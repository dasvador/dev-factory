import contextvars
import hashlib
import json
import asyncio
import logging
import os
import re
import signal
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Mapping, Optional
from zoneinfo import ZoneInfo

from app.core import workspace_paths
from app.core.config import settings
from app.services.project_type_utils import detect_project_type
from app.services.evolution_guardian import evolution_guardian
from app.services import guide_parts
from app.services import guide_relevance
from app.services import sandbox_runner
from app.services import sdk_phase
from app.services.context_budget import resolve_execution_model
from app.services.claude_pty_runtime import (
    CLAUDE_PRINT_JSON_ARGS,
    PTYPhaseRequest,
    PTYPhaseResult,
    PTYPhaseSession,
    PhaseWatchdogConfig,
    append_completion_marker_instructions,
    build_runtime_env,
    model_cli_env,
    run_claude_print_phase,
)

logger = logging.getLogger(__name__)

# Phases that answer USERS on the host with model-written shell (`mysql`, Bash) — they get an
# allowlisted env (claude_pty_runtime.model_cli_env) instead of the factory's whole environment.
MODEL_ENV_PHASES = frozenset({"answer_project_question",
                              # the factory PR reviewer reads model-written text: it gets the
                              # allowlisted env, never the factory's secrets (factory_verify.py)
                              "factory_pr_review"})


def _prompt_only_cwd() -> str:
    """cwd for every prompt-in/text-out phase below, so the CLI does not load the
    factory's own CLAUDE.md as ancestor memory.

    Delegates rather than aliasing the function object, so a reload of the paths module
    (tests do this to exercise ``FACTORY_WORKSPACES_ROOT``) can't leave this pointing at a
    stale implementation. See app/core/workspace_paths.prompt_only_cwd().
    """
    return workspace_paths.prompt_only_cwd()


# ── MAB (Multi-Armed Bandit) Strategy Settings ─────────────────────────────
# Fallback chain: if a strategy underperforms, escalate to the next one.
# minimalist is the last resort and is never dropped.
STRATEGY_CHAIN: List[str] = ["tdd_warrior", "detective", "architect", "minimalist"]
EPSILON: float = 0.10          # 10 % exploration rate
MAB_MIN_SAMPLES: int = 5       # minimum samples before MAB kicks in
MAB_THRESHOLD: float = 0.60    # success-rate threshold; below this → switch


def _load_strategy_stats() -> dict:
    """The FROZEN legacy totals from evolution_memory.json (read-only since 2026-10-28).

    Results used to be written there as read → add → write with only an in-process lock, so
    two tickets finishing together (or two worker processes) dropped each other's counts. New
    results go to the `strategy_results` table (`record_strategy_result`); these old totals are
    added to the SQL aggregate (`load_strategy_stats`) so the selector does not restart from 0.
    """
    try:
        memory = evolution_guardian.load_memory()
        return memory.get("strategy_stats", {})
    except Exception as e:
        logger.error(f"[MAB] Failed to load strategy stats: {e}")
        return {}


async def load_strategy_stats(sessionmaker=None) -> dict:
    """Win/loss per strategy = frozen legacy totals + COUNT over `strategy_results`.
    A DB failure falls back to the legacy totals (the selector still works)."""
    stats = {k: dict(v) for k, v in _load_strategy_stats().items()}
    try:
        from sqlalchemy import case, func, select
        from app.models import StrategyResult, async_session_maker
        async with (sessionmaker or async_session_maker)() as db:
            rows = (await db.execute(
                select(StrategyResult.strategy, func.count(),
                       func.sum(case((StrategyResult.success.is_(True), 1), else_=0)))
                .group_by(StrategyResult.strategy)
            )).all()
        for strategy, total, wins in rows:
            entry = stats.setdefault(strategy, {"success": 0, "fail": 0, "total": 0})
            total, wins = int(total or 0), int(wins or 0)
            entry["success"] = entry.get("success", 0) + wins
            entry["fail"] = entry.get("fail", 0) + (total - wins)
            entry["total"] = entry.get("total", 0) + total
    except Exception as e:  # noqa: BLE001 — stats are advisory; never block a ticket
        logger.error(f"[MAB] Failed to load strategy results from DB: {e}")
    return stats


async def record_strategy_result(strategy: str, success: bool, *, ticket_id: Optional[int] = None,
                                 category: Optional[str] = None, sessionmaker=None) -> None:
    """One INSERT into `strategy_results` — atomic, so concurrent results are never lost.
    Fire-and-forget: a failure is only logged."""
    try:
        from app.models import StrategyResult, async_session_maker
        async with (sessionmaker or async_session_maker)() as db:
            db.add(StrategyResult(ticket_id=ticket_id, strategy=strategy, category=category,
                                  success=bool(success)))
            await db.commit()
        logger.info(f"[MAB] recorded {strategy}: {'success' if success else 'fail'} (ticket={ticket_id})")
    except Exception as e:  # noqa: BLE001
        logger.error(f"[MAB] Failed to save strategy result: {e}")


class ClaudeCLIPersistentError(Exception):
    """Base exception for Claude CLI errors that should not be retried."""
    pass


class ClaudeRateLimitError(ClaudeCLIPersistentError):
    """Claude CLI rate limit hit - retrying immediately is pointless."""
    pass


class ClaudeAuthError(ClaudeCLIPersistentError):
    """Claude CLI authentication failure - requires manual intervention."""
    pass


class ClaudePromptTooLongError(ClaudeCLIPersistentError):
    """The assembled prompt exceeded the model's context window.

    Deterministic per prompt: the CLI answers `Prompt is too long` in seconds and
    the SAME ticket re-run assembles the SAME prompt, so retrying is pointless —
    the prompt has to get smaller (fewer/short injected sections, smaller
    project_structure) before this ticket can run at all.
    """
    pass


# Patterns to detect persistent errors from Claude CLI stdout
_RATE_LIMIT_PATTERNS = [
    "rate limit",
    "too many requests",
]

# The plan-limit message embeds the model/plan name, e.g.
#   "You've hit your Sonnet limit · resets 9pm (Asia/Seoul)"
#   "You've hit your Opus limit · resets ..."  /  "You've hit your usage limit"
# so a fixed "you've hit your limit" substring misses it. This regex matches the
# variable model name and the distinctive "limit · resets <time>" tail (model-agnostic),
# plus the older "usage limit reached" / "N-hour limit" forms.
_RATE_LIMIT_REGEX = re.compile(
    r"you'?ve hit your\b.{0,40}?\blimit"   # "You've hit your [Sonnet/Opus/usage] limit"
    r"|\blimit\s*[·⋅]\s*resets"            # "limit · resets 9pm"
    r"|usage limit reached"
    r"|\b\d+\s*-?\s*hour limit",           # "5-hour limit"
    re.IGNORECASE,
)

_AUTH_ERROR_PATTERNS = [
    "not logged in",
    "please run /login",
    "authentication required",
    "unauthorized",
]

# What the CLI prints when its own login is gone. Matched ONLY against the health ping, whose
# whole answer is "pong" or an error — there is no model-written text to false-positive on.
# Ticket output is model-written (a login-bug fix says "failed to authenticate"), which is why
# `_AUTH_ERROR_PATTERNS` above stays narrow. Measured 2026-10-31~11-03: 28 hourly pings failed
# with "Failed to authenticate: OAuth session expired and could not be refreshed", which none
# of `_AUTH_ERROR_PATTERNS` matches, and nobody was told for 3½ days.
_PING_AUTH_PATTERNS = (
    "not logged in",
    "please run /login",
    "failed to authenticate",
    "oauth session expired",
    "oauth token has expired",
    "invalid auth token",
    "authentication_error",
)


@dataclass
class PingResult:
    """`kind`: `ok`, `auth` (the account's login is gone — a human must log in again) or
    `error` (anything else: timeout, rate limit, CLI crash — the hourly retry handles it)."""
    ok: bool
    kind: str
    detail: str = ""


def _ping_failure(detail: str) -> PingResult:
    detail = (detail or "").strip()
    low = detail.lower()
    return PingResult(False, "auth" if any(p in low for p in _PING_AUTH_PATTERNS) else "error", detail)


_PROMPT_TOO_LONG_PATTERNS = [
    "prompt is too long",
    "prompt too long",
    "input length and `max_tokens` exceed context limit",
]

# The Claude CLI reports some failures as ordinary *stdout text* with a SUCCESS exit
# status — e.g. `Prompt is too long` (18 chars, returned in ~8s). Such a string is
# non-empty, so every caller that only checks "did we get output?" accepts it as the
# model's answer: it gets saved as a ticket work summary, cached as a guide/document
# summary, and recorded as a strategy win. Ticket #2834 is the measured case (four
# runs, all 18 chars, all booked as success). These markers make that text
# recognizable as "no answer at all".
#
# Sibling of project_spec_service._is_bad_response, which guards the spec MAP/REDUCE
# path with its own (prose-tuned) threshold. Kept separate on purpose — the two paths
# have different notions of "a plausibly real answer".
#
# Two match modes, because "starts with an error word" is NOT the same claim for every
# marker. `Connection refused` is ALSO how a real work summary in this codebase opens
# ("Connection refused 오류를 재현해 커넥션 풀 설정을 수정했습니다") — matching that as a prefix
# throws away finished work. So:
#
#   PREFIX  — reads as an error report no matter what follows it. The CLI's own punctuation
#             is part of the marker where it has any (`API Error:`), which is what separates
#             the report from a summary that happens to start with the same words.
#   EXACT   — the response IS the phrase and nothing else. These words are too ordinary to
#             judge by their first occurrence, so only a bare one-liner counts.
_CLI_ERROR_RESPONSE_PREFIXES = (
    "prompt is too long", "prompt too long",
    "api error:",
    "unable to connect to",
    "invalid api key",
    "credit balance is too low",
    "claude ai usage limit reached",
)

_CLI_ERROR_RESPONSE_EXACT = (
    "overloaded", "connection error", "connection closed", "connection refused",
    "econnrefused", "request timed out", "internal server error",
    "connection closed mid-response",
)

# Real CLI error reports are one short line — the measured ones run 18-80 chars
# (`Prompt is too long` = 18, `API Error: Connection closed mid-response` = 41). The bound
# is what keeps a genuine summary that merely *quotes* an error out of the prefix rule; it
# is deliberately near the observed maximum rather than generous, because a Korean work
# summary is often short too and 600 chars covered most real ones.
_CLI_ERROR_RESPONSE_MAX_LEN = 200


def detect_cli_error_response(text: Optional[str]) -> Optional[str]:
    """Return the matched marker if `text` is a Claude CLI error masquerading as output.

    Returns None for a real answer (including an empty one — emptiness is already
    handled by every caller).
    """
    t = (text or "").strip()
    if not t or len(t) > _CLI_ERROR_RESPONSE_MAX_LEN:
        return None
    head = t.lstrip("#>*- \t\r\n").lower()
    for marker in _CLI_ERROR_RESPONSE_PREFIXES:
        if head.startswith(marker):
            return marker
    bare = head.rstrip(" \t\r\n.!。·").strip()
    for marker in _CLI_ERROR_RESPONSE_EXACT:
        if bare == marker:
            return marker
    return None


def _accepted_output_text(result, phase: str = "") -> str:
    """``result.output_text``, emptied when it is a CLI error masquerading as output.

    ``_run_text_phase_via_pty`` does this for the helper phases it wraps, but six callers
    drive ``_run_phase_via_pty`` directly and read ``output_text`` themselves. Leaving
    them on the exit-code check alone contradicts this module's own premise — that the
    CLI reports some failures as ordinary stdout text — and two of them **commit the
    result to the customer's repository**: `update_project_structure` writes
    ``project_structure.md`` and its sanitizer explicitly returns header-less text
    unchanged, so an 18-char `Prompt is too long` would be committed and pushed as the
    project's structure document (the pollution this file already documents for #1578).

    Emptying rather than raising is deliberate: every one of those callers already has a
    correct empty-response path (keep the current document / fall back to the originals /
    return None), so this reuses their own decision instead of inventing one. Call it
    AFTER the ``status != "success"`` block — that block feeds the raw text to
    ``_detect_persistent_error`` and must keep seeing it.
    """
    text = getattr(result, "output_text", "") or ""
    marker = detect_cli_error_response(text)
    if not marker:
        return text
    logger.error(
        "Claude CLI returned an error string as output — treating as no answer "
        "(phase=%s, session=%s, marker=%r, text=%r)",
        phase or getattr(result, "phase_name", "?"),
        getattr(result, "session_id", "?"), marker, text.strip()[:120],
    )
    return ""


def is_prompt_too_long(text: Optional[str]) -> bool:
    """True if `text` is the CLI's context-window-overflow report.

    Two steps, deliberately: the marker check decides *whether this is an error at all*
    (that is where the false-positive guarding lives), then the overflow phrase is looked
    for ANYWHERE in it. Keying off which marker matched instead missed the wrapped form —
    `API Error: 400 {... "message":"prompt is too long: 215068 tokens > 200000 maximum"}`
    matches on `api error:`, so it was classified transient and sent to the 3× retry path,
    where every retry assembles the same oversized prompt and overflows identically.
    ``_detect_persistent_error`` already substring-matches the same phrases; the two must
    not disagree about the same string.
    """
    if not detect_cli_error_response(text):
        return False
    low = (text or "").lower()
    return any(p in low for p in _PROMPT_TOO_LONG_PATTERNS)


def _detect_persistent_error(stdout_text: str, stderr_text: str) -> Optional[Exception]:
    """Detect persistent errors from Claude CLI output that should not be retried.

    Returns an appropriate exception if a persistent error is detected, None otherwise.
    """
    combined = (stdout_text + " " + stderr_text).lower()

    for pattern in _PROMPT_TOO_LONG_PATTERNS:
        if pattern in combined:
            return ClaudePromptTooLongError(stdout_text.strip() or stderr_text.strip())

    if _RATE_LIMIT_REGEX.search(combined):
        return ClaudeRateLimitError(stdout_text.strip() or stderr_text.strip())

    for pattern in _RATE_LIMIT_PATTERNS:
        if pattern in combined:
            return ClaudeRateLimitError(stdout_text.strip() or stderr_text.strip())

    for pattern in _AUTH_ERROR_PATTERNS:
        if pattern in combined:
            return ClaudeAuthError(stdout_text.strip() or stderr_text.strip())

    return None


@dataclass
class RecentTicketsAnalysis:
    context_summary: str    # Context string for relevant ticket summaries
    is_bug_loop: bool       # Whether AI determined this is a repeated same-bug loop
    loop_reasoning: str     # AI's reasoning for the bug loop verdict


# AI output logs directory
AI_OUTPUTS_DIR = Path(__file__).parent.parent.parent / "ai_outputs"
AI_OUTPUTS_DIR.mkdir(exist_ok=True)

# Prompt templates directory
PROMPT_TEMPLATES_DIR = Path(__file__).parent.parent / "prompt_templates"

# Summary cache directories
CACHE_DIR = Path(__file__).parent.parent.parent / "data"
GUIDE_SUMMARY_CACHE_PATH = CACHE_DIR / "guide_summary_cache.json"

# ⚠️ 가이드 요약은 **티켓과 무관해야 한다.** 그러지 않으면 캐시가 거짓말을 한다.
#
# 요약 프롬프트는 원래 "이 티켓에 필요한 부분만 뽑아라"(제목·설명을 프롬프트에 넣고,
# 무관하면 `NONE` 한 줄)였는데 저장은 티켓이 없는 키로 했다. 그래서 **그 가이드 파일이
# 마지막으로 바뀐 날 처음 도착한 티켓 하나가 그 뒤 모든 티켓이 볼 내용을 결정**했다.
#
# 실측 (2026-08-25, data/guide_summary_cache.json): web/spec 티켓에 실리는 가이드 9개 중
#   ai_api / batch_jobs / openai_vision / payment_integration / social_login  = 문자 그대로 "NONE" (4자)
#   unit_test_writing = 어느 일본어 문구 삭제 티켓용 요약(`grep -rn "バージョン" src/test/`)
# 즉 5개가 아무것도 전달하지 않고, 2개는 남의 티켓 지시서였다. openai_vision 은 07-27 부터
# **29일** 동결. p70/p71 이 결제 작업을 하는 동안 payment_integration 은 "NONE" 이었다.
#
# 뿌리는 오래된 설계 모순이지만, 예전에는 캐시 검증이 **가이드 전체 mtime 사전 비교**
# (`cached_mtimes == current_mtimes`)라 야간 크론이 web_dev_guide.md 를 매일 건드리는 것만으로
# 통짜 요약이 매일 새로 만들어졌다 — 오염의 수명이 하루였다. PR b8207cc(2026-06-10)가
# 가이드별 캐시로 옮기며 그 세척 장치를 없애고(가이드별 mtime) 키에서 type·category 까지
# 빼면서, 수명이 "그 파일이 다시 바뀔 때까지"로, 반경이 전역으로 늘었다.
#
# 그래서 이제 요약은 티켓을 보지 않는다. 캐시 키도 **내용 해시**다(아래 `_guide_cache_key`) —
# 같은 입력이면 같은 출력이므로 캐시가 정당해지고, 모든 티켓이 같은 것을 본다.
_GUIDE_SUMMARY_PROMPT_VERSION = "v3-ticket-independent-budgeted"

# ⚠️ 티켓 무관 요약은 **분량이 늘어난다.** 티켓 좁히기가 빠졌으니 당연한 결과인데,
# 이 시스템에는 그 여유가 없다. 실측(2026-08-25, `~/.claude/projects/*/*.jsonl` 첫 usage,
# 입력 8만 토큰 초과 2,606건): 최상위가 **199,305 토큰 = 창의 100%** 이고 197~199K 구간이
# 줄지어 있다. 상위 구간의 여유는 29K 가 아니라 **0** 이다. `prompt_too_long` 도 이미
# 08-24 6건 · 08-25 1건 나고 있다.
#
# 예산 없이 재보면 가이드 섹션이 13,151자 → 약 88,000자(+22,000 토큰)로 6.7배가 된다
# (`openai_vision` 13,038→10,316 · `payment_integration` 40,522→12,698 ·
#  `social_login` 109,374→27,178). 그걸 얹으면 85% 티켓이 96% 가 되고, 08-15 코드리뷰가
# 죽은 지점이 **93%** 다(프롬프트는 수락됐는데 툴 결과를 담을 다음 턴이 안 들어갔다).
# 정확성을 고치면서 프롬프트 초과를 늘리는 교환은 성립하지 않는다.
#
# ⚠️ **예산은 총량으로 잡는다.** 가이드당으로 잡으면 8~9개가 모였을 때 합이 예측 불가고,
# 실제 구속 조건은 티켓 프롬프트 총량이다. 현행 13,151자의 2배 = 85% 티켓이 87% 로 가는 선.
#
# 🔴 **이 값은 「달성 목표」가 아니라 「넘으면 다른 처방이 필요하다」는 임계다.**
# v3 실측(2026-08-25): 소프트 목표 2,600 을 프롬프트에 실어도 **원문이 13K 든 109K 든
# 결과가 4.2K~6.6K 로 수렴한다**(openai_vision 13,038→4,186 · payment_integration
# 40,522→6,226 · social_login 109,374→6,310 · ai_api 6,304 · batch_jobs 6,562 ·
# unit_test 6,358 · tech_stack 703 raw). 7개 소계 **36,649자** — `web_dev_guide` 를 빼고도
# 이미 초과다. 즉 **어떤 per-guide 예산으로도 이 값에 도달할 수 없다.**
# ⚠️ **그러니 다음 사람은 상시 경고를 보고 "규칙을 깎아 맞추자"로 가면 안 된다.** 그건 이
# 절이 고친 것을 되돌리는 길이다(v3 에서 이미 `social_login` 의 `DUMMY_HASH` 타이밍 방어와
# `trustHost` 가 v2 대비 사라졌다 — 모델은 "MUST/NEVER 를 깎지 마라"를 안 지킨다).
# 값을 올리는 것도 답이 아니다 — 45,000 은 +8K 토큰이라 85% 티켓이 89%, 상위 구간은 이미
# 100% 다. 초과가 상시라면 그것은 **어떤 가이드를 실을지 좁히라**는 신호다.
GUIDE_SECTION_BUDGET = 26_000
# 예산 초과 경고 dedup — (가이드 조합, 5K 버킷). 상시 조건이라 티켓마다 찍으면 소음이다.
_GUIDE_BUDGET_WARNED: set = set()
# 같은 이유의 1회성 경고 억제 — (project_id, 10K 버킷) 당 한 번.
_PROMPT_SIZE_WARNED: set = set()
# 총량을 대표 가이드 수(web/spec 9개)로 나눈 가이드당 **소프트** 목표. 프롬프트에 싣지만
# 모델이 지키는 제약이라 아래 결정적 확인이 반드시 함께 있어야 한다.
GUIDE_SUMMARY_TARGET = 2_600
# ⚠️ **작은 가이드는 요약하지 않고 원문으로 넣는다 — 단, 기준은 압축비가 아니라 절대 크기다.**
# 압축비로 잡으면 역효과가 난다: `openai_vision` 은 요약이 79% 라 "요약 이득이 없다"로
# 보이지만, 원문 13,038 vs 요약 10,316 이라 원문 주입은 오히려 **+2,722자**다. 하한은
# 시간을 아끼지 크기를 아끼지 못한다. 그래서 **목표치 이하인 가이드만** 원문으로 보낸다 —
# 그러면 원문이 요약 목표를 넘을 수 없으므로 예산이 커질 수 없고, CLI 호출 한 번을 던다
# (`tech_stack_guide` 703바이트가 이 경우다).
GUIDE_RAW_INJECT_MAX = GUIDE_SUMMARY_TARGET
DOC_SUMMARY_CACHE_PATH_TEMPLATE = "doc_summary_cache_{project_id}.json"

# 🔴 **티켓마다 도는 보조 단계는 텍스트를 넣고 텍스트를 받는다 — CLI 의 도구·MCP·동적 시스템
# 프롬프트가 필요 없다.** 그런데 그 단계들이 Claude Code 의 기본 구성을 통째로 실어 보냈고,
# 우리 프롬프트(최근 티켓 요약 ≈ 8.6K자)보다 그 고정비가 훨씬 컸다. 실측(2026-10-03, 같은
# 한 줄 "Reply with exactly: OK", sonnet, 조상 CLAUDE.md 없는 빈 디렉터리, 콜드):
#
#     기본                                              $0.0490  cache_write 11,717
#     --tools ""                                        $0.0128  cache_write  3,023
#     + --strict-mcp-config                             $0.0083  cache_write  2,039
#     + --exclude-dynamic-system-prompt-sections        $0.0076  cache_write  1,863   ← 여기까지 기본
#     + --setting-sources ""                            $0.0049  cache_write  1,144
#
# ⚠️ **목록에 넣는 조건은 「프롬프트가 도구를 요구하지 않는다」이다.** 도구를 쓰는 단계(로그 분석은
#   Read 로 파일을 연다, 브라우저 테스트는 MCP 를 쓴다, 질문 답변은 이미지를 Read 한다)에 붙이면
#   조용히 깨진다. 그래서 전역 기본이 아니라 **이름으로 고른 허용 목록**이다.
# ⚠️ `--setting-sources ""` 는 기본에서 뺐다 — 사용자 설정의 env·훅을 끄는데, 운영 서버의
#   사용자 설정에 무엇이 있는지(프록시·base URL 등)는 여기서 확인할 수 없다. 얻는 것은 호출당
#   $0.0027 뿐이다.
# `FACTORY_LEAN_TEXT_PHASES=off` 로 되돌린다.
TEXT_ONLY_PHASES = frozenset({
    "analyze_and_summarize_guides",       # 가이드 요약 + haiku 파트 선택 (가이드 원문을 프롬프트에)
    "analyze_and_summarize_documents",    # 프로젝트 문서 요약 (문서 원문을 프롬프트에)
    "summarize_recent_tickets_context",   # 최근 티켓 요약 (티켓 본문을 프롬프트에)
})
TEXT_ONLY_CLI_ARGS = ("--tools", "", "--strict-mcp-config", "--exclude-dynamic-system-prompt-sections")


# Does the installed CLI know these flags? Checked once per process. An older `claude` on a
# server would exit "unknown option" and the summarizers would quietly return nothing (only
# "completion marker missing and output empty" in the log) — every ticket losing its document
# and recent-ticket context while the health check, which does not use these flags, stays green.
_LEAN_FLAGS_SUPPORTED: Optional[bool] = None


def _cli_supports_lean_flags(claude_cmd: Optional[str] = None) -> bool:
    global _LEAN_FLAGS_SUPPORTED
    if _LEAN_FLAGS_SUPPORTED is None:
        import subprocess
        try:
            out = subprocess.run([claude_cmd or shutil.which("claude") or "claude", "--help"],
                                 capture_output=True, text=True, timeout=20)
            help_text = (out.stdout or "") + (out.stderr or "")
            _LEAN_FLAGS_SUPPORTED = all(f in help_text for f in (
                "--tools", "--strict-mcp-config", "--exclude-dynamic-system-prompt-sections"))
        except Exception as e:  # noqa: BLE001
            logger.warning("[LeanText] could not read `claude --help` (%s) — text phases run with defaults", e)
            _LEAN_FLAGS_SUPPORTED = False
        if not _LEAN_FLAGS_SUPPORTED:
            logger.warning("[LeanText] the installed claude CLI lacks --tools/--strict-mcp-config/"
                           "--exclude-dynamic-system-prompt-sections — text phases run with the full "
                           "default configuration (upgrade the CLI to cut their fixed cost)")
    return _LEAN_FLAGS_SUPPORTED


def text_phase_cli_args(phase_name: str, environ: Optional[Mapping[str, str]] = None) -> List[str]:
    e = os.environ if environ is None else environ
    if (e.get("FACTORY_LEAN_TEXT_PHASES") or "on").strip().lower() in ("0", "off", "false", "no"):
        return []
    if phase_name not in TEXT_ONLY_PHASES or not _cli_supports_lean_flags():
        return []
    return list(TEXT_ONLY_CLI_ARGS)

# 티켓 제목 길이 — 프롬프트에 싣는 **소프트 목표**와, 코드가 재는 **경고 임계**를 나눈다
# (`GUIDE_SUMMARY_TARGET` ↔ `GUIDE_SECTION_BUDGET` 과 같은 관용구). 목표는 모델이 조준할
# 값이고, 경고는 "명백히 넘친 것"만 세야 소음이 되지 않는다.
#
# ⚠️ **두 값 모두 잠정이다 — "읽기 쉽다"의 라벨 데이터가 없어서 지금은 정할 수 없다.**
# 근거로 쓸 수 있는 것은 실측 분포뿐이다. ⚠️ **모집단을 반드시 함께 적을 것** — 아래 두
# 숫자는 서로 다른 모집단에서 나왔고, 그걸 안 적었다가 리뷰에서 재현이 안 됐다.
#
#   (A) 생성기가 쓴 제목    n=196  평균 67 · 중앙값 64 · p90 99.5 · 최대 158 · 70자 초과 35%
#       created_time >= '2026-08-20' AND (description LIKE '%## 구현%' OR '%## 목적%')
#       AND title NOT LIKE '[Browser Test]%'/'[CODE REVIEW]%'/'[Auto-Bug]%'
#   (B) 자동생성 4계열 제외  n=298  평균 62 ·                        70자 초과 **24%**
#       created_time >= '2026-08-20'
#       AND title NOT LIKE '[Browser Test]%'/'[CODE REVIEW]%'/'[Auto-Bug]%'/'[Immune]%'
#
# ⚠️ 중앙값은 **64** 다. 초안의 62 는 10자 버킷 히스토그램에서 눈대중한 값이라 틀렸다
# (62 는 45퍼센타일 = 196개 중 89번째). p90 은 선형보간 99.5 / nearest-rank 102 다 —
# 분위수는 관례에 따라 값이 달라지므로 **어느 관례인지 함께 적을 것.**
#
# 다중 절(`및`/`: `/` + `)은 (A)에서 83건 42%. 60자 초과 115건 중 다중 절은 49건뿐이라
# **"한 제목 = 한 가지"만으로는 긴 제목의 절반밖에 못 잡는다** — 나머지는 이유·범위 한정까지
# 제목에 넣어서 길다. 그래서 규칙의 본체는 길이가 아니라 「독자는 사람이고, 제목은 자족적일
# 필요가 없다」이고, 아래 숫자는 보조다.
#
# ⚠️ **길이 상한을 코드로 자르지 않는다.** 자르면 정보가 조용히 사라지고, 그건 이 규칙이
# 없애려는 병과 같은 종류다. 넘치면 경고만 남기고 등록은 그대로 진행한다.
TICKET_TITLE_TARGET_CHARS = 50
# 경고 임계 — 위 (B) 모집단의 상위 24% 지점(같은 값이 (A)에서는 상위 35%다).
# 목표(50)로 경고하면 (B)의 40%가 울려 배경 소음이 된다.
#
# ⚠️ 이 임계가 실제로 관측하는 모집단은 (A)·(B) 어느 쪽도 아니다 — `warn_on_long_titles` 는
# 생성기뿐 아니라 `[Browser Test]`·`[CODE REVIEW]`·대화하기 raw-action 폴백에도 걸려 있다
# (프롬프트는 각자의 몫이라 안 고치지만, 계측에서 빼면 초과의 43%가 분포에서 사라진다).
# 그 두 계열은 초과율이 각각 91%·94%라, 쌓인 분포로 값을 다시 고를 때는 **계열별로 나눠서**
# 볼 것. 통짜 평균으로 보면 생성기 쪽 개선이 그 둘에 묻힌다.
TICKET_TITLE_WARN_CHARS = 70


def warn_on_long_titles(tickets: list, project_id: Optional[int] = None) -> list:
    """생성기가 낸 제목 길이를 **코드가 재고**, 임계를 넘으면 그 제목의 이름을 남긴다.

    ⚠️ 프롬프트에 "약 N자" 를 적는 것만으로는 부족하다 — 모델이 지키는 소프트 제약이라
    넘쳐도 아무 일이 일어나지 않는다(`_log_guide_section_size` 와 같은 이유). 조용히
    통과시키면 임계를 재조정할 분포 자체가 쌓이지 않는다.

    🔴 **자르지 않는다.** 자르면 제목에서 정보가 조용히 사라지고, 그건 이 규칙이 없애려는
    병과 정확히 같은 종류다. 넘치면 경고만 남기고 티켓은 **그대로** 돌려준다 — 그래서
    반환값은 입력 리스트 그 자체다(호출부가 이 함수를 감싸도 동작이 바뀌지 않는다).
    """
    try:
        for ticket in tickets or []:
            if not isinstance(ticket, dict):
                continue
            title = ticket.get("title") or ""
            if len(title) > TICKET_TITLE_WARN_CHARS:
                logger.warning(
                    "[TICKET-TITLE] %d chars (warn>%d, target %d) project=%s | %s",
                    len(title),
                    TICKET_TITLE_WARN_CHARS,
                    TICKET_TITLE_TARGET_CHARS,
                    project_id,
                    title,
                )
    except Exception as e:  # 계측은 부가 기능이다 — 어떤 실패도 티켓 생성을 막지 않는다.
        logger.debug("[TICKET-TITLE] length check skipped: %s", e)
    return tickets

# Guide part-selection / size bounds. A single 617K guide overflows the
# summarizer's context, and its old failure path returned the FULL guide ->
# "Prompt is too long" (#2195/#2196). These bound every path.
#
# ⚠️ **The budget bounds the RULE Parts, not the whole slice** — the core is
# always injected whole (``guide_parts.assemble_selected``). The old whole-slice
# reading silently dropped core Parts once core outgrew the number, which it
# quietly did: core was ~219K when the 300K constant was written and measured
# **448,038 chars on 2026-08-06** (web_dev_guide.md, Part 0-10; full file 448K
# because rotation had archived every rule Part). So the summarizer input is
# ``core + <= GUIDE_RULE_BUDGET``, and core has its own alarm below.
PART_SELECTION_THRESHOLD = 150_000   # only guides larger than this use part-selection
GUIDE_RULE_BUDGET = 60_000           # max chars of RULE Parts added on top of core
# 요약이 실패했을 때 대신 싣는 원문의 상한.
#
# 🔴 **120,000 이던 이 값이 티켓을 죽이고 있었다.** 실측(2026-08-26 #3649, p71):
#     15:06:04  Error summarizing guide web_dev_guide.md: Prompt is too long
#     15:06:04  [GUIDE-FALLBACK] → web_dev_guide.md 120,042(fallback)
#     15:06:46  Ticket#3649  Prompt is too long                    ← 티켓도 죽음
#   guides 절이 23,843 → **136,940자(5.7배)**, 프롬프트가 199,021 → **312,395자**가 됐다.
#
# ⚠️ 폴백의 의도는 "요약이 실패해도 규칙은 주자" 인데, 120,000 에서는 **티켓이 죽어서
#   아무것도 못 준다**. 즉 의도가 스스로를 부정하는 값이었다. 12,000 이면 잘린 원문의
#   10%만 남지만, 0%(사망)보다는 낫다 — 이게 이 변경의 전부다.
#
# 값의 근거: 같은 가이드의 **정상 요약본 실측 분포**(2026-08-26, 6콜 + 보유 로그 15건)가
#   6,110 ~ 10,643자다. 폴백을 그 상단 근처에 두면 요약이 실패해도 프롬프트가 정상
#   범위를 벗어나지 않는다. 요약본보다 크게 잡을 이유가 없다 — 잘린 원문은 앞부분뿐이라
#   정보 밀도가 요약본보다 낮다.
#
# ⚠️ 이건 **요약 실패 자체를 고치지 않는다.** 근본은 `web_dev_guide` 의 core 450,253자가
#   예산 면제로 요약기에 통째로 들어가 그 한계를 넘기는 것이다
#   (`[GUIDE-CORE][WARN] core alone is 450253 > ceiling 320000`). 손댈 곳은
#   `core_part_max` 이고 별도 작업이다. 이 상수는 그 실패가 **티켓까지 죽이는 것**만 막는다.
GUIDE_FALLBACK_CAP = 12_000

# Core is unbounded by construction (it is never rotated and never dropped), so
# the only defence is that it cannot grow quietly. Crossing this logs a warning
# naming the guide and its size; it does NOT truncate — a silent bound is what
# the whole-slice budget already got wrong.
GUIDE_CORE_CEILING = 320_000         # core alone above this => shout (2026-08-06: 448K)
# (guide_name, core_chars) already warned about. Keyed on size so a core that
# grows further warns again, while a standing 448K does not repeat per ticket.
_CORE_CEILING_WARNED: set = set()


def _truncate_guide_fallback(content: str, cap: int = GUIDE_FALLBACK_CAP) -> str:
    """Last-resort fallback when a guide's summarization fails.

    NEVER returns the full content (that is what put 617K into the prompt and
    caused "Prompt is too long"). Prefers the foundational core if it fits the
    cap, otherwise a hard char-slice — always bounded.
    """
    if len(content) <= cap:
        return content
    try:
        parts = guide_parts.split_guide_parts(content)
        core = "".join(p.body for p in parts if p.is_core)
        if 0 < len(core) <= cap:
            return core + "\n\n<!-- non-core guide parts omitted to fit context -->\n"
    except Exception:
        pass
    # ⚠️ The one path where the core-is-never-dropped invariant does NOT hold, and
    # it cannot: summarization already failed, so the choice is a bounded slice or
    # a context overflow. On the 2026-08-06 guide (core 448K vs a 120K cap) this
    # yields title + Part 0 + half of Part 1 — no Security, no Accessibility.
    # Behaviour is deliberately unchanged here; what changes is that it says so.
    # A ticket that quietly got a third of its guide looks identical to one that
    # got all of it, and that is how the last two silences started.
    logger.warning(
        "[GUIDE-FALLBACK][WARN] summarization failed and the core does not fit "
        "the %d-char fallback cap (guide is %d chars) — falling back to a HARD "
        "SLICE. Core Parts past the cut are missing from this ticket's guide.",
        cap, len(content),
    )
    return content[:cap] + "\n\n<!-- guide truncated to fit context -->\n"


# Other prompt inputs that scale with PROJECT size (not guide size). They have no
# Part structure to select, so they are bounded by a plain char cap. Without this,
# a large project's documents/ or project_structure.md overflow the context the
# same way the guide did — the same "Prompt is too long" class of bug.
DOC_SUMMARY_INPUT_CAP = 200_000   # docs fed INTO the summarizer (one sonnet call)
# 문서 요약이 **빈 응답**을 냈을 때 대신 싣는 원문의 상한.
#
# 🔴 **80,000 은 `GUIDE_FALLBACK_CAP` 120,000 과 같은 병이다** — 요약 실패의 대가로
#   프롬프트를 폭발시켜 티켓을 죽인다. 실측(2026-08-26):
#     정상 문서 요약 출력   2,094 ~ 4,780자
#     p70·p71 프롬프트      199,021 ~ 208,806자  ← 여유가 거의 없다
#   여기서 문서 폴백이 걸리면 +80,000자 = **즉사**다. #3649 는 documents 50,381자였으므로
#   폴백이었다면 198,734 → 246,734자가 됐다.
#
# ⚠️ 실패는 실제로 일어난다 — 보유 로그에 문서 요약 실패 **10건**(2026-08-24 3건 연속 포함).
#   다만 그중 `PTY phase failed` 경로는 `return ""`(문서 절 없이 진행)이라 안전하고,
#   위험한 것은 **빈 응답** 경로 하나다. 이 상수는 그 경로에서만 쓰인다.
#
# 값의 근거: 정상 요약 출력 상단(4,780)의 약 1.7배. 잘린 원문은 앞부분뿐이라 요약본보다
#   정보 밀도가 낮으므로 더 크게 잡을 이유가 없고, 8,000이면 프롬프트가 정상 범위를
#   벗어나지 않는다.
DOC_FALLBACK_CAP = 8_000
# 프롬프트에 싣는 project_structure 원문 상한.
#
# 🔴 **죽는 선은 문자가 아니라 토큰이다.** 2026-08-27 코퍼스(p70·p71 티켓 #3600~#3653 의
#   CLI 트랜스크립트 **83세션 전량** — 첫 실모델 `usage` 가 읽히지 않아 빠진 세션은 **0건**
#   이다)에서 죽음/생존이 완전히 갈렸다 — 겹치는 판이 하나도 없다:
#     죽음 10판 최저 **172,977**  (최고 203,334)
#     생존 73판 최대 **172,922**
#   ⚠️ **그러므로 이 코퍼스가 말하는 것은 "벽이 172,922~172,977 구간에 있다"이지
#   "172,000 이 상수다"가 아니다.** 벽 = 창 − (출력 + 그 턴의 툴 결과)라 **파생값**이고,
#   모델·`max_tokens`·툴 결과 크기가 바뀌면 움직인다. 상수로 굳히지 말 것.
#   ⚠️ 판정은 `model=='<synthetic>'` 레코드로 한다. 느슨한 문자열 grep 으로 세면 **오탐이
#   난다** — 이 문제를 다루던 티켓(#3618·#3621·#3622)이 `tool_result`·`attachment` 안에
#   `too long` 을 담고 있어 초판이 4건을 "대화 도중 사망"으로 잘못 셌다(synthetic 레코드 0건).
#
# ⚠️ **기전 — 죽는 것은 첫 요청이 아니라 두 번째 요청이다.** 죽은 10판 전부 구조가 같다:
#   조립한 프롬프트로 첫 요청 → **정상 응답**(실응답 턴 1회, thinking/텍스트/tool_use) →
#   tool_result 가 붙은 다음 요청 → `model=<synthetic>` · usage 전부 0 · 본문
#   `Prompt is too long`. 즉 여기 적힌 토큰 값은 **거절된 요청의 크기가 아니라 그 앞
#   첫 턴의 입력 크기**이고(그래서 값이 남아 있다), 실패의 정체는 "첫 툴 결과가 더는
#   안 들어간다"이다. 툴 결과 크기가 판마다 다르므로 위 구간도 그만큼 무른 값이다.
#   출처: `~/.claude/projects/*ticket-N-main/*.jsonl` 의 첫 실모델 `usage`
#   (= `input_tokens + cache_creation_input_tokens + cache_read_input_tokens`;
#   `model=<synthetic>` 레코드는 usage 가 0 이라 제외).
#   ⚠️ **이 코퍼스에는 "첫 요청 자체가 거절된" 판이 없다 — 그리고 그 부재는 증명이 아니다.**
#   첫 요청이 거절되면 실모델 `usage` 가 아예 안 남아 이 방식으로는 **원리적으로 안 보인다.**
#   여기 83세션에는 그런 판이 0건이라 위 10판에 대해 "두 번째 요청이 죽는다"는 참이지만,
#   그 실패 모드가 없다는 뜻은 아니다. 다만 흔히 후보로 꼽히는 예는 반증됐다 — 08-26 #3649
#   의 가이드 폴백 프롬프트 **312,395자는 첫 요청을 통과했다**(203,334 토큰 수락 + 툴 6회
#   호출 후 두 번째 요청에서 사망). 그래서 **하드 상한 ≥ 203,334** 이고, 200,000 이 아니다.
#
#   ⚠️ 대화 도중에는 이 구간을 넘겨도 산다(생존 판 최대 179,448) — 벽은 **조립한 첫
#   프롬프트**에 선다. 다만 그것이 "조립 시점 1회 측정으로 충분하다"는 뜻은 아니다:
#   우리가 통제하는 것이 조립 시점뿐일 뿐, **예산에는 첫 툴 결과 예약분이 반드시 들어가야
#   한다.** 예약 없이 172,900 에 맞춘 예산은 첫 툴 호출이 큰 파일을 Read 하는 티켓에서
#   더 낮은 조립 크기로도 죽는다. 구간이 55토큰으로 날카로운 것은 판마다 첫 툴 결과가
#   우연히 비슷했다는 뜻이지 경계가 단단하다는 뜻이 아니다.
#   예약분은 실측돼 있다 — 생존 70판의 (2번째 요청 입력 − 첫 턴 입력) = 출력 + 첫 툴 결과:
#     최소 258 · 중앙 4,076 · p90 15,299 · **p95 17,018** · 최대 20,032
#   즉 전역 예산은 `예산 = 하드 상한 − max_tokens − p95(첫 툴 결과)` 로 **파생**시킨다.
#
# ⚠️ **그래서 문자 관측선(230,000)은 이 실패를 원리적으로 못 본다.** #3652 는 203,709자로
#   관측선 아래인데 173,159 토큰으로 죽었고, 같은 날 #3653 은 203,597자(112자 차이)인데
#   124,792 토큰으로 살았다 — tok/char 가 0.613~1.023 으로 1.67배 벌어지기 때문이다
#   (p71 어드민이 일관되게 밀도가 높다).
#
# 100,000 → 80,000 의 근거:
#   ① 이 절이 프롬프트의 **49%** 로 단일 최대 기여자다(#3652 100,278 / 203,709).
#   ② **티켓마다 자란다** — #3636 96,236 → 96,974 → 98,529 → #3652 100,278(하루). 즉
#      #3652 한 건이 아니라 p70·p71 전체가 벽을 향해 밀려가고 있었다. 문서가 상한보다
#      크면 이 절은 상한에 고정되므로, 상한만이 그 증가를 결정적으로 끊는다(AI 압축은
#      9회 시도 전부 게이트 거부 = 핵심 경로 소실).
#   ③ **잘리는 것이 무엇인지 확인하고 골랐다.** p71 문서는 헤딩이 7개뿐이고 73,223자부터
#      끝(100,164)까지가 전부 `## 기타` — 티켓별 테스트 케이스 설명이 덧붙기만 한 누적분
#      이다. 80,000 컷은 그 꼬리 20,164자만 버리고 아키텍처 서술은 건드리지 않는다.
#   ④ 효과: #3652 기준 약 17,000 토큰 감소 → 173,159 → 약 156,000. 의미 있는 기준은
#      200k 창이 아니라 위 구간이다 — **구간 하단(172,922) 대비 약 17,000 토큰 여유**이고,
#      이는 실측된 첫 툴 결과 p95(17,018)와 거의 같다. 즉 여유가 예약분 한 판 분량이라
#      "넉넉하다"가 아니라 "이제 겨우 한 판 버틴다"로 읽어야 한다.
#
# ⚠️ **이건 응급처치다 — 폭탄은 그대로다.**
#   🔢 **절별 상한 합계 — 이 저장소에서 이 숫자가 사는 유일한 곳이다.**
#   (테스트 주석 등 다른 곳에서는 값을 복제하지 말고 이 블록을 가리킬 것. 복제하면 갈라지고,
#    갈라진 합은 "합을 대조한 적이 없다"는 이 PR 의 주장 자체를 무너뜨린다.)
#
#     project_structure(이 상수)          80,000
#     schema + source_schema              50,000 × 2   (어드민은 둘 다 실린다)
#     guides                              26,000       (소프트 — 실측 최대 136,940)
#     documents 폴백                       8,000
#     base_template + design_rules        35,856       (고정)
#     ticket_desc                         65,469       (**상한 없음**, 실측 최대)
#     ─────────────────────────────────────────────
#     단일 프로젝트 최악                   315,325자
#     + connected_project_structure       80,000       (mobile↔api 연결 프로젝트)
#     ─────────────────────────────────────────────
#     연결 프로젝트 최악                   395,325자   ≈ 벽의 **2배**
#
#   ⚠️ **이 상수의 주입점은 셋이고 그중 둘이 동시에 실린다.** `project_structure_fe`/`_be`
#   는 ticket_type 으로 갈려 하나만 실리지만, `connected_project_structure` 는 메인 구조와
#   **나란히** 실린다(프롬프트 조립부에서 `connected_structure_section` 바로 다음 줄이
#   `project_structure_section`). 그래서 연결 프로젝트는 구조 절만 2 × cap = 160,000자다.
#
#   위 합은 상한의 합(상계)이라 모든 절이 동시에 최대가 되지는 않는다 — 요점은 크기가 아니라
#   **상한이 각자 사고가 난 뒤에 하나씩 손으로 정해졌고, 그 합을 벽과 대조한 적이 없다**는 것
#   이다. 근본 처방은 조립 시점의 **전역 토큰 예산 + 우선순위 하역**(결정적, AI 0콜)이고,
#   그때 이 상수는 그 예산의 입력 중 하나로 흡수된다. 예산값은 위 구간에서 **파생**시킬 것
#   (하드코딩 금지) — 벽 자체가 파생값이다.
PROJECT_STRUCTURE_CAP = 80_000

# 문서 자동 갱신(update_documents_from_changes)에 넣는 diff 상한.
# 종전 2,000자는 이관처럼 파일이 여러 개인 커밋에서 diff의 극히 일부만 보여줬고, 모델이
# 나머지를 **관례로 추론해** 문서를 썼다. 실측 사고: 코드가 409인데 api_spec.md 에 400 이라
# 적혔고, 코드 리뷰가 그 문서를 계약으로 삼아 정상 코드를 되돌렸다(티켓 #99030 → #99032).
# 상한을 올리되, 잘렸다는 사실을 프롬프트에 명시하고 **코드를 직접 읽으라고** 지시한다.
_DOC_DIFF_CHARS = 40_000


def _truncate_text(content: str, cap: int, note: str) -> str:
    """Head-truncate arbitrary text to a hard char cap with a marker. For prompt
    inputs (project structure, documents) that have no Part structure to select.

    Truncation is logged, not just marked in-band. The marker is an HTML comment
    inside the prompt — nobody reads it. Measured: project 80's project_structure.md
    sat at 106,475 chars against a 100,000 cap, so 6,475 chars (a whole
    ``### 利用者詳細タブ`` section) were dropped from every ticket prompt for weeks
    with no operator-visible trace.
    """
    if not content or len(content) <= cap:
        return content
    logger.warning(
        "[Truncate] %s — dropping %d chars from the tail (%d -> %d)",
        note, len(content) - cap, len(content), cap,
    )
    return content[:cap] + f"\n\n<!-- {note} ({len(content)} -> {cap} chars) -->\n"


# === Structure-regeneration preflight ==========================================
# `update_project_structure` regenerates the WHOLE project_structure.md as model
# output, so its cost is O(document). The failure mode is a cliff, not a slope.
#
# Measured over the 980 `ai_outputs/pty_sessions/*/update_project_structure_*` runs
# that carried a document, bucketed by `_estimate_tokens` of that document.
#
# Extraction (matters — an earlier pass of this analysis got it wrong): the document
# is the text between `**Current Project Structure:**\n```markdown\n` and the
# `\n```\n\n**Files changed in the latest commit:**` that follows. It has to be
# anchored on that trailing marker, NOT on the first closing fence —
# project_structure.md contains its own ``` code blocks, so a non-greedy match
# truncates 39% of the corpus (one 38,271-token document measured as 5,710).
#
#     document tokens      n   timeout%
#          0-10,000      465        2%
#     10,000-20,000      254       22%
#     20,000-25,000       96       89%   <-- cliff
#     25,000-30,000       87       99%
#     30,000-40,000       67       96%
#     40,000+             11       82%
#
# Above the cliff the phase burns the full 600s watchdog and returns 0 bytes,
# which `ticket_executor` then logs as "No changes to project structure". A
# ~95%-failure region is a decidable condition, not a distribution — so we decide
# it before spending the 600s.
#
# The budget is stated in units of `_estimate_tokens` and derived from the
# OBSERVED distribution, not from a speed model. An earlier revision of this
# constant was computed as "50,000 tokens x 10.5 s/1k = 525 s"; that number is a
# mean-rate extrapolation and it landed 2.3x above the empirical cliff, so it
# skipped nothing at all (max document ever observed: 46,784 tokens; runs above
# 50,000: zero). Deriving the threshold in the estimator's own units also makes
# the estimator's bias cancel out — its absolute chars/token accuracy stops
# mattering, which is what the earlier revision got wrong (it assumed 1.35
# chars/token for CJK; real structure documents measure 2.5-3.85 because they are
# mostly paths, identifiers and directory trees).
#
# 22,000 sits just above the p99 of documents that DID regenerate successfully
# (21,697; p95 19,049). Trade-off across the same 980 runs:
#
#     budget    skipped   watchdog-seconds recovered   successful runs forgone
#     20,000      261             139,786                17
#     22,000      216             119,973                 7   <-- chosen
#     25,000      165              91,547                 6
#     50,000        0                   0                 0
#
# i.e. 22,000 forgoes 7 of 674 successful regenerations (1.0%) to recover ~120,000
# seconds of guaranteed-dead watchdog time.
STRUCTURE_REGEN_TOKEN_BUDGET = 22_000

# Where compaction aims. Deliberately well under the budget rather than just below it,
# because the document resumes growing the moment regeneration is unblocked (measured:
# +1,138KB from work commits and +353KB from this phase over one branch's history, i.e.
# both writers only ever add). Landing at 21,900 would buy days. For scale, of the 18
# active projects only two are over budget today (80 at 27,627 tokens, 82 at 47,130)
# while the healthy majority sit at 2,000-11,000.
STRUCTURE_COMPACT_TARGET_TOKENS = 12_000

# 문서 안에 박아두는 한 줄. 이 파일은 재생성 프롬프트와 **티켓 실행 프롬프트 양쪽에** 매번
# 통째로 실려 들어가므로, 문서 안의 한 줄이 두 writer 모두에게 매 실행 전달된다. 성장의 76%가
# 티켓 실행 중 AI 가 직접 쓰는 몫이라, 재생성 쪽만 손대면 대부분을 놓친다.
#
# ⚠️ 이걸 모델에게 "첫 줄에 이렇게 써라"라고 시키지 않고 **코드가 붙인다.** 고정 문자열이라
# 모델이 재현해 줄 이유가 없고, 시키면 조용히 빠져도 아무도 모른다(37KB 문서를 검토하는 사람이
# 첫 줄을 확인하리라 기대할 수 없다). 코드가 붙이면 유실이 불가능하고 프롬프트도 짧아진다.
#
# "변경 이력은 사양서가 담당합니다"를 덧붙인 이유: 금지만 하면 그 정보를 어디에 둘지 몰라
# 다른 형태로 다시 들어온다.
STRUCTURE_BANNER = (
    "> 이 문서는 코드베이스의 **지도**입니다. 티켓별 변경 이력·`(Ticket #N)` 주석을 "
    "추가하지 마세요 — 이 문서가 재생성 불가능한 크기로 자라는 원인입니다. "
    "변경 이력은 사양서가 담당합니다."
)
_BANNER_PREFIX = "> 이 문서는 코드베이스의"


def _session_key_belongs_to_ticket(session_key: Any, ticket_id: Any) -> bool:
    """이 PTY 세션 키가 그 티켓의 것인가.

    ⚠️ 종전 판정은 `str(session_key).startswith(str(ticket_id))` 였다. 티켓 id 는 자릿수
    경계가 없는 10진수라, **짧은 id 를 취소하면 그것으로 시작하는 모든 긴 id 가 함께 죽는다.**
    한 방향으로만 나는 사고다(짧은 쪽이 긴 쪽을 죽인다).

        #31  취소 -> "3107", "310" 세션도 종료
        #18  취소 -> "181".."189", "1800".. 전부 종료

    실측(티켓 2,354건): 접두 관계 쌍 **2,161개**, 다른 티켓을 죽일 수 있는 id **107개**.
    #18 하나로 최대 108건이 사정권이다. 동시 실행이 3이고 저장소 단위로 직렬화되므로 실제로
    맞물리려면 두 티켓이 같이 돌아야 하는데, 매시 FAILED -> REGISTERED 스윕이 옛 짧은 id 를
    되살리므로 그 조합이 만들어진다.

    티켓에 속하는 키는 `"{id}"` 이거나 `"{id}_..."` 다. `app/` 전수(claude_service.py 한
    파일이 아니라 — 초판 열거가 그 범위였다):

        "{id}"                          execute_ticket
        "{id}_validation"               validate_and_fix_code_against_guides (+ 프로세스 키)
        "{id}_verification"             requirements_verification
        "{id}_retry_{n}"                execute_ticket_with_constraints
        "{id}_merge_conflicts"          isolated_git_service
        "{id}_rebase_conflicts_{n}"     isolated_git_service
        "{id}_review_{role}"            committee_review_service (프로세스 키)
        "{id}_code_review"              post_commit_pipeline (프로세스 키)

    이 규약은 `tests/test_cancel_ticket_key_boundary.py` 의 소스 스캔이 지킨다 — 새 키가
    `{id}-...` 처럼 다른 구분자를 쓰면 취소가 조용히 안 닿기 때문이다.

    그 외 헬퍼 단계의 키는 `guide_summary:`·`project_structure:` 처럼 티켓 id 로 시작하지
    않으므로 애초에 취소가 닿지 않는다(별건 — 그쪽은 세션 키에 ticket_id 를 접두로 붙여야
    한다).
    """
    key = str(session_key)
    tid = str(ticket_id)
    return key == tid or key.startswith(f"{tid}_")


def _with_structure_banner(doc: str) -> str:
    """문서 맨 위(H1 이 있으면 그 다음)에 배너를 놓는다. 멱등."""
    lines = [ln for ln in doc.splitlines() if not ln.lstrip().startswith(_BANNER_PREFIX)]
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and lines[0].lstrip().startswith("# "):
        head, rest = lines[:1], lines[1:]
    else:
        head, rest = [], lines
    while rest and not rest[0].strip():
        rest.pop(0)
    return "\n".join(head + ["", STRUCTURE_BANNER, ""] + rest).strip() + "\n"


def _estimate_tokens(text: str) -> int:
    """Rough token estimate, used only as the unit the preflight budget is stated in.

    Its absolute accuracy does not matter: `STRUCTURE_REGEN_TOKEN_BUDGET` is
    calibrated against this function's own output on real documents, so any
    consistent bias cancels. Do not reuse this to predict wall-clock or cost.

    (For reference, on real `project_structure.md` files this returns roughly
    chars/3 — measured 2.5-3.85 chars per estimated token, because those documents
    are dominated by paths, identifiers and tree glyphs rather than prose.)
    """
    if not text:
        return 0
    cjk = sum(1 for ch in text if ord(ch) > 0x2E7F)
    latin = len(text) - cjk
    return int(cjk / 1.35 + latin / 4.0)


# === Structure write guard =====================================================
# History, because the rules here are much smaller than they used to be.
#
# The phase that owned this guard rewrote the ENTIRE document from model output
# after every commit, so any degenerate response replaced months of accumulated
# content. Measured across 4 branches' full history: **22 destruction events**, the
# document collapsing from 13-130 KB to 54-1,959 bytes. Actual committed "documents":
#
#     "The project structure document has been updated with a new section for Ticket #2506..."
#     "All six edits are done. The updated project_structure.md now reflects..."
#     "API Error: The socket connection was closed unexpectedly."
#     "You've hit your Sonnet limit · resets 9pm (Asia/Seoul)"
#     "header textareas (主な日常生活活動 / 週単位以外のサービス) saved onBlu"   <- truncated tail
#
# The dominant shape is the model editing the file with its tools and then REPORTING
# in prose — and the report becoming the document.
#
# Counting note (so a later re-tune compares like with like): "22 events" counts
# (previous, next) pairs across FOUR branch histories — minnanocare-jp main + dev and
# jang2su-prototype project_90 + project_91 — where the document fell below 2,000
# bytes AND lost more than 5,000. main/dev and p90/p91 share ancestry, so ~3 events
# are counted on both sides of a shared commit; a two-branch count of the same
# corpus reports 17. The detection rate is unaffected either way.
#
# ⚠️ That per-commit rewrite is GONE (see `bootstrap_project_structure`). Nothing
# replaces an existing document from model output any more — the ticket AI maintains
# it inside its own commit. So the baseline-relative rules this block used to carry
# (H2-count collapse, previous first-section missing, floor-vs-previous) were removed
# with the path they guarded: they had no baseline left to compare against, and the
# validator was already a literal no-op whenever there was no previous document.
#
# What survives is the one hazard the remaining path can still produce: a prose
# report becoming a project's FIRST document. The rule is "the response must contain
# a top-level (H1/H2) markdown header", enforced by `_MD_DOC_HEADER_RE` at the
# bootstrap write site. Measured against the recorded destruction corpus kept in
# tests/test_structure_write_guard.py: **6 of 6 rejected** — 5 are headerless prose,
# and the truncated tail is caught because it resumes at an `###` sub-heading.
#
# Why H1/H2 and not any header: `#{1,6}` accepts that `###` tail. Why no size floor:
# a legitimate FIRST document starts small and grows (measured on minnanocare main:
# 212 -> 296 -> 401 -> ... -> 1,399 bytes), so no floor separates it from a 176-byte
# truncation. A false reject is recoverable anyway — the document stays absent, so
# the next ticket runs the bootstrap again.
STRUCTURE_MIN_CHARS = 2048

# Any markdown header. Used by the sanitizer (strip prose before the document starts)
# and by compaction, which rewrites an EXISTING document and must not reject one that
# legitimately begins at a deeper level.
_MD_HEADER_RE = re.compile(r"^\s*#{1,6}\s+\S", re.MULTILINE)
# A DOCUMENT header. Stricter on purpose — see the note above.
_MD_DOC_HEADER_RE = re.compile(r"^\s*#{1,2}\s+\S", re.MULTILINE)


def _looks_like_summary_failure(text: str) -> bool:
    """A summarization 'response' that is actually a CLI error, not a real summary.

    The Claude CLI can print an error to stdout and still exit 0 (e.g. the 1M-context
    'Usage credits required' error), so an empty-check alone lets the error string get
    cached as if it were a valid summary — which then poisons every same-key ticket.
    Detect those known failure strings explicitly. Kept narrow to avoid flagging a real
    summary that merely *mentions* errors.
    """
    if not text or not text.strip():
        return True
    low = text.strip().lower()
    if low.startswith("api error"):
        return True
    if "usage credits required" in low:
        return True
    # ⚠️ A bare "NONE" is a refusal, not a summary. Under the old ticket-conditioned
    # prompt it was a legitimate answer ("this guide is irrelevant to THIS ticket") —
    # and caching it is exactly how five guides came to deliver 4 characters to every
    # ticket for weeks. The prompt no longer offers that option, so if it still comes
    # back, treat it as a failure: fall back to bounded content and do NOT cache it.
    if low in ("none", "n/a", "없음"):
        return True
    return False


def _log_guide_section_size(combined: str, lengths: list) -> None:
    """조립된 가이드 섹션 길이를 **코드가 재고**, 예산을 넘기면 범인 이름을 남긴다.

    ⚠️ 프롬프트에 "약 N자 이내" 를 적는 것만으로는 부족하다 — 그건 모델이 지키는 소프트
    제약이라 넘쳐도 아무 일도 일어나지 않는다. 이 저장소의 원칙 그대로 **모델은 제안하고
    코드가 판정한다**. 조용히 통과시키면 배포 후 예산을 재조정할 데이터 자체가 안 쌓인다 —
    코드리뷰의 `_MAX_DIFF_CHARS` 60,000 이 **세 번 잘릴 때까지** 아무도 몰랐던 이유가
    정확히 그것이고, 그걸 끝낸 게 매 리뷰마다 찍는 `DIFF_SIZE` 였다.

    그래서 INFO 는 **매번** 찍는다(분포가 쌓여야 값을 고칠 수 있다). 초과 시에만 WARNING.
    ⚠️ **자르지 않는다** — MUST/NEVER 만으로 예산을 넘기는 가이드가 나오면 그건 "이 가이드가
    모든 web 티켓에 실릴 이유가 없다"는 뜻이고, 규칙을 깎을 게 아니라 어떤 가이드를 실을지
    좁혀야 한다는 신호다(별도 설계).
    """
    try:
        total = len(combined)
        parts = sorted(lengths, key=lambda x: -x[1])
        detail = " · ".join(f"{n} {c:,}({src})" for n, c, src in parts)
        logger.info("[GUIDE-SECTION] total=%d chars (budget %d) | %s",
                    total, GUIDE_SECTION_BUDGET, detail)
        if total > GUIDE_SECTION_BUDGET:
            # ⚠️ 한 번씩만, 티켓마다가 아니다. 예산 초과는 (b)가 끝날 때까지 **상시 조건**이라
            # (실측 v3: 7개 소계 36,649자) 티켓마다 찍으면 배경 소음이 되고, 그건 이 알람이
            # 없애려는 침묵과 같은 실패다 — `_CORE_CEILING_WARNED` 가 core 450K 에 대해
            # 내린 것과 같은 판단이고, PR #222 가 방금 고친 잡음이기도 하다.
            # INFO 는 매번 찍히므로 분포는 그대로 쌓인다.
            names = ",".join(sorted(n for n, _c, _s in lengths))
            seen_key = (names, total // 5_000)
            if seen_key not in _GUIDE_BUDGET_WARNED:
                _GUIDE_BUDGET_WARNED.add(seen_key)
                over = [f"{n} {c:,}" for n, c, _ in parts[:3]]
                logger.warning(
                    "[GUIDE-BUDGET][WARN] 가이드 섹션 %d자 > 임계 %d — 상위 기여: %s. "
                    "규칙을 깎아 맞추지 말 것: 어떤 가이드를 실을지 좁히라는 신호다.",
                    total, GUIDE_SECTION_BUDGET, " · ".join(over),
                )
    except Exception as e:  # noqa: BLE001 — 계측이 티켓을 막지 않는다
        logger.debug(f"[GUIDE-SECTION] size log failed: {e}")


# 티켓 실행 프롬프트가 얼마나 커졌는지 재는 눈금 — **"죽는 선"이 아니라 "여기부터 사람이 본다"**.
#
# ⚠️ **크기 경계는 존재하지 않는다.** 처음엔 "300K 에서 죽는다"고 적었다가 PR #236 리뷰의
# 토큰 실측에 반증됐다: 같은 밤 p71 에서 #3634 는 135,261 토큰으로 살고 #3637 은 187,043
# 토큰으로 죽었는데 **프롬프트 크기 차는 640자뿐**이다. 즉 죽음을 설명하는 것은 토큰이고,
# 크기는 그 대리 지표일 뿐이다(같은 크기라도 CJK 비율·툴 결과 누적에 따라 토큰이 달라진다).
# 그래서 이 값은 임계가 아니라 **노이즈 바닥**이다 — 넘으면 "봐야 할 만큼 커졌다"는 뜻이지
# "여기서 죽는다"가 아니다.
#
# ⚠️ **단위는 문자다. 바이트가 아니다.** 최초 값 280,000 은 `wc -c`(바이트)로 잰 관측에서
# 뽑아 놓고 `len(prompt)`(문자)와 비교해서, 일본어 프로젝트(바이트/문자 1.19~1.28)에서는
# **한 번도 발화할 수 없었다** — 죽은 세 건이 전부 임계 아래였다(#3637 301,442B = 243,860자).
# 값의 근거: 보존 코퍼스 1,937건 중 230,000자를 넘는 것은 드물고, 관측된 사망·생존 구간
# (약 243,000자)보다 아래라 그 구간에 닿기 전에 운다. 같은 로그 줄의 절별 내역도 문자이고
# `[GUIDE-SECTION]` 과도 단위가 맞는다.
TICKET_PROMPT_WARN_CHARS = 230_000


def combine_guides(summarized, raw_sections):
    """요약된 가이드와 §6 원문 목록을 **합치지 않고** 하나를 고른다.

    반환: `(guides_section, 안 실은 원문 이름 목록)`

    ⚠️ 이 다섯 줄이 순수 함수인 이유는 계약을 직접 잠그기 위해서다. 처음엔 §8 인라인에
    두고 테스트가 `assert "guides_section +=" not in source` 로 확인했는데, 그건 **변수
    이름에 묶인 검사**라 이름만 바꿔도 초록불인 채 중복이 돌아온다. `advances_pointer` ·
    `gate_issues` · `classify_review_scope` 와 같은 관용구다.

    왜 합치면 안 되는가(실측 2026-08-26, #3635·#3636·#3637):
      [GUIDE-SECTION] total=29,740   <- 호출부가 모아 요약한 가이드
      [PROMPT-SIZE]   guides 60,987  <- 실제 주입량
                      차이  31,247   <- **세 티켓 모두 동일한 상수**
    `unit_test_writing_guide` 30,553 + `tech_stack_guide` 691 + 구분자 3 = 31,247.
    호출부의 `collect_applicable_guides()` 가 그 둘을 **이미 포함**하므로 덧붙이면
    같은 파일이 두 번 실린다. `tech_stack_guide` 는 `GUIDE_RAW_INJECT_MAX` 아래라
    호출부도 원문으로 싣기 때문에 **바이트 단위 완전 복제**였다.

    ⚠️ 폴백은 남긴다 — `summarized` 가 비는 호출부에서는 §6 목록이 유일한 가이드
    공급원이다(legacy behavior).
    """
    raw_sections = raw_sections or []
    if summarized:
        # ⚠️ 이름과 바이트를 **함께** 돌려준다. 호출부가 바이트를 따로 세면 오늘처럼
        #    all-or-nothing 일 때만 맞고, "이 가이드만 빼자" 가 생기는 날 **이름은 맞고
        #    숫자만 틀린 로그**가 된다 — 로그가 조용히 거짓말하는 형태다.
        return summarized, [(n, len(c)) for n, c in raw_sections]
    return chr(10).join(c for _n, c in raw_sections), []


def _log_ticket_prompt_size(prompt, sections, ticket_id=None, project_id=None) -> None:
    """조립된 **전체** 실행 프롬프트 길이를 코드가 재고, 임계를 넘기면 범인 이름을 남긴다.

    ⚠️ 이 계측이 없어서 2026-08-26 사고의 원인 규명에 `ai_outputs/pty_sessions/*/prompt.txt`
    를 손으로 뒤져야 했다. `[GUIDE-SECTION]` 은 가이드 절만 재고 조립된 전체 크기는 **어디에도
    남지 않았다** — 그래서 프롬프트가 265K 에서 297K 로 뛴 것도, 300K 벽에 붙은 것도 아무도
    몰랐고, 알게 된 계기는 티켓이 죽은 뒤였다. `_MAX_DIFF_CHARS` 60,000 이 세 번 잘릴 때까지
    아무도 몰랐던 것과 **같은 병**이고, 그걸 끝낸 게 매 리뷰마다 찍는 `DIFF_SIZE` 였다.

    그래서 INFO 는 **매번** 찍는다(분포가 쌓여야 값을 고칠 수 있다). 초과 시에만 WARNING.

    ⚠️ **자르지 않는다.** 자르면 어느 절이 사라졌는지 모른 채 AI 가 "그 부분은 없다"로 읽는다
    (코드리뷰 절단이 이미 겪은 실패). 넘친다는 것은 구조문서를 압축하거나 어떤 가이드를 실을지
    좁히라는 신호이지, 프롬프트를 몰래 깎으라는 뜻이 아니다.

    ⚠️ 계측이 티켓을 막지 않는다 — `_log_guide_section_size` 와 같은 계약이다.
    """
    # ⚠️ 총량은 **detail 조립 밖에서** 먼저 확정한다 — "INFO 는 매번" 이 부분 실패에서도
    # 참이어야 하는데, 같은 try 안에 두면 절 하나가 이상한 날 총량까지 통째로 유실된다.
    # 그러면 하필 프롬프트가 이상한 날 크기 기록이 사라지는, 이 계측이 없애려던 그 침묵이다.
    try:
        total = len(prompt or "")
    except Exception:  # noqa: BLE001 — 계측이 티켓을 막지 않는다
        return
    detail = ""
    try:
        # ⚠️ 절 길이는 **여기서** 잰다 — 호출부에서 `len(x)` 를 12번 하면 그 평가는 try 밖이라,
        # 절 하나가 None 이 되는 날 TypeError 가 execute_ticket 밖으로 나가고 CLI 직전이라
        # 그 티켓이 통째로 죽는다. 계측이 티켓을 죽이는 것은 이 함수의 계약 위반이다.
        sized = [(n, len(v or "")) for n, v in (sections or [])]
        parts = sorted((x for x in sized if x[1] > 0), key=lambda x: -x[1])
        shown = parts[:6]
        # 목록에 없는 절(conditional_sections 등)과 parts[:6] 이 버린 나머지를 한 항목으로
        # 되살린다 — "목록에 없는 절은 범인 후보에도 못 오른다"는 성질은 이 계측이 없애려는
        # 침묵과 같은 모양이다. ⚠️ 라벨이 **기타·미표시** 인 이유: 이 값은 목록에 없는 절과
        # `shown` 밖으로 밀린 명명 절을 함께 담는다(p71 은 비어 있지 않은 절이 8~9개라 3개쯤이
        # 여기로 들어간다). "기타" 라고만 적으면 그 3개가 이름 없는 무언가로 읽힌다.
        other = max(0, total - sum(c for _n, c in shown))
        detail = " · ".join(f"{n} {c:,}" for n, c in shown)
        if other:
            detail += f" · (기타·미표시 {other:,})"
    except Exception as e:  # noqa: BLE001 — 절별 내역이 실패해도 총량은 남긴다
        detail = f"(절 내역 조립 실패: {e})"

    # ↑ 여기부터는 detail 이 무엇이든 실행된다. 절 내역이 없어도 총량은 반드시 남아야
    #   "INFO 는 매번" 이 참이 되고, 그래야 분포에 구멍이 안 생긴다.
    try:
        logger.info("[PROMPT-SIZE] ticket=%s project=%s total=%d chars (warn %d) | %s",
                    ticket_id, project_id, total, TICKET_PROMPT_WARN_CHARS, detail)
        if total > TICKET_PROMPT_WARN_CHARS:
            # ⚠️ 한 번씩만, 티켓마다가 아니다 — 한 프로젝트가 임계를 넘으면 그 상태는
            # 압축·정리 전까지 **상시**라, 매번 찍으면 배경 소음이 되고 그건 이 알람이
            # 없애려는 침묵과 같은 실패다(`_GUIDE_BUDGET_WARNED` 와 같은 판단).
            # INFO 는 매번 찍히므로 분포는 그대로 쌓인다.
            seen_key = (project_id, total // 10_000)
            if seen_key not in _PROMPT_SIZE_WARNED:
                _PROMPT_SIZE_WARNED.add(seen_key)
                logger.warning(
                    "[PROMPT-SIZE][WARN] 실행 프롬프트 %d자 > 관측선 %d (project=%s) — 상위 기여: %s. "
                    "⚠️ 이건 '죽는 선'이 아니라 '봐야 할 만큼 커졌다'는 뜻이다 — 실제 한계는 토큰이고 "
                    "크기와 1:1 이 아니다(실측: 크기 640자 차이로 135,261 토큰 생존 / 187,043 토큰 사망). "
                    "참고로 `Prompt is too long` 이 실제로 난 구간은 약 243,000자였다. "
                    "구조문서 압축(scripts/compact_project_structure.py) 또는 주입 절 축소를 검토할 것.",
                    total, TICKET_PROMPT_WARN_CHARS, project_id, detail,
                )
    except Exception as e:  # noqa: BLE001 — 계측이 티켓을 막지 않는다
        logger.debug(f"[PROMPT-SIZE] size log failed: {e}")


def _guide_cache_key(guide_name: str, content: str) -> str:
    """Content-addressed key for one guide's condensation.

    Carries the prompt version so a prompt change invalidates every entry (the old
    ticket-conditioned entries simply become unreachable — no migration needed, and
    a poisoned "NONE" can never be read again).
    """
    digest = hashlib.sha256(
        f"{_GUIDE_SUMMARY_PROMPT_VERSION}\x00{guide_name}\x00{content}".encode("utf-8")
    ).hexdigest()[:16]
    return f"{guide_name}:{_GUIDE_SUMMARY_PROMPT_VERSION}:{digest}"


def _load_json_cache(path: Path) -> dict:
    """Load JSON cache from file. Returns empty dict if file doesn't exist or is invalid."""
    try:
        if path.exists():
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.warning(f"Failed to load cache from {path}: {e}")
    return {}


def _save_json_cache(path: Path, data: dict) -> None:
    """Save JSON cache to file. Non-fatal on failure."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except OSError as e:
        logger.warning(f"Failed to save summary cache to {path}: {e}")


def _get_file_mtimes(file_paths: List[str]) -> Dict[str, float]:
    """Get modification times for a list of file paths."""
    mtimes = {}
    for p in file_paths:
        try:
            if os.path.exists(p):
                mtimes[p] = os.path.getmtime(p)
        except OSError:
            pass
    return mtimes


def _is_cache_valid(cached_mtimes: dict, current_mtimes: dict) -> bool:
    """Check if cached mtimes match current file mtimes."""
    return cached_mtimes == current_mtimes



# The ticket being processed in this task (TicketExecutor._process_ticket sets it). The helper
# phases a ticket runs before and after its execution — recent-ticket summary, guide and document
# summaries, document update — call `_run_phase_via_pty` without a ticket id, so their session
# logs went to `ticket_none/` and their ledger rows had no ticket: the ticket's progress panel was
# blank for the first minute and their cost belonged to nobody. A ContextVar is per asyncio task
# (and copied into tasks it starts), so concurrent tickets never see each other's id.
_TICKET_SCOPE: "contextvars.ContextVar[Optional[int]]" = contextvars.ContextVar("factory_ticket_scope", default=None)


def current_ticket_id() -> Optional[int]:
    return _TICKET_SCOPE.get()


class ticket_scope:
    """`with ticket_scope(ticket.id): ...` — model calls inside are attributed to that ticket."""

    def __init__(self, ticket_id: Optional[int]):
        self.ticket_id = ticket_id
        self._token = None

    def __enter__(self):
        self._token = _TICKET_SCOPE.set(self.ticket_id)
        return self

    def __exit__(self, *exc):
        _TICKET_SCOPE.reset(self._token)
        return False

def _ts_backend_note(backend_dir: Optional[str]) -> str:
    """A connected backend built from the TypeScript template (app/core/stacks.py — SPA + API or
    API only) keeps its server in `api/`, not at the root: say so, or a mobile ticket goes looking
    for routes in the wrong place (or in the backend's own web screens)."""
    try:
        if backend_dir and (Path(backend_dir) / "api" / "src" / "routes").is_dir():
            return ("\n  ↳ TypeScript backend: the API server is `api/` (Fastify — routes in "
                    "`api/src/routes/`, every endpoint under `/api`, DB in `api/src/lib/db.ts`). "
                    "A `web/` directory there is that backend's own web screens, not this app.")
    except OSError:
        pass
    return ""


class ClaudeService:
    def __init__(self):
        self.claude_cmd = "claude"  # Don't cache path — CLI auto-updates change binary location
        self._active_processes: Dict[int, asyncio.subprocess.Process] = {}  # ticket_id -> process
        self._active_sessions: Dict[Any, PTYPhaseSession] = {}  # phase-scoped CLI sessions
        self._template_cache: Dict[str, str] = {}  # Template cache to avoid repeated file reads

    @staticmethod
    def _get_clean_env() -> dict:
        """Get environment variables with CLAUDECODE removed to prevent nested session detection."""
        return build_runtime_env(os.environ.copy())

    def _get_model_args(self, model: Optional[str] = None) -> List[str]:
        """Get model arguments for Claude CLI.

        Args:
            model: Explicit model override. If None, defaults to "sonnet".

        Returns:
            List of CLI arguments for model selection.
        """
        from app.services.model_alias import resolve_model_alias
        effective_model = resolve_model_alias(model or "sonnet")
        if effective_model and effective_model != "default":
            return ["--model", effective_model]
        return []

    def _get_phase_watchdog(self, phase_name: str) -> PhaseWatchdogConfig:
        phase_defaults = {
            "claude_health_version": PhaseWatchdogConfig(timeout_seconds=10),
            "claude_health_ping": PhaseWatchdogConfig(timeout_seconds=30),
            "requirements_verification": PhaseWatchdogConfig(timeout_seconds=settings.ai_timeout),
            "analyze_and_summarize_documents": PhaseWatchdogConfig(timeout_seconds=600),
            "summarize_recent_tickets_context": PhaseWatchdogConfig(timeout_seconds=600),
            "analyze_logs_for_issues": PhaseWatchdogConfig(timeout_seconds=900),
            "classify_evolution_intent": PhaseWatchdogConfig(timeout_seconds=300),
            "failure_rca_classification": PhaseWatchdogConfig(timeout_seconds=300),
            "generate_tickets_from_prompt": PhaseWatchdogConfig(timeout_seconds=600),
            "generate_ticket_from_prompt": PhaseWatchdogConfig(timeout_seconds=300),
            "generate_db_operation_sql": PhaseWatchdogConfig(timeout_seconds=900),
            "plan_csv_import": PhaseWatchdogConfig(timeout_seconds=300),
            "answer_project_question": PhaseWatchdogConfig(timeout_seconds=2400),
            "generate_bug_solution": PhaseWatchdogConfig(timeout_seconds=300),
            "analyze_and_summarize_guides": PhaseWatchdogConfig(timeout_seconds=600),
            "execute_ticket": PhaseWatchdogConfig(timeout_seconds=5400),
            "execute_ticket_with_constraints": PhaseWatchdogConfig(timeout_seconds=5400),
            "update_project_structure": PhaseWatchdogConfig(timeout_seconds=600),
            # Compaction writes a SMALLER document than the regeneration it unblocks
            # (~12k tokens vs the 22k budget), so it finishes well inside this window;
            # the margin is for a big input document, not a big output.
            "compact_project_structure": PhaseWatchdogConfig(timeout_seconds=1800),
            "update_documents_from_changes": PhaseWatchdogConfig(timeout_seconds=900),
            "validate_and_fix_code_against_guides": PhaseWatchdogConfig(timeout_seconds=3600),
            "committee_review_security": PhaseWatchdogConfig(timeout_seconds=900),
            "committee_review_correctness": PhaseWatchdogConfig(timeout_seconds=900),
            "committee_review_architecture": PhaseWatchdogConfig(timeout_seconds=900),
            "post_commit_code_review": PhaseWatchdogConfig(timeout_seconds=900),
            "factory_pr_review": PhaseWatchdogConfig(timeout_seconds=1200),
            "resolve_merge_conflicts": PhaseWatchdogConfig(timeout_seconds=1200),
            "resolve_rebase_conflicts_step": PhaseWatchdogConfig(timeout_seconds=900),
            "browser_test_diff": PhaseWatchdogConfig(timeout_seconds=2700),
            "browser_test_full": PhaseWatchdogConfig(timeout_seconds=5400),
            "legacy_run_claude": PhaseWatchdogConfig(timeout_seconds=settings.ai_timeout),
        }
        # timeout_seconds is the only bound: `--print` emits nothing until the run
        # ends, so there is no output stream to judge idleness by.
        return phase_defaults.get(
            phase_name,
            PhaseWatchdogConfig(timeout_seconds=settings.ai_timeout),
        )

    async def _run_raw_command_via_pty(
        self,
        *,
        phase_name: str,
        command: List[str],
        cwd: str,
        session_key: Any,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> PTYPhaseResult:
        request = PTYPhaseRequest(
            session_key=str(session_key),
            phase_name=phase_name,
            command=command,
            prompt="",
            cwd=cwd,
            env=self._get_clean_env(),
            expect_completion_marker=False,
            watchdog=self._get_phase_watchdog(phase_name),
            metadata=metadata or {},
        )
        session = PTYPhaseSession(request=request)
        self._active_sessions[session_key] = session
        try:
            return await session.run()
        finally:
            self._active_sessions.pop(session_key, None)

    async def _run_phase_via_pty(
        self,
        *,
        phase_name: str,
        prompt: str,
        model: Optional[str],
        cwd: str,
        session_key: Any,
        ticket_id: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
        extra_args: Optional[List[str]] = None,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> PTYPhaseResult:
        if ticket_id is None:
            ticket_id = current_ticket_id()   # a helper run on behalf of the ticket being processed
        effective_prompt = append_completion_marker_instructions(prompt, phase_name)
        command = [self.claude_cmd, *CLAUDE_PRINT_JSON_ARGS, "--dangerously-skip-permissions"]
        command.extend(text_phase_cli_args(phase_name))
        if extra_args:
            command.extend(extra_args)
        command.extend(self._get_model_args(model))
        if phase_name in MODEL_ENV_PHASES:
            env = model_cli_env(extra_env)
        else:
            env = self._get_clean_env()
            if extra_env:
                env.update({k: str(v) for k, v in extra_env.items()})
        # FACTORY_SANDBOX_MODE=docker: the phase runs in a one-shot container that sees
        # only this ticket's workspace and an allowlisted egress (model API). Pure
        # rewrite of (command, cwd, env); a no-op for phases outside the sandbox list.
        spec = sandbox_runner.wrap_phase(
            command=command, cwd=cwd, env=env, phase_name=phase_name, ticket_id=ticket_id,
        )
        request = PTYPhaseRequest(
            session_key=str(session_key),
            phase_name=phase_name,
            command=spec.command,
            prompt=effective_prompt,
            cwd=spec.cwd,
            env=spec.env,
            ticket_id=ticket_id,
            watchdog=self._get_phase_watchdog(phase_name),
            metadata={**(metadata or {}), **spec.metadata},
        )
        session = PTYPhaseSession(request=request)
        self._active_sessions[session_key] = session
        try:
            result = await session.run()
            # The Claude CLI prints a plan/usage-limit notice to stdout and still
            # exits 0 (status="success"), e.g. "You've hit your Sonnet limit · resets
            # 9pm". Left untouched, that text becomes a phase's "output" — a bogus
            # work summary (ticket marked COMPLETED) or question answer. Downgrade it
            # to a failure here so the existing persistent-error handling raises
            # ClaudeRateLimitError (→ ticket FAILED → re-registered by the hourly
            # health check once the CLI recovers). Only the strict plan-limit regex is
            # applied on the success path so a genuine summary that merely mentions
            # "rate limit" as a feature isn't misclassified.
            if (
                result.status == "success"
                and result.output_text
                and _RATE_LIMIT_REGEX.search(result.output_text)
            ):
                result.status = "persistent_error"
                if not result.failure_reason:
                    result.failure_reason = result.output_text.strip()[:300]
            return result
        finally:
            self._active_sessions.pop(session_key, None)
            if spec.container_name:
                # A SIGKILLed docker client leaves its container running; `--rm`
                # only fires on a clean exit. Make the container's lifetime = the phase's.
                await sandbox_runner.reap_container(spec.container_name, docker_cmd=spec.docker_cmd)

    async def _run_execute_phase(
        self,
        *,
        phase_name: str,
        prompt: str,
        model: Optional[str],
        cwd: str,
        session_key: Any,
        ticket_id: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
        engine: str = "claude",
    ) -> PTYPhaseResult:
        """The ticket-execution phases' single entry: CLI subprocess (default) or the SDK
        executor (`FACTORY_EXECUTOR_MODE=sdk` — loop on the host, tools in a `--network none`
        container), or the Codex CLI (`engine="codex"`, codex_phase.py — its own sandbox).
        All return a PTYPhaseResult, so callers do not know which ran."""
        if ticket_id is None:
            ticket_id = current_ticket_id()
        if engine == "codex":
            from app.services import codex_phase
            return await codex_phase.run(
                phase_name=phase_name, prompt=prompt, cwd=cwd,
                timeout_seconds=self._get_phase_watchdog(phase_name).timeout_seconds,
                ticket_id=ticket_id, project_id=(metadata or {}).get("project_id"),
                model=None,   # the ticket's Claude model name means nothing to Codex
            )
        if sdk_phase.executor_mode() != "sdk":
            return await self._run_phase_via_pty(
                phase_name=phase_name, prompt=prompt, model=model, cwd=cwd, session_key=session_key,
                ticket_id=ticket_id, metadata=metadata,
            )
        from app.services.model_alias import resolve_model_alias
        effective_model = resolve_model_alias(model or "sonnet")
        if effective_model == "default":
            effective_model = None

        def _register(handle: sdk_phase.SdkPhaseHandle) -> None:
            self._active_sessions[session_key] = handle

        try:
            return await sdk_phase.run_sdk_execute_phase(
                phase_name=phase_name,
                prompt=prompt,
                model=effective_model,
                cwd=cwd,
                ticket_id=ticket_id,
                timeout_seconds=self._get_phase_watchdog(phase_name).timeout_seconds,
                metadata=metadata,
                on_handle=_register,
            )
        finally:
            self._active_sessions.pop(session_key, None)

    async def _run_text_phase_via_pty(
        self,
        *,
        phase_name: str,
        prompt: str,
        model: Optional[str],
        cwd: str,
        session_key: Any,
        ticket_id: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
        empty_fallback: Optional[str] = None,
        extra_args: Optional[List[str]] = None,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> tuple[Optional[str], PTYPhaseResult]:
        result = await self._run_phase_via_pty(
            phase_name=phase_name,
            prompt=prompt,
            model=model,
            cwd=cwd,
            session_key=session_key,
            ticket_id=ticket_id,
            metadata=metadata,
            extra_args=extra_args,
            extra_env=extra_env,
        )
        response = result.output_text.strip() if result.output_text else ""

        if result.status != "success":
            persistent_error = _detect_persistent_error(response, result.raw_output_text)
            if persistent_error:
                raise persistent_error
            if result.timed_out or result.idle_timed_out:
                raise asyncio.TimeoutError(result.failure_reason or f"{phase_name} timeout")
            return empty_fallback, result

        if not response:
            return empty_fallback, result

        # A "successful" phase can still carry a CLI error string instead of an answer
        # (see _CLI_ERROR_RESPONSE_PREFIXES). Returning it would cache/persist the error
        # AS the answer — the guide-summary poisoning class of bug. Treat it as no answer
        # so the caller's existing empty-response path (fallback / cap / skip) engages.
        cli_error = detect_cli_error_response(response)
        if cli_error:
            logger.error(
                "Claude CLI returned an error string as output — treating as no answer "
                "(phase=%s, session=%s, marker=%r, text=%r)",
                phase_name, result.session_id, cli_error, response[:120],
            )
            return empty_fallback, result

        return response, result

    async def _run_json_phase_via_pty(
        self,
        *,
        phase_name: str,
        prompt: str,
        model: Optional[str],
        cwd: str,
        session_key: Any,
        ticket_id: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
        extra_args: Optional[List[str]] = None,
    ) -> tuple[dict, PTYPhaseResult]:
        response, result = await self._run_text_phase_via_pty(
            phase_name=phase_name,
            prompt=prompt,
            model=model,
            cwd=cwd,
            session_key=session_key,
            ticket_id=ticket_id,
            metadata=metadata,
            empty_fallback="",
            extra_args=extra_args,
        )
        if not response:
            return {}, result
        return self._parse_json_response(response), result

    async def _run_claude(self, prompt: str, model: Optional[str] = None,
                          cwd: Optional[str] = None) -> str:
        """Run Claude via the PTY runtime and return plain response text.

        Args:
            prompt: The prompt to send to Claude CLI.
            model: Model override (e.g., "sonnet", "opus"). Defaults to "sonnet".
            cwd: Working directory for the CLI — pass a repo clone to let Claude
                Grep/Read that project's real code (spec_code_verifier). Defaults
                to the factory root.
        """
        try:
            response, _ = await self._run_text_phase_via_pty(
                phase_name="legacy_run_claude",
                prompt=prompt,
                model=model or "sonnet",
                cwd=cwd or _prompt_only_cwd(),
                session_key=f"legacy_run:{hashlib.md5(prompt.encode('utf-8')).hexdigest()[:12]}",
                metadata={"model": model or "sonnet"},
                empty_fallback="",
            )
            return response or ""

        except FileNotFoundError:
            logger.error("Claude CLI not found. Make sure 'claude' is installed and in PATH")
            return ""
        except ClaudeCLIPersistentError:
            raise
        except Exception as e:
            logger.error(f"Error running Claude CLI: {e}")
            return ""

    def _load_template(self, template_name: str, **kwargs) -> str:
        """Load a prompt template from file with optional variable substitution (CACHE DISABLED)"""
        template_path = PROMPT_TEMPLATES_DIR / f"{template_name}.md"
        try:
            with open(template_path, 'r', encoding='utf-8') as f:
                template = f.read()

            # Variable substitution if kwargs provided
            if kwargs:
                template = template.format(**kwargs)

            return template
        except FileNotFoundError:
            logger.error(f"Template not found: {template_path}")
            return ""
        except Exception as e:
            logger.error(f"Error loading template {template_name}: {e}")
            return ""

    def _parse_json_response(self, response: str) -> dict:
        """Extract and parse JSON from response"""
        try:
            start_idx = response.find('{')
            end_idx = response.rfind('}') + 1
            if start_idx != -1 and end_idx > start_idx:
                json_str = response[start_idx:end_idx]
                return json.loads(json_str)
        except json.JSONDecodeError as e:
            logger.error(f"JSON parse error: {e}")
        return {}

    def _parse_result_json(self, response: str) -> dict:
        """Extract and parse JSON from response with markers"""
        try:
            # Try to find JSON within markers first
            start_marker = "<<<RESULT_JSON>>>"
            end_marker = "<<<END_RESULT_JSON>>>"

            start_idx = response.find(start_marker)
            end_idx = response.find(end_marker)

            if start_idx != -1 and end_idx != -1:
                json_section = response[start_idx + len(start_marker):end_idx].strip()
                return json.loads(json_section)

            # Fallback to original parsing method
            return self._parse_json_response(response)
        except json.JSONDecodeError as e:
            logger.error(f"JSON parse error: {e}")
            # Fallback to original parsing method
            return self._parse_json_response(response)

    def _extract_overflow_pixels(self, description: str) -> float:
        """Extract overflow pixel value from ticket description"""
        if not description:
            return 0.0

        # Match patterns like "4.0 픽셀 오버플로우", "3.2픽셀 오버플로우", "4px overflow"
        patterns = [
            r'(\d+\.?\d*)\s*픽셀.*?오버플로우',
            r'(\d+\.?\d*)\s*px.*?overflow',
            r'overflow.*?(\d+\.?\d*)\s*픽셀',
            r'overflow.*?(\d+\.?\d*)\s*px',
        ]

        for pattern in patterns:
            match = re.search(pattern, description, re.IGNORECASE)
            if match:
                try:
                    return float(match.group(1))
                except (ValueError, IndexError):
                    continue

        return 0.0

    def _load_guide_config(self) -> dict:
        """Load guide configuration from JSON file (no caching - always fresh)"""
        config_path = PROMPT_TEMPLATES_DIR / "guide_config.json"
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except FileNotFoundError:
            logger.error(f"Guide config not found: {config_path}")
            return {"guides": {}}
        except json.JSONDecodeError as e:
            logger.error(f"Guide config JSON error: {e}")
            return {"guides": {}}
        except Exception as e:
            logger.error(f"Error loading guide config: {e}")
            return {"guides": {}}

    def _is_guide_applicable(
        self,
        conditions: dict,
        project_type: str,
        ticket_category: str,
        is_evolution: bool = False,
        strategy: str = None,
        ticket_text: Optional[str] = None,
        stack: Optional[str] = None,
    ) -> bool:
        """Check if a guide is applicable based on its conditions.

        `conditions["stacks"]` narrows a type-matched guide to projects built with those
        stacks (app/core/stacks.py): `web_dev_guide` is Next.js, not every web project. A missing
        `stack` is read as the type's legacy meaning (web = nextjs).

        `conditions["keywords"]` (정규식) 은 **다른 모든 조건보다 먼저** 티켓 본문으로
        좁힌다 — `always: true` 도 이긴다. 재현율 우선으로 넓게 쓴다(근거는
        guide_config.json 주석).

        ⚠️ **`ticket_text` 가 없으면 키워드 조건을 무시하고 싣는다(fail-open).** 호출부가
        본문을 넘기지 않는 경로에서 가이드가 **조용히 빠지는 것**이 이 기능의 유일한 위험이고,
        그 실패는 #233 이 방금 고친 "가이드가 NONE 이라 규칙을 못 봤다"와 같은 종류다.
        빠지는 쪽이 기본값이면 새 호출부가 생길 때마다 그 사고가 재생산된다.
        """
        # ── 키워드 veto — 다른 어떤 조건보다 **먼저** 본다.
        # ⚠️ 뒤에 두면 `always: true` 가 이겨서 조건이 조용히 무력화되고, 그걸 피하려고
        #    always 를 떼면 L1258 의 `is_evolution and not always` 에 걸려 **evolution
        #    티켓이 그 가이드를 통째로 잃는다**(PR #237 리뷰가 잡은 회귀 — `ai_api_guide` 는
        #    evolution 티켓이 받던 유일한 비-evolution 가이드였고, 팩토리 자신이 OpenAI 를
        #    세 곳에서 부른다). 앞에 두면 always 를 유지한 채 좁힐 수 있어 **함정 자체가
        #    사라진다** — 테스트로 막는 것보다 낫다.
        keywords = conditions.get("keywords")
        if keywords and ticket_text:
            try:
                if not re.search(keywords, ticket_text, re.I):
                    return False
            except re.error as e:  # 잘못된 정규식이 가이드를 통째로 죽이지 않는다
                logger.warning("[GUIDE-KEYWORDS] 잘못된 정규식 — 조건 무시하고 싣는다: %s", e)

        # Strategy-specific guides: only load if strategy matches
        if conditions.get("strategy"):
            return strategy == conditions["strategy"]

        # Evolution-only guides: load only for evolution project tickets
        if conditions.get("evolution_only", False):
            return is_evolution

        # Skip non-evolution guides for evolution projects
        if is_evolution and not conditions.get("always", False):
            return False

        # If 'always' is true, guide always applies
        if conditions.get("always", False):
            return True

        # Check project_types condition
        project_types = conditions.get("project_types", [])
        if project_types and project_type not in project_types:
            return False

        # Check stacks condition (what the project is built with — app/core/stacks.py)
        wanted_stacks = conditions.get("stacks")
        if wanted_stacks:
            from app.core.stacks import effective_stack
            if effective_stack(project_type, stack) not in wanted_stacks:
                return False

        # Check categories condition (if specified)
        categories = conditions.get("categories", [])
        if categories and ticket_category not in categories:
            return False

        # If project_types matched and no categories specified, or categories matched
        return bool(project_types)

    @staticmethod
    def select_strategy(ticket_category: str, ticket_title: str, ticket_description: str,
                        stats: Optional[dict] = None) -> str:
        """Auto-select execution strategy with MAB (Epsilon-Greedy) enhancement.

        Selection flow:
        1. Keyword-based initial strategy selection
        2. Epsilon-greedy (10 %): deterministic exploration via content hash
        3. MAB fallback: if strategy has ≥5 samples and <60 % success rate,
           advance through chain: tdd_warrior → detective → architect → minimalist
           (minimalist is always the final fallback; never dropped)

        Returns strategy name: tdd_warrior, detective, architect, minimalist
        """
        text = f"{ticket_title} {ticket_description}".lower()

        # ── Step 1: Keyword-based initial selection ────────────────────────
        if ticket_category == "bug":
            detective_keywords = ["intermittent", "sometimes", "random", "unclear", "reproduce",
                                  "stack trace", "log", "error pattern", "원인불명", "간헐적", "반복"]
            if any(kw in text for kw in detective_keywords):
                base_strategy = "detective"
            else:
                minimalist_keywords = ["hotfix", "urgent", "simple", "typo", "긴급", "간단", "오타"]
                if any(kw in text for kw in minimalist_keywords):
                    base_strategy = "minimalist"
                else:
                    base_strategy = "tdd_warrior"
        elif ticket_category == "spec":
            minimalist_keywords = ["add button", "change text", "update label", "버튼 추가",
                                   "텍스트 변경", "색상 변경", "간단"]
            if any(kw in text for kw in minimalist_keywords):
                base_strategy = "minimalist"
            else:
                base_strategy = "architect"
        else:
            base_strategy = "architect"

        # ── Step 2: Epsilon-greedy exploration (deterministic via stable hash) ──
        # Using hashlib (not the built-in hash()) ensures reproducibility across
        # Python processes regardless of PYTHONHASHSEED.  Both calls with the same
        # inputs (from ticket_executor and from execute_ticket) produce identical
        # results, so no per-ticket shared state is required.
        raw = f"{ticket_category}{ticket_title}{ticket_description}".encode()
        content_hash = int(hashlib.md5(raw).hexdigest()[:4], 16)  # 0–65535
        if content_hash % 1000 < int(EPSILON * 1000):
            explore_idx = (content_hash // 4) % len(STRATEGY_CHAIN)
            chosen = STRATEGY_CHAIN[explore_idx]
            logger.info(f"[MAB] Epsilon-greedy exploration: {base_strategy} → {chosen}")
            return chosen

        # ── Step 3: MAB fallback chain ─────────────────────────────────────
        # Walk the fallback chain until we find a strategy that meets the threshold
        # or reach minimalist (which is always kept as last resort).
        # Callers pass `await load_strategy_stats()` (legacy + DB). Without it: legacy only.
        if stats is None:
            stats = _load_strategy_stats()
        strategy = base_strategy
        visited: set = set()

        while strategy not in visited:
            visited.add(strategy)
            entry = stats.get(strategy, {})
            total = entry.get("total", 0)
            successes = entry.get("success", 0)

            if total >= MAB_MIN_SAMPLES and successes / total < MAB_THRESHOLD:
                idx = STRATEGY_CHAIN.index(strategy) if strategy in STRATEGY_CHAIN else -1
                if 0 <= idx < len(STRATEGY_CHAIN) - 1:
                    next_strategy = STRATEGY_CHAIN[idx + 1]
                    logger.info(
                        f"[MAB] {strategy} win rate {successes/total:.0%} < {MAB_THRESHOLD:.0%} "
                        f"(n={total}), switching to {next_strategy}"
                    )
                    strategy = next_strategy
                    continue
            break

        return strategy

    def collect_applicable_guides(
        self,
        project_type: str,
        ticket_category: str,
        template_vars: dict = None,
        is_evolution: bool = False,
        strategy: str = None,
        ticket_text: Optional[str] = None,
        stack: Optional[str] = None,
    ) -> tuple[str, list[str]]:
        """
        Collect all applicable guide templates for a ticket.
        Dynamically loads guides based on guide_config.json.
        Args:
            project_type: Project type (web/mobile/api)
            ticket_category: Ticket category (spec/bug)
            template_vars: Variables to substitute in templates
            is_evolution: Whether this is an evolution project ticket
            strategy: Selected strategy name (tdd_warrior, detective, etc.)
        Returns tuple of (combined guide text, list of guide names).
        """
        guides = []
        guide_names = []
        skipped_by_keyword = []
        skipped_by_evolution = []

        # Load configuration (fresh from disk each time)
        config = self._load_guide_config()
        guide_configs = config.get("guides", {})

        # Process each guide in config
        for guide_name, guide_info in guide_configs.items():
            conditions = guide_info.get("conditions", {})

            applicable = self._is_guide_applicable(
                conditions, project_type, ticket_category, is_evolution, strategy,
                ticket_text=ticket_text, stack=stack,
            )
            # evolution 티켓에서 프로젝트 타입 가이드가 배제된 것도 이름을 남긴다.
            # ⚠️ 2026-04-02 설계상 의도된 배제지만(`is_evolution and not always`), 그
            #    설계는 인자가 안 넘어와 4개월간 한 번도 발화하지 않았다 — 즉 **검증된
            #    적이 없다**. 무엇을 잃는지 보이지 않으면 다음에 또 4개월이 걸린다.
            if not applicable and is_evolution and not conditions.get("always")                     and not conditions.get("evolution_only") and not conditions.get("strategy"):
                if self._is_guide_applicable(conditions, project_type, ticket_category,
                                             is_evolution=False, strategy=strategy,
                                             ticket_text=ticket_text, stack=stack):
                    skipped_by_evolution.append(guide_name)

            # 키워드로만 탈락한 것은 이름을 남긴다 — 조용히 빠지면 "왜 이 티켓이 그 규칙을
            # 못 봤나" 를 사후에 규명할 수 없다.
            if not applicable and conditions.get("keywords") and ticket_text:
                if self._is_guide_applicable(conditions, project_type, ticket_category,
                                             is_evolution, strategy, ticket_text=None, stack=stack):
                    skipped_by_keyword.append(guide_name)

            # Check if guide is applicable
            if applicable:
                guide_content = self._load_template(guide_name)
                if guide_content:
                    # Safe variable substitution (replace {var} without breaking code examples)
                    if template_vars:
                        for key, value in template_vars.items():
                            guide_content = guide_content.replace(f"{{{key}}}", value)
                    guides.append(guide_content)
                    guide_names.append(f"{guide_name}.md")
                    logger.debug(f"Loaded guide: {guide_name}.md for {project_type}/{ticket_category}")

        logger.info(f"Collected {len(guides)} guides for {project_type}/{ticket_category}: {guide_names}")
        if skipped_by_evolution:
            logger.info(
                "[GUIDE-EVOLUTION] 자기수정 티켓이라 프로젝트 타입 가이드를 제외: %s "
                "(evolution_guide 가 대신 실린다)",
                ", ".join(skipped_by_evolution),
            )
        if skipped_by_keyword:
            logger.info("[GUIDE-KEYWORDS] 티켓 본문과 무관해 제외: %s", ", ".join(skipped_by_keyword))

        return "\n\n---\n\n".join(guides), guide_names


    def _get_guide_file_paths(self, guide_names: List[str]) -> List[str]:
        """Get absolute file paths for guide template files."""
        paths = []
        for name in guide_names:
            # guide_names contain ".md" suffix already
            path = PROMPT_TEMPLATES_DIR / name
            paths.append(str(path))
        return paths

    async def analyze_and_summarize_guides(
        self,
        full_guides: str,
        guide_names: List[str],
        ticket_title: str,
        ticket_description: str,
        ticket_type: str,
        ticket_category: str,
        project_signal: str = "",
    ) -> str:
        """
        Summarize guides for the current ticket, ONE GUIDE AT A TIME.

        Oversized/flagged structured guides (e.g. web_dev_guide.md, 90 Parts) are
        first reduced to only the Parts relevant to this ticket (+ foundational
        core) via ``_maybe_select_parts`` — this bounds the summarizer input so a
        single huge guide can't overflow the context window (root cause of
        "Prompt is too long", #2195/#2196).

        Cache is PER GUIDE, keyed by ``name:mtime[:selection_signature]``. mtime
        invalidates on edit; the selection signature lets tickets that pick the
        same Parts share a cached summary while differing selections never collide.
        ``project_signal`` (project_structure / touched paths) sharpens selection.
        """
        if not full_guides:
            return ""

        cache = _load_json_cache(GUIDE_SUMMARY_CACHE_PATH)
        per_guide_cache = cache.setdefault("per_guide", {})

        parts_out: List[str] = []
        lengths: List[tuple] = []   # (guide, chars, source) — 예산 확인용
        dirty = False
        for name in guide_names:
            template_name = name[:-3] if name.endswith(".md") else name
            content = self._load_template(template_name)
            if not content or not content.strip():
                continue

            # Part selection stays: it is the deterministic, AI-free way to narrow a
            # huge guide to this ticket, and it bounds the summarizer's input (that was
            # its original job — #2195/#2196 "Prompt is too long"). Its signature is no
            # longer part of the cache key because the selected slice IS the key's input.
            content, _sel_sig = await self._maybe_select_parts(
                content, name, ticket_title, ticket_description, project_signal
            )

            # ⚠️ Content-addressed, ticket-free. `mtime` was a stand-in for "has the file
            # changed", but it also made a rarely-edited guide freeze forever: whatever
            # the first ticket after that edit produced was served to everyone until the
            # next edit (openai_vision_guide.md sat at "NONE" for 29 days). A hash of the
            # exact input + prompt version is the honest key — same input, same output.
            # 목표치 이하인 가이드는 요약하지 않고 원문 그대로 — CLI 한 번을 덜고 압축
            # 손실도 없다. ⚠️ 기준이 절대 크기인 이유는 위 `GUIDE_RAW_INJECT_MAX` 주석에.
            # A memory-tools digest (titles + index) is built to be read verbatim:
            # condensing it would delete the very titles the model searches by.
            if len(content) <= GUIDE_RAW_INJECT_MAX or (_sel_sig or "").startswith("memtools:"):
                parts_out.append(f"# Guide: {name}\n{content.strip()}")
                lengths.append((name, len(content.strip()), "raw" if not (_sel_sig or "").startswith("memtools:") else "digest"))
                continue

            ck = _guide_cache_key(name, content)

            cached = per_guide_cache.get(ck)
            if cached is not None:
                parts_out.append(f"# Guide: {name}\n{cached}")
                lengths.append((name, len(cached), "cache"))
                continue

            # ⚠️ 요약 실패는 **재시도로 대부분 회복된다** — 결과가 비결정적이기 때문이다.
            #   실측(2026-08-26): 같은 슬라이스 509,245자를 6번 돌려 요약이 6,110~9,463자로
            #   나왔고 **6번 다 성공**했다. 그런데 티켓 #3649 에서는 같은 가이드가
            #   `Prompt is too long` 으로 죽었다 — 즉 실패는 입력의 성질이 아니라 그 판의
            #   운이다. 재시도 없이 한 번에 포기하면 그 운이 곧 티켓 사망이 된다:
            #     15:06:04  Error summarizing guide web_dev_guide.md: Prompt is too long
            #     15:06:04  [GUIDE-FALLBACK] → 120,042자 원문
            #     15:06:46  Ticket#3649 Prompt is too long          ← 티켓도 죽음
            #
            # ⚠️ 재시도가 공짜는 아니다(요약 1회 = 수십 초). 그래서 **실패한 가이드에
            #   한해 1회만** 한다 — 성공하면 그 판이 끝나고, 실패해도 폴백이 받는다.
            summary, ok = await self._summarize_one_guide(
                guide_name=name,
                guide_content=content,
            )
            if not ok:
                logger.warning(
                    "[GUIDE-RETRY] %s 요약 실패 — 1회 재시도한다(결과가 비결정적이므로 "
                    "대부분 회복된다). 실패하면 폴백 %d자로 진행.",
                    name, GUIDE_FALLBACK_CAP,
                )
                retry_summary, retry_ok = await self._summarize_one_guide(
                    guide_name=name,
                    guide_content=content,
                )
                if retry_ok:
                    logger.info("[GUIDE-RETRY] %s 재시도 성공 (%d자)", name, len(retry_summary))
                    summary, ok = retry_summary, retry_ok
                else:
                    logger.warning("[GUIDE-RETRY] %s 재시도도 실패 — 폴백으로 진행", name)
            lengths.append((name, len(summary), "fresh" if ok else "fallback"))
            parts_out.append(f"# Guide: {name}\n{summary}")
            # Only cache a clean (non-degraded) summary so a fallback isn't poisoned in.
            if ok:
                per_guide_cache[ck] = summary
                dirty = True

        combined = "\n\n".join(parts_out).strip()
        _log_guide_section_size(combined, lengths)
        if not combined:
            logger.warning("Per-guide summarization produced nothing, falling back to full guides")
            return full_guides

        if dirty:
            try:
                _save_json_cache(GUIDE_SUMMARY_CACHE_PATH, cache)
            except Exception as e:  # cache write must never break summarization
                logger.warning("Failed to save guide summary cache: %s", e)
        return combined

    async def _maybe_select_parts(self, content, guide_name, ticket_title,
                                  ticket_description, project_signal):
        """For oversized OR ``part_selectable``-flagged structured guides, return
        only the Parts relevant to this ticket (+ foundational core) so the
        summarizer input stays bounded. Small/unflagged guides are returned
        unchanged (backward compatible). Returns ``(content_or_slice, signature)``;
        signature is None when no selection happened.
        """
        cfg = self._load_guide_config().get("guides", {}).get(
            guide_name[:-3] if guide_name.endswith(".md") else guide_name, {}
        )
        flagged = bool(cfg.get("part_selectable", False))
        if len(content) < PART_SELECTION_THRESHOLD and not flagged:
            return content, None
        try:
            core_max = int(cfg.get("core_part_max", guide_parts.DEFAULT_CORE_PART_MAX))
            # Deliberately NOT falling back to the old ``select_budget`` key: it
            # meant "whole slice" and the numbers written under it (300000) are a
            # 5x over-read as a rule budget. A stale key must be ignored, not
            # silently reinterpreted.
            budget = int(cfg.get("rule_budget", GUIDE_RULE_BUDGET))
            parts = guide_parts.split_guide_parts(content, core_part_max=core_max)
            core_len = guide_parts.core_chars(parts)
            if core_len > GUIDE_CORE_CEILING:
                # Not a truncation — the core ships whole either way. This is the
                # only place that can notice, because rotation only ever sees the
                # rule Parts and reports "rotated N" whether or not core is sane.
                #
                # ⚠️ Once per (guide, size), NOT per ticket. Oversized core is a
                # standing condition (448K for weeks), so a per-ticket warning
                # would fire on every web ticket and become background noise —
                # the exact mirror of the 2-week silence this alarm exists to end.
                # A log nobody reads and a log nobody writes fail the same way.
                seen_key = (guide_name, core_len)
                if seen_key not in _CORE_CEILING_WARNED:
                    _CORE_CEILING_WARNED.add(seen_key)
                    logger.warning(
                        "[GUIDE-CORE][WARN] %s: core alone is %d chars > ceiling %d "
                        "(%d rule parts on disk). Core is injected whole into every "
                        "ticket using this guide and cannot be rotated down — trim "
                        "the core Parts. (logged once per size)",
                        guide_name, core_len, GUIDE_CORE_CEILING,
                        sum(1 for p in parts if not p.is_core),
                    )
            if not any(not p.is_core for p in parts):
                return content, None  # nothing rotatable -> leave as-is

            if sdk_phase.memory_tools_enabled():
                # Pull, not push: the model has `search_guide`, so the rule Parts
                # travel as a one-line index and are fetched on demand. Core is
                # still whole. No haiku selection call either.
                from app.services.guide_digest import core_digest
                from app.services.sdk_memory_tools import guide_index_section
                # The core itself goes as a titles-only digest (intro checklist +
                # every ##/### heading, ~15K on the live guide) — verbatim, so no
                # summarizer call and no rule lost. Section bodies are pulled via
                # search_guide, which indexes the core at ##/### granularity.
                slice_text = core_digest(parts, guide_name) + guide_index_section(parts)
                sig = "memtools:" + hashlib.sha1(slice_text.encode("utf-8")).hexdigest()[:12]
                logger.info(
                    "Part-selection %s: %d -> %d chars (core %d as a titles digest + index of %d "
                    "rule parts; bodies on demand via search_guide; no summarizer)",
                    guide_name, len(content), len(slice_text), core_len,
                    sum(1 for p in parts if not p.is_core),
                )
                return slice_text, sig

            async def _runner(prompt):
                resp, _pr = await self._run_text_phase_via_pty(
                    phase_name="analyze_and_summarize_guides",
                    prompt=prompt, model="haiku", cwd=_prompt_only_cwd(),
                    session_key=f"guide_select:{guide_name}",
                    empty_fallback="",
                )
                return resp

            result = await guide_relevance.select_relevant_parts(
                parts, ticket_title, ticket_description, project_signal,
                mode="auto", runner=_runner,
            )
            slice_text = guide_parts.assemble_selected(parts, result.selected_ids, budget)
            sig = hashlib.sha1(
                ",".join(str(i) for i in sorted(result.selected_ids)).encode("utf-8")
            ).hexdigest()[:12]
            logger.info(
                "Part-selection %s: %d -> %d chars (core %d + rule <= %d, "
                "%d/%d rule parts ranked, method=%s)",
                guide_name, len(content), len(slice_text), core_len, budget,
                len(result.selected_ids), sum(1 for p in parts if not p.is_core),
                result.method,
            )
            return slice_text, sig
        except Exception as e:
            logger.warning("Part-selection failed for %s (%r); bounded fallback", guide_name, e)
            return _truncate_guide_fallback(content), None

    async def _summarize_one_guide(
        self,
        guide_name: str,
        guide_content: str,
    ) -> tuple[str, bool]:
        """Condense one guide, **independently of any ticket**.

        ⚠️ The ticket's title/description are deliberately NOT parameters. The result is
        shared by every ticket through a content-addressed cache, so conditioning it on
        one ticket is what froze five guides at the literal string "NONE" (see
        `_GUIDE_SUMMARY_PROMPT_VERSION`). Ticket-specific narrowing is the job of
        `_maybe_select_parts`, which is deterministic and costs no AI call.

        Returns (text, ok). On any failure (non-success status, empty, a CLI error string,
        or a refusal like "NONE") returns (bounded full content, False) so the guide is
        never silently dropped — and `ok=False` keeps that fallback out of the cache.
        """
        target = GUIDE_SUMMARY_TARGET
        prompt = f"""You are a development guide condensation expert.
Condense the single guide below into its **complete rule set**, losing as little as possible.

**Guide:** {guide_name}

**Guide Content:**
{guide_content}

**Instructions:**
1. This condensation is read by MANY different tickets. You do **not** know what they are about.
   Never drop a rule because it "looks unrelated" — you cannot tell.
2. Keep **every** MANDATORY / MUST / NEVER rule. Prefer dropping prose, rationale and repeated
   case studies over dropping a rule.
3. Keep short code examples verbatim where they ARE the rule (a pattern that must be copied).
   Long illustrative blocks may be reduced to one line naming the pattern.
4. Always keep UI element identifier guidelines (data-testid, Semantics.identifier) if present.
5. Keep rules about keeping tests in sync with source changes — they are load-bearing.
6. **Never output "NONE" or an empty answer.** Every guide has rules; if you think it does not,
   you have misread it. Output the rules you can see.
7. **Aim for about {target} characters.** This condensation is injected into every ticket prompt
   and the window is already near full, so length is a hard constraint in practice.
   When you must cut, cut in this order: rationale/case studies → long examples → duplicate
   phrasings. **Never cut a MUST/NEVER rule to fit** — if the MUST/NEVER rules alone exceed the
   target, output them all and let it run long; that is a signal for a human, not for you to drop
   a rule.

**Output Format:**
### Mandatory Rules
- [every MUST/NEVER rule in this guide]

### Code Writing Guidelines
- [patterns and code examples that must be followed]

### Test Writing Guidelines (if applicable)
- [test-related rules, including keeping existing tests in sync]
"""
        try:
            response, phase_result = await self._run_text_phase_via_pty(
                phase_name="analyze_and_summarize_guides",
                prompt=prompt,
                model="sonnet",
                cwd=_prompt_only_cwd(),
                session_key=f"guide_summary:{_GUIDE_SUMMARY_PROMPT_VERSION}:{guide_name}",
                metadata={"guide": guide_name, "prompt_version": _GUIDE_SUMMARY_PROMPT_VERSION},
                empty_fallback="",
            )
            if phase_result.status != "success" or _looks_like_summary_failure(response):
                logger.warning(
                    "Guide summarization failed for %s (status=%s), using full content as fallback",
                    guide_name,
                    getattr(phase_result, "status", "?"),
                )
                return _truncate_guide_fallback(guide_content), False
            return response.strip(), True

        except (ClaudeRateLimitError, ClaudeAuthError):
            raise  # Let persistent errors propagate
        except Exception as e:
            logger.error(f"Error summarizing guide {guide_name}: {e}")
            return _truncate_guide_fallback(guide_content), False

    async def analyze_and_summarize_documents(
        self,
        documents_content: str,
        ticket_title: str,
        ticket_description: str,
        ticket_type: str,
        ticket_category: str,
        project_id: Optional[int] = None,
        doc_file_paths: Optional[List[str]] = None
    ) -> str:
        """
        Analyze project documents (API specs, ERD, spec docs) and extract only relevant information for current ticket.
        Uses mtime-based cache per project to avoid re-summarizing unchanged documents.
        Returns a summary of relevant documentation.
        """
        if not documents_content:
            return ""

        # Bound the input so the summarization call itself can't overflow context
        # on a large project's documents/ (same failure class as the oversized guide).
        documents_content = _truncate_text(
            documents_content, DOC_SUMMARY_INPUT_CAP,
            "documents truncated to fit summarization context",
        )

        # Check cache if project_id and doc file paths are provided
        cache_path = None
        current_mtimes = {}
        if project_id is not None and doc_file_paths:
            cache_path = CACHE_DIR / DOC_SUMMARY_CACHE_PATH_TEMPLATE.format(project_id=project_id)
            current_mtimes = _get_file_mtimes(doc_file_paths)

            cache = _load_json_cache(cache_path)
            cached_mtimes = cache.get("doc_mtimes", {})
            if _is_cache_valid(cached_mtimes, current_mtimes):
                cached_summary = cache.get("summary", "")
                if cached_summary:
                    logger.info(f"Document summary cache hit for project {project_id}")
                    return cached_summary

            logger.info(f"Document summary cache miss for project {project_id}, running AI summarization")

        prompt = f"""You are a development document analysis expert.
Analyze the project documents below and extract **only the content directly needed** for processing the current ticket.

**Current Ticket Info:**
- Title: {ticket_title}
- Description: {ticket_description}
- Type: {ticket_type}
- Category: {ticket_category}

**Project Document Content:**
{documents_content}

**Instructions:**
1. From the documents above, extract **only the information actually needed** to process this ticket.
2. API specification: Include only the API endpoints and request/response formats related to this ticket.
3. ERD/Database: Include only the tables, fields, and relationships used in this ticket.
4. Spec documents: Include only the requirements and constraints for features to implement in this ticket.
5. Exclude all unrelated content.
6. Include important examples or code snippets if available.
7. If the documents are not relevant to the ticket at all, respond with: "No relevant documents"

**Output Format:**
## Related Document Summary

### API Specification (if applicable)
- [Related API endpoints and specs]

### Database Schema (if applicable)
- [Related tables, fields, relationships]

### Feature Requirements (if applicable)
- [Related specs and constraints]
"""

        try:
            result = await self._run_phase_via_pty(
                phase_name="analyze_and_summarize_documents",
                prompt=prompt,
                model="sonnet",
                cwd=_prompt_only_cwd(),
                session_key=f"documents_summary:{project_id or 'global'}:{hashlib.md5((ticket_title + ticket_description).encode('utf-8')).hexdigest()[:8]}",
                ticket_id=None,
                metadata={"project_id": project_id, "ticket_type": ticket_type, "ticket_category": ticket_category},
            )

            response = result.output_text
            if result.status != "success":
                persistent_error = _detect_persistent_error(response, result.raw_output_text)
                if persistent_error:
                    raise persistent_error
                logger.warning(
                    "Document summarization PTY phase failed: %s (session=%s)",
                    result.failure_reason,
                    result.session_id,
                )
                return ""

            response = _accepted_output_text(result, "analyze_and_summarize_documents")
            if not response or not response.strip():
                # ⚠️ 가이드와 같은 이유로 **1회 재시도**한다 — 요약 결과는 비결정적이라
                #   빈 응답이 입력의 성질이 아니라 그 판의 운인 경우가 많다(가이드 실측:
                #   같은 입력 6회 중 6회 성공했는데 티켓 #3649 에서만 죽었다).
                #   재시도 없이 폴백으로 가면 그 운이 곧 프롬프트 폭발이 된다.
                logger.warning(
                    "[DOC-RETRY] 문서 요약이 빈 응답 — 1회 재시도한다(실패하면 폴백 %d자)",
                    DOC_FALLBACK_CAP,
                )
                retry_result = await self._run_phase_via_pty(
                    phase_name="analyze_and_summarize_documents",
                    prompt=prompt,
                    model="sonnet",
                    cwd=_prompt_only_cwd(),
                    session_key=f"documents_summary_retry:{project_id or 'global'}",
                    ticket_id=None,
                    metadata={"project_id": project_id, "retry": True},
                )
                if retry_result.status == "success":
                    retry_text = _accepted_output_text(
                        retry_result, "analyze_and_summarize_documents")
                    if retry_text and retry_text.strip():
                        logger.info("[DOC-RETRY] 재시도 성공 (%d자)", len(retry_text.strip()))
                        response = retry_text
                    else:
                        logger.warning("[DOC-RETRY] 재시도도 빈 응답 — 폴백으로 진행")
                else:
                    logger.warning("[DOC-RETRY] 재시도 실패(%s) — 폴백으로 진행",
                                   retry_result.failure_reason)
            if not response or not response.strip():
                logger.warning("Document summarization returned empty response, falling back to bounded original documents")
                return _truncate_text(
                    documents_content, DOC_FALLBACK_CAP,
                    "documents truncated to fit context",
                )

            # Check if response indicates no relevant documents
            if "No relevant documents" in response or "No relevant" in response:
                return ""

            summary = response.strip()

            # Save to cache
            if cache_path and current_mtimes:
                cache_data = {
                    "summary": summary,
                    "doc_mtimes": current_mtimes
                }
                _save_json_cache(cache_path, cache_data)

            return summary

        except (ClaudeRateLimitError, ClaudeAuthError):
            raise  # Let persistent errors propagate
        except Exception as e:
            logger.error(f"Error summarizing documents: {e}")
            return ""

    async def summarize_recent_tickets_context(
        self,
        recent_tickets: List[Dict[str, Any]],
        ticket_title: str,
        ticket_description: str,
        ticket_category: str
    ) -> RecentTicketsAnalysis:
        """
        Analyze recent project tickets and summarize their relevance to the current ticket.
        Uses Claude CLI to identify connections between past work and the current task.
        For BUG category tickets with consecutive BUG history, also asks AI to determine
        if this is a repeated same-bug loop.
        """
        if not recent_tickets:
            return RecentTicketsAnalysis(context_summary="", is_bug_loop=False, loop_reasoning="")

        # Build tickets text
        tickets_text_parts = []
        for t in recent_tickets:
            tickets_text_parts.append(
                f"[Ticket #{t['ticket_id']}] ({t['category']}/{t['status']}) {t['title']}\n"
                f"  Description: {t['description']}\n"
                f"  Result: {t['solution'] if t['solution'] else '(no result)'}"
            )
        tickets_text = "\n\n".join(tickets_text_parts)

        # Build ticket titles list for fallback
        titles_list = "\n".join(f"- #{t['ticket_id']}: {t['title']}" for t in recent_tickets)

        # Determine if bug loop analysis is needed:
        # Current ticket must be BUG and there must be consecutive BUG tickets in recent history
        needs_bug_loop_check = False
        if ticket_category == "bug" and len(recent_tickets) >= 5:
            consecutive_bugs = 0
            for t in recent_tickets:
                if t["category"] == "bug":
                    consecutive_bugs += 1
                else:
                    break
            needs_bug_loop_check = consecutive_bugs >= 5

        if needs_bug_loop_check:
            bug_loop_section = """
**IMPORTANT - Bug Loop Detection:**
The current ticket is a BUG fix, and the last 5+ tickets in this project are also BUG fixes.
You MUST determine whether these bugs represent the SAME underlying bug being attempted repeatedly
(a bug loop) or DIFFERENT independent bugs.

Criteria for SAME_BUG (bug loop) — ALL conditions must be met:
- ALL 5 recent tickets must be about the same underlying issue
- Same error message or very similar symptoms across ALL tickets
- Same root cause being attempted with similar or identical fix approaches
- No meaningful progress between attempts (fixes keep failing the same way)

Criteria for DIFFERENT_BUGS — if ANY of these apply, verdict is DIFFERENT_BUGS:
- Even ONE ticket out of 5 addresses a different issue → DIFFERENT_BUGS
- Different error messages or symptoms in any ticket
- Different root causes or different areas of the codebase
- Each ticket addresses a distinct issue even if they touch similar files
- Progressive fixes where each ticket resolves a different aspect

⚠️ Be VERY conservative with SAME_BUG — only use it when you are 100% certain that ALL 5 tickets
are repeated failed attempts at fixing the exact same bug. If in doubt, choose DIFFERENT_BUGS.

Your response MUST start with exactly one of these two lines:
BUG_LOOP_VERDICT: SAME_BUG
BUG_LOOP_VERDICT: DIFFERENT_BUGS

Followed by a one-sentence reasoning on the next line.
Then provide the context summary below.
"""
        else:
            bug_loop_section = ""

        prompt = f"""You are a project context analyst.
Analyze the recent project tickets below and determine their relevance to the current ticket.

**Current Ticket:**
- Title: {ticket_title}
- Description: {ticket_description}
- Category: {ticket_category}

**Recent {len(recent_tickets)} Tickets (most recent first):**
{tickets_text}
{bug_loop_section}
**Instructions:**
1. Analyze each recent ticket and determine if it is relevant to the current ticket.
2. Relevant means: same feature area, related files, similar bug patterns, dependent changes, or prerequisite work.
3. For relevant tickets: summarize what was done and how it relates to the current ticket. If a relevant ticket was a failed bug fix, clearly warn NOT to repeat the same approach.
4. For irrelevant tickets: do not include details.
5. If NO tickets are relevant, respond with exactly this format:

Recent tickets (not directly related):
{titles_list}
These tickets do not appear directly related to the current task, but may contain useful context if unexpected connections arise.

6. Keep the summary concise (under 500 characters for relevant content).
7. ALWAYS respond in English regardless of the ticket language.
"""

        try:
            response, phase_result = await self._run_text_phase_via_pty(
                phase_name="summarize_recent_tickets_context",
                prompt=prompt,
                model="sonnet",
                cwd=_prompt_only_cwd(),
                session_key=f"recent_tickets:{hashlib.md5((ticket_title + ticket_description + ticket_category).encode('utf-8')).hexdigest()[:8]}",
                metadata={"ticket_category": ticket_category, "recent_ticket_count": len(recent_tickets)},
                empty_fallback="",
            )
            if not response:
                logger.warning(
                    "Recent tickets context returned empty/invalid response (session=%s, status=%s)",
                    phase_result.session_id,
                    phase_result.status,
                )
                return RecentTicketsAnalysis(context_summary="", is_bug_loop=False, loop_reasoning="")

            response = response.strip()

            # Parse bug loop verdict if we requested it
            is_bug_loop = False
            loop_reasoning = ""
            context_summary = response

            if needs_bug_loop_check and response.startswith("BUG_LOOP_VERDICT:"):
                lines = response.split("\n", 2)
                verdict_line = lines[0].strip()

                if "SAME_BUG" in verdict_line:
                    is_bug_loop = True
                # else: DIFFERENT_BUGS or unparseable → default False

                if len(lines) > 1:
                    loop_reasoning = lines[1].strip()
                if len(lines) > 2:
                    context_summary = lines[2].strip()
                else:
                    context_summary = ""

            return RecentTicketsAnalysis(
                context_summary=context_summary,
                is_bug_loop=is_bug_loop,
                loop_reasoning=loop_reasoning
            )
        except (ClaudeRateLimitError, ClaudeAuthError):
            raise  # Let persistent errors propagate
        except Exception as e:
            logger.error(f"Error summarizing recent tickets context: {e}")
            return RecentTicketsAnalysis(context_summary="", is_bug_loop=False, loop_reasoning="")

    async def analyze_logs_for_issues(
        self,
        log_file_path: str,
        app_type: str,
        ignore_instructions: List[str] = None
    ) -> List[Dict[str, Any]]:
        """Analyze application logs and identify issues that need tickets

        Args:
            log_file_path: Path to the log file to analyze
            app_type: "fe" or "be"
            ignore_instructions: List of patterns to ignore

        Returns:
            List of issues found
        """

        ignore_section = ""
        if ignore_instructions:
            ignore_list = "\n".join(f"- {inst}" for inst in ignore_instructions)
            ignore_section = f"""
IMPORTANT: Do not register the following items as bugs (they are known issues or can be ignored):
{ignore_list}

"""

        prompt = f"""You are a software quality analyst.
Analyze the following log file and identify issues that need to be fixed.

Log file path: {log_file_path}
Application type: {app_type}
{ignore_section}
**IMPORTANT**: Read the log file above directly using the Read tool for analysis. If the file is large, use offset and limit to read it in multiple passes.

Respond in the following JSON format:
{{
    "issues": [
        {{
            "title": "Issue title",
            "description": "Detailed description of the issue",
            "severity": "high", "medium", or "low",
            "type": "fe", "be", or "fullstack"
        }}
    ]
}}

If there are no issues that need fixing, return an empty issues array.
Return only JSON."""

        # AI will read the file directly using Read tool
        response, _ = await self._run_text_phase_via_pty(
            phase_name="analyze_logs_for_issues",
            prompt=prompt,
            model="sonnet",
            # The ONLY phase that legitimately runs at the repo root: the prompt tells
            # Claude to Read `log_file_path`, and callers pass it relative to the factory
            # tree. It therefore still pays the ancestor-CLAUDE.md tax — acceptable because
            # it has no live caller today (no reference outside this file); give it a clone
            # or an absolute path before wiring it up.  _ALLOW_REPO_CWD
            cwd=os.getcwd(),
            session_key=f"log_issues:{hashlib.md5((log_file_path + app_type).encode('utf-8')).hexdigest()[:8]}",
            metadata={"log_file_path": log_file_path, "app_type": app_type},
            empty_fallback="",
        )
        result = self._parse_json_response(response)
        return result.get("issues", [])


    async def execute_ticket(
        self,
        ticket_title: str,
        ticket_description: str,
        ticket_type: str,
        working_directory: str,
        ticket_id: Optional[int] = None,
        project_id: Optional[int] = None,
        fe_directory: Optional[str] = None,
        be_directory: Optional[str] = None,
        recent_tickets_context: Optional[str] = None,
        project_structure_fe: Optional[str] = None,
        project_structure_be: Optional[str] = None,
        ticket_category: Optional[str] = None,
        app_bundle_id: Optional[str] = None,
        guides: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        documents_summary: Optional[str] = None,
        connected_project_id: Optional[int] = None,
        connected_working_directory: Optional[str] = None,
        connected_project_structure: Optional[str] = None,
        connected_project_type: Optional[str] = None,
        connected_project_name: Optional[str] = None,
        model: Optional[str] = None,
        repo_guided: bool = False,
        engine: str = "claude",
    ) -> Optional[str]:
        """
        Execute a ticket using Claude CLI with template-based prompts.
        Returns the AI's work summary from stdout, or None if execution failed.

        `repo_guided` (ticket_branch.repo_guided): the repository's own AGENTS.md/CLAUDE.md are
        the rules — the factory's guides, schema/design sections and base instructions are left out.
        """

        # === 2. Build directory info ===
        # ticket_type is now: web, mobile, api (derived from project.project_type)
        if ticket_type in ["web", "mobile"]:
            dir_info = f"- Frontend directory: {working_directory}"
        elif ticket_type == "api":
            dir_info = f"- Backend directory: {working_directory}"
        else:
            dir_info = f"- Working directory: {working_directory}"

        # Add connected project directory info
        if connected_working_directory:
            if connected_project_type == "api":
                dir_info += f"\n- Reference directory (API, READ-ONLY): {connected_working_directory}"
                dir_info += _ts_backend_note(connected_working_directory)
            elif connected_project_type in ["web", "mobile"]:
                dir_info += f"\n- Reference directory ({connected_project_type.upper()}, READ-ONLY): {connected_working_directory}"

        # === 3. Build connected project structure section ===
        connected_structure_section = ""
        connected_project_structure = _truncate_text(
            connected_project_structure, PROJECT_STRUCTURE_CAP,
            "connected project structure truncated; explore the repo for the rest",
        ) if connected_project_structure else connected_project_structure
        if connected_project_structure and connected_working_directory:
            project_type_label = {
                "web": "Web Frontend",
                "mobile": "Mobile",
                "api": "API/Backend"
            }.get(connected_project_type, connected_project_type)

            connected_structure_section = f"""
📁 Connected Project Structure ({project_type_label} - {connected_project_name}):

**🔴 IMPORTANT: This project is READ-ONLY for reference. Do NOT modify it!**

{connected_project_structure}

Use this structure for reference only. You can check API endpoints, data models, business logic, etc.

**Do NOT modify or commit any files in this directory ({connected_working_directory})!**

---
"""

        # === 4. Build main project structure section ===
        project_structure_section = ""
        structure_cache_path = ""

        # project_structure is injected RAW (not summarized). On a large project it
        # can be huge, so cap it — otherwise it overflows the prompt the same way
        # the oversized guide did.
        project_structure_fe = _truncate_text(
            project_structure_fe, PROJECT_STRUCTURE_CAP,
            "project structure truncated; explore the repo for the rest",
        ) if project_structure_fe else project_structure_fe
        project_structure_be = _truncate_text(
            project_structure_be, PROJECT_STRUCTURE_CAP,
            "project structure truncated; explore the repo for the rest",
        ) if project_structure_be else project_structure_be

        if ticket_type in ["web", "mobile"]:
            if project_structure_fe:
                project_structure_section = f"""
📁 Project Structure:
{project_structure_fe}

This structure was pre-generated by analyzing the project.
Use this structure as a reference for your work. There is no need to re-analyze the entire project.
"""
            else:
                project_structure_section = ""

        elif ticket_type == "api":
            if project_structure_be:
                project_structure_section = f"""
📁 Project Structure (API):
{project_structure_be}

This structure was pre-generated by analyzing the project.
Use this structure as a reference for your work. There is no need to re-analyze the entire project.
"""
            else:
                project_structure_section = ""

        # === 5. Load base template ===
        base_template = self._load_template("base_ticket_execution")

        # === 6. Conditionally load additional templates ===
        #
        # ⚠️ **이 목록은 `guides` 가 없을 때만 쓰인다** (§8 참조). 호출부가 이미
        # `collect_applicable_guides()` 로 모아 **요약한** 가이드를 넘겨주면 여기서 만든
        # 원문은 버린다 — 안 그러면 같은 파일이 요약본과 원문으로 **두 번** 실린다.
        #
        # 실측(2026-08-26 #3635, p70): `unit_test_writing_guide` 가 요약본 4,189자 +
        # 원문 30,553자로 동시에 들어가 `guides` 절이 60,987자가 됐다(요약 합계는 29,740).
        # 프롬프트 239,009자 중 **31,244자가 중복**이었고, 그 티켓은 `Prompt is too long`
        # 으로 죽었다. 요약 파이프라인(호출부)이 생기기 전의 레거시 경로가 남은 것이다.
        #
        # 폴백은 살려 둔다 — `guides` 가 비는 호출부(테스트·구버전 경로)에서는 이 목록이
        # 유일한 가이드 공급원이다.
        additional_sections = []

        # Unit test writing guide (applies to ALL project types)
        unit_test_guide = self._load_template("unit_test_writing_guide")
        if unit_test_guide:
            additional_sections.append(("unit_test_writing_guide", unit_test_guide))

        # Detect project type from ticket_type (web/mobile/api)
        # ticket_type is now directly the project type
        project_type = ticket_type if ticket_type in ["web", "mobile"] else "mobile"
        if ticket_type in ["web", "mobile"] and fe_directory:
            # Double-check with actual project detection
            project_type = detect_project_type(fe_directory)

        # Tech stack guide (for web/mobile only, not for API)
        if ticket_type in ["web", "mobile"]:
            tech_guide = self._load_template("tech_stack_guide")
            if tech_guide:
                additional_sections.append(("tech_stack_guide", tech_guide))

            if project_type == "mobile":
                # Flutter development guide (for mobile projects only)
                # Includes: Platform setup, UI testing identifiers, UI overflow fixes
                flutter_dev_guide = self._load_template("flutter_dev_guide")
                if flutter_dev_guide:
                    additional_sections.append(("flutter_dev_guide", flutter_dev_guide))
            elif project_type == "web":
                # Web development guide already includes UI testing guidelines (data-testid)
                pass

        # API development guide (for API projects only)
        if ticket_type == "api":
            api_dev_guide = self._load_template("api_dev_guide")
            if api_dev_guide:
                additional_sections.append(("api_dev_guide", api_dev_guide))

        # === 6. Build conditional sections ===
        conditional_sections = []

        # Recent tickets context (project history for relevance and avoiding repeated failures)
        if recent_tickets_context:
            conditional_sections.append(recent_tickets_context)

        # UI overflow guidance (now part of flutter_dev_guide for mobile)
        # Note: UI overflow section is included in flutter_dev_guide.md Part 3
        # No need to load separately - it's already loaded for mobile projects above

        # === 7. Build documents section ===
        documents_section = ""
        if documents_summary:
            documents_section = f"""
## 📖 Project Documents (API Specs, ERD, Spec Documents)

{documents_summary}

Refer to the above documents to accurately reflect API endpoints, database schemas, and feature requirements.
"""

        # === 7.5. Build attachments section ===
        # Branch the wording by attachment kind so the AI doesn't treat a CSV/ZIP
        # data dump as a "reference image". Recurring bug: schema gets created but
        # the actual rows from attached CSV/JSON/Excel never make it into the DB.
        attachments_section = ""
        if attachments:
            IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".heic"}
            ARCHIVE_EXTS = {".zip", ".tar", ".gz", ".tgz", ".bz2", ".7z", ".rar"}
            DATA_EXTS = {".csv", ".tsv", ".json", ".jsonl", ".ndjson",
                         ".xls", ".xlsx", ".xlsm", ".parquet", ".sql"}
            # 디자인 원본. `.svg` 는 위 IMAGE_EXTS 가 먼저 잡으므로 여기 두지 않는다.
            DESIGN_EXTS = {".html", ".htm", ".css", ".scss", ".sass", ".less"}
            DOC_EXTS = {".pdf", ".md", ".txt", ".doc", ".docx", ".rtf"}

            def _classify(att: Dict[str, Any]) -> str:
                name = (att.get("filename") or "").lower()
                ct = (att.get("content_type") or "").lower()
                if ct.startswith("image/") or any(name.endswith(e) for e in IMAGE_EXTS):
                    return "image"
                if any(name.endswith(e) for e in ARCHIVE_EXTS):
                    return "archive"
                if any(name.endswith(e) for e in DATA_EXTS):
                    return "data"
                if any(name.endswith(e) for e in DESIGN_EXTS):
                    return "design"
                if any(name.endswith(e) for e in DOC_EXTS):
                    return "doc"
                return "other"

            type_label = {"image": "Image", "archive": "Archive", "data": "Data",
                          "design": "Design source", "doc": "Document", "other": "File"}
            counts = {k: 0 for k in type_label}
            attachment_lines = []
            for att in attachments:
                kind = _classify(att)
                counts[kind] += 1
                meta = ""
                if att.get("width") and att.get("height"):
                    meta = f" ({att['width']}x{att['height']}px)"
                attachment_lines.append(
                    f"- [{type_label[kind]}] {att['filename']}{meta}\n  Path: {att['path']}"
                )

            handling_notes = []
            if counts["image"]:
                handling_notes.append(
                    "- **Image files**: Use the Read tool to view them. "
                    "Refer to UI designs, layouts, error screens, etc. for your implementation."
                )
            if counts["archive"]:
                handling_notes.append(
                    "- **Archive files (zip/tar/etc.)**: Extract them **first**, then `ls -R` the "
                    "result and decide what it is before writing any code — an archive holds "
                    "either DATA files or DESIGN sources, and the two are handled completely "
                    "differently (both sets of rules are below). For zip files with non-ASCII "
                    "(CJK) filenames, prefer `python3 -m zipfile -e <zip> <out>` over system "
                    "`unzip` to avoid locale errors.\n"
                    "  - Inner files are **data** (csv/json/sql/xlsx): extract into the project "
                    "repo (e.g. `data_imports/raw/`) and **commit the extracted files** along "
                    "with the importer code, then follow the data-file rules below.\n"
                    "  - Inner files are **design sources** (html/css/assets): they are the "
                    "**authoritative source** for what you build — follow the design-source "
                    "rules below. Extract to a scratch dir and Read them; only commit the "
                    "asset files the app actually serves (images/fonts), not the reference "
                    "html/css itself.\n"
                    "  Do **not** leave the archive in `.ticket_inbox/` — it is git-ignored and "
                    "won't be deployed."
                )
            if counts["data"] and repo_guided:
                # the factory's import recipe below (`_doInit()`, `web_dev_guide.md`) belongs to the
                # factory's own Next.js template — an existing repository has its own conventions
                handling_notes.append(
                    "- **Data files (csv/tsv/json/sql/xlsx/...)**: The user expects this data to be "
                    "**used**, not just read — usually loaded or imported. Do it the way this "
                    "repository's instruction files and existing code do (its migrations, seed or "
                    "import scripts). Copy what the change needs from `.ticket_inbox/` into the repo "
                    "(that folder is git-ignored), and confirm with `git status` that it is staged."
                )
            elif counts["data"]:
                handling_notes.append(
                    "- **Data files (csv/tsv/json/sql/xlsx/...)**: These are **NOT reference docs** — "
                    "the user expects the rows to be **loaded into the database**. "
                    "Required steps: "
                    "(1) **Copy the file** from `.ticket_inbox/` into the importer-expected "
                    "location in the repo (e.g. `data_imports/raw/<name>.csv`). "
                    "The `.ticket_inbox/` copy is git-ignored and is NOT part of the deploy. "
                    "(2) 🔴 **VERIFY STAGING** — after `cp` + `git add -A`, run "
                    "`git status --short data_imports/raw/<name>.csv`. If output is empty, the file is "
                    "being silently ignored. Run `git check-ignore -v data_imports/raw/<name>.csv` to find "
                    "the offending rule and **FIX `.gitignore`** before continuing. The known foot-gun is a "
                    "whitelist block (`/data_imports/raw/*` + `!/data_imports/raw/<existing>.csv` lines) — "
                    "**delete that entire block** (prefer this over adding another whitelist line). This was "
                    "the root cause of #379's empty commit. "
                    "(3) Create the schema. "
                    "(4) Write the importer and import the rows. "
                    "(5) Wire it into `_doInit()` so the deployed container auto-imports on first request. "
                    "See `web_dev_guide.md` → **\"Bulk Data Import from Attachments\"** for the full pattern "
                    "(encoding/BOM detection, batched INSERT or LOAD DATA LOCAL INFILE, idempotent re-run). "
                    "Do NOT stop at DDL. Do NOT skip step (2) — silent `git add` skips look like a successful "
                    "commit but deploy zero rows."
                )
            if counts["design"]:
                handling_notes.append(
                    "- **Design sources (html/css/scss/...)**: These are **NOT reference docs and "
                    "NOT inspiration** — they are the **authoritative definition of the result**. "
                    "Read the file and **reproduce it as-is**. "
                    "Copy the literal values across: CSS custom-property **names and values**, "
                    "colors, spacing, class names, element/section **ids**, DOM order, and user-visible "
                    "**copy** (headings, labels, button text). "
                    "Do **not** rename a variable/class, re-pick a color, reorder sections, reword copy, "
                    "or \"improve\" the layout — that is reinterpretation, not implementation. "
                    "Adapt only what the target platform forces (framework wiring, routing, "
                    "hardcoded URLs → env vars, `data-testid` hooks the tests need), and say in your "
                    "summary exactly which adaptations you made and why. "
                    "If something in the source looks wrong, implement it as written and note it in the "
                    "summary — do not silently fix it."
                )
            if counts["doc"]:
                handling_notes.append(
                    "- **Document files (pdf/md/txt/...)**: Read for spec/requirements context."
                )
            if counts["other"]:
                handling_notes.append(
                    "- **Other files**: Open with the Read tool first to determine intent."
                )

            handling_block = "\n".join(handling_notes) if handling_notes else (
                "- Read each file with the Read tool and incorporate it into your work."
            )

            data_critical = ""
            if counts["data"] or counts["archive"]:
                data_critical = (
                    "\n\n**🔴 Critical**: If any attachment is a DATA file (CSV/JSON/SQL/Excel) — "
                    "including data files **inside archives** — the user's intent is to "
                    "**populate the database with that data**. Creating only the schema and "
                    "leaving tables empty is a recurring bug. Always import the actual rows."
                )

            # 디자인 원본을 "참고"로 읽고 새로 해석해 버리는 실패가 반복됐다 — alpha p70 LP:
            # 원본 zip 이 붙은 티켓과 실제로 만든 티켓이 갈려 있어 만든 쪽이 원본을 못 봤고,
            # 변수명·색·클래스명·섹션 id·히어로 카피를 전부 새로 지었다. 되돌리는 데 티켓 2건
            # (항목별 복원 → 원안 전면 교체)이 더 들었다.
            design_critical = ""
            if counts["design"] or counts["archive"]:
                design_critical = (
                    "\n\n**🔴 Critical**: If any attachment is a DESIGN source (html/css) — "
                    "including design files **inside archives** — it is the **single source of "
                    "truth**, not a starting point. Reproduce its values verbatim. "
                    "Re-deriving your own variable names, colors, class names, section ids or copy "
                    "from it is a recurring failure that costs multiple follow-up tickets to undo. "
                    "When the attachment and the ticket description disagree, **the attachment wins** "
                    "— the description is a summary of it, written by hand, and is likely incomplete."
                )

            attachments_section = f"""
## 📎 Attachments

{chr(10).join(attachment_lines)}

**How to handle these attachments:**
{handling_block}{data_critical}{design_critical}
"""

        if repo_guided:
            # The repository's own instruction files are the rules (ticket_branch.repo_guided):
            # none of the factory's guides, schema registry, design rules or Next.js build gate,
            # and the factory's base instructions give way to repo_ticket_execution.md. Lessons
            # (this project's own past cases) stay — they come from this repository's tickets.
            guides_section = schema_section = source_schema_section = ""
            design_rules_section = first_ticket_build_gate_section = ""
            project_structure_section = ""
            base_template = self._load_template("repo_ticket_execution")
        else:
            # === 8. Combine provided guides with additional_sections ===
            # 판정은 `combine_guides` 한 곳에 있다 — 왜 합치면 안 되는지는 그 docstring 참조.
            guides_section, skipped_raw = combine_guides(guides, additional_sections)
            if skipped_raw:
                logger.info(
                    "[GUIDE-DEDUP] 요약본에 이미 있어 원문을 싣지 않는다: %s (합계 %d자 절약)",
                    " · ".join(f"{n} {c:,}" for n, c in skipped_raw),
                    sum(c for _n, c in skipped_raw),
                )

            # === 8.5 정본 DB 스키마 주입 (Stage 1, 플래그 프로젝트 한정) ===
            # 현재 dev DB에 실제로 존재하는 테이블/컬럼을 권위 있게 주입해 AI가 같은 개념의
            # 테이블을 새로 만들지 않고 재사용하게 한다. 실패해도 빈 문자열(티켓 진행 보장).
            try:
                from app.services.schema_registry_service import build_schema_section
                schema_section = await build_schema_section(project_id, working_directory)
                if schema_section:
                    logger.info(f"[SchemaRegistry] Injected authoritative schema for project {project_id} ({len(schema_section)} chars)")
            except Exception:  # noqa: BLE001
                schema_section = ""

            # === 8.6 어드민: 관리 대상(SOURCE_DB) 스키마 주입 ===
            # 이 프로젝트가 어드민(db_source_project_id 설정)이면, 관리 대상 프로젝트의 DB
            # 스키마를 주입해 어드민 코드가 추측 없이 정확한 스키마로 작성되게 한다(방어적 쿼리 포함).
            try:
                from app.services.schema_registry_service import build_source_schema_section
                source_schema_section = await build_source_schema_section(project_id)
                if source_schema_section:
                    logger.info(f"[SchemaRegistry] Injected SOURCE schema for admin project {project_id} ({len(source_schema_section)} chars)")
            except Exception:  # noqa: BLE001
                source_schema_section = ""

            # === 8.8 첫 티켓 한정 빌드 게이트 (web) — 실패해도 "" ===
            # 빌드가 한 번도 통과한 적 없는 프로젝트의 첫 티켓에만 `npm run build` 통과를 완료
            # 조건으로 못박는다. `tsc --noEmit`은 webpack을 타지 않아 빌드 전용 실패를 못 보고,
            # 그 결과 CI에서야 깨지며 [Auto-Bug] 연쇄가 생겼다(프로젝트 88 / 티켓 #2647).
            # 둘째 티켓부터는 빈 문자열 → 종전과 동일하게 동작한다.
            try:
                from app.services.first_ticket_build_gate import build_first_ticket_build_gate_section
                first_ticket_build_gate_section = await build_first_ticket_build_gate_section(
                    project_id, ticket_id, ticket_type
                )
            except Exception:  # noqa: BLE001
                first_ticket_build_gate_section = ""

            # === 8.9 디자인 규율 주입 (web) — 실패해도 "" ===
            # /planner의 '디자인 생성'은 디자이너 가이드를 반영하는데, 그 디자인이 코드가 된 뒤
            # 화면을 추가·수정하는 일반 티켓은 그 가이드를 전혀 보지 못했다 — 그래서 둘째 티켓부터
            # 만들어지는 UI가 첫 디자인과 따로 논다(새 색 발명·합성 볼드·좁은 패딩).
            # 규칙 본문은 디자인 생성 엔진과 **같은 md 파일**에서 읽고(단일 소스), 프로젝트 자신의
            # globals.css 토큰과 함께 **원문 그대로** 붙인다(요약을 거치면 수치 상한이 뭉개진다).
            try:
                from app.services.design_rules_service import build_design_rules_section
                design_rules_section = await build_design_rules_section(
                    ticket_type, working_directory
                )
            except Exception:  # noqa: BLE001
                design_rules_section = ""

        # === 8.7 과거 유사 사례 주입 (교훈 저장소) — 실패해도 "" ===
        # 이 프로젝트(그다음 같은 스택)의 교훈 top-K를 주입해 반복 실수를 줄인다.
        # 교훈이 없거나 FACTORY_LESSONS_READ=off 면 무주입. 어떤 실패에도 빈 문자열(티켓 진행 보장).
        # 저장소 지침 모드(repo_guided)에도 싣는다 — 이 저장소 자신의 티켓에서 나온 교훈이다.
        try:
            from app.services import lesson_service
            if sdk_phase.memory_tools_enabled():
                # The model asks `similar_cases` itself, with the error text it
                # actually saw — a better query than the ticket title.
                ticket_knowledge_section = ""
                if lesson_service.read_enabled():
                    # what WOULD have been injected, recorded but not shown — the archive batch's
                    # usage signal must not depend on the execution mode (lessons.md 「3b」)
                    await lesson_service.note_relevance(
                        f"{ticket_title} {ticket_description or ''}", project_id)
            elif lesson_service.read_enabled():
                # this project's lessons (then its stack's) — never another project's tickets
                ticket_knowledge_section = await lesson_service.build_section(
                    f"{ticket_title} {ticket_description or ''}", project_id)
            else:
                ticket_knowledge_section = ""
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[Lessons] past-case injection failed for ticket {ticket_id}: {e}")
            ticket_knowledge_section = ""

        # === 9. Build final prompt ===
        prompt = f"""{connected_structure_section}

{project_structure_section}

{schema_section}

{source_schema_section}

{ticket_knowledge_section}

Task Info:
- Title: {ticket_title}
- Description: {ticket_description}
- Type: {ticket_type} (web: Web Frontend, mobile: Mobile, api: Backend)
- Project ID: {project_id}
{dir_info}

{documents_section}

{attachments_section}

{guides_section}

{chr(10).join(conditional_sections)}

{base_template}

{design_rules_section}

{first_ticket_build_gate_section}
"""
        # ↑ 디자인 규율은 의도적으로 **base_template 뒤**에 온다. 처음엔 guides_section 바로
        #   뒤에 뒀는데, 그러면 base_ticket_execution.md 의 「티켓 설명이 가이드와 충돌하면
        #   GUIDE 를 따르라 … the guide wins」가 **뒤에 남아** 디자인 규율의 우선순위 조항을
        #   덮어버린다. 실측(티켓 #99051·#99052): 첨부 원본과 설명이 지정한 `#FFD400`(채도 100%)·
        #   `border-radius:28px`·`uppercase`·`letter-spacing:0.14em`·`font-weight:800` 을 전부
        #   토큰·상한값으로 바꿔치기했고, 요약에 「the work instructions say the guide wins over
        #   the ticket description on technical specifics」라고 그 근거까지 적었다.
        #   base_ticket_execution.md 는 고치지 않는다 — 그 규칙은 **플랫폼 계약**(env 변수명·
        #   엔드포인트·DB 스키마·라이브러리)을 지키는 것이고 티켓 #2005(결제 전면 파손) 근거가
        #   있다. 대신 디자인 값에 한한 예외를 이 섹션이 **뒤에서** 명시한다.
        # ↑ 빌드 게이트는 의도적으로 **base_template 뒤**에 온다. 이 섹션은
        #   base_ticket_execution.md 의 "Self-Verification(=tsc만)" 과 "Server/Application
        #   Execution Prohibited" 를 이 티켓에 한해 덮어쓰는 성격이라, 덮을 대상보다
        #   앞에 두면 상충하는 지시가 뒤에 남는다.

        # 조립이 끝난 시점 — 여기서만 전체 크기를 알 수 있다(절 하나하나로는 못 본다).
        # ⚠️ 길이가 아니라 **값**을 넘긴다 — 여기서 len() 을 돌리면 그 평가는 계측 함수의
        #   try 밖이라, 절 하나가 None 이 되는 날 CLI 직전에서 티켓이 통째로 죽는다.
        _log_ticket_prompt_size(
            prompt,
            [
                ("project_structure", project_structure_section),
                ("guides", guides_section),
                ("schema", schema_section),
                ("source_schema", source_schema_section),
                ("connected_structure", connected_structure_section),
                ("ticket_knowledge", ticket_knowledge_section),
                ("documents", documents_section),
                ("attachments", attachments_section),
                ("design_rules", design_rules_section),
                ("build_gate", first_ticket_build_gate_section),
                ("base_template", base_template),
                ("ticket_desc", ticket_description),
            ],
            ticket_id=ticket_id,
            project_id=project_id,
        )

        # === 8. Determine strategy for MAB tracking ===
        # Re-run select_strategy with the same inputs as ticket_executor's earlier call.
        # Because epsilon-greedy uses a deterministic content hash, both calls produce
        # identical results, so there is no per-ticket shared state required and no
        # race condition between concurrent tickets.
        _mab_strategy: Optional[str] = None
        if ticket_category:
            _mab_strategy = ClaudeService.select_strategy(
                ticket_category, ticket_title, ticket_description,
                stats=await load_strategy_stats(),
            )

        # === 9. Run Claude CLI ===
        try:
            # Use ticket's recommended model (from auto-register AI analysis)
            # Falls back to settings.claude_model, then to "sonnet" default
            effective_model = model or settings.claude_model or "sonnet"
            # 클론 루트에 큰 CLAUDE.md 가 있으면 CLI 가 그걸 메모리로 자동 로드해 창을
            # 먹는다(실측 120,297토큰 = 60%). 그 경우만 롱컨텍스트 판으로 돌린다.
            # ⚠️ 판정을 `_get_model_args` 에 넣지 말 것 — 거긴 모든 phase 가 지나는
            #    단일 초크포인트다. 여기가 프로젝트와 cwd 를 둘 다 아는 유일한 자리다.
            effective_model = resolve_execution_model(effective_model, working_directory)
            logger.info(f"Ticket execution using model: {effective_model}")
            result = await self._run_execute_phase(
                phase_name="execute_ticket",
                prompt=prompt,
                model=effective_model,
                engine=engine,
                cwd=working_directory,
                session_key=ticket_id or f"execute:{project_id}:{hashlib.md5(ticket_title.encode('utf-8')).hexdigest()[:8]}",
                ticket_id=ticket_id,
                metadata={"project_id": project_id, "ticket_type": ticket_type, "ticket_category": ticket_category},
            )

            stdout_str = result.output_text or ((result.marker_payload or {}).get("summary", "") if result.marker_payload else "")
            stderr_str = result.raw_output_text

            if result.status != "success":
                logger.error(
                    "Claude PTY phase failed (session=%s, phase=%s, reason=%s, exit_code=%s)",
                    result.session_id,
                    result.phase_name,
                    result.failure_reason,
                    result.exit_code,
                )
                persistent_error = _detect_persistent_error(stdout_str, stderr_str)
                if persistent_error:
                    raise persistent_error
                if result.timed_out or result.idle_timed_out:
                    raise asyncio.TimeoutError(result.failure_reason or "Claude PTY phase timeout")
                if _mab_strategy:
                    await record_strategy_result(_mab_strategy, False, ticket_id=ticket_id,
                                                 category=ticket_category)
                return None

            if stdout_str.strip():
                # A CLI error reported as stdout on a SUCCESS status is not a work
                # summary. Accepting it booked a strategy win, saved the error string as
                # ticket.solution, and — because no file changed — failed the ticket as
                # `no_code_change`, i.e. "the AI refused to fix it" when the AI never ran
                # (Ticket #2834). Classify it before anything treats it as an answer.
                cli_error = detect_cli_error_response(stdout_str)
                if cli_error:
                    logger.error(
                        "Claude CLI returned an error string instead of a work summary "
                        "(session=%s, marker=%r, text=%r)",
                        result.session_id, cli_error, stdout_str.strip()[:200],
                    )
                    # Deliberately NOT recorded in the MAB stats: the strategy was never
                    # exercised, so scoring it either way corrupts the win rates.
                    if is_prompt_too_long(stdout_str):
                        raise ClaudePromptTooLongError(stdout_str.strip())
                    return None  # transient → caller's empty-response retry path

                logger.info(
                    "Claude PTY phase completed. Output length: %d chars (session=%s)",
                    len(stdout_str),
                    result.session_id,
                )
                if _mab_strategy:
                    await record_strategy_result(_mab_strategy, True, ticket_id=ticket_id,
                                                 category=ticket_category)
                return stdout_str.strip()

            logger.warning("Claude PTY phase returned empty output (session=%s)", result.session_id)
            if _mab_strategy:
                await record_strategy_result(_mab_strategy, False, ticket_id=ticket_id,
                                             category=ticket_category)
            return None

        except ClaudeCLIPersistentError:
            # Rate limit / auth / prompt-too-long: propagate to ticket_executor so it can
            # park the ticket with the right marker. None of them is a strategy outcome.
            raise
        except FileNotFoundError:
            logger.error("Claude CLI not found")
            return None
        except Exception as e:
            logger.error(f"Error executing Claude CLI: {e}")
            return None

    def _read_claude_config(self) -> dict:
        """Read Claude CLI configuration file"""
        # Try multiple possible config locations
        config_paths = [
            Path.home() / ".claude" / "settings.json",
            Path.home() / ".config" / "claude" / "settings.json"
        ]

        for config_path in config_paths:
            try:
                if config_path.exists():
                    with open(config_path, 'r') as f:
                        return json.load(f)
            except Exception as e:
                logger.debug(f"Could not read config from {config_path}: {e}")

        return {}

    def _get_model_display_name(self, model_key: str) -> str:
        """Convert model key to display name"""
        model_map = {
            "sonnet": "Claude Sonnet 4.5",
            "opus": "Claude Opus 4.5",
            "haiku": "Claude Haiku 3.5"
        }
        # Default model is Opus 4.5
        if model_key in ("unknown", "", None):
            return "Claude Opus 4.5 (Default)"
        return model_map.get(model_key, f"Claude ({model_key})")

    async def check_status(self) -> Dict[str, Any]:
        """Check Claude CLI status and get model information"""
        try:
            result = await self._run_raw_command_via_pty(
                phase_name="claude_health_version",
                command=[self.claude_cmd, "--version"],
                cwd=_prompt_only_cwd(),
                session_key="claude_health_version",
                metadata={"health_check": "version"},
            )
            if result.exit_code != 0:
                return {
                    "connected": False,
                    "error": "Claude CLI not responding"
                }

            version = result.output_text.strip()

            # Read model from configuration file
            config = self._read_claude_config()
            model_key = config.get("model", "unknown")
            model_info = self._get_model_display_name(model_key)

            return {
                "connected": True,
                "version": version,
                "model": model_info
            }

        except FileNotFoundError:
            return {
                "connected": False,
                "error": "Claude CLI not installed"
            }
        except asyncio.TimeoutError:
            return {
                "connected": False,
                "error": "Claude CLI timeout"
            }
        except Exception as e:
            logger.error(f"Error checking Claude CLI status: {e}")
            return {
                "connected": False,
                "error": str(e)
            }

    async def ping(self) -> bool:
        """Send a simple prompt to Claude CLI to verify it can actually respond.

        Unlike check_status() which only checks --version, this sends a real prompt
        to detect rate limit recovery. Returns True if Claude responds successfully.

        Uses print mode (stdin pipe, no PTY) so it bypasses the TUI permission
        dialog that --dangerously-skip-permissions raises on first use per machine.
        """
        return (await self.ping_check()).ok

    async def ping_check(self) -> PingResult:
        """`ping()` that also says WHY it failed — `auth` needs a human, the rest does not."""
        try:
            result = await run_claude_print_phase(
                phase_name="claude_health_ping",
                prompt="Reply with exactly: pong",
                model="sonnet",
                claude_cmd=self.claude_cmd,
                cwd=_prompt_only_cwd(),
                timeout_seconds=30,
                session_key="claude_health_ping",
                metadata={"health_check": "ping"},
            )
            ok = result.status == "success" and len((result.output_text or "").strip()) > 0
            if ok:
                logger.info("[HEALTH] Claude CLI ping succeeded")
                return PingResult(True, "ok")
            logger.warning(
                "[HEALTH] Claude CLI ping failed: status=%s, exit_code=%s, output_len=%d",
                result.status,
                result.exit_code,
                len((result.output_text or "").strip()),
            )
            reason, out = (result.failure_reason or "").strip(), (result.output_text or "").strip()
            return _ping_failure(reason if out in reason else f"{reason} {out}")
        except asyncio.TimeoutError:
            logger.warning("[HEALTH] Claude CLI ping timed out (30s)")
            return PingResult(False, "error", "ping timed out (30s)")
        except Exception as e:
            logger.warning(f"[HEALTH] Claude CLI ping error: {e}")
            return _ping_failure(str(e))

    async def run_prompt_in_directory(
        self,
        working_directory: str,
        prompt: str,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Run a prompt in a specific directory and return the output (uses sonnet by default)"""
        try:
            response, phase_result = await self._run_text_phase_via_pty(
                phase_name="answer_project_question",
                prompt=prompt,
                model="sonnet",
                cwd=working_directory,
                session_key=f"run_prompt:{hashlib.md5((working_directory + prompt[:200]).encode('utf-8')).hexdigest()[:8]}",
                metadata={"working_directory": working_directory},
                empty_fallback="",
                extra_env=extra_env,
            )
            if phase_result.status != "success" and not response:
                error_text = phase_result.failure_reason or "Claude PTY phase failed"
                return {"success": False, "output": "", "error": error_text}

            return {"success": True, "output": response or ""}

        except FileNotFoundError:
            return {"success": False, "output": "", "error": "Claude CLI not found"}
        except asyncio.TimeoutError:
            return {"success": False, "output": "", "error": "Timeout"}
        except Exception as e:
            return {"success": False, "output": "", "error": str(e)}

    async def answer_project_question(
        self,
        question_text: str,
        working_directory: str,
        project_structure: Optional[str] = None,
        image_paths: Optional[list] = None,
        referenced_tickets: Optional[list] = None,
        deployed_db: Optional[Dict[str, str]] = None,
        rag_context: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Answer a user's question about a project codebase.

        Args:
            question_text: The user's question.
            working_directory: Path to the project repository clone.
            project_structure: Cached project_structure.md content (if available).
            image_paths: Optional list of workspace-relative image paths the
                user attached to the question (e.g. [".question_images/foo.png"]).
                Claude's built-in Read tool will load these from disk.
            referenced_tickets: Optional list of ticket-record dicts that were
                referenced in the question text. When present, Claude must ground
                its answer on these records instead of guessing. Each dict may
                contain: id, title, description, status, category, commit_hash,
                commit_url, solution, failure_reason, retry_count, project_id,
                created_time, updated_time.
            deployed_db: Optional connection info for the project's deployed (dev)
                database. When present, the credentials are injected as DB_* env
                vars into the Claude subprocess (never into the prompt text) and
                Claude is told it may run read-only queries against the live DB
                via the `mysql` CLI. Keys: host, port, user, password, database.

        Returns:
            Dict with 'success' and 'output' (answer text) or 'error'.
        """
        logger.info(
            f"[Question] Answering question in {working_directory}: {question_text[:80]}... "
            f"(images={len(image_paths or [])}, tickets={len(referenced_tickets or [])})"
        )

        structure_section = ""
        if project_structure:
            structure_section = f"""## Project Structure (cached)
The following is a cached summary of the project structure. Reference this first before exploring files.

{project_structure}

---
"""

        images_section = ""
        if image_paths:
            listed = "\n".join(f"- `{p}`" for p in image_paths)
            images_section = f"""## Attached Images
The user attached the following image file(s). They are stored inside the working
directory at the paths listed below. Use your Read tool with each path to view
the image contents — your Read tool supports image files directly.

{listed}

Consider the images together with the question text when forming your answer.
If the question references something visual (layout, UI, error screenshot, diagram),
the answer should reference what you observed in the image.

---
"""

        tickets_section = self._build_referenced_tickets_section(referenced_tickets)

        db_section = ""
        extra_env: Optional[Dict[str, str]] = None
        if deployed_db and deployed_db.get("host") and deployed_db.get("database"):
            extra_env = {
                "DB_HOST": str(deployed_db.get("host", "")),
                "DB_PORT": str(deployed_db.get("port", "3306")),
                "DB_USER": str(deployed_db.get("user", "")),
                "DB_PASSWORD": str(deployed_db.get("password", "")),
                "DB_NAME": str(deployed_db.get("database", "")),
            }
            source_line = ""
            if deployed_db.get("source_database"):
                extra_env["SOURCE_DB_NAME"] = str(deployed_db["source_database"])
                # only when there is one — a non-admin project (and Coolify mode) has no value
                source_line = ("- `$SOURCE_DB_NAME` — this is an admin project: the managed (parent) app's "
                               "database, where\n  the admin's actual data lives. Same credentials; pass it "
                               "as the database name.\n")
            db_section = """## Live Deployed Database (dev)
This project is deployed and its live **dev** database is reachable from this
machine. The connection credentials are provided as environment variables
(do NOT print them in your answer):
- `$DB_HOST`, `$DB_PORT`, `$DB_USER`, `$DB_PASSWORD`, `$DB_NAME`
""" + source_line + """
When the question asks about actual runtime data (e.g. "list users", "find the
user with email X", "how many orders exist"), query the live DB instead of
guessing or reading only the source code. Use the `mysql` CLI from Bash, e.g.:

```bash
mysql -h"$DB_HOST" -P"$DB_PORT" -u"$DB_USER" -p"$DB_PASSWORD" "$DB_NAME" \\
  -e "SELECT id, email, name FROM users ORDER BY id;"
```

STRICT RULES:
- **Read-only only.** Run ONLY `SELECT` / `SHOW` / `DESCRIBE` statements. NEVER
  run `INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `CREATE`, or any statement
  that modifies data or schema.
- This is the **dev** database, not production. Say so if the data matters.
- Never reveal the password or full connection string in your answer.
- If a query fails (table missing, connection error), report that plainly
  rather than fabricating data.

---
"""

        rag_section = ""
        if rag_context:
            rag_section = rag_context.rstrip() + "\n\n"

        prompt = f"""{structure_section}{images_section}{tickets_section}{db_section}{rag_section}## Question
{question_text}

## Instructions
You are answering a developer's question about this project codebase.
- If the project structure is provided above, reference it first.
- If images are attached, Read them before answering and incorporate what you see.
- If referenced ticket records are provided above, treat them as the authoritative
  source for what happened on those tickets. Base any claim about a ticket's
  outcome, commit, failure, or "why no changes were made" on those records. Do
  NOT invent infrastructure reasons (e.g. disk space, network) that are not
  supported by the ticket record itself.
- If a live deployed database section is provided above and the question is
  about actual runtime data, query that database (read-only) for the answer.
- If a RAG 지식베이스 section is provided above, treat it as relevant reference
  material: ground your answer on it first and cite the sources you use inline
  as `[n]`. Do NOT fabricate facts that the material does not support.
- If you need more detail, read the relevant source files directly.
- Provide a clear, concise answer in the same language as the question.
- Include specific file paths and code snippets when relevant.
- Do NOT modify the existing source code. This is a read-only analysis of the code.
- HOWEVER, if the user asks for a downloadable file / data export / report
  (e.g. "테이블·컬럼 정리해서 파일로 만들어줘", a list, a schema dump), CREATE the
  deliverable as a NEW file in the working directory — it is automatically captured
  and offered to the user as a browser download (writing such an output file is
  allowed; it does not touch the source code). Requirements:
  * Output a **CSV** (UTF-8) the user can open directly in Excel — do NOT output a
    .sql or .xlsx file, a clean CSV is what's needed.
  * Make it readable for a NON-DEVELOPER: translate technical types to plain words
    (VARCHAR→"텍스트", INT→"숫자", DATETIME→"날짜/시간", TINYINT(1)/BOOLEAN→"예/아니오"),
    and include a description column explaining what each table/column is.
  * Do NOT just paste a server file path in your answer — actually write the file.
"""

        result = await self.run_prompt_in_directory(working_directory, prompt, extra_env=extra_env)
        logger.info(f"[Question] Answer result: success={result.get('success')}, output_len={len(result.get('output', ''))}")
        return result

    @staticmethod
    def _build_referenced_tickets_section(referenced_tickets: Optional[list]) -> str:
        """Render referenced ticket records as a markdown section for the Q&A prompt."""
        if not referenced_tickets:
            return ""

        def _truncate(value: Optional[str], limit: int) -> str:
            if not value:
                return "(none)"
            if len(value) <= limit:
                return value
            return value[:limit] + f"\n… [truncated, {len(value) - limit} more chars]"

        blocks = []
        for t in referenced_tickets:
            blocks.append(
                "### Ticket #{id}\n"
                "- title: {title}\n"
                "- status: {status}\n"
                "- category: {category}\n"
                "- project_id: {project_id}\n"
                "- commit_hash: {commit_hash}\n"
                "- commit_url: {commit_url}\n"
                "- retry_count: {retry_count}\n"
                "- created_time: {created_time}\n"
                "- updated_time: {updated_time}\n"
                "- description:\n```\n{description}\n```\n"
                "- solution (AI work summary / no-change reason):\n```\n{solution}\n```\n"
                "- failure_reason:\n```\n{failure_reason}\n```".format(
                    id=t.get("id"),
                    title=t.get("title") or "(none)",
                    status=t.get("status") or "(none)",
                    category=t.get("category") or "(none)",
                    project_id=t.get("project_id"),
                    commit_hash=t.get("commit_hash") or "(none — no commit was produced)",
                    commit_url=t.get("commit_url") or "(none)",
                    retry_count=t.get("retry_count") if t.get("retry_count") is not None else "(none)",
                    created_time=t.get("created_time") or "(none)",
                    updated_time=t.get("updated_time") or "(none)",
                    description=_truncate(t.get("description"), 2000),
                    solution=_truncate(t.get("solution"), 3000),
                    failure_reason=_truncate(t.get("failure_reason"), 2000),
                )
            )

        return (
            "## Referenced Tickets\n"
            "The user's question references the following ticket(s). These are the "
            "actual DB records — use them as ground truth.\n\n"
            "- If `commit_hash` is `(none …)`, no code changes were produced by this "
            "ticket. The reason, if known, is captured in `solution` (look for a "
            "'코드 변경 없음' header) or in `failure_reason`.\n"
            "- Do NOT speculate about infrastructure causes (disk space, network, "
            "rate limit, etc.) unless they are explicitly mentioned in one of these "
            "fields.\n\n"
            + "\n\n".join(blocks)
            + "\n\n---\n"
        )

    async def generate_ticket_from_prompt(self, free_text: str) -> Dict[str, Any]:
        """Generate ticket info (title/description/type/category) from free text"""
        prompt = f"""Based on the free text input below, generate a work ticket.

Input:
{free_text}

Return only JSON:
{{
  "title": "Concise ticket title",
  "description": "Clear task description",
  "type": "fe" | "be" | "fullstack",
  "category": "spec" | "bug" | "db_operation"
}}

Category criteria:
- "spec": New feature addition, feature improvement, new spec implementation (including all schema/structure changes — CREATE/ALTER/DROP)
- "bug": Bug fix, error resolution, problem solving
- "db_operation": one-off operation on EXISTING dev-DB data (delete/reset/bulk-insert rows). The "description" MUST contain a fenced ```sql block with DML only (DELETE/INSERT/UPDATE/TRUNCATE — never CREATE/ALTER/DROP); it runs directly against the dev DB. Never touch protected tables (users/accounts/elderly_persons/user_certifications/m_*).

**IMPORTANT: The "title" and "description" fields MUST be written in Korean.** (except code, filenames, and technical terms)"""

        result, phase_result = await self._run_json_phase_via_pty(
            phase_name="generate_ticket_from_prompt",
            prompt=prompt,
            model="sonnet",
            cwd=_prompt_only_cwd(),
            session_key=f"generate_ticket:{hashlib.md5(free_text.encode('utf-8')).hexdigest()[:8]}",
            metadata={"free_text_preview": free_text[:120]},
        )

        if not result or "title" not in result:
            logger.warning(
                "Claude did not return valid ticket info, falling back to default text (session=%s, status=%s)",
                phase_result.session_id,
                phase_result.status,
            )
            return {
                "title": free_text[:60] or "AI 생성 티켓",
                "description": free_text,
                "type": "fullstack",
                "category": "spec",
                "provider_fallback": True
            }

        return result

    async def _get_system_capabilities(self) -> dict:
        """Gather the factory's current capabilities for capability checking."""
        # Guides
        config = self._load_guide_config()
        guide_list = []
        for name, info in config.get("guides", {}).items():
            guide_list.append(f"- {name}: {info.get('description', '')}")
        guides_str = "\n".join(guide_list) if guide_list else "- (none)"

        # API Catalogs from DB
        catalog_list = []
        try:
            from app.models import async_session_maker
            from app.models.api_catalog import ApiCatalog
            from sqlalchemy import select
            async with async_session_maker() as db:
                result = await db.execute(
                    select(ApiCatalog).where(ApiCatalog.is_active == True)
                )
                catalogs = result.scalars().all()
                for c in catalogs:
                    catalog_list.append(f"- {c.service_name}: {c.base_url or 'N/A'} (key: {'registered' if c.has_api_key else 'not registered'})")
        except Exception:
            pass
        catalogs_str = "\n".join(catalog_list) if catalog_list else "- (none)"

        return {"guides": guides_str, "catalogs": catalogs_str}

    async def classify_evolution_intent(
        self,
        free_text: str,
        project_info: dict = None
    ) -> dict:
        """Check if the factory has the infrastructure to support this request.

        Instead of asking "is this a system modification?", asks:
        "does the factory have the capability/guide/catalog to support this?"
        If not, the system needs to add infrastructure first.

        Args:
            free_text: User's free text input.
            project_info: Current project context (name, type).

        Returns:
            {"is_evolution": bool, "confidence": float, "reasoning": str}
        """
        # Gather current capabilities
        capabilities = await self._get_system_capabilities()

        project_context = ""
        if project_info:
            project_context = f"\nTarget project: {project_info.get('project_name', 'unknown')} (type: {project_info.get('project_type', 'unknown')})"

        prompt = f"""You are a capability checker for the factory (Renaissance Factory). The factory is an automated system that processes tickets and generates code for projects using AI.

The factory currently has these capabilities:

## Available Guide Templates (AI instructions for code generation)
{capabilities['guides']}

## Registered API Services (with keys/credentials)
{capabilities['catalogs']}

## System Features
- Ticket management, AI-powered code generation, CI/CD pipeline
- Dashboard, Settings, Admin controls, Scheduler
- Email notifications on failure
{project_context}

User request:
{free_text}

QUESTION: Does the factory currently have the guide templates, API catalogs, or infrastructure needed to properly handle this request for the target project?

Respond in this exact JSON format:
{{
  "is_evolution": true/false,
  "evolution_type": "system_only" or "infrastructure_needed" or "none",
  "confidence": 0.0-1.0,
  "reasoning": "brief explanation",
  "missing_capability": "what the factory needs to add (if is_evolution=true, otherwise empty string)"
}}

Rules for is_evolution:
- true: the factory needs modification before this request can be properly handled.
- false: the factory already has everything needed. Directly implement in target project.

Rules for evolution_type (only when is_evolution=true):
- "system_only": The request is DIRECTLY about modifying the factory itself. No project ticket needed afterward.
  Keywords: Renaissance Factory, 르네상스, factory, 팩토리, dev-factory, jang2su, 장이수, 시스템, 대시보드, 설정 페이지, 티켓 관리, 관리자
  Examples: "팩토리 대시보드에 차트 추가해줘", "설정 페이지에 다크모드 넣어줘", "티켓 목록에 우선순위 추가해줘", "factory 알림 기능 개선해줘"
- "infrastructure_needed": the factory is MISSING infrastructure (guide/catalog/template) that must be added BEFORE the project ticket can run. BOTH a system ticket and a project ticket are needed.
  Examples: "소셜 로그인 추가해줘" (no social login guide/catalog), "결제 기능 붙여줘" (no payment guide/catalog), "슬랙 알림 연동해줘" (no Slack catalog)
- "none": is_evolution=false, no system modification needed.

Confidence: 0.9+ for clear cases, 0.5-0.7 for ambiguous."""

        try:
            result, phase_result = await self._run_json_phase_via_pty(
                phase_name="classify_evolution_intent",
                prompt=prompt,
                model="sonnet",
                cwd=_prompt_only_cwd(),
                session_key=f"classify_evolution:{hashlib.md5((free_text + project_context).encode('utf-8')).hexdigest()[:8]}",
                metadata={"project_name": project_info.get("project_name") if project_info else None},
            )
            if not result:
                logger.warning(
                    "Evolution intent classification returned empty/invalid response (session=%s, status=%s)",
                    phase_result.session_id,
                    phase_result.status,
                )
                return {"is_evolution": False, "confidence": 0.0, "reasoning": "Empty response"}

            return {
                "is_evolution": bool(result.get("is_evolution", False)),
                "evolution_type": str(result.get("evolution_type", "none")),
                "confidence": float(result.get("confidence", 0.0)),
                "reasoning": str(result.get("reasoning", "")),
                "missing_capability": str(result.get("missing_capability", ""))
            }
        except (ClaudeRateLimitError, ClaudeAuthError):
            raise  # Let persistent errors propagate
        except Exception as e:
            logger.error(f"Evolution intent classification error: {e}")
            return {"is_evolution": False, "confidence": 0.0, "reasoning": f"Error: {e}"}

    async def plan_csv_import(self, intent: str, schema_summary: str, headers: list,
                              sample_rows: list, project_id: int = 0) -> dict:
        """Map an attached CSV to a target dev-DB table + column mapping (for a chunked
        system-side bulk insert). Returns {"table": str, "column_map": {csv_header: table_col},
        "on_duplicate": "update"|"ignore"|"error"}."""
        import hashlib as _h, json as _j
        prompt = f"""Map an attached CSV to a dev-DB table for a one-off bulk data import.

## Intent
{intent}

## CSV headers
{_j.dumps(headers, ensure_ascii=False)}

## CSV sample rows (first few)
{_j.dumps(sample_rows[:3], ensure_ascii=False)}

## DB schema (table(columns))
{schema_summary or '(schema unavailable)'}

## Output JSON only
{{"table": "<target table from schema>", "column_map": {{"<csv_header>": "<table_column>", ...}}, "on_duplicate": "<update|ignore|error>"}}

## Rules
- Pick the target table from the schema that best matches the intent/CSV.
- Map each CSV header to the matching table column (names may differ — map by meaning). Omit headers that have no matching column.
- Use EXACT table/column names from the schema. Do NOT invent columns (no DDL).
- If no suitable table exists in the schema, return {{"table": "", "column_map": {{}}, "on_duplicate": "update"}}.
- Choose `on_duplicate` based on the intent and table type:
  - "update" (default): master/reference/dimension data (tables prefixed m_, code tables, lookup tables) or when the intent says "전체 시딩", "갱신", "덮어쓰기", "upsert" — re-imports must be idempotent, refresh existing rows.
  - "ignore": append-only seed data where existing rows must not be touched ("없는 것만 추가", "초기 데이터", "기존 유지").
  - "error": strictly new unique records where any duplicate is an error ("신규 등록만", "중복 불가").
- Output the JSON object only."""
        result, _ = await self._run_json_phase_via_pty(
            phase_name="plan_csv_import",
            prompt=prompt, model="sonnet", cwd=_prompt_only_cwd(),
            session_key=f"csv_import:{project_id}:{_h.md5((intent+str(headers)).encode('utf-8')).hexdigest()[:8]}",
            metadata={"project_id": project_id},
        )
        return result if isinstance(result, dict) else {}

    async def generate_db_operation_sql(self, intent: str, schema_summary: str, project_id: int = 0,
                                        csv_preload: bool = False) -> str:
        """Generate DML SQL for a one-off dev-DB data op from a natural-language intent
        + the live schema (run at EXECUTION time so it matches the real schema).
        Returns SQL text, or '' if it can't safely generate.

        `csv_preload=True` narrows the job to PRE-LOAD CLEANUP for a ticket that also
        carries a CSV attachment: the system loads the rows itself, so only the
        preparation the intent asks for (typically "clear the table first") may be
        emitted — never an INSERT, which would duplicate the loader's work. A re-seed
        instruction states that clearing step in prose, not in a ```sql block, so
        without this the clearing step is silently skipped (Ticket #2605).
        """
        import hashlib as _h
        preload_rules = """
## THIS TICKET ALSO HAS A CSV ATTACHMENT (important)
The system loads the CSV rows itself, in chunks, right after your SQL runs.
- Emit ONLY the preparation that must happen BEFORE those rows are loaded — typically
  deleting existing rows when the intent says to replace/re-seed the table.
- NEVER emit INSERT / REPLACE / LOAD DATA: the loader inserts the rows. Emitting them
  would double-load the data.
- The intent usually states the clearing step in prose (e.g. "delete all existing rows
  first", "既存行を全削除"), NOT as SQL. Translate that prose into the DELETE.
- If the intent asks for NO pre-load cleanup (a pure additive load), return {"sql": ""}.
- Honour explicit prohibitions in the intent (e.g. "do not use TRUNCATE/DROP") — prefer
  DELETE when the intent says to keep the table definition.
""" if csv_preload else ""
        prompt = f"""You generate SQL for a ONE-OFF data operation on a project's DEV database.
{preload_rules}
## Natural-language intent
{intent}

## Dev DB schema (table(columns))
{schema_summary or '(schema unavailable)'}

## Output
Return only JSON: {{"sql": "<statements separated by ; , or empty string if not derivable>"}}

## Rules (strict)
- DML ONLY: DELETE / INSERT / UPDATE / TRUNCATE / REPLACE. NEVER CREATE / ALTER / DROP / RENAME.
- Use EXACT table/column names from the schema above. If the target table is not in the schema, return {{"sql": ""}}.
- For FK-less deletes, order child-before-parent.
- BULK/DUMMY/SEED data (many rows, e.g. '30명'/'60명'/'다수'): NEVER enumerate rows one by one — it makes huge output and times out. Generate COMPACT set-based SQL with a MySQL recursive CTE, e.g.: INSERT INTO t (name, status) WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n < 30) SELECT CONCAT('더미', n), ELT(1+(n MOD 4), 'scheduled','in_progress','completed','cancelled') FROM seq; . Vary/mix values via expressions of n (CONCAT, ELT, CASE, n MOD k, DATE_ADD). Keep the WHOLE output to a handful of statements.
- Match column TYPES exactly (types/enums/nullability are shown in the schema above): integers for int columns (never quoted strings), one of the listed enum(...) values for enum columns, valid JSON or NULL for json columns, valid date/datetime literals. Provide every NOT NULL column lacking a DEFAULT; skip 'PK auto' columns and DEFAULT columns you do not need.
- Link child rows to parents inserted earlier in THIS transaction via INSERT ... SELECT (join/limit/MOD by row order); order statements parent-before-child.
- Do NOT include START TRANSACTION / COMMIT — the executor wraps everything in one transaction.
- Output the JSON object only, no prose."""
        result, _ = await self._run_json_phase_via_pty(
            phase_name="generate_db_operation_sql",
            prompt=prompt, model="sonnet", cwd=_prompt_only_cwd(),
            session_key=f"dbop_sql:{project_id}:{'pre' if csv_preload else 'full'}:"
                        f"{_h.md5(intent.encode('utf-8')).hexdigest()[:8]}",
            metadata={"project_id": project_id},
        )
        return (result or {}).get("sql", "") if isinstance(result, dict) else ""

    async def generate_tickets_from_prompt(
        self,
        free_text: str,
        project_id: int = None,
        project_info: Dict[str, Any] = None
    ) -> List[Dict[str, Any]]:
        """Generate a single ticket from free text per request.

        Always generates exactly 1 ticket, consolidating all requirements into one.
        Exception: mobile + connected API project creates 2 tickets (one per project).
        Claude's sub-agent capability handles parallel work within a single ticket.

        Args:
            free_text: User's requirement text
            project_id: Target project ID
            project_info: Project information including type and connected_project
        """
        # Build project context for prompt
        project_context = ""
        if project_info:
            project_type = project_info.get("project_type", "")
            project_name = project_info.get("project_name", "")
            project_structure = project_info.get("project_structure")
            connected_project = project_info.get("connected_project")

            project_context = f"\nProject Info:\n- Project: {project_name} ({project_type})"

            # Add default project_id to prompt (CRITICAL: AI must know which project_id to use)
            if project_id:
                project_context += f"\n- Default Project ID: {project_id}"

            # Add project structure if available
            if project_structure:
                project_context += f"\n\nExisting Project Structure:\n```\n{project_structure}\n```"
                project_context += f"\n\nIMPORTANT: Refer to the project structure above to generate tickets consistent with the existing architecture."
                project_context += f"\n- Follow existing directory structure, file naming conventions, and patterns"
                project_context += f"\n- If similar functionality already exists, reference its location and style"

            if project_type == "mobile" and connected_project:
                connected_name = connected_project.get("name", "")
                connected_id = connected_project.get("id", "")
                connected_structure = connected_project.get("project_structure")

                project_context += f"\n- Connected API Project: {connected_name} (ID: {connected_id})"

                # Add connected project structure if available
                if connected_structure:
                    project_context += f"\n\nConnected API Project Structure:\n```\n{connected_structure}\n```"

                project_context += f"\n\nIMPORTANT: If API server modifications are needed to implement mobile app features, create exactly two tickets:"
                project_context += f"\n1. Mobile ticket (project_id: {project_id}) - Mobile app UI/UX implementation (refer to the mobile project structure above)"
                project_context += f"\n2. API ticket (project_id: {connected_id}) - Backend API endpoint additions/modifications (refer to the API project structure above)"

        prompt = f"""Analyze the free text input below and generate a work ticket.
{project_context}

Input:
{free_text}

IMPORTANT: Always generate exactly ONE ticket that consolidates all requirements from the input.
Do NOT split into multiple tickets even if the input contains multiple features or tasks.
The AI executor uses sub-agents to handle parallel work within a single ticket, so splitting is unnecessary.
Exception 1: If a mobile project has a connected API project and API changes are needed, create exactly 2 tickets (one for mobile, one for API) since they belong to different repositories.
Exception 2: If the request mixes code/schema/UI work WITH a one-off operation on EXISTING database data (delete/reset/bulk-insert rows), split into 2 tickets: a "spec" ticket for the code/schema/UI, and a separate "db_operation" ticket for the data operation (see Category criteria below). Schema changes themselves stay in the "spec" ticket — db_operation is data-only.

Return only JSON:
{{
  "tickets": [
    {{
      "title": "Descriptive ticket title",
      "description": "Implementation plan based on project structure (for db_operation: must contain a ```sql fenced block, see criteria)",
      "category": "spec" | "bug" | "db_operation",
      "project_id": Project ID (use the project_id provided above, omit if not available),
      "recommended_model": "sonnet" | "opus"
    }}
  ]
}}

Title rules:
The goal is that a teammate scanning the ticket list knows WHAT WILL CHANGE. Being short
is not the goal — being unambiguous is. A shorter title that dropped the values telling it
apart from a neighbouring ticket is WORSE, not better.

- A title is a STATEMENT OF WORK, not an observation of a symptom. Write "무엇을 어떻게
  한다", never "무엇이 이상하다". If the action only appears in parentheses at the end,
  the title is written backwards.
    observation (bad): "좌측 메뉴 1뎁스 그룹 사이가 16px — 2뎁스는 0px 인데 유독 성기다 (8px 로)"
    statement (good):  "좌측 메뉴 1뎁스 그룹 간격 16px → 8px 로 좁히기"
- KEEP the concrete values that identify the change: before → after numbers, the screen
  label being changed, and THE FEATURE AREA OR SCREEN THIS WORK BELONGS TO (AEO/GEO,
  문서탭, CRM, 좌측 메뉴 …). These are exactly what tells two neighbouring tickets apart,
  and the area name is what makes the ticket findable later — never drop it to save length.
- At most ONE component or file identifier in a title. If you would list two or more, give
  the group and the count instead ("문서탭 4개 섹션", "모달 CSS 5개 파일") and leave the
  names to the description.
- Use only nouns that appear in the input. Do not introduce a word of your own
  (e.g. calling something a "검토보고서" when the input never called it that).
- DROP what is evidence or justification rather than the change itself — why it matters,
  the expected effect ("~하여 ~를 제거"), how it was found, comparison with other parts,
  and references to earlier tickets. All of that belongs in the description.
    bad:  "... Suspense fallback을 스켈레톤 UI로 교체하여 소프트 네비게이션 시 빈 화면 플래시 제거"
    good: "주요 페이지 Suspense fallback을 스켈레톤 UI로 교체"
- NEVER append a trailing parenthetical that restates the symptom or the reason
  ("(새로고침 전까지 이전 로케일로 남는 문제 수정)", "(한자 자형 오류 유발)"). A parenthetical
  may carry a count or a value ("(variant 8종·size 4종)", "(16px → 8px)") — never an
  explanation, and never a list of component or file names.
- One change per title. If the work really covers several, name the umbrella concept
  instead of listing them with 및 / + / :.
- Written this way a title normally lands within {TICKET_TITLE_TARGET_CHARS} Korean
  characters. If yours is longer, look for a reason clause or a second change and remove
  that — never fix the length by deleting the values or abbreviating words.
- Example (good): "홈 화면 배너 슬라이더 추가 및 자동 전환 구현"
- Example (bad, too vague): "배너 기능 추가"

Description rules:
- The description must be an implementation plan based on the project's existing structure (project_structure.md provided above).
- Reference specific existing files, directories, and patterns from the project structure.
- Outline step-by-step what needs to be created/modified, where, and how it fits into the existing architecture.
- Include: which files to create/modify, which existing patterns to follow, database changes if needed, API endpoints if needed, and UI components if needed.
- If project structure is not available, write a general implementation plan based on the user's requirements.
- **Do NOT invent or prescribe platform/library contract details that canonical guides govern** — e.g. environment variable names (`STRIPE_PRICE_ID` vs `STRIPE_PLANS`), payment/auth integration contracts, exact env keys, framework-specific APIs, or **concrete design values (hex colors, spacing, border-radius, font families, type scale)** — the project already has a design system (its `globals.css` tokens) that the executor is given at build time, so a color or spacing you name here will contradict it. You do not see those guides here, so any such specifics you write are likely stale and will conflict with the guide the executor applies at build time (the executor is instructed to follow the guide over the description). Describe the **goal, scope, and constraints** and reference existing project structure; leave guide-governed "how" (env-var names, library contracts, integration schema) to the executor.

Category criteria:
- "spec": New feature addition, feature improvement, new spec implementation. **All schema/structure changes (CREATE/ALTER/DROP TABLE or columns) are "spec"** — they belong in the app's DB-init/migration code, NOT db_operation.
- "bug": Bug fix, error resolution, problem solving
- "db_operation": a ONE-OFF data operation on the dev database — deleting/resetting rows, inserting/updating rows, **including importing rows from an attached data file (CSV/Excel/JSON)** (e.g. "care_plans 데이터 다 지워줘", "테스트 데이터 초기화", "첨부한 CSV를 products 테이블에 넣어줘"). NOT a feature, NOT a schema change (CREATE/ALTER/DROP → "spec").
  - Write the "description" as a **clear NATURAL-LANGUAGE statement** (which table(s), what operation, which attached file if any, what to preserve). **Do NOT write SQL** — the executor reads any attached data file + the live DB schema and generates the SQL at run time, recording it in the result.
  - Protected tables (`users`/`accounts`/`elderly_persons`/`user_certifications`/`m_*`) must never be deleted — note it in the description if relevant.

project_id rules:
- For a single project, use that project's project_id
- Only for mobile + connected API: create one ticket per project with the correct project_id

recommended_model criteria:
- "opus": Complex initial project setup from documents, multi-feature implementation requiring deep architectural reasoning, ambiguous requirements needing creative interpretation
- "sonnet": Well-defined single features, bug fixes, simple enhancements, tasks with clear requirements and straightforward implementation

**IMPORTANT: The "title" and "description" fields MUST be written in Korean.** (except code, filenames, and technical terms)"""

        result, phase_result = await self._run_json_phase_via_pty(
            phase_name="generate_tickets_from_prompt",
            prompt=prompt,
            model="sonnet",
            cwd=_prompt_only_cwd(),
            session_key=f"generate_tickets:{project_id or 'none'}:{hashlib.md5(free_text.encode('utf-8')).hexdigest()[:8]}",
            metadata={"project_id": project_id, "project_name": project_info.get("project_name") if project_info else None},
        )

        if not result or "tickets" not in result or not result["tickets"]:
            logger.warning(
                "Claude did not return a valid ticket list, falling back to single ticket generation (session=%s, status=%s)",
                phase_result.session_id,
                phase_result.status,
            )
            single = await self.generate_ticket_from_prompt(free_text)
            return warn_on_long_titles([single], project_id)

        return warn_on_long_titles(result["tickets"], project_id)

    async def cancel_ticket_execution(self, ticket_id: int) -> bool:
        """Cancel the execution of a ticket by killing its process and all child processes"""
        import psutil
        import os
        import signal

        # Check for both main process and validation process
        processes_to_kill = []
        main_process = self._active_processes.get(ticket_id)
        validation_process = self._active_processes.get(f"{ticket_id}_validation")

        if main_process and main_process.returncode is None:
            processes_to_kill.append((ticket_id, main_process, "main"))

        if validation_process and validation_process.returncode is None:
            processes_to_kill.append((f"{ticket_id}_validation", validation_process, "validation"))

        sessions_to_cancel = []
        for session_key, session in list(self._active_sessions.items()):
            if _session_key_belongs_to_ticket(session_key, ticket_id):
                sessions_to_cancel.append((session_key, session))

        for session_key, session in sessions_to_cancel:
            logger.info(f"Canceling PTY session {session.session_id} for ticket {ticket_id} (key={session_key})")
            await session.cancel(reason="ticket_canceled")

        if not processes_to_kill and not sessions_to_cancel:
            logger.warning(f"No active processes found for ticket {ticket_id}")
            return False

        any_killed = bool(sessions_to_cancel)

        # Kill all processes (main + validation)
        for process_key, process, process_type in processes_to_kill:
            logger.info(f"Attempting to kill {process_type} process (key: {process_key}, PID: {process.pid})")

            if process and process.returncode is None:
                try:
                    # Try to kill the entire process group first (works with start_new_session=True)
                    try:
                        logger.info(f"Killing process group {process.pid} for {process_type} ({process_key})")
                        os.killpg(process.pid, signal.SIGTERM)

                        # Wait for graceful termination
                        await asyncio.sleep(3)

                        # Force kill if still alive
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                            logger.warning(f"Force killed process group {process.pid} for {process_type} ({process_key})")
                        except (ProcessLookupError, PermissionError):
                            # Process group already terminated
                            pass

                        logger.info(f"Killed process group {process.pid} for {process_type} ({process_key})")

                    except (ProcessLookupError, PermissionError) as e:
                        # Process group doesn't exist or no permission, fall back to psutil
                        logger.warning(f"Failed to kill process group {process.pid}: {e}, trying psutil")

                        try:
                            parent = psutil.Process(process.pid)
                            children = parent.children(recursive=True)

                            # Kill children first (bottom-up)
                            for child in children:
                                try:
                                    logger.info(f"Killing child process {child.pid} for {process_type} ({process_key})")
                                    child.terminate()
                                except psutil.NoSuchProcess:
                                    pass

                            # Kill parent process
                            try:
                                logger.info(f"Killing parent process {process.pid} for {process_type} ({process_key})")
                                parent.terminate()
                            except psutil.NoSuchProcess:
                                pass

                            # Wait for graceful termination
                            gone, alive = psutil.wait_procs(children + [parent], timeout=3)

                            # Force kill any remaining processes
                            for p in alive:
                                try:
                                    logger.warning(f"Force killing process {p.pid} for {process_type} ({process_key})")
                                    p.kill()
                                except psutil.NoSuchProcess:
                                    pass

                            logger.info(f"Killed Claude CLI process tree (parent {process.pid} + {len(children)} children) for {process_type} ({process_key})")

                        except psutil.NoSuchProcess:
                            logger.warning(f"Process {process.pid} already terminated for {process_type} ({process_key})")
                        except Exception as e:
                            logger.error(f"Failed to kill process tree using psutil: {e}, falling back to process.kill()")
                            process.kill()

                    await process.wait()
                    any_killed = True
                except Exception as e:
                    logger.error(f"Failed to kill {process_type} process ({process_key}): {e}")

        return any_killed

    async def generate_bug_solution(
        self,
        ticket_title: str,
        ticket_description: str,
        execution_summary: str,
        files_modified: List[str]
    ) -> str:
        """Generate a solution summary for a completed bug ticket"""

        files_text = "\n".join(f"- {f}" for f in files_modified) if files_modified else "None"

        prompt = f"""You are a software development documentation expert.
Write a solution summary for the completed bug fix task.

Bug Info:
- Title: {ticket_title}
- Description: {ticket_description}

Work Performed:
{execution_summary}

Modified Files:
{files_text}

Summarize clearly and concisely how this bug was resolved.
Write it so it can be referenced when a similar bug occurs in the future.

**IMPORTANT: Your response MUST be written in Korean.** (except code, filenames, and technical terms)

Include the following:
1. Root cause of the bug
2. How it was resolved
3. Key changes made

Write in plain text, not JSON. Summarize concisely in about 3-5 sentences."""

        response, phase_result = await self._run_text_phase_via_pty(
            phase_name="generate_bug_solution",
            prompt=prompt,
            model="sonnet",
            cwd=_prompt_only_cwd(),
            session_key=f"bug_solution:{hashlib.md5((ticket_title + ''.join(files_modified)).encode('utf-8')).hexdigest()[:8]}",
            metadata={"ticket_title": ticket_title[:120], "modified_file_count": len(files_modified)},
            empty_fallback="",
        )

        if not response or len(response.strip()) < 10:
            logger.warning(
                "Bug solution generation returned empty/short response (session=%s, status=%s)",
                phase_result.session_id,
                phase_result.status,
            )
            # Return default summary if generation fails
            return f"Bug fix completed: {execution_summary[:200]}"

        return response.strip()

    @staticmethod
    def _sanitize_structure_output(raw: str) -> str:
        """Drop any analysis/commentary Claude may have leaked before the first
        markdown header. Protects project_structure.md from meta-commentary pollution.

        Known bug pattern (observed on ticket #1578 and others): Claude's
        non-interactive `--print` mode sometimes responds with a prose
        explanation of its reasoning BEFORE the actual document body, e.g.:

            "The only change in page.tsx is the button text from X to Y.
             The structure document needs that one reference updated.

             # Project Structure
             ..."

        Saving this verbatim writes the commentary into project_structure.md,
        which then pollutes every subsequent ticket that reads the file as
        context. This sanitizer looks for the first markdown header and drops
        everything before it.

        ⚠️ The header match is level-agnostic (`#`..`######`) on purpose. It used
        to be `^\\s*#\\s+\\S`, i.e. H1-only — and real documents frequently have no
        H1 at all (measured: of 22 document-destruction events, **0** produced an
        H1, and live `project_structure.md` files have shipped as H2-only for
        weeks at a time). So the sanitizer was a no-op on exactly the outputs it
        was written to catch.

        If Claude omits every header, the raw output is returned unchanged — the
        caller's header check then rejects it rather than committing prose as the
        document. (That check used to be `_validate_structure_output`, a
        baseline-relative guard; it went away with the regeneration path it
        protected — see `bootstrap_project_structure`.)
        """
        import re
        text = (raw or "").strip()
        if not text:
            return text
        header_match = re.search(r"^\s*#{1,6}\s+\S", text, re.MULTILINE)
        if not header_match or header_match.start() == 0:
            return text
        dropped = text[: header_match.start()].strip()
        if dropped:
            logger.warning(
                "[StructureSanitize] Dropped %d chars of pre-header content: %r",
                len(dropped),
                dropped[:120],
            )
        return text[header_match.start():].strip()

    async def compact_project_structure(
        self,
        current_structure: str,
        target_tokens: int = STRUCTURE_COMPACT_TARGET_TOKENS,
        project_id: Optional[int] = None,
    ) -> Optional[str]:
        """Rewrite an oversized project_structure.md down to `target_tokens`.

        This is the recovery path for a project the preflight has frozen
        (`STRUCTURE_REGEN_TOKEN_BUDGET`). It is a **human-triggered maintenance
        operation**, not a scheduled job: it is the one place that deliberately
        makes the document much smaller, so it must be reviewed before it lands.
        Orchestration (clone / diff / commit) lives in
        `scripts/compact_project_structure.py`; this method only produces the
        candidate text.

        The returned document always opens with `STRUCTURE_BANNER` — **the code
        prepends it**, the model is not asked to reproduce it. See that constant for
        why. Whether the banner actually slows growth is unproven; the check is to
        compact, then re-measure the growth rate (~+3,800 tokens/day on an active
        branch today).

        Returns the compacted document, or None if the model produced something
        unusable. Never raises.
        """
        if not current_structure or not current_structure.strip():
            return None
        prompt = f"""**Task: Compact a project structure document**

The document below has grown past the size at which it can be regenerated at all,
so it is now frozen. Rewrite it so it fits in roughly **{target_tokens:,} tokens**
while remaining useful as a map of the codebase.

**What to KEEP**
- The directory / module map: which files and directories exist and what each is for.
- Routes, API endpoints, exported functions, database tables, test locations.
- Rules that are still true about how the code is organised.

**🔴 NEVER DROP A FILE PATH.** Every `src/...` path that appears in the document below
must still appear in your output. Shorten its *description* as much as you like — one
short clause is fine — but the entry itself is the point of this document. A path that
disappears from the map is a file the next task will not know exists, and will recreate
in parallel. Measured: compaction runs repeatedly dropped `src/lib/auth/account.ts`,
`src/lib/auth/otp`, `src/lib/auth/rate-limit.ts` as a group while reporting a healthy
overall size — exactly the shared helpers that get duplicated when they are invisible.
This applies with special force to `src/lib/**` (shared libraries) and to
`route.ts` / `page.tsx` / `layout.tsx` (entry points): list them **individually**, never
merged into a summary line like "plus various auth helpers".

**What to REMOVE**
- Per-ticket change history. This document accumulated one-off notes like
  "**(Ticket #2870)** the signup route's per-IP gate ..." — that is a changelog,
  not structure, and it is the reason the document outgrew its budget.
- `(Ticket #NNNN)` / `(Tickets #A, #B)` suffixes on headings and list items.
  **Keep the heading text itself** — the title is structure, the ticket number is not.
- Narrative about *why* a past change was made, or what a previous fix did.
- Duplicated *descriptions* of the same file in several places — keep one entry per
  file, not zero. (Deduplicating descriptions must never reduce the set of paths.)

**Current document ({len(current_structure):,} chars):**
```markdown
{current_structure}
```

**🚨 CRITICAL OUTPUT RULE**

Your ENTIRE response is written verbatim to `project_structure.md`.
- Start directly with the first markdown header. NO prose before it.
- End after the last line of the document. NO prose after it.
- No commentary, no "Here is the compacted document", no code fences around the whole file.
"""
        try:
            result = await self._run_phase_via_pty(
                phase_name="compact_project_structure",
                prompt=prompt,
                model="sonnet",
                cwd=_prompt_only_cwd(),
                session_key=f"compact_structure:{project_id if project_id is not None else 'adhoc'}",
                metadata={"project_id": project_id, "target_tokens": target_tokens},
            )
            if result.status != "success":
                logger.error("Structure compaction failed: %s (session=%s)",
                             result.failure_reason, result.session_id)
                return None
            text = _accepted_output_text(result, "compact_project_structure").strip()
            if not text:
                logger.error("Structure compaction returned an empty response")
                return None
            text = self._sanitize_structure_output(text)
            if not _MD_HEADER_RE.search(text):
                logger.error("Structure compaction produced no markdown header: %r", text[:120])
                return None
            if len(text) < STRUCTURE_MIN_CHARS:
                logger.error("Structure compaction produced %d chars, below the %d floor",
                             len(text), STRUCTURE_MIN_CHARS)
                return None
            if len(text) >= len(current_structure):
                logger.error("Structure compaction did not shrink the document (%d -> %d chars)",
                             len(current_structure), len(text))
                return None
            # ⚠️ Do NOT add `_validate_structure_output` here. It was tried and
            # reverted: that guard's section-collapse rule treats a drop in `## `
            # headings as destruction, but collapsing sections is *what compaction
            # legitimately does* (measured on this suite's own fixture: 900 -> 1).
            # The rules that apply to a candidate with no prior document — a
            # markdown header must exist, and the absolute character floor — are
            # already enforced directly above.
            return _with_structure_banner(text)
        except Exception as exc:  # noqa: BLE001
            logger.error("Structure compaction raised: %s", exc)
            return None

    async def bootstrap_project_structure(
        self,
        working_dir: str,
        commit_hash: str,
        current_structure: Optional[str] = None,
        project_id: Optional[int] = None,
        ticket_id: Optional[int] = None,
    ) -> Optional[str]:
        """Generate `project_structure.md` **once**, for a project that has none.

        This used to regenerate the WHOLE document from model output after every
        commit, in the ticket's critical path, while holding the repo lock
        (`TicketExecutor._busy_repo_keys` keys off `PROCESSING`, and this ran 109
        lines ahead of the COMPLETED transition). Cost was O(document), so it hit
        the 600s watchdog as documents grew — measured over 980 runs, 91–99% timed
        out above 20k estimated tokens, burning 113,001 seconds in 9 days of logs.

        It was **removed rather than optimized** because a natural experiment showed
        the regeneration was redundant. On project 80 this phase stopped producing
        commits entirely after 2026-07-28 08:12 UTC — **it was timing out**, not
        being skipped: the preflight size check (#188) did not merge until 08-04, a
        week later. So through the whole window it kept burning its 600s watchdog per
        ticket and returning nothing. Yet `project_structure.md` kept being updated
        *accurately* by the **ticket** AI as a side effect of normal work:

            2026-07-28 08:12    82,573 bytes   <- last phase-authored commit
            2026-07-31 15:27   111,441 bytes   <- +35%, entirely from ticket commits

        Across four repositories ticket commits account for roughly half of all
        changes to this document (p80 19/29, p70 14/29, p90 18/30, p91 14/30). The
        phase was also the larger source of *bloat* — same project, adjacent weeks,
        comparable ticket rate: +1,087 bytes/ticket with the phase alive versus
        +481 bytes/ticket without it.

        What remains is the bootstrap. A project with no document at all has nothing
        for the ticket AI to maintain, and the document is still injected into every
        ticket prompt — so this runs only when the document is absent, i.e. roughly
        once per project, off the steady-state path.

        ⚠️ The phase name stays `update_project_structure` on purpose: it keys the
        watchdog config and the historical `ai_outputs/pty_sessions` corpus that the
        numbers above were measured from. Renaming it would orphan that record.

        Args:
            working_dir: Working directory path
            commit_hash: Commit hash to analyze changes
            current_structure: Existing document. **If non-empty this returns it
                unchanged without calling the CLI** — that is the entire point.
            project_id: Owning project (logging only).
            ticket_id: Owning ticket. Attributes this phase's PTY session to the
                ticket — without it every run of this phase lands in
                `ai_outputs/pty_sessions/ticket_none/` (measured: 980 of 980),
                which made per-project analysis impossible.

        Returns:
            The generated document, `current_structure` unchanged when one already
            exists, or None on failure.
        """
        # Steady state: a document exists and the ticket AI keeps it current.
        # No CLI call, no lock time. See the docstring for the measurement.
        if current_structure and current_structure.strip():
            return current_structure

        try:
            # Get changed files from commit
            import subprocess
            result = subprocess.run(
                ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", commit_hash],
                cwd=working_dir,
                capture_output=True,
                timeout=30
            )

            if result.returncode != 0:
                logger.error(f"Failed to get changed files from commit {commit_hash}: {result.stderr.decode('utf-8', errors='replace')}")
                return None

            changed_files = [f.strip() for f in result.stdout.decode('utf-8', errors='replace').strip().split('\n') if f.strip()]

            if not changed_files:
                logger.info("No files changed in commit, structure update not needed")
                return current_structure

            logger.info(f"Analyzing {len(changed_files)} changed files for structure update")

            # Build prompt for structure update
            changed_files_list = '\n'.join([f"- {f}" for f in changed_files])

            prompt = f"""**Task: Generate Project Structure Document**

Analyze the file structure of the current working directory and generate project_structure.md content.

**Files changed in the latest commit:**
{changed_files_list}

**Requirements:**
1. Read and analyze the actual file system (use Read tool)
2. Include only major directories and files (do NOT list all files)
3. Include tech stack, directory structure, major components/modules descriptions
4. Write in markdown format

**Output format example:**
```markdown
# Project Structure

## Tech Stack
- React 19 + TypeScript
- Vite

## Directory Structure
```
src/
├── components/     # UI components
│   ├── Header.tsx
│   └── ...
├── pages/          # Pages
│   └── ...
├── services/       # API services
└── types/          # Type definitions
```

## Main Components
- **Header**: Header component
- ...

## Routing
- `/` - Main page
- ...
```

**🚨 CRITICAL OUTPUT RULE — READ THIS TWICE 🚨**

Your ENTIRE response will be written verbatim to `project_structure.md`.
Anything that is not valid markdown document content will be saved as if
it belongs in the file and will corrupt the structure document for every
future ticket on this project.

Therefore:
- Your response MUST start directly with `# Project Structure` (the first markdown header). NO prose before it.
- Your response MUST end after the last line of the document. NO prose after it.
- Do NOT include analysis, reasoning, confirmations, or commentary at any position.
- Output ONLY the raw markdown document, nothing else.
"""

            result = await self._run_phase_via_pty(
                phase_name="update_project_structure",
                prompt=prompt,
                # 오늘은 p76 에서 발화하지 않는다(`project_structure.md` 가 이미
                # 있으면 이 phase 는 돌지 않는다). 그 파일이 사라지는 날 조용히
                # 벽에 부딪히지 않도록 같이 승격해 둔다.
                model=resolve_execution_model("sonnet", working_dir),
                cwd=working_dir,
                session_key=f"project_structure:{commit_hash[:12]}",
                ticket_id=ticket_id,
                metadata={"commit_hash": commit_hash, "project_id": project_id},
            )

            if result.status != "success":
                logger.error(
                    "Structure update PTY phase failed: %s (session=%s)",
                    result.failure_reason,
                    result.session_id,
                )
                return None

            updated_structure = _accepted_output_text(result, "update_project_structure").strip()

            if not updated_structure:
                logger.warning("Structure update returned empty response")
                return current_structure

            # Strip any leading commentary Claude may have leaked before the
            # first markdown header — see _sanitize_structure_output docstring
            # for the known pollution pattern.
            updated_structure = self._sanitize_structure_output(updated_structure)

            if not updated_structure:
                logger.warning("Structure update was empty after sanitization")
                return current_structure

            # Write guard, sized to what this path can actually break: a prose
            # report becoming this project's FIRST document. See the "Structure
            # write guard" block near _MD_DOC_HEADER_RE for why the rule is
            # H1/H2-only and why there is no size floor. Rejected 6/6 against the
            # recorded destruction corpus.
            if not _MD_DOC_HEADER_RE.search(updated_structure):
                logger.error(
                    "[StructureWriteGuard] REJECTED generated project_structure.md "
                    "(project %s, session %s) — no top-level markdown header "
                    "(looks like a prose report or a truncated fragment, not a "
                    "document): %r",
                    project_id if project_id is not None else "?",
                    result.session_id, updated_structure.strip()[:120],
                )
                # The 22 destruction events all "were in the log" and nobody saw
                # them for months. Put it where a human actually looks.
                if ticket_id is not None:
                    try:
                        from app.services.execution_logger import execution_logger
                        await execution_logger.log_ticket_warning(
                            ticket_id,
                            "Project structure generation rejected — the response is "
                            "prose, not a document (no markdown header). No document "
                            "was created.", {},
                        )
                    except Exception:  # noqa: BLE001 — logging must not break the ticket
                        logger.debug("[StructureWriteGuard] ticket-level log failed", exc_info=True)
                return current_structure

            updated_structure = _with_structure_banner(updated_structure)
            logger.info(f"Project structure document created ({len(updated_structure)} chars)")
            return updated_structure

        except Exception as e:
            logger.error(f"Error generating project structure: {e}")
            return None

    async def update_documents_from_changes(
        self,
        working_dir: str,
        commit_hash: str,
        current_documents: Optional[Dict[str, str]] = None
    ) -> Optional[Dict[str, str]]:
        """
        Update project documents based on commit changes.

        Args:
            working_dir: Working directory path
            commit_hash: Commit hash to analyze changes
            current_documents: Current documents content dict {filename: content}

        Returns:
            Updated documents dict {filename: content} or None if no update needed
        """
        try:
            # Get changed files from commit
            import subprocess
            result = subprocess.run(
                ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", commit_hash],
                cwd=working_dir,
                capture_output=True,
                timeout=30
            )

            if result.returncode != 0:
                logger.error(f"Failed to get changed files from commit {commit_hash}: {result.stderr.decode('utf-8', errors='replace')}")
                return None

            changed_files = [f.strip() for f in result.stdout.decode('utf-8', errors='replace').strip().split('\n') if f.strip()]

            if not changed_files:
                logger.info("No files changed in commit, documents update not needed")
                return None

            # Check if changes might affect documentation (API, models, database, etc.)
            relevant_patterns = [
                'api/', 'models/', 'schemas/', 'migrations/', 'database/',
                'controller', 'service', 'repository', 'entity', 'dto',
                '.sql', 'schema', 'migration'
            ]

            has_relevant_changes = any(
                any(pattern in f.lower() for pattern in relevant_patterns)
                for f in changed_files
            )

            if not has_relevant_changes:
                logger.info("No documentation-relevant changes detected")
                return None

            logger.info(f"Analyzing {len(changed_files)} changed files for documents update")

            # Get git diff for changed files
            diff_result = subprocess.run(
                ["git", "show", commit_hash, "--format=%B"],
                cwd=working_dir,
                capture_output=True,
                timeout=60
            )

            commit_diff = diff_result.stdout.decode('utf-8', errors='replace') if diff_result.returncode == 0 else ""

            # Build current documents content
            current_docs_text = ""
            if current_documents:
                for filename, content in current_documents.items():
                    current_docs_text += f"\n## File: {filename}\n\n{content}\n\n---\n"

            changed_files_list = '\n'.join([f"- {f}" for f in changed_files])

            prompt = f"""Project development documents (API specs, ERD, spec documents) need to be updated.

**Current documents directory content:**
{current_docs_text if current_docs_text else "(No documents yet)"}

**Files changed in the latest commit:**
{changed_files_list}

**Commit changes summary (TRUNCATED — this is only the first {_DOC_DIFF_CHARS:,} characters of the diff):**
{commit_diff[:_DOC_DIFF_CHARS]}
{"...(diff truncated — read the files directly for anything not shown above)" if len(commit_diff) > _DOC_DIFF_CHARS else ""}

**CRITICAL — read the code, do not infer.**
The diff above is truncated and is NOT the whole change. You are running inside the repository,
so use Read/Grep on the actual source files before writing any concrete value.

Every concrete value you write MUST be copied from the code you just read — never guessed from
convention. This applies to: HTTP status codes, response/request field names, error message
wording, default values, environment variable names, endpoint paths, enum values, table/column names.

If you cannot verify a value by reading the code, **omit it** — an incomplete document is fine,
a confidently wrong one is not. These documents are injected into later tickets as context, so a
guessed value becomes a false contract that later work is built on (or "fixed" toward).

**Task:**
1. Analyze the changed files to determine if document updates are needed
2. API endpoint changes: Update API specification
3. Database model changes: Update ERD/schema documentation
4. Feature additions/changes: Update spec documentation
5. If no update is needed, respond with "NO_UPDATE_NEEDED"

**Response format (JSON):**
If update is needed:
```json
{{
  "update_needed": true,
  "documents": {{
    "api_spec.md": "Updated API specification content",
    "database_schema.md": "Updated ERD/schema content",
    "feature_spec.md": "Updated feature spec content"
  }}
}}
```

If no update is needed:
```json
{{
  "update_needed": false
}}
```

**Important**: Include only documents directly related to the changes, and respond in JSON format only.
"""

            result = await self._run_phase_via_pty(
                phase_name="update_documents_from_changes",
                prompt=prompt,
                # 이 phase 도 클론을 cwd 로 받으므로 p76 에서는 자기 프롬프트 전에
                # 이미 창의 78%(36,407 + 120,297)를 쓴다. post-commit 이고 실패가
                # 삼켜져 티켓은 COMPLETED 되므로 **조용히 열화**한다 — 그건
                # `bootstrap_project_structure` 의 `None` 반환이 "No changes to
                # project structure" 로 찍히던 것과 같은 모양이다. sonnet→sonnet-1m
                # 은 같은 급 안에서의 승격이라 비용 급도 바뀌지 않는다.
                model=resolve_execution_model("sonnet", working_dir),
                cwd=working_dir,
                session_key=f"documents_update:{commit_hash[:12]}",
                metadata={"commit_hash": commit_hash},
            )

            if result.status != "success":
                logger.error(
                    "Documents update PTY phase failed: %s (session=%s)",
                    result.failure_reason,
                    result.session_id,
                )
                return None

            response_text = _accepted_output_text(result, "update_documents_from_changes").strip()

            if not response_text:
                logger.warning("Documents update returned empty response")
                return None

            # Parse JSON response
            response_json = self._parse_json_response(response_text)

            if not response_json or not response_json.get("update_needed"):
                logger.info("No documents update needed")
                return None

            updated_documents = response_json.get("documents", {})

            if not updated_documents:
                logger.warning("Documents update response has no documents")
                return None

            logger.info(f"Documents updated: {list(updated_documents.keys())}")
            return updated_documents

        except Exception as e:
            logger.error(f"Error updating documents: {e}")
            return None

    async def verify_ticket_requirements(
        self,
        working_directory: str,
        ticket_id: int,
        ticket_title: str,
        ticket_description: str
    ) -> Optional[str]:
        """
        Verify that code changes meet the ticket requirements.
        Spawns a new Claude process to compare changes against requirements.

        Returns:
            Verification summary, or None if verification failed
        """
        from .execution_logger import execution_logger

        await execution_logger.log_ticket_info(
            ticket_id,
            "Starting requirements verification step",
            {}
        )

        prompt = f"""# Requirements Verification

## Ticket Requirements
- Title: {ticket_title}
- Description: {ticket_description}

## Instructions

1. **Review all code changes**: Use `git diff HEAD~1` to see what was changed in the last commit.
2. **Compare against requirements**: Check if every requirement from the ticket title and description has been implemented.
3. **Identify missing implementations**: List any requirements that are NOT yet implemented or are incomplete.
4. **Fix issues**: If any requirements are missing or incomplete, implement them now.
5. **Output verification result**:

**IMPORTANT: Your response MUST be written in Korean.** (except code, filenames, and technical terms)

```
[요구사항 검증 결과]

구현된 사항:
- [구현된 기능 1]
- [구현된 기능 2]

미구현/미흡한 사항:
- [미구현 사항] (해당 없으면 "없음")

수정 내역:
- [수정한 파일: 수정 내용] (수정 없으면 "없음")

결론: [모든 요구사항 충족 / N개 미흡 사항 수정 완료]
```

**Important**:
- Be thorough - check EVERY requirement mentioned in the ticket
- If fixes are needed, make the changes BEFORE outputting the summary
- Output in plain text format, not JSON
"""

        try:
            verification_key = f"{ticket_id}_verification"
            result = await self._run_phase_via_pty(
                phase_name="requirements_verification",
                prompt=prompt,
                model="opus",
                cwd=working_directory,
                session_key=verification_key,
                ticket_id=ticket_id,
                metadata={"ticket_id": ticket_id, "step": "requirements_verification"},
            )
            if result.status != "success":
                if result.timed_out or result.idle_timed_out:
                    await execution_logger.log_ticket_error(ticket_id, "Requirements verification timeout", {})
                    return None
                await execution_logger.log_ticket_error(
                    ticket_id,
                    "Requirements verification failed",
                    {
                        "failure_reason": result.failure_reason,
                        "session_id": result.session_id,
                        "exit_code": result.exit_code,
                    }
                )
                return None

            verification_output = _accepted_output_text(result, "requirements_verification").strip()
            if verification_output:
                await execution_logger.log_ticket_info(
                    ticket_id,
                    f"Requirements verification completed ({len(verification_output)} chars)",
                    {}
                )
                return verification_output

            await execution_logger.log_ticket_warning(
                ticket_id,
                "Requirements verification returned empty result",
                {}
            )
            return None

        except Exception as e:
            logger.error(f"Error in requirements verification for ticket {ticket_id}: {e}")
            return None

    async def execute_ticket_with_constraints(
        self,
        working_directory: str,
        ticket,
        rejection_constraints: List[List[str]],
        attempt: int,
        execution_context: dict = None,
    ) -> Optional[str]:
        """Re-execute ticket with rejection constraints from previous review.

        Reuses execution context (guides, docs) to avoid re-summarization.
        Prepends constraint section to prompt so Claude knows what to fix.
        """
        # Build constraint section
        all_constraints = []
        for round_idx, constraints in enumerate(rejection_constraints, 1):
            all_constraints.append(f"### Round {round_idx} rejection:")
            all_constraints.extend(constraints)

        constraint_prompt = f"""## ⚠️ CRITICAL: Previous Implementation Was REJECTED (Attempt {attempt}/{3})

Your previous implementation was reviewed by 3 expert reviewers and REJECTED.
You MUST fix ALL issues below. Do NOT repeat the same mistakes.

{chr(10).join(all_constraints)}

### Rules for this retry:
- Fix every issue listed above before implementing anything else
- If the issue is about mock/patch paths: patch where the import is USED, not where it's DEFINED
- If the issue is about logic: re-read the existing code carefully before changing
- Run your changes mentally to verify correctness
- Write or fix tests that cover the rejected issues
"""

        # Build the actual implementation prompt using constraint + existing context
        ticket_title = ticket.title or ""
        ticket_description = ticket.description or ""

        impl_prompt = f"""{constraint_prompt}

## Task
- Ticket: #{ticket.id} - {ticket_title}
- Description: {ticket_description}

Fix the issues above and re-implement correctly.
"""

        try:
            model = ticket.recommended_model or "sonnet"
            # ⚠️ execute_ticket 과 같은 클론(cwd)에서 돌므로 같은 벽에 부딪힌다.
            # 이 경로는 `review_before_push_service.review_and_retry` 만 부르고
            # 그 호출은 `_is_evolution` 으로 게이팅되므로 **들어오는 프로젝트가
            # 팩토리 자신뿐**이다 = CLAUDE.md 를 클론에 갖는 유일한 저장소.
            # 빠뜨리면 커미티 REJECT 후 재구현이 맨 모델로 돌아 죽고, 증상이
            # `Prompt is too long` 으로 똑같아 원인이 구분되지 않는다.
            model = resolve_execution_model(model, working_directory)
            process_key = f"{ticket.id}_retry_{attempt}"
            result = await self._run_execute_phase(
                phase_name="execute_ticket_with_constraints",
                prompt=impl_prompt,
                model=model,
                cwd=working_directory,
                session_key=process_key,
                ticket_id=ticket.id,
                # project_id: the SDK executor's memory tools serve this project's lessons
                metadata={"attempt": attempt, "ticket_id": ticket.id, "project_id": ticket.project_id},
            )

            if result.status != "success":
                if result.timed_out or result.idle_timed_out:
                    logger.error(
                        "[RetryExec] Attempt %d timed out (session=%s, reason=%s)",
                        attempt,
                        result.session_id,
                        result.failure_reason,
                    )
                    return None

                persistent_error = _detect_persistent_error(result.output_text, result.raw_output_text)
                if persistent_error:
                    raise persistent_error

                logger.error(
                    "[RetryExec] Attempt %d failed (session=%s, exit=%s, reason=%s)",
                    attempt,
                    result.session_id,
                    result.exit_code,
                    result.failure_reason,
                )
                return None

            response_text = _accepted_output_text(result, "execute_ticket_with_constraints").strip()
            logger.info(
                "[RetryExec] Attempt %d completed, output: %d chars (session=%s)",
                attempt,
                len(response_text),
                result.session_id,
            )
            return response_text or None

        except Exception as e:
            logger.error(f"[RetryExec] Attempt {attempt} error: {e}")
            return None

    async def validate_and_fix_code_against_guides(
        self,
        working_directory: str,
        guide_names: List[str],
        ticket_id: int,
        ticket_title: str,
        ticket_description: str,
        project_type: str,
        ticket_category: str,
        summarized_guides: Optional[str] = None
    ) -> Optional[str]:
        """
        Validate code changes against guides and fix any violations.

        This method creates a new Claude process to:
        1. Compare code changes with applicable guides
        2. Fix any code that doesn't follow guide rules
        3. Return a summary of fixes

        Args:
            working_directory: Project working directory
            guide_names: List of guide template names used in ticket execution
            ticket_id: Ticket ID (for process tracking)
            ticket_title: Ticket title
            ticket_description: Ticket description
            project_type: Project type (web/mobile/api)
            ticket_category: Ticket category (spec/bug)
            summarized_guides: Pre-summarized guides from execution step (reused to reduce prompt size)

        Returns:
            Summary of validation and fixes, or None if validation failed
        """
        from .execution_logger import execution_logger

        await execution_logger.log_ticket_info(
            ticket_id,
            "Starting code guide compliance validation",
            {"guide_count": len(guide_names), "guides": guide_names}
        )

        # Use summarized guides if available, otherwise fall back to full guides
        if summarized_guides:
            guides_content = summarized_guides
            await execution_logger.log_ticket_info(
                ticket_id,
                f"Reusing summarized guides from execution step ({len(summarized_guides)} chars)",
                {}
            )
        else:
            # Fallback: collect full guides
            # ⚠️ 실행 단계와 **같은 좁힘**을 적용한다 — 여기만 전량을 실으면 폴백이
            #   도리어 프롬프트를 키운다(이 경로는 항상 opus 다).
            full_guides, _ = self.collect_applicable_guides(
                project_type=project_type,
                ticket_category=ticket_category,
                ticket_text=f"{ticket_title}" + chr(10) + f"{ticket_description}",
            )

            if not full_guides:
                await execution_logger.log_ticket_warning(
                    ticket_id,
                    "No applicable guides found, skipping validation",
                    {}
                )
                return None

            guides_content = full_guides
            await execution_logger.log_ticket_info(
                ticket_id,
                f"Using full guides as fallback ({len(full_guides)} chars)",
                {}
            )

        # 디자인 규율도 검증 대상에 넣는다. 이 단계가 가이드 준수의 **집행부**(항상 opus)라,
        # 여기에 없으면 실행 단계에만 규칙이 있고 검증은 그 규칙을 모른 채 돈다.
        # 실행 단계와 같은 md 파일에서 읽으므로 두 단계가 갈라질 수 없다. 실패해도 "".
        design_rules_section = ""
        try:
            from app.services.design_rules_service import build_design_rules_section
            design_rules_section = await build_design_rules_section(
                project_type, working_directory
            )
        except Exception:  # noqa: BLE001
            design_rules_section = ""
        if design_rules_section:
            guides_content = f"{guides_content}\n\n{design_rules_section}"

        # Build prompt for validation and fixing
        prompt = f"""# Code Guide Compliance Validation and Fixing

## Task Context

Recently completed ticket:
- Title: {ticket_title}
- Description: {ticket_description}
- Project Type: {project_type}
- Category: {ticket_category}

## Applied Guides

Guide list referenced by the previous Claude process:
{', '.join(guide_names)}

Guide content:
{guides_content}

## Instructions

1. **Check changed code**:
   - Use `git diff HEAD~1` to review the changes in the last commit
   - Review all changed files

2. **Verify guide violations**:
   - Compare the guide rules above with the code changes
   - Identify code that does not follow the guides
   - Examples: missing timestamp logging, non-responsive design, missing tests, etc.

3. **Fix violating code**:
   - If guide violations are found, fix them immediately
   - Apply fixes directly to the files

4. **Output result summary** (output to stdout, not JSON):

**IMPORTANT: Your response MUST be written in Korean.** (except code, filenames, and technical terms)

   ```
   [가이드 준수 검증 결과]

   검증한 가이드: [가이드 목록]

   위반 사항:
   - [파일명:라인]: [위반 내용]
   - ...

   수정 내역:
   - [파일명]: [수정 내용]
   - ...

   결론: [위반 사항 없음 / N개 위반 사항 수정 완료]
   ```

**Important**:
- If there are no guide violations, output "위반 사항 없음"
- If violations are found, fix the code first then output the summary
- Output in plain text format, not JSON
"""

        try:
            await execution_logger.log_ticket_info(
                ticket_id,
                "Running Claude CLI for guide validation (model: opus)",
                {"working_dir": working_directory, "model": "opus"}
            )

            # Track this process for cancellation
            validation_key = f"{ticket_id}_validation"
            result = await self._run_phase_via_pty(
                phase_name="validate_and_fix_code_against_guides",
                prompt=prompt,
                model="opus",
                cwd=working_directory,
                session_key=validation_key,
                ticket_id=ticket_id,
                metadata={"guide_names": guide_names, "project_type": project_type, "ticket_category": ticket_category},
            )

            if result.status != "success":
                if result.timed_out or result.idle_timed_out:
                    await execution_logger.log_ticket_error(
                        ticket_id,
                        f"Guide validation timeout ({self._get_phase_watchdog('validate_and_fix_code_against_guides').timeout_seconds}s)",
                        {}
                    )
                    return None

                await execution_logger.log_ticket_error(
                    ticket_id,
                    "Guide validation failed",
                    {
                        "failure_reason": result.failure_reason,
                        "session_id": result.session_id,
                        "exit_code": result.exit_code,
                    }
                )
                return None

            validation_result = _accepted_output_text(result, "validate_and_fix_code_against_guides").strip()

            if not validation_result:
                await execution_logger.log_ticket_warning(
                    ticket_id,
                    "Guide validation returned empty response",
                    {}
                )
                return None

            await execution_logger.log_ticket_info(
                ticket_id,
                f"Guide validation completed ({len(validation_result)} chars)",
                {"session_id": result.session_id}
            )

            return validation_result

        except asyncio.TimeoutError:
                await execution_logger.log_ticket_error(
                    ticket_id,
                    f"Guide validation timeout ({settings.ai_timeout}s)",
                    {}
                )
                return None

        except Exception as e:
            await execution_logger.log_ticket_error(
                ticket_id,
                f"Error during guide validation: {str(e)}",
                {"error": str(e)}
            )
            return None

    async def shutdown(self) -> None:
        """Shutdown service and kill all active Claude CLI processes"""
        import os
        import signal

        if not self._active_processes and not self._active_sessions:
            logger.info("No active Claude processes to clean up")
            return

        logger.warning(
            "Shutting down ClaudeService with %d active subprocesses and %d active PTY sessions",
            len(self._active_processes),
            len(self._active_sessions),
        )

        for session_key, session in list(self._active_sessions.items()):
            try:
                logger.info("Canceling PTY session %s during shutdown (key=%s)", session.session_id, session_key)
                await session.cancel(reason="service_shutdown")
            except Exception as e:
                logger.warning(f"Failed to cancel PTY session {session_key}: {e}")

        self._active_sessions.clear()

        # Kill all active processes
        for ticket_id, process in list(self._active_processes.items()):
            if process.returncode is not None:
                # Process already terminated
                continue

            try:
                logger.info(f"Killing process group {process.pid} for ticket {ticket_id} during shutdown")
                os.killpg(process.pid, signal.SIGTERM)

                # Wait briefly for graceful termination
                await asyncio.sleep(1)

                # Force kill if still alive
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    # Process group already terminated
                    pass

            except (ProcessLookupError, PermissionError, AttributeError) as e:
                logger.warning(f"Failed to kill process for ticket {ticket_id}: {e}")
                # Try killing just the process itself as fallback
                try:
                    process.kill()
                except Exception:
                    pass

        # Clear the dictionary
        self._active_processes.clear()
        logger.info("ClaudeService shutdown complete")


claude_service = ClaudeService()
