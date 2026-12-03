"""Project Spec (사양서) generator.

Builds a living specification document for a project from its **completed ticket
history**, using a map-reduce over the tickets:

- **Change log (변경 이력)**: deterministic — one entry per completed ticket
  ({id, date, category, title, commit_url}), newest first. No AI, always reliable
  and complete.
- **Latest spec (최신 사양)**: AI map-reduce —
    * MAP: completed tickets are chunked chronologically; each chunk → concise
      feature-spec notes (what the product does, user/product perspective).
    * REDUCE: all chunk notes are synthesized into one coherent, module-grouped
      specification document (hierarchical fold if the notes are too large for a
      single call).

Runs as a fire-and-forget background task (see `app/api/project_spec.py`). A row
in `project_specs` tracks status (generating → completed/failed). A server
restart mid-generation strands `generating` rows; `recover_stuck_specs()` fails
them on startup (same contract as questions).
"""

import asyncio
import hashlib
import json
import logging
import re
import time
import unicodedata
from typing import List, Optional

from sqlalchemy import select, func

from app.models import async_session_maker, Project
from app.models.project_spec import ProjectSpec, ProjectSpecStatus
from app.models.spec_map_cache import SpecMapCache
from app.models.ticket import Ticket, TicketStatus
from app.services.claude_service import claude_service

logger = logging.getLogger(__name__)

# --- Tuning knobs ---------------------------------------------------------
BATCH_SIZE = 40                 # completed tickets per MAP call
MAX_DESC_CHARS = 600            # truncate each ticket's description in MAP input
MAX_SOLUTION_CHARS = 1200       # truncate each ticket's solution in MAP input
MAP_CONCURRENCY = 3             # parallel MAP calls (Claude CLI rate limit is shared)
REDUCE_MAX_CHARS = 90_000       # if concatenated notes exceed this, fold hierarchically
REDUCE_GROUP = 8                # notes merged per intermediate reduce in a fold
MAP_MODEL = "sonnet"
REDUCE_MODEL = "opus"
PATCH_MODEL = "sonnet"          # classify + section patch (speed over the full REDUCE)
INCREMENTAL_MAX_DELTA = 20      # ≤ this many new tickets → section-patch; else full re-synthesis
CLAUDE_MAX_RETRIES = 3          # retry a MAP/REDUCE call on a transient CLI error
VERIFY_MIN_INTERVAL = 6 * 3600  # min seconds between code-verification passes on the auto-update
                                # path (a pass is a multi-minute opus run; user-triggered
                                # generation ignores this and always verifies)
_verified_at: dict = {}         # project_id -> last code-verification time (in-memory; a restart
                                # just means the next auto-update verifies once)

# The Claude CLI sometimes returns a transient failure as *stdout text* (not an
# exception), e.g. "API Error: Connection closed mid-response". Such a string is
# non-empty, so it must be explicitly rejected — otherwise it gets saved as the
# spec. Matched case-insensitively against the response's start.
_CLI_ERROR_PREFIXES = (
    "api error", "unable to connect", "connection closed", "connection refused",
    "connection error", "econnrefused", "rate limit", "request timed out", "overloaded",
)


def _is_bad_response(text: Optional[str]) -> bool:
    """True if a MAP/REDUCE response is empty or a Claude CLI error string."""
    t = (text or "").strip()
    if not t:
        return True
    # CLI errors are short and lead with a known marker; a real note/spec is long
    # and starts with markdown/prose. Only treat short, marker-led text as an error.
    if len(t) < 600:
        head = t.lstrip("#> *-").lower()
        if any(head.startswith(p) for p in _CLI_ERROR_PREFIXES):
            return True
    return False


async def _run_claude_retrying(prompt: str, model: str, label: str) -> Optional[str]:
    """_run_claude, retried ONLY on a genuinely absent answer (empty output / CLI error string).

    Deliberately does *not* retry on "the model said something I didn't expect" — that answer is
    usually correct (e.g. "이 티켓들은 화면에 아무 변화도 만들지 않는다"), and re-rolling until it
    produces the shape we demanded is how you get invented content. Shape handling belongs to the
    caller. Returns None when there was no answer at all after `CLAUDE_MAX_RETRIES` tries.
    """
    for attempt in range(1, CLAUDE_MAX_RETRIES + 1):
        try:
            text = (await claude_service._run_claude(prompt, model=model) or "").strip()
        except Exception as e:  # noqa: BLE001
            text = ""
            logger.warning("[ProjectSpec] %s attempt %s raised: %s", label, attempt, e)
        if not _is_bad_response(text):
            return text
        logger.warning("[ProjectSpec] %s attempt %s: %s", label, attempt,
                       f"CLI error response ({text[:60]!r})" if text else "empty response")
        if attempt < CLAUDE_MAX_RETRIES:
            await asyncio.sleep(3 * attempt)
    logger.warning("[ProjectSpec] %s: 응답 없음 — %s회 시도 후 포기", label, CLAUDE_MAX_RETRIES)
    return None


async def _run_claude_checked(prompt: str, model: str, label: str) -> str:
    """_run_claude with retry on transient CLI errors. Returns "" if all attempts fail."""
    for attempt in range(1, CLAUDE_MAX_RETRIES + 1):
        try:
            text = (await claude_service._run_claude(prompt, model=model) or "").strip()
        except Exception as e:  # noqa: BLE001
            text = ""
            logger.warning("[ProjectSpec] %s attempt %s raised: %s", label, attempt, e)
        if not _is_bad_response(text):
            return text
        logger.warning("[ProjectSpec] %s attempt %s got bad/empty response%s",
                       label, attempt, f" ({text[:80]!r})" if text else " (empty)")
        if attempt < CLAUDE_MAX_RETRIES:
            await asyncio.sleep(3 * attempt)  # brief backoff
    return ""

# Bump when the MAP prompt wording changes so stale cached notes are invalidated.
_MAP_PROMPT_VERSION = "4"  # v4: 독자=QA·기획자 → 화면에서 관찰 가능한 것만. 개발 노트 폐지(부록 없음)
                           #     + rename(문구·라벨·상태값)은 새 값으로 반드시 보존 (v2가 버려서 옛 값이 고착됐다)
# Bump when the REDUCE prompt/logic changes so an unchanged-ticket reuse re-synthesizes.
_REDUCE_PROMPT_VERSION = "3"  # v3: 제품 사양 단일 문서 (개발·운영 부록 폐지 — 독자는 QA·기획자)


def _truncate(text: Optional[str], limit: int) -> str:
    if not text:
        return ""
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + " …(생략)"


async def _fetch_completed_tickets(project_id: int) -> List[Ticket]:
    """All COMPLETED tickets for a project, oldest-first (chronological)."""
    async with async_session_maker() as db:
        result = await db.execute(
            select(Ticket)
            .where(Ticket.project_id == project_id)
            .where(Ticket.status == TicketStatus.COMPLETED)
            .order_by(Ticket.created_time.asc(), Ticket.id.asc())
        )
        return list(result.scalars().all())


def _build_change_log(tickets: List[Ticket]) -> List[dict]:
    """Deterministic ticket-based change history, newest-first — SPEC tickets only.

    The change history reflects **spec/feature changes**. BUG tickets are excluded
    (many are pure fixes, not spec changes) and DB_OPERATION tickets are excluded
    (they only insert/clean data — never a spec change). Note the map-reduce spec
    *synthesis* still reads all completed tickets, since a bug fix can establish a
    behavior rule worth stating in the spec — only this visible list is SPEC-only.
    """
    entries = []
    for t in tickets:
        cat_val = getattr(t.category, "value", t.category)  # enum → value, or raw
        if not (isinstance(cat_val, str) and cat_val.lower() == "spec"):
            continue
        entries.append({
            "id": t.id,
            "date": t.created_time.strftime("%Y-%m-%d") if t.created_time else None,
            "category": t.category.value if t.category else None,
            "title": t.title,
            "commit_url": t.commit_url,
        })
    entries.sort(key=lambda e: (e["date"] or "", e["id"]), reverse=True)
    return entries


def _render_batch(tickets: List[Ticket]) -> str:
    """Render a batch of tickets into the text block fed to a MAP call."""
    lines = []
    for t in tickets:
        date = t.created_time.strftime("%Y-%m-%d") if t.created_time else "?"
        cat = t.category.value if t.category else "?"
        lines.append(f"--- #{t.id} [{cat}] {t.title} ({date})")
        desc = _truncate(t.description, MAX_DESC_CHARS)
        if desc:
            lines.append(f"설명: {desc}")
        sol = _truncate(t.solution, MAX_SOLUTION_CHARS)
        if sol:
            lines.append(f"구현요약: {sol}")
    return "\n".join(lines)


def _map_cache_key(project_name: str, block: str) -> str:
    """Content-addressed key for a MAP call: project + batch content + model + prompt version.

    Deliberately excludes the cosmetic batch index/total (which shift as the ticket
    count grows) so byte-stable older batches stay cache-hittable across regenerations.
    """
    payload = f"{_MAP_PROMPT_VERSION}\x00{MAP_MODEL}\x00{project_name}\x00{block}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _reduce_key(project_name: str, batch_keys: List[str]) -> str:
    """Fingerprint of the whole generation input: ordered MAP-batch keys + reduce
    model/prompt version. Identical tickets ⇒ identical batch keys ⇒ identical
    reduce key ⇒ the previous spec can be reused verbatim (skip MAP+REDUCE)."""
    payload = f"{_REDUCE_PROMPT_VERSION}\x00{REDUCE_MODEL}\x00{project_name}\x00" + "|".join(batch_keys)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _get_cached_notes(cache_key: str) -> Optional[str]:
    try:
        async with async_session_maker() as db:
            row = (await db.execute(
                select(SpecMapCache).where(SpecMapCache.cache_key == cache_key)
            )).scalar_one_or_none()
            return row.notes if row else None
    except Exception as e:  # noqa: BLE001 — cache is an optimization; never fail generation over it
        logger.warning("[ProjectSpec] MAP cache read failed: %s", e)
        return None


async def _store_cached_notes(cache_key: str, notes: str):
    try:
        async with async_session_maker() as db:
            db.add(SpecMapCache(cache_key=cache_key, notes=notes))
            await db.commit()
    except Exception as e:  # noqa: BLE001 — a duplicate-key race or write error is harmless
        logger.debug("[ProjectSpec] MAP cache write skipped: %s", e)


async def _map_batch(project_name: str, tickets: List[Ticket], idx: int, total: int):
    """MAP: extract feature-spec notes from one chronological batch of tickets.

    Returns (notes, from_cache). Cache-hit batches skip the Claude call entirely.
    """
    block = _render_batch(tickets)
    cache_key = _map_cache_key(project_name, block)

    cached = await _get_cached_notes(cache_key)
    if cached is not None:
        return cached, True

    prompt = f"""당신은 소프트웨어 사양 분석가입니다. 아래는 "{project_name}" 프로젝트에서 실제로 완료된 개발 티켓들의 시간순 목록입니다 (배치 {idx}/{total}). 각 티켓은 이미 구현·반영된 기능 또는 수정 사항입니다.

이 배치에서 **두 종류로 분리된** 사양 노트를 추출하세요.

이 사양서의 **독자는 QA 담당자와 기획자**다(개발자가 아니다). 그들이 하는 일은 사양서를 들고 **화면을 열어 대조**하는 것이다. 그러므로 **화면에서 관찰 가능한 것만** 적는다.

**적을 것** — 사용자가 무엇을 할 수 있는지, 화면·플로우, 화면에 보이는 문구·라벨·버튼·선택지·상태값, 업무 규칙, 검증 규칙과 그 오류 메시지, 목록의 기본 필터·정렬, 모달·탭 동작.

**적지 말 것 (전부 생략)** — 구현·운영 세부: 테이블/컬럼명, API 경로(`/api/...`), HTTP 상태코드, 환경변수, AI 모델명, 인프라(S3 등), 기술 스택/라이브러리명, 배치·크론, 마이그레이션. **개발 노트는 아예 만들지 않는다** (이 사양서에 개발 부록은 없다).

규칙:
- **현재 상태만** 기술한다. "무엇이 제거/폐지/변경되었다"는 변경 이력은 쓰지 말 것(별도 변경이력에서 다룸). 단 현재 동작을 규정하는 규칙이면 서술.
- ⚠️ **이름이 바뀐 것(rename)은 예외 — 반드시 남겨라.** 화면 문구·라벨·상태값·선택지가 바뀐 티켓이면, **바뀐 뒤의 값으로 그 항목 전체를 다시 적어라**(예: 상태값이 바뀌었으면 "상태는 A → B → C → D" 처럼 전체 목록을 새 값으로). 바뀐 사실만 적고 새 값을 빼먹으면, 이후 종합 단계에는 **옛 값이 살아남는다**(다른 배치의 옛 노트가 이기기 때문). 새 값을 못 적겠으면 그 항목은 통째로 생략하라 — 낡은 값을 남기는 것보다 낫다. QA는 이 값으로 화면을 대조한다.
- BUG 티켓은 확정된 동작 규칙만. DB_OPERATION(데이터 작업)은 사양 영향 없으면 생략.
- 추측 금지, 티켓에 드러난 사실만.

출력 형식(마크다운):
- (기능/도메인별 불릿)

[티켓들]
{block}

출력: 위 형식의 노트만. 서론/결론/코드블록 없이."""

    try:
        text = await _run_claude_checked(prompt, MAP_MODEL, f"MAP batch {idx}/{total}")
        if not text:  # empty or persistent CLI error → drop this batch (never cache it)
            logger.warning("[ProjectSpec] MAP batch %s/%s returned no usable notes", idx, total)
            return None, False
        await _store_cached_notes(cache_key, text)
        return text, False
    except Exception as e:  # noqa: BLE001 — one bad batch shouldn't kill the whole spec
        logger.warning("[ProjectSpec] MAP batch %s/%s failed: %s", idx, total, e)
        return None, False


async def _reduce_once(project_name: str, notes: List[str], final: bool) -> str:
    """One REDUCE call: merge a set of feature-note blocks into a spec (or partial)."""
    joined = "\n\n".join(f"== 노트 {i + 1} ==\n{n}" for i, n in enumerate(notes))
    if final:
        goal = """이를 종합해 최신 사양서를 작성하세요. **독자는 QA 담당자와 기획자**입니다(개발자가 아닙니다).

문서 구조(정확히 이 순서):
1. `# {제품명} 기능 사양서` (제목)
2. `> ` 제품 한 줄 요약
3. `## 목차` — 아래 섹션들 나열
4. `## 1. …` ~ `## N. …` 기능/도메인 모듈별 섹션
   - 사용자/제품 관점의 화면·플로우·업무 규칙·검증·상태. **화면에서 관찰 가능한 것**(문구·라벨·버튼·선택지·상태값·오류 메시지·기본 필터)을 정확히 적는다 — QA가 이 값으로 화면을 대조한다.
   - **구현 용어(테이블/컬럼명, API 경로, HTTP 상태코드, 환경변수, AI 모델명, 인프라, 기술스택, 크론) 절대 금지** — 그런 내용은 이 문서에 **넣지 않고 버린다**. 개발·운영 부록은 만들지 않는다.

규칙:
- **현재 상태만**. 상충 시 뒤(최신) 노트 기준. 중복 통합.
- 순수 마크다운."""
    else:
        goal = """이를 **중복을 합치고 정리한 중간 노트**로 통합하세요. 아직 최종본이 아니니 목차/제목 없이 모듈별 불릿만 남깁니다. 구현·운영 세부(테이블·API·환경변수·인프라·크론)는 버립니다. 상충 시 뒤(최신) 노트 기준. 순수 마크다운."""

    prompt = f"""당신은 시니어 프로덕트 아키텍트입니다. 아래는 "{project_name}" 프로젝트의 완료 티켓을 배치별로 분석한 노트 모음입니다 (앞쪽이 오래된, 뒤쪽이 최신 티켓 기준).

{goal}

[배치별 노트]
{joined}

출력: {"완성된 사양서" if final else "통합 노트"} 마크다운만."""

    # Retry on transient CLI errors ("API Error: Connection closed …") — the long
    # opus response is failure-prone and a single hiccup shouldn't ruin the run.
    return await _run_claude_checked(prompt, REDUCE_MODEL, "REDUCE" if final else "REDUCE(fold)")


async def _reduce_notes(project_name: str, notes: List[str]) -> str:
    """Hierarchical REDUCE: fold notes into intermediates until they fit one final call."""
    notes = [n for n in notes if n and n.strip()]
    if not notes:
        return ""
    # Fold while the concatenated notes are too large for a single final call.
    level = 0
    while len("\n\n".join(notes)) > REDUCE_MAX_CHARS and len(notes) > 1:
        level += 1
        logger.info("[ProjectSpec] REDUCE fold level %s over %s notes", level, len(notes))
        folded: List[str] = []
        for i in range(0, len(notes), REDUCE_GROUP):
            group = notes[i:i + REDUCE_GROUP]
            if len(group) == 1:
                folded.append(group[0])
            else:
                folded.append(await _reduce_once(project_name, group, final=False))
        notes = [f for f in folded if f and f.strip()]
    return await _reduce_once(project_name, notes, final=True)


# ---------------------------------------------------------------------------
# Section-level incremental patch: when only a few new tickets appeared since the
# last spec, classify each to a section and rewrite ONLY affected sections — far
# cheaper than re-synthesizing the whole document.
# ---------------------------------------------------------------------------

def _slugify_heading(text: str) -> str:
    """GitHub-style heading slug — must match the browser (project_spec.js)."""
    text = (text or "").strip().lower()
    out = []
    for ch in text:
        if ch in " -":
            out.append(ch)
        elif unicodedata.category(ch)[0] in ("L", "N"):
            out.append(ch)
    return "".join(out).replace(" ", "-")


def _is_toc_title(title: str) -> bool:
    t = (title or "").strip().lower()
    return "목차" in t or t in ("contents", "table of contents")


# 부록 헤딩의 레벨은 모델이 정한다 — 실제로 `## 개발·운영 부록` 로 지시했는데도
# `# 개발·운영 부록 (개발자용)` (h1) 로 나온 문서가 있다. 레벨을 가리지 않고 잡는다.
_APPENDIX_RE = re.compile(r"^#{1,4}\s+.*개발.*부록", re.MULTILINE)


def strip_appendix(md: str) -> str:
    """Drop the legacy `## 개발·운영 부록 (개발자용)` section and everything after it.

    The spec's readers are QA and 기획자, not developers — implementation/ops detail
    (tables, API routes, env vars, cron) is noise to them, so the generator no longer
    produces an appendix. Specs written before that change still carry one; this strips
    it wherever an old document surfaces (display, export, and the base of an incremental
    patch — so a legacy spec sheds its appendix the first time it is updated).
    The 목차 already excludes the appendix, so nothing else needs fixing up.
    """
    if not md:
        return md or ""
    m = _APPENDIX_RE.search(md)
    return md if not m else md[:m.start()].rstrip() + "\n"


def _split_spec_sections(md: str):
    """Split spec markdown into (preamble, sections) on level-2 (`## `) headings.

    preamble = everything before the first `## ` (h1 title + product summary).
    sections = [{'title', 'text'}] in order (includes the 목차 section).
    """
    lines = (md or "").split("\n")
    preamble, sections, cur = [], [], None
    for line in lines:
        if line.startswith("## "):
            if cur is not None:
                sections.append(cur)
            cur = {"title": line[3:].strip(), "lines": [line]}
        elif cur is None:
            preamble.append(line)
        else:
            cur["lines"].append(line)
    if cur is not None:
        sections.append(cur)
    for s in sections:
        s["text"] = "\n".join(s["lines"]).strip()
    return "\n".join(preamble).strip(), sections


def _parse_marked_json(text: str, start: str, end: str) -> Optional[dict]:
    try:
        i, j = text.find(start), text.find(end)
        if i != -1 and j != -1:
            return json.loads(text[i + len(start):j].strip())
        # fallback: first {...}
        a, b = text.find("{"), text.rfind("}") + 1
        if a != -1 and b > a:
            return json.loads(text[a:b])
    except Exception:  # noqa: BLE001
        return None
    return None


async def _classify_delta(project_name: str, titles: List[str], added: List[Ticket]) -> Optional[dict]:
    """Map each new ticket to an existing section title, "__NEW__", or "__SKIP__"."""
    title_list = "\n".join(f"- {t}" for t in titles)
    block = _render_batch(added)
    prompt = f"""아래는 "{project_name}" 기능 사양서의 **기존 섹션 제목 목록**과, 새로 완료된 **티켓들**입니다. 각 티켓 내용이 어느 섹션에 속하는지 분류하세요.

규칙:
- 이 사양서는 **QA·기획자**가 읽고 **화면과 대조**하는 문서다. 그러므로 기준은 하나다 — **화면에서 관찰 가능한 변화가 있었는가.**
- **화면에 아무 변화도 없는 티켓은 반드시 section="__SKIP__"**: 내부 리팩토링, 상수·타입 정의 이동, 파일 분리, 성능 개선, 테스트 추가, 로깅, 빌드·배포 설정, 순수 데이터 작업. 코드가 바뀌었다고 사양이 바뀐 것이 아니다. 억지로 섹션에 배정하지 마라.
- 화면에 변화가 있는 티켓만 가장 관련 있는 **기존 섹션 제목 하나**에 정확히 매핑(제목 문자열 그대로).
- 기존 어디에도 안 맞으면 section="__NEW__" 로 하고 new_title 제안.

[기존 섹션 제목]
{title_list}

[새 티켓]
{block}

출력은 아래 형식의 JSON만:
<<<ASSIGN_JSON>>>
{{"assignments":[{{"id":123,"section":"1. 인증 · 세션"}},{{"id":124,"section":"__NEW__","new_title":"알림"}},{{"id":125,"section":"__SKIP__"}}]}}
<<<END_ASSIGN_JSON>>>"""
    text = await _run_claude_retrying(prompt, PATCH_MODEL, "classify_delta")
    data = _parse_marked_json(text or "", "<<<ASSIGN_JSON>>>", "<<<END_ASSIGN_JSON>>>")
    if not data or "assignments" not in data:
        logger.warning("[ProjectSpec] classify_delta: 응답을 해석할 수 없음 (head=%r)", (text or "")[:100])
        return None
    result = {}
    for a in data["assignments"]:
        try:
            tid = int(a["id"])
        except (KeyError, ValueError, TypeError):
            continue
        sec = (a.get("section") or "").strip()
        if sec == "__SKIP__" or not sec:
            continue
        if sec == "__NEW__":
            result[tid] = ("__NEW__", (a.get("new_title") or "기타 변경").strip())
        else:
            result[tid] = sec
    return result


NO_CHANGE = "NO_CHANGE"   # 이 섹션에 반영할 제품 변화가 없다 — 정상 결과이지 실패가 아니다.
PATCH_FAILED = None       # 응답을 못 받았다(빈 응답·CLI 오류) — 다음 티켓 때 다시 시도된다.

_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")


def _extract_section_markdown(text: str) -> Optional[str]:
    """모델 응답에서 섹션 마크다운만 꺼낸다. 못 찾으면 None.

    응답이 ```markdown 펜스로 감싸이거나 앞에 한두 줄 머리말이 붙는 것은 흔하다. 그걸
    '실패'로 처리하면 멀쩡한 답을 버리게 되므로 관대하게 파싱한다.
    """
    t = _FENCE_RE.sub("", (text or "").strip()).strip()
    if t.startswith("#"):
        return t
    idx = t.find("\n## ")
    return t[idx + 1:].strip() if idx != -1 else None


async def _patch_section(project_name: str, section_text: str, tickets: List[Ticket]) -> Optional[str]:
    """섹션을 새 티켓 내용으로 갱신한다. 반환: 갱신된 마크다운 / NO_CHANGE / None(실패).

    **`NO_CHANGE`가 이 함수의 존재 이유 절반이다.** 완료 티켓의 상당수는 내부 리팩토링·상수
    이동처럼 화면에 아무 변화도 만들지 않는다. 그때 모델의 정직한 답은 "고칠 것 없음"이다.
    예전 계약은 "갱신된 섹션을 내놓아라"뿐이어서 그 답을 **실패로 처리**했고, 그 실패가 자동
    갱신 전체를 조용히 무산시켰다(프로젝트 80: 티켓 #2570·#2575 = 순수 리팩토링 → 모델이 4번 중
    3번 "변경 없음"이라고 산문으로 답 → 매번 폐기 → 사양서가 며칠째 갱신 안 됨). 여기서 재시도로
    억지로 섹션을 받아내는 것은 해법이 아니다 — 없는 변경을 지어내라고 압박하는 것과 같다.
    """
    block = _render_batch(tickets)
    prompt = f"""아래는 "{project_name}" 기능 사양서의 한 **섹션**과, 이 섹션에 반영해야 할 **새 티켓들**입니다.

먼저 판단하세요: 이 티켓들이 **화면에서 관찰 가능한 변화**(문구·라벨·선택지·상태값·규칙·플로우)를 만들었습니까?

- **만들지 않았다면** (내부 리팩토링, 상수·타입 이동, 성능 개선, 테스트 추가, 순수 데이터 작업 등) → 정확히 `{NO_CHANGE}` **한 줄만** 출력하세요. 이것은 정상적인 답입니다. 억지로 문장을 바꾸지 마세요.
- **만들었다면** → 섹션을 갱신해 **마크다운만** 출력하세요.

갱신 규칙:
- 기존 내용은 최대한 유지하고, 새 티켓이 추가/변경한 것만 반영. **현재 상태만**(제거/변경 이력 서술 금지).
- 섹션 제목(`## ...`) 줄은 그대로 유지.
- 독자는 **QA·기획자**다. 사용자/제품 언어로만 서술하고, 화면에서 관찰 가능한 값(문구·라벨·선택지·상태값·오류 메시지)을 정확히 적는다.
- 구현 용어(테이블/컬럼명·API 경로·HTTP 상태코드·환경변수·모델명·인프라·기술스택·크론)는 **쓰지 말 것**.

[현재 섹션]
{section_text}

[반영할 티켓]
{block}

출력: `{NO_CHANGE}` 또는 갱신된 섹션 마크다운(`## 제목` 포함)."""
    label = f"patch_section({section_text.splitlines()[0][:40]})"
    text = await _run_claude_retrying(prompt, PATCH_MODEL, label)
    if text is None:
        return PATCH_FAILED                      # 빈 응답/CLI 오류 → 재시도해도 안 됨
    if NO_CHANGE in text[:80]:
        return NO_CHANGE
    md = _extract_section_markdown(text)
    if md:
        return md
    # 섹션도 아니고 NO_CHANGE 선언도 아닌 산문 — 대개 "바뀔 게 없다"는 설명이다.
    # 지어내게 다그치는 대신 원문을 지킨다(보수적 해석). 어떤 응답이었는지는 남긴다.
    logger.info("[ProjectSpec] %s: 섹션 형식이 아닌 응답 → 변경 없음으로 처리 (head=%r)",
                label, text[:100])
    return NO_CHANGE


async def _generate_section(project_name: str, title: str, tickets: List[Ticket]) -> Optional[str]:
    block = _render_batch(tickets)
    prompt = f""""{project_name}" 기능 사양서에 추가할 **새 섹션 "{title}"** 을 아래 티켓들로부터 작성하세요.

규칙:
- 사용자/제품 관점의 기능·규칙·데이터.
- 최상단 줄은 정확히 `## {title}`.
- 순수 마크다운.

[티켓]
{block}

출력: 섹션 마크다운(`## {title}` 포함)만."""
    text = await _run_claude_retrying(prompt, PATCH_MODEL, f"generate_section({title[:40]})")
    if not text:
        return None
    md = _extract_section_markdown(text) or text
    if not md.startswith("## "):
        md = f"## {title}\n\n{md}"
    return md


def _append_toc_entries(toc_lines: List[str], new_titles: List[str]) -> List[str]:
    """Append `- [title](#slug)` entries for new sections to the existing 목차 block."""
    lines = list(toc_lines)
    while lines and not lines[-1].strip():
        lines.pop()
    for t in new_titles:
        lines.append(f"- [{t}](#{_slugify_heading(t)})")
    return lines


async def _incremental_patch(project_name: str, base_md: str, added: List[Ticket]) -> Optional[str]:
    """Patch only the sections affected by `added` tickets; return the full updated md.

    Returns the (possibly unchanged) document on success, or None only when the LLM gave no
    usable answer at all. "이 티켓들은 사양에 영향이 없다" is a SUCCESS — it returns base_md.
    A failure in one section no longer discards the others: the rest are kept and the failed
    section is logged by name, so a single flaky call can't silently drop the whole update.
    """
    base_md = strip_appendix(base_md)  # legacy specs shed the dev appendix on first update
    preamble, sections = _split_spec_sections(base_md)
    if not sections:
        logger.warning("[ProjectSpec] 증분 패치 중단: 기준 사양서에 `## ` 섹션이 없음")
        return None
    content_titles = [s["title"] for s in sections if not _is_toc_title(s["title"])]
    if not content_titles:
        logger.warning("[ProjectSpec] 증분 패치 중단: 목차 외 본문 섹션이 없음")
        return None

    ids = [t.id for t in added]
    assignments = await _classify_delta(project_name, content_titles, added)
    if assignments is None:
        logger.warning("[ProjectSpec] 증분 패치 중단: 티켓 %s 섹션 분류 실패", ids)
        return None
    if not assignments:  # every ticket was __SKIP__ — a normal outcome, not a failure
        logger.info("[ProjectSpec] 티켓 %s: 화면에 보이는 변화 없음(__SKIP__) — 사양서 원문 유지", ids)
        return base_md

    tmap = {t.id: t for t in added}
    by_existing, new_groups = {}, {}
    for tid, target in assignments.items():
        t = tmap.get(tid)
        if not t:
            continue
        if isinstance(target, tuple):  # ("__NEW__", title)
            new_groups.setdefault(target[1], []).append(t)
        elif target in content_titles:
            by_existing.setdefault(target, []).append(t)
        else:  # LLM returned an unrecognized title → treat as a new section
            new_groups.setdefault(target, []).append(t)

    if not by_existing and not new_groups:
        return base_md

    # Patch affected existing sections. A section that reports NO_CHANGE is kept as-is; a
    # section whose call failed is kept as-is too, but logged — losing one section's update
    # must not throw away the others (that all-or-nothing rule is what silently stalled
    # project 80's spec for days).
    from app.services.spec_flow_service import split_flow  # 순환 import 회피

    patched, failed = {}, []
    for title, tks in by_existing.items():
        sec = next(s for s in sections if s["title"] == title)
        # 화면 흐름(mermaid) 블록은 모델에게 넘기지 않는다 — 섹션을 다시 쓰게 하면 다이어그램이
        # 뭉개진다. 떼어내고 패치한 뒤 원본 그대로 다시 붙인다.
        body_text, flow = split_flow(sec["text"])
        body = await _patch_section(project_name, body_text, tks)
        if body is PATCH_FAILED:
            failed.append(title)
        elif body != NO_CHANGE:
            patched[title] = (body.rstrip() + "\n\n" + flow + "\n") if flow else body

    # Generate new sections.
    new_sections = []
    for title, tks in new_groups.items():
        body = await _generate_section(project_name, title, tks)
        if body:
            new_sections.append({"title": title, "text": body})
        else:
            failed.append(title)

    if failed:
        logger.warning("[ProjectSpec] 티켓 %s: 섹션 %s 갱신 실패 — 해당 섹션은 원문 유지", ids, failed)
    if not patched and not new_sections:
        if failed:
            return None  # nothing succeeded and something failed → retry on the next ticket
        logger.info("[ProjectSpec] 티켓 %s: 모든 대상 섹션이 '변경 없음' — 사양서 원문 유지", ids)
        return base_md
    logger.info("[ProjectSpec] 티켓 %s: 섹션 %s 갱신%s", ids, list(patched) + [n["title"] for n in new_sections],
                f" (신규 {len(new_sections)}개)" if new_sections else "")

    # Reassemble in original order; append new sections; extend TOC if needed.
    out = []
    for s in sections:
        if _is_toc_title(s["title"]) and new_sections:
            out.append("\n".join(_append_toc_entries(s["lines"], [n["title"] for n in new_sections])).strip())
        elif s["title"] in patched:
            out.append(patched[s["title"]].strip())
        else:
            out.append(s["text"])
    out.extend(n["text"].strip() for n in new_sections)
    return (preamble.rstrip() + "\n\n" + "\n\n".join(out)).strip() + "\n"


def _changed_section_titles(before_md: str, after_md: str) -> List[str]:
    """패치 전후를 비교해 실제로 내용이 달라진 `## ` 섹션 제목만 돌려준다(검증 범위 산정용)."""
    def _by_title(md: str) -> dict:
        _, secs = _split_spec_sections(md or "")
        return {s["title"]: s["text"].strip() for s in secs}

    before, after = _by_title(before_md), _by_title(after_md)
    return [t for t, body in after.items() if before.get(t) != body and not _is_toc_title(t)]


async def _verify_and_save(project: Project, spec_id: int,
                           only_sections: Optional[List[str]] = None) -> bool:
    """이미 저장된 사양서를 코드와 대조해 고치고, 고칠 게 있을 때만 다시 저장한다.

    패치 저장과 분리된 독립 단계다 — 검증이 실패하거나 중간에 서버가 죽어도 티켓 반영분은
    이미 DB에 있다. 자동 갱신 경로에서는 스로틀(VERIFY_MIN_INTERVAL)이 걸린다.
    """
    try:
        async with async_session_maker() as db:
            row = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
            if not row or row.status != ProjectSpecStatus.COMPLETED.value or not row.spec_markdown:
                return False
            current = row.spec_markdown

        verified = await _verified_against_code(project, current, force=False,
                                               only_sections=only_sections)
        if verified.strip() == current.strip():
            return False

        async with async_session_maker() as db:
            row = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
            if not row or row.spec_markdown != current:
                logger.info("[ProjectSpec] 검증 결과 폐기: 그 사이 사양서가 바뀌었음 (spec#%s)", spec_id)
                return False   # 그 사이 다른 패치가 저장됐다 → 낡은 본문으로 덮지 않는다
            row.spec_markdown = verified
            await db.commit()
        logger.info("[ProjectSpec] 코드 대조 검증 반영 완료 (spec#%s)", spec_id)
        return True
    except Exception as e:  # noqa: BLE001 — 검증 실패가 티켓 반영을 되돌리지 않는다
        logger.warning("[ProjectSpec] 검증 단계 실패 (project=%s, spec#%s): %s", project.id, spec_id, e)
        return False


async def _verified_against_code(project: Project, spec_md: str, force: bool = True,
                                 only_sections: Optional[List[str]] = None) -> str:
    """Correct code-verifiable facts (labels, status values, columns, routes) against the repo.

    The spec is synthesized from ticket text alone, so a value a later ticket renamed can
    be lost in MAP's compression and then never revisited (MAP notes are content-addressed;
    patches only touch sections assigned to NEW tickets). Grounding writes in the code is
    what keeps the document from drifting. Fail-open: any problem → text unchanged.

    `force=False` (auto-update, which fires on EVERY ticket completion) throttles to
    `VERIFY_MIN_INTERVAL`. One pass is a multi-minute opus run over the whole document, and
    the Claude CLI rate limit is shared with ticket execution — verifying 6-7×/day per project
    would crowd out the executor for little gain. User-triggered generation always verifies.
    """
    try:
        if not force and (time.time() - _verified_at.get(project.id, 0.0)) < VERIFY_MIN_INTERVAL:
            return spec_md
        from app.services.spec_code_verifier import verify_spec_against_code
        result = await verify_spec_against_code(project, spec_md, only_sections=only_sections)
        _verified_at[project.id] = time.time()
        return result.spec_markdown or spec_md
    except Exception as e:  # noqa: BLE001 — verification must never break generation
        logger.warning("[ProjectSpec] code verification failed (project=%s): %s", project.id, e)
        return spec_md


async def _try_incremental_patch(project: Project, spec_id: int, tickets: List[Ticket],
                                 ticket_ids: List[int], reduce_key: str) -> bool:
    """If only a few tickets changed vs the last spec, patch affected sections.

    Returns True if the spec was produced via patch (caller should stop); False to
    fall through to the full map-reduce. Any failure → False (safe fallback).
    """
    try:
        async with async_session_maker() as db:
            base = (await db.execute(
                select(ProjectSpec)
                .where(ProjectSpec.project_id == project.id)
                .where(ProjectSpec.status == ProjectSpecStatus.COMPLETED.value)
                .where(ProjectSpec.spec_markdown.isnot(None))
                .where(ProjectSpec.id != spec_id)
                .order_by(ProjectSpec.version.desc())
                .limit(1)
            )).scalar_one_or_none()
        if not base or not base.based_on_ticket_ids or not base.spec_markdown:
            return False

        base_ids = set(base.based_on_ticket_ids)
        added = [t for t in tickets if t.id not in base_ids]
        removed = base_ids - set(ticket_ids)
        # Only handle the common add-only case; removals/large deltas → full regen.
        if removed or not added or len(added) > INCREMENTAL_MAX_DELTA:
            return False

        logger.info("[ProjectSpec#%s] Incremental patch: %s new ticket(s) since v%s",
                    spec_id, len(added), base.version)
        patched_md = await _incremental_patch(project.name, base.spec_markdown, added)
        if not patched_md:
            return False
        patched_md = await _verified_against_code(
            project, patched_md,
            only_sections=_changed_section_titles(strip_appendix(base.spec_markdown), patched_md),
        )

        async with async_session_maker() as db:
            row = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
            if not row:
                return True
            row.spec_markdown = patched_md
            row.model = f"{PATCH_MODEL}-patch"
            row.source_hash = reduce_key
            row.status = ProjectSpecStatus.COMPLETED.value
            await db.commit()
        logger.info("[ProjectSpec#%s] Incremental patch complete (based on v%s)", spec_id, base.version)
        return True
    except Exception as e:  # noqa: BLE001 — never block; fall back to full map-reduce
        logger.warning("[ProjectSpec#%s] incremental patch failed → full regen: %s", spec_id, e)
        return False


async def _set_failed(spec_id: int, reason: str):
    try:
        async with async_session_maker() as db:
            row = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
            if row:
                row.status = ProjectSpecStatus.FAILED.value
                row.failure_reason = reason
                await db.commit()
    except Exception as e:  # noqa: BLE001
        logger.error("[ProjectSpec#%s] failed to record failure: %s", spec_id, e)


async def generate_spec(spec_id: int, project: Project):
    """Background task: build change log + map-reduce the latest spec, then persist."""
    logger.info("[ProjectSpec#%s] Generating spec for project %s (%s)", spec_id, project.id, project.name)
    try:
        tickets = await _fetch_completed_tickets(project.id)
        if not tickets:
            await _set_failed(spec_id, "완료(COMPLETED)된 티켓이 없어 사양서를 생성할 수 없습니다.")
            logger.warning("[ProjectSpec#%s] no completed tickets", spec_id)
            return

        change_log = _build_change_log(tickets)
        ticket_ids = [t.id for t in tickets]

        # Fingerprint the whole input up front. If a prior completed spec has the
        # same fingerprint, the tickets are unchanged → reuse it and skip AI.
        batches = [tickets[i:i + BATCH_SIZE] for i in range(0, len(tickets), BATCH_SIZE)]
        total = len(batches)
        batch_keys = [_map_cache_key(project.name, _render_batch(b)) for b in batches]
        reduce_key = _reduce_key(project.name, batch_keys)

        # Persist the (cheap, reliable) change log immediately so the UI can show
        # progress even before the AI synthesis finishes.
        async with async_session_maker() as db:
            row = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
            if not row:
                logger.error("[ProjectSpec#%s] row disappeared before generation", spec_id)
                return
            row.change_log = change_log
            row.based_on_ticket_ids = ticket_ids
            row.ticket_count = len(tickets)

            # Reuse an unchanged prior spec: same fingerprint ⇒ identical AI output.
            prior = (await db.execute(
                select(ProjectSpec)
                .where(ProjectSpec.project_id == project.id)
                .where(ProjectSpec.source_hash == reduce_key)
                .where(ProjectSpec.status == ProjectSpecStatus.COMPLETED.value)
                .where(ProjectSpec.spec_markdown.isnot(None))
                .where(ProjectSpec.id != spec_id)
                .order_by(ProjectSpec.version.desc())
                .limit(1)
            )).scalar_one_or_none()
            if prior:
                row.spec_markdown = prior.spec_markdown
                row.model = prior.model
                row.source_hash = reduce_key
                row.status = ProjectSpecStatus.COMPLETED.value
                await db.commit()
                logger.info(
                    "[ProjectSpec#%s] Tickets unchanged — reused v%s spec, skipped MAP+REDUCE",
                    spec_id, prior.version,
                )
                return
            await db.commit()

        # Few new tickets since the last spec → patch only affected sections
        # (much cheaper than re-synthesizing the whole document).
        if await _try_incremental_patch(project, spec_id, tickets, ticket_ids, reduce_key):
            return

        # MAP: chunk tickets and extract feature notes (bounded concurrency).
        logger.info("[ProjectSpec#%s] MAP over %s tickets in %s batches", spec_id, len(tickets), total)

        sem = asyncio.Semaphore(MAP_CONCURRENCY)

        async def _run(idx: int, batch: List[Ticket]):
            async with sem:
                notes, from_cache = await _map_batch(project.name, batch, idx + 1, total)
                return idx, notes, from_cache

        results = await asyncio.gather(*[_run(i, b) for i, b in enumerate(batches)])
        # Keep chronological order (idx) so REDUCE sees oldest→newest.
        ordered = sorted(results, key=lambda r: r[0])
        notes = [n for _, n, _ in ordered if n]
        hits = sum(1 for _, n, fc in ordered if n and fc)
        logger.info("[ProjectSpec#%s] MAP done: %s/%s batches from cache", spec_id, hits, total)
        if not notes:
            await _set_failed(spec_id, "티켓 분석(MAP) 단계에서 유효한 결과를 얻지 못했습니다.")
            logger.error("[ProjectSpec#%s] all MAP batches empty", spec_id)
            return

        # REDUCE: synthesize the final spec.
        logger.info("[ProjectSpec#%s] REDUCE over %s note blocks", spec_id, len(notes))
        spec_md = await _reduce_notes(project.name, notes)
        if not spec_md:
            await _set_failed(spec_id, "사양서 종합(REDUCE) 단계에서 빈 결과가 반환되었습니다.")
            logger.error("[ProjectSpec#%s] REDUCE returned empty", spec_id)
            return
        spec_md = await _verified_against_code(project, spec_md)

        async with async_session_maker() as db:
            row = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
            if not row:
                logger.error("[ProjectSpec#%s] row disappeared after generation", spec_id)
                return
            row.spec_markdown = spec_md
            row.model = REDUCE_MODEL
            row.source_hash = reduce_key  # enables instant reuse on an unchanged regen
            row.status = ProjectSpecStatus.COMPLETED.value
            await db.commit()
        logger.info("[ProjectSpec#%s] Completed (spec %s chars, %s changes)",
                    spec_id, len(spec_md), len(change_log))

    except Exception as e:  # noqa: BLE001
        logger.error("[ProjectSpec#%s] Exception during generation: %s", spec_id, e)
        await _set_failed(spec_id, str(e))


async def add_screen_flows(project_id: int, spec_id: int,
                           only_titles: Optional[List[str]] = None) -> int:
    """저장된 사양서의 복잡한 섹션들에 화면 흐름 블록을 채워 넣고 제자리 저장한다.

    새 버전을 만들지 않는다(목차·구성 유지). 실패는 문서를 건드리지 않는다.
    """
    try:
        from app.services.spec_flow_service import enrich_spec_markdown

        async with async_session_maker() as db:
            row = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
            project = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
            if not row or not project or not row.spec_markdown:
                return 0
            current = row.spec_markdown

        enriched, added = await enrich_spec_markdown(project, current, only_titles)
        if not added:
            logger.info("[ProjectSpec] project %s: 추가된 화면 흐름 없음", project_id)
            return 0

        async with async_session_maker() as db:
            row = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
            if not row or row.spec_markdown != current:
                logger.info("[ProjectSpec] 화면 흐름 폐기: 그 사이 사양서가 바뀌었음 (spec#%s)", spec_id)
                return 0
            row.spec_markdown = enriched
            await db.commit()
        logger.info("[ProjectSpec] project %s: 화면 흐름 %s개 추가 — 저장 완료", project_id, added)
        return added
    except Exception as e:  # noqa: BLE001
        logger.warning("[ProjectSpec] 화면 흐름 보강 실패 (project=%s): %s", project_id, e)
        return 0


async def recover_stuck_specs() -> int:
    """Fail spec rows stranded in GENERATING by a server restart (fire-and-forget task)."""
    async with async_session_maker() as db:
        result = await db.execute(
            select(ProjectSpec).where(ProjectSpec.status == ProjectSpecStatus.GENERATING.value)
        )
        stuck = result.scalars().all()
        for s in stuck:
            s.status = ProjectSpecStatus.FAILED.value
            s.failure_reason = "생성 중 서버 재시작으로 작업이 중단되었습니다. 다시 생성해 주세요."
            logger.warning("[ProjectSpec#%s] Reset GENERATING→FAILED due to server restart", s.id)
        if stuck:
            await db.commit()
            logger.info("Recovered %s stuck project spec(s) on startup", len(stuck))
        return len(stuck)


async def next_version(project_id: int) -> int:
    """Next per-project version number (max existing + 1)."""
    async with async_session_maker() as db:
        current = (await db.execute(
            select(func.max(ProjectSpec.version)).where(ProjectSpec.project_id == project_id)
        )).scalar()
        return (current or 0) + 1


# Statuses that mean a generation is already in progress (auto-update defers to it).
_ACTIVE_STATUSES = (ProjectSpecStatus.PENDING.value, ProjectSpecStatus.GENERATING.value)
# Per-project guard so overlapping ticket completions don't run concurrent auto-updates.
_autoupdate_locks: set = set()


async def autoupdate_spec_for_project(project_id: int) -> bool:
    """Keep an EXISTING spec current after a ticket completes — patch the latest
    spec IN PLACE with the new ticket(s). No new version (that's the manual button).

    Gating:
    - Only projects that already have a completed spec (first spec stays manual).
    - Only the incremental add-only case; removals / large deltas (>INCREMENTAL_MAX_DELTA)
      / patch failure are left to the manual button (full re-synthesis).
    - Skips if a manual generation is in flight, or another auto-update is running.
    Fire-and-forget, fully guarded; never raises. Loops to catch tickets that
    completed while a patch was running.
    """
    if project_id in _autoupdate_locks:
        logger.info("[ProjectSpec autoupdate] project %s: 이미 실행 중 — skip", project_id)
        return False
    _autoupdate_locks.add(project_id)
    try:
        for _ in range(3):  # catch-up iterations
            async with async_session_maker() as db:
                active = (await db.execute(
                    select(ProjectSpec.id)
                    .where(ProjectSpec.project_id == project_id)
                    .where(ProjectSpec.status.in_(_ACTIVE_STATUSES))
                    .limit(1)
                )).scalar_one_or_none()
                if active:
                    logger.info("[ProjectSpec autoupdate] project %s: 수동 생성 진행 중(spec#%s) — skip",
                                project_id, active)
                    return False  # a manual generation is running — let it handle it
                base = (await db.execute(
                    select(ProjectSpec)
                    .where(ProjectSpec.project_id == project_id)
                    .where(ProjectSpec.status == ProjectSpecStatus.COMPLETED.value)
                    .where(ProjectSpec.spec_markdown.isnot(None))
                    .order_by(ProjectSpec.version.desc())
                    .limit(1)
                )).scalar_one_or_none()
                proj = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()

            if not base or base.based_on_ticket_ids is None or not proj or not proj.is_active:
                logger.info("[ProjectSpec autoupdate] project %s: 기준 사양서 없음/비활성 프로젝트 — skip",
                            project_id)
                return False  # no spec yet → first spec is manual (opt-in)
            if not getattr(proj, "spec_autoupdate_enabled", True):
                logger.info("[ProjectSpec autoupdate] project %s: 자동 갱신 off — skip", project_id)
                return False  # auto-update disabled for this project (manual button still works)

            tickets = await _fetch_completed_tickets(project_id)
            base_ids = set(base.based_on_ticket_ids)
            added = [t for t in tickets if t.id not in base_ids]
            removed = base_ids - {t.id for t in tickets}
            if not added and not removed:
                logger.info("[ProjectSpec autoupdate] project %s: v%s 이미 최신", project_id, base.version)
                return True  # already current
            if removed or len(added) > INCREMENTAL_MAX_DELTA:
                logger.info(
                    "[ProjectSpec autoupdate] project %s: +%s/-%s vs v%s — left to manual (full regen)",
                    project_id, len(added), len(removed), base.version,
                )
                return False

            logger.info("[ProjectSpec autoupdate] project %s: 티켓 %s 반영 시작 (v%s)",
                        project_id, [t.id for t in added], base.version)
            patched = await _incremental_patch(proj.name, base.spec_markdown, added)
            if not patched:
                logger.warning(
                    "[ProjectSpec autoupdate] project %s: 증분 패치 실패 — 티켓 %s 미반영 "
                    "(다음 티켓 완료 시 재시도)", project_id, [t.id for t in added],
                )
                return False  # patch failed → next ticket's run picks these up again

            change_log = _build_change_log(tickets)
            ticket_ids = [t.id for t in tickets]
            batches = [tickets[i:i + BATCH_SIZE] for i in range(0, len(tickets), BATCH_SIZE)]
            batch_keys = [_map_cache_key(proj.name, _render_batch(b)) for b in batches]
            reduce_key = _reduce_key(proj.name, batch_keys)

            async with async_session_maker() as db:
                row = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == base.id))).scalar_one_or_none()
                if not row or row.status != ProjectSpecStatus.COMPLETED.value:
                    return False
                row.spec_markdown = patched
                row.change_log = change_log
                row.based_on_ticket_ids = ticket_ids
                row.ticket_count = len(tickets)
                row.source_hash = reduce_key
                row.model = f"{PATCH_MODEL}-patch"
                await db.commit()  # updated_time auto-bumps (onupdate)
            changed = patched.strip() != strip_appendix(base.spec_markdown).strip()
            logger.info(
                "[ProjectSpec autoupdate] project %s: v%s %s (티켓 %s) — 저장 완료",
                project_id, base.version,
                "본문 갱신됨" if changed else "본문 변경 없음(티켓만 반영 기록)",
                [t.id for t in added],
            )

            # 코드 대조 검증은 **저장한 뒤** 별도로 돈다. 검증은 수 분짜리 opus 작업이라, 저장을
            # 그 뒤로 미루면 (a) 티켓 반영이 그 시간만큼 보이지 않고 (b) 도중에 서버가 재시작되면
            # 패치 결과까지 통째로 날아간다 — alpha에서 실제로 그렇게 유실됐다(16:09 티켓).
            await _verify_and_save(
                proj, base.id,
                only_sections=_changed_section_titles(strip_appendix(base.spec_markdown), patched),
            )
            # loop again — pick up any tickets completed during this patch
        return True
    except Exception as e:  # noqa: BLE001 — never affect ticket processing
        logger.warning("[ProjectSpec autoupdate] project %s failed: %s", project_id, e)
        return False
    finally:
        _autoupdate_locks.discard(project_id)


async def create_imported_spec(project_id: int, spec_markdown: str, *,
                               kind: str = "ticket",
                               source_data: Optional[dict] = None,
                               last_surveyed_commit: Optional[str] = None) -> Optional[int]:
    """Create a COMPLETED spec on `project_id` from an imported export (spec migration).

    The 변경 이력 is rebuilt from the TARGET project's own completed tickets (an
    imported change log references the source project's ticket ids, which don't
    exist here). Base tracking (based_on_ticket_ids + source_hash) is snapshotted
    to the target's *current* tickets, so the imported spec becomes the living
    base: an unchanged regenerate reuses it, and new target tickets patch it
    incrementally instead of clobbering it. Returns the new spec id, or None.

    v2(screen) migration: pass `kind="screen"` + `source_data` + `last_surveyed_commit`
    from a schema≥2 export. They are restored verbatim so the target's next
    generation runs the **incremental** path (diff last_surveyed_commit..HEAD →
    survey only changed screens) — **no full re-survey**. The base commit is diffed
    in the target's own clone; if the target shares the source repo it is reachable
    and incremental works, otherwise `_changed_files_since` degrades to full inventory.
    """
    spec_markdown = (spec_markdown or "").strip()
    if not spec_markdown:
        return None
    async with async_session_maker() as db:
        proj = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
    if not proj:
        return None

    tickets = await _fetch_completed_tickets(project_id)
    change_log = _build_change_log(tickets)
    ticket_ids = [t.id for t in tickets]
    batches = [tickets[i:i + BATCH_SIZE] for i in range(0, len(tickets), BATCH_SIZE)]
    batch_keys = [_map_cache_key(proj.name, _render_batch(b)) for b in batches]
    reduce_key = _reduce_key(proj.name, batch_keys) if batch_keys else None
    version = await next_version(project_id)

    async with async_session_maker() as db:
        row = ProjectSpec(
            project_id=project_id,
            version=version,
            status=ProjectSpecStatus.COMPLETED.value,
            spec_markdown=spec_markdown,
            change_log=change_log,
            based_on_ticket_ids=ticket_ids,
            ticket_count=len(tickets),
            source_hash=reduce_key,
            model="imported",
            # v2(screen) 증분 기준 복원 — 이게 있어야 다음 생성이 전체 재조사 없이 증분을 탄다.
            kind=kind if kind in ("ticket", "screen") else "ticket",
            source_data=source_data if kind == "screen" else None,
            last_surveyed_commit=last_surveyed_commit if kind == "screen" else None,
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        logger.info("[ProjectSpec] Imported spec into project %s as v%s (id=%s)", project_id, version, row.id)
        return row.id
