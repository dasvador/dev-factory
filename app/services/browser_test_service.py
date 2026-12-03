"""Browser-based E2E verification service using Playwright MCP.

Automatically tests deployed dev apps via Claude CLI + Playwright MCP,
finds bugs, and creates bug tickets for auto-fix cycle.

Flow:
  Scheduler (10min) → find eligible projects → Claude + Playwright MCP → parse bugs
  → completed checks + acceptable bug disposition: mark verified
  → observed bugs: create bug tickets even when testing is incomplete
  → invalid/incomplete report: retain evidence and retry within the durable budget
"""

import asyncio
import json
import logging
import os
import re
import signal
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Set

from zoneinfo import ZoneInfo

from app.core import workspace_paths
from app.services.browser_feature_map import FALLBACK_CHECK, load_feature_plan, select_features
from app.services.browser_test_report import (
    BrowserTestResultError, REPORT_INSTRUCTIONS, parse_report, required_checks,
)

logger = logging.getLogger(__name__)


# Per-project E2E login credentials. Gitignored — lives only in the server's
# data/ dir. The Browser Test logs in with these through the app UI instead of
# reverse-engineering auth or writing to the DB. Shape:
#   {"<project_id>": {"email": "...", "password": "..."}}
_BROWSER_TEST_CREDS_PATH = (
    Path(__file__).resolve().parent.parent.parent / "data" / "browser_test_credentials.json"
)


def _load_test_credentials(project_id: int):
    """Return (email, password) for a project's E2E test account, or None."""
    try:
        data = json.loads(_BROWSER_TEST_CREDS_PATH.read_text(encoding="utf-8"))
        c = data.get(str(project_id)) or {}
        if c.get("email") and c.get("password"):
            return c["email"], c["password"]
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("[BrowserTest] failed to read test credentials: %s", e)
    return None

# ⚠️ 여기에 타임아웃 상수를 두지 않는다. 예전에 `BROWSER_TEST_TIMEOUT = 1800` 이
# 있었는데 **어디서도 참조되지 않는 죽은 상수**였고, 값마저 실제와 달랐다. 실제 상한은
# `claude_service._get_phase_watchdog` 의 phase 기본값이다 —
# `browser_test_diff` = 2700s, `browser_test_full` = 5400s (idle 감지는 꺼져 있어서
# 에이전트가 멈춰도 이 상한을 통째로 채운다). 실측(2026-08-14 #70): 18:21:44 시작 →
# 로그인 화면에서 26분 무동작 → 19:06:47 `phase timeout after 2700s`. 이때 30분으로
# 알고 이 상수를 고쳤다면 아무 일도 일어나지 않는다. 상한을 바꾸려면 그 phase 기본값을
# 바꿔라.
MAX_CONCURRENT_TESTS = 3

# Files the post-commit pipeline and other internal tooling write that
# don't represent production behavior. The diff-mode browser test skips
# any cycle whose diff contains only these files.
#
# ⚠️ 이 목록은 원래 브라우저 테스트의 diff 필터였지만, 지금은 **보안 성격의 보증**을
# 하나 더 지고 있다 — `code_review_service.gate_issues` 가 "테스트 파일은 지적의 근거로
# 쓸 수 없다"를 이 함수로 판정한다(테스트는 낡은 값을 그대로 단언하고 있을 수 있어서,
# `spec_code_verifier` 도 같은 이유로 테스트를 근거에서 뺀다). 여기서 빠뜨린 확장자는
# 곧 "테스트 파일을 운영 소스로 오인"이 되므로 넓게 잡는다.
_NON_PRODUCTION_PATH_PREFIXES = ("src/test/", "tests/", "test/")
# **디렉토리 이름 전체와 일치**할 때만 테스트로 본다. 부분문자열로 보면 `latest/`,
# `contests/`, `attest/`, `Note2e/` 같은 정상 디렉토리가 테스트로 오분류되고, 그러면
# 그 파일은 리뷰 근거로 쓸 수 없게 되어 정당한 지적이 조용히 기각된다.
_NON_PRODUCTION_DIR_SEGMENTS = frozenset({
    "test", "tests", "__tests__", "__mocks__", "spec", "e2e", "cypress", "fixtures",
})
_NON_PRODUCTION_FILENAMES = ("project_structure.md", "README.md", "CLAUDE.md")
_NON_PRODUCTION_SUFFIXES = (".test.ts", ".test.tsx", ".test.js", ".test.jsx",
                            ".test.mjs", ".spec.ts", ".spec.tsx", ".spec.js",
                            ".spec.jsx", ".spec.mjs", "_test.py", "_spec.rb")

# How far to walk back when last_tested_commit is NULL (first run). Bounded
# to keep the diff scope manageable while still skipping over cache-only
# commits the post-commit pipeline pushes on top of feature commits.
_FIRST_RUN_BASE_LOOKBACK = 10

# 버그 신고 형식 — 두 프롬프트(full/diff)가 공유한다.
#
# **관찰과 추측을 구조적으로 분리하는 것이 요점이다.** 예전 형식은 `title` +
# 자유텍스트 `description` 뿐이라 둘이 한 덩어리로 섞였고, 수정자는 그중 검증
# 가능한 것 — 즉 **추측** — 만 확인할 수 있었다. 추측이 틀리면 신고 전체를 기각했다.
#
# 실측(p90 2026-07-31): `/admin/accounts` 가 런타임에서 실제로 크래시했고
# (`(0, _client.buildQuery) is not a function`) E2E 는 그것을 정확히 관측했다.
# 그런데 신고문이 원인을 `api.ts` / `social-links.ts` / `unlinked-page.test.tsx` 로
# 지목했고 셋 다 틀렸다. 수정자는 그 인용들을 하나씩 반증한 뒤 "고칠 것 없음"으로
# 종결했다 — 관측은 사실이었는데도. 같은 일이 5시간 반 동안 19번 반복됐고,
# 실제 수정은 14시간 뒤 무관한 티켓의 부수효과로 이뤄졌다.
#
# 그래서 관측(URL·화면·콘솔 원문·실제 수행한 절차)은 필수 구조화 필드로 받고,
# 원인 추정은 선택 필드로 받아 **검증되지 않은 가설이라고 명시해서** 전달한다.
_BUG_OUTPUT_FORMAT = REPORT_INSTRUCTIONS


def _is_production_file(path: str) -> bool:
    normalized = (path or "").replace("\\", "/")
    if normalized.startswith(_NON_PRODUCTION_PATH_PREFIXES):
        return False
    # 마지막 조각은 파일명이므로 제외 — 디렉토리 이름만 본다.
    if any(seg in _NON_PRODUCTION_DIR_SEGMENTS for seg in normalized.split("/")[:-1]):
        return False
    if normalized in _NON_PRODUCTION_FILENAMES:
        return False
    if normalized.endswith(_NON_PRODUCTION_SUFFIXES):
        return False
    return True


def new_data_marker() -> str:
    """A short token unique to one browser-test run."""
    import secrets
    return f"e2e{secrets.token_hex(3)}"


def data_marker_section(marker: str) -> str:
    """Prompt rule: every text the agent enters carries the run's marker, so the cleanup deletes
    exactly the rows this run made (and never a person's rows created meanwhile)."""
    return (
        "\n\n## Test data marker (MANDATORY)\n"
        f"Every free-text value you TYPE when you create data must contain the marker `{marker}` — "
        f"titles, names, notes, messages (e.g. `Test {marker}`). Fields with a fixed format (email, "
        "phone, numbers, dates, codes) take a valid value as usual — never break a field's format "
        "for the marker. After the run the factory deletes exactly the rows whose text carries it. "
        "Never delete data that does not carry this marker — it may be a real person's.\n"
    )


class BrowserTestService:
    """Automated browser testing via Claude CLI + Playwright MCP."""

    # Alternative C: how many fix attempts a recurring [Browser Test] bug gets (each a
    # separate linked ticket, original=1) before it is parked for a human. Completed
    # tickets are never mutated — recurrences spawn new tickets to preserve history.
    MAX_FIX_VERIFY_ATTEMPTS = 3
    MAX_PARSE_FAILURES = 3
    _REPORT_ROOT = Path(__file__).resolve().parents[2] / "ai_outputs" / "browser_test_reports"

    # 한 프로젝트가 최근 창(ISSUE_WINDOW_HOURS) 안에 발행해 놓고 **아직 완료로 끝내지
    # 못한** [Browser Test] 티켓의 상한. 넘으면 새 신고를 발행하지 않는다.
    #
    # ── 무엇을 세는가 ──────────────────────────────────────────────────────────
    # 세는 대상은 "발행 건수"가 아니라 **완료로 끝나지 않은 발행**이다. 병리는 속도가
    # 아니라 **적체**다 — 고쳐지지 않는 신고를 계속 쌓는 것.
    #
    # ⚠️ CANCELED 도 반드시 센다. 말은 "취소됨"이지만 `_auto_cancel_stale_browser_test_
    # tickets` 가 매 사이클 FAILED → CANCELED 로 지우므로, 빼면 카운터가 매번 0 으로
    # 리셋되어 상한이 한 번도 발동하지 못한다. 그래서 정확한 표현은 "미해결"이 아니라
    # **"완료로 끝나지 않은 발행"** 이다.
    #
    # ⚠️ **"열려 있는 건수"로 세면 안 된다.** p90 은 하룻밤에 같은 버그로 19건을 발행했는데
    # 그때 **열린 [Browser Test] 는 매 시점 0~1건**이었다 — 위 자동취소가 지웠기 때문이다
    # (그 함수는 이름과 달리 나이 조건이 없고, 자격 검사에서 `has_blocking_failure` 보다
    # 먼저 돈다). 실측 타임스탬프가 그 엔진이다: 19건 전부 생성 4~18분 뒤 `:X8:43` 에
    # 균일하게 취소됐다(사람이면 한 시점에 몰린다).
    #
    # ── 값 5의 근거 (30일 코퍼스 177건 재생, 발행 시점의 적체 분포) ─────────────
    #
    #     적체  0건에서 발행: 118회 ┐
    #     적체  1건에서 발행:  20회 │ 정상 운영
    #     적체  2건에서 발행:  13회 │
    #     적체  3건에서 발행:   7회 │
    #     적체  4건에서 발행:   2회 ┘
    #     ─────────────────────────── 절벽
    #     적체  5건에서 발행:   2회 ┐
    #     적체  6~20건에서 발행: 각 1회 │ **전부 같은 한 사건**(p90 buildQuery 밤,
    #                                  │ 적체가 5 → 20 으로 단조 증가)
    #                                  ┘
    # 정상 운영은 적체 4까지만 간다. 5 부터는 이 코퍼스에서 파일업 하나뿐이다.
    #
    # ⚠️ **여유는 1 이다.** 위 표는 30일 창이라 적체 4가 2회로만 보이지만, 전 기간(575건)
    # 으로 넓히면 **48회**이고 그중 **46회가 p64 AI Rescue 한 프로젝트**다(2026-04-08~09,
    # 74건 발행, COMPLETED 70 / CANCELED 4). 즉 **건강한 프로젝트가 적체 4 에 46회 앉아
    # 있었다** — 이 상한이 보호하려는 바로 그 형태다.
    #
    # 원인이 이 카운터의 성질을 드러낸다: **끝내 완료되지 않은 4건이 24시간 창의 영구
    # 바닥이 된다.** 다른 것을 아무리 고쳐도 그 4는 안 빠진다. 그래서 카운터는 "속도"가
    # 아니라 **바닥 + 진행분**이고, 바닥이 4면 실제 여유는 1 뿐이다.
    #
    # 구체적 오탐: 건강한 프로젝트가 하루에 **못 고치는 버그 5개**를 만나면, 나머지를 전부
    # 고치고 있어도 그 뒤 24시간 새 신고가 멈춘다.
    #
    # 값을 올리는 것으로는 못 푼다 — 6 으로 올리면 p90 파일업이 13건 더 나간 뒤에야 걸린다.
    # 다음 사람이 이 절충을 알고 판단하도록 여기 적어 둔다.
    #
    # ⚠️ **옛 근거(달력일 발행 건수 분포)는 폐기됐다.** PR #198 은 "일별 8건 이상 = 파일업"
    # 으로 보고 `일수 11/5/7/3/6/2/0/3/1/2/1` 에서 "7건인 날이 0개"를 근거로 삼았는데,
    # 그 분류가 파일업 탐지기가 아니었다. 그 기준의 9일을 결과 형태로 갈라 보면:
    #
    #     p90 20건 (CANCELED 19)  ← 진짜 파일업
    #     p91  8건 (CANCELED  6)  ← 진짜 파일업
    #     p90 11건 (COMPLETED 10) ┐
    #     p80 10건 (COMPLETED 10) │ 버그를 많이 찾아 **많이 고친 날**.
    #     p91 10건 (COMPLETED 10) │ 막았어야 할 이유가 없다.
    #     p91  9건 (COMPLETED  9) │
    #     p80  8건 (COMPLETED  7) │
    #     p90  8건 (COMPLETED  7) │
    #     p90  8건 (COMPLETED  7) ┘
    #
    # 발행 레이트로 세면 그 7일까지 같이 막는다 — 재생 실측으로 **실제로 완료된 신고를
    # 32건** 막았다. 적체로 세면 같은 코퍼스에서 그 부수 피해가 **1건**이 된다.
    #
    # ── 알고 남긴 구멍 ────────────────────────────────────────────────────────
    # **완료형 파일업은 이 상한에 안 걸린다** — AI 가 매번 "고쳤다"고 완료하는데 버그는
    # 계속 재발하고, 제목이 매 사이클 달라 재발 탐지도 안 되는 형태. 지금 코퍼스엔 없지만
    # 원리적으로 가능하다. 그때 남는 방어는 재발 카운터(`_count_prior_attempts`)뿐인데,
    # 그건 p90 19건을 8그룹으로 쪼갠 전력이 있다. 막으라는 게 아니라 **안 막힌다는 것을
    # 알고 있으라**는 뜻이다.
    #
    # 상한은 **자연 해제된다** — 창이 흘러가거나 앞선 신고가 완료되면 예산이 돌아온다.
    # 오래된 실패 하나가 검수를 영구히 멈춰 prod 게이트를 닫아버린 전례(#118)를 만들지
    # 않기 위한 성질이다.
    MAX_UNRESOLVED_IN_WINDOW = 5
    ISSUE_WINDOW_HOURS = 24

    def __init__(self):
        self.claude_cmd = shutil.which("claude") or "claude"
        self._testing_project_ids: Set[int] = set()
        self._active_processes: Dict[int, asyncio.subprocess.Process] = {}
        self._semaphore = asyncio.Semaphore(MAX_CONCURRENT_TESTS)
        # Strong refs so the loop doesn't GC deploy-triggered runs mid-test.
        self._deploy_trigger_tasks: Set[asyncio.Task] = set()
        # 마지막 자격 판정에서 그 프로젝트가 걸린 게이트. **쓰는 쪽은 배포 트리거뿐이지만
        # 채우는 쪽은 스케줄러 스캔도 마찬가지다** — 10분 주기 스캔도 같은
        # `_get_eligible_projects` 를 지나므로 여기 값을 갱신한다. 트리거는 자기 실행
        # 직전에 자기 프로젝트 항목을 지워서 지난 사이클 사유를 물려받지 않는다.
        # 크기는 프로젝트 수만큼만 커진다. 값은 (사유, benign) — benign=False 는
        # "사람이 볼 만한 상태"라는 뜻이다.
        self._skip_reasons: Dict[int, tuple] = {}
        # 기능 지도 형식 오류 알림을 이미 보낸 (프로젝트 → 지도 blob). 같은 지도 내용엔 한 번만 알린다.
        self._map_alerted: Dict[int, str] = {}
        # `_probe_stall` 이 이번 사이클에 잰 dev 도메인 도달성. 아래 자격 게이트가
        # 재사용한다 — 다시 부르면 HTTP 호출도 WARNING 로그도 두 번씩 난다.
        self._domain_ok: Dict[int, bool] = {}

    async def _run_browser_test_phase(
        self,
        *,
        project_id: int,
        mode: str,
        prompt: str,
        mcp_config_path: str,
    ) -> Optional[str]:
        from .claude_service import claude_service

        phase_name = "browser_test_diff" if mode == "diff" else "browser_test_full"
        response, phase_result = await claude_service._run_text_phase_via_pty(
            phase_name=phase_name,
            prompt=prompt,
            model="sonnet",
            # Drives a browser over MCP against a deployed URL; Bash/Write/Edit are
            # disallowed below and the MCP config is an absolute temp path, so nothing
            # here reads the repo — it was only paying the ancestor-CLAUDE.md tax.
            cwd=workspace_paths.prompt_only_cwd(),
            session_key=f"browser_test:{project_id}:{mode}",
            metadata={"project_id": project_id, "mode": mode},
            # Browser-only: forbid shell/file-mutation tools so the test can't
            # reverse-engineer auth via the DB (decode creds, hash passwords,
            # INSERT/UPDATE users) — the path that made one run spend ~20min in
            # MySQL. It must authenticate through the app UI instead.
            extra_args=["--mcp-config", mcp_config_path,
                        "--disallowedTools", "Bash", "Write", "Edit", "NotebookEdit"],
            empty_fallback="",
        )
        if phase_result.status != "success" or not response:
            logger.warning(
                "[BrowserTest] PTY phase failed for project #%d (mode=%s, session=%s, status=%s, reason=%s)",
                project_id,
                mode,
                phase_result.session_id,
                phase_result.status,
                phase_result.failure_reason,
            )
            return None
        return response

    # ========== Scheduler Entry Point ==========

    async def run_once(self, only_project_id: Optional[int] = None) -> int:
        """Called by scheduler every 10 minutes. Find and test eligible projects.

        Returns the number of projects **dispatched** to `_test_project` — the
        post-deploy trigger logs it, because "the trigger fired" and "a test
        actually started" are different claims and only the second one is worth
        anything (a run that dies on a gate is silent otherwise). Note dispatched
        ≠ completed: `_test_project` still has its own early returns (diff build
        failure, empty diff scope).

        `only_project_id` narrows the scan to one project — used by
        `trigger_after_deploy` so a freshly deployed app is tested immediately
        instead of waiting out the polling interval. The eligibility rules
        themselves are unchanged: the filter only decides WHICH project is
        considered, never whether it qualifies.
        """
        from app.services.deploy_mode import browser_test_target, disabled_reason
        if browser_test_target() is None:
            # Remote mode with Coolify switched off: no dev app anywhere to test. (Local
            # mode tests the local deployments — `_get_eligible_projects`.)
            logger.debug("[BrowserTest] skipped: %s", disabled_reason())
            return 0
        try:
            projects = await self._get_eligible_projects(only_project_id=only_project_id)
            if not projects:
                return 0

            logger.info("[BrowserTest] Found %d eligible project(s)", len(projects))

            tasks = []
            for p in projects:
                project_id, project_name, dev_url, description = p[0], p[1], p[2], p[3]
                repo_url = p[4] if len(p) > 4 else ""
                repo_branch = p[5] if len(p) > 5 else ""
                last_tested_commit = p[6] if len(p) > 6 else None
                tasks.append(self._test_project(
                    project_id, project_name, dev_url, description,
                    mode="diff",
                    repo_url=repo_url,
                    repo_branch=repo_branch,
                    last_tested_commit=last_tested_commit,
                ))

            await asyncio.gather(*tasks, return_exceptions=True)
            return len(tasks)

        except Exception as e:
            logger.error("[BrowserTest] run_once failed: %s", e)
            return 0

    def trigger_after_deploy(self, project_id: int) -> None:
        """**티켓 파이프라인** dev 배포가 응답하기 시작한 직후 그 프로젝트만 즉시 검수한다.

        ⚠️ **이건 폴링 주기를 줄이는 것과 다르다.** 10분 주기를 짧게 잡으면 자격 스캔도,
        실패 루프에서 타는 opus 도 같은 배수로 늘어난다(어제 #70 은 같은 이유로 14회 연속
        실패했다). 여기서 없애는 건 **앱이 이미 떠 있는데 다음 tick 을 기다리는 유휴 시간**
        뿐이라, 검수 횟수는 그대로고 시작만 앞당겨진다.

        실측(2026-08-12, project 70, 배포완료→검수완료 6회): 전파 3분 35초 + **유휴 5분
        33초** + 실행 7분 04초 = 16분 11초. 유휴가 전체의 34% 이고, 그게 이 함수가 걷어내는
        몫이다(#3290 은 10:33:19 에 이미 살아 있었는데 10:41:41 에 시작했다).

        호출부는 `deploy_warmup_service` — 배포가 `finished` 인 것을 확인하고 `/api/health`
        가 실제로 응답한 뒤라, "떴다"의 판정이 워밍업과 한 곳에서 나온다.

        ⚠️ **켜는 쪽은 배포 경로가 명시적으로 정한다**(`spawn_warmup(trigger_browser_test=)`,
        기본 False). 워밍업은 티켓 파이프라인(dev)과 수동 `/api/deploy/trigger`(dev·rc)가
        같이 쓰는데, **자격이 있는 건 파이프라인뿐**이다:

        - **rc 는 PROD RDS 를 쓴다** — 거기서 E2E 가 돌면 운영 데이터에 테스트 행이 들어간다.
        - **수동 dev 배포는 사람이 그 앱을 만지러 가는 순간이다.** `_cleanup_test_data` 는
          `DELETE ... WHERE id > 스냅샷` 이라 사람이 만든 행과 테스트 행을 구분하지 못하고,
          2026-08-10 낮 스윕이 실제로 가입 계정을 지웠다(복구 불가). 그 스윕을 사람의 클릭에
          직접 묶을 이유가 없다 — 게다가 위 실측 6회는 **전부 파이프라인 경로**라 수동 경로에
          걸린 이득은 0이다.

        그래서 판정을 `environment` 문자열로 하지 않는다. 문자열이면 "모든 호출부가 값을
        올바르게 넘긴다"에 안전이 걸리고, 인자를 잊은 미래의 호출부는 **켜진 채로** 태어난다.
        불리언 기본값 False 면 잊은 호출부는 꺼진 채로 태어난다.

        자격 판정은 **`run_once` 와 완전히 같은 경로**를 탄다 — 미검수 여부, 진행 중 티켓,
        차단 실패, 배포 커밋 일치, 도메인 도달성까지 그대로다. 즉 이 트리거는 순서를 앞당길
        뿐 아무 게이트도 우회하지 않는다.

        ⚠️ **중복 실행은 "슬롯이 남아 있는 한" 불가능하다.** `_test_project` 는 세마포어를
        잡은 뒤 `_testing_project_ids` 를 검사·추가하는데 그 사이에 await 가 없다 — 그래서
        동시 진입은 막힌다. 다만 `MAX_CONCURRENT_TESTS`(3) 가 포화면 두 번째 코루틴은
        acquire 에서 yield 하고, 깨어났을 때 첫 실행이 이미 `finally` 에서 discard 한 뒤라면
        같은 프로젝트를 한 번 더 돈다. 실해는 "검수 1회 더"라 막지 않았다.
        """
        try:
            task = asyncio.create_task(self._run_after_deploy(project_id))
            self._deploy_trigger_tasks.add(task)
            task.add_done_callback(self._deploy_trigger_tasks.discard)
        except RuntimeError:
            # No running event loop (e.g. synchronous test context) — the scheduled
            # job still covers this project on its next tick.
            pass

    async def _note_query_stage_skip(self, db, project_id: int) -> None:
        """자격 **쿼리**에서 빠진 이유를 기록한다(루프에 들어오지 못한 프로젝트).

        PK 조회 한 번이고, 배포 트리거 경로에서 그 프로젝트가 후보에 없을 때만 돌다.
        "쿼리 조건에 안 맞는다"로 뭉뚱그리지 않는 이유: 셋 중 어느 것이냐가 대응을
        가른다 — `is_verified` 는 정상(앞선 검수가 이 배포를 이미 덮었다)이고,
        비활성/비-web 은 트리거가 애초에 오지 말았어야 할 프로젝트다.
        """
        from app.models import Project
        from sqlalchemy import select

        try:
            row = (
                await db.execute(select(Project).where(Project.id == project_id))
            ).scalar_one_or_none()
        except Exception:  # noqa: BLE001 — 사유 조회 실패가 판정을 바꾸지 않는다
            row = None

        if row is None:
            self._note_skip(project_id, "프로젝트를 찾을 수 없다", benign=False)
        elif getattr(row, "is_verified", False):
            self._note_skip(project_id, "이미 검수완료 — 앞선 검수가 이 배포를 덮었다")
        elif not getattr(row, "is_active", True):
            self._note_skip(project_id, "비활성 프로젝트", benign=False)
        elif getattr(row, "project_type", None) != "web":
            self._note_skip(
                project_id,
                f"web 프로젝트가 아니다(project_type={getattr(row, 'project_type', None)})",
                benign=False,
            )
        else:
            self._note_skip(project_id, "자격 쿼리 대상이 아니다", benign=False)

    async def _probe_stall(self, project, app_uuid: Optional[str], dev_ip: str) -> None:
        """이 프로젝트의 검수가 **구조적으로** 막혀 있는지만 본다(자격 판정과 무관).

        `e2e_stall_monitor` 에 쓰는 곳은 **여기와 `deploy_warmup_service._report_stall_now`
        둘뿐**이고, 그 둘은 서로 다른 시점에 돈다(이쪽은 10분 주기 관측, 저쪽은 재배포를
        다 쓴 순간). 검수 게이트 쪽에서는 여기가 유일한 기록자여야 한다 — 상태 키 하나를
        게이트 여러 곳에서 쓰면 한쪽이 다른 쪽의 알림을 조용히 지운다(배포 정체를 알린
        직후 도메인 판정이 "안 막혔다"로 덮는 식). 그래서 배포 상태와 도메인 도달성을
        **여기서 순서대로** 판정하고, 도메인 결과는 아래 게이트가 재사용하도록 이번
        사이클 동안 캐시한다.

        ⚠️ 여기서 보는 배포 상태는 **종결 여부뿐**이고 커밋 일치는 보지 않는다.
        `deployed != HEAD` 는 티켓이 연달아 들어올 때 정상적으로 생기고 저절로 풀리는
        상태라, 그걸 정체로 세면 평소 운영이 알림이 된다(`_note_skip(benign=True)` 와
        같은 판단). 여기서 세는 것은 **사람이 개입하지 않으면 안 풀리는 것**뿐이다.
        """
        from app.services.cd_client_service import dev_app_origin
        from app.services.coolify_service import CoolifyService, coolify_service
        from app.services.e2e_stall_monitor import (
            REASON_DEPLOY_FAILED,
            REASON_DEPLOY_UNRESOLVED,
            REASON_DOMAIN_UNREACHABLE,
            e2e_stall_monitor,
        )

        try:
            if not app_uuid:
                return  # 앱을 모르면 배포 상태도 모른다 — 없는 사실로 알림을 만들지 않는다.

            deployment = await coolify_service.get_latest_deployment(app_uuid)
            status = ((deployment or {}).get("status") or "").lower()
            if status and status != "finished":
                detail = {
                    "배포": f"{(deployment or {}).get('finished_at') or (deployment or {}).get('created_at') or ''}"
                            f" · 커밋 {(deployment or {}).get('commit') or '?'}",
                    "상태": status,
                    "영향": "dev 앱은 직전 성공 버전이 계속 서비스 중 · prod 배포 게이트는 닫힌 상태",
                }
                await e2e_stall_monitor.report(
                    project.id, project.name, blocked=True,
                    reason=REASON_DEPLOY_FAILED if status == "failed" else REASON_DEPLOY_UNRESOLVED,
                    detail_lines=detail,
                )
                return

            domain = (project.dev_domain or "").strip()
            if domain:
                port = CoolifyService.dev_port(project.id)
                url = dev_app_origin(project.dev_domain, dev_ip, port)
                ok = await self._is_dev_url_serving(project.id, url)
                self._domain_ok[project.id] = ok
                if not ok:
                    await e2e_stall_monitor.report(
                        project.id, project.name, blocked=True,
                        reason=REASON_DOMAIN_UNREACHABLE, detail_lines={"주소": url},
                    )
                    return

            await e2e_stall_monitor.report(project.id, project.name, blocked=False)
        except Exception as e:  # noqa: BLE001 — 관측이 검수를 깨면 안 된다
            logger.debug("[BrowserTest] stall probe 실패 #%s: %s", project.id, e)

    async def _hold_for_feature_map(self, project_id: int, project_name: str, plan) -> None:
        """Skip this run: an invalid feature map makes verification impossible — no model run, no
        retry strike. The map is the repository's to fix, so alert once per map content (blob),
        naming the file and the parse error. Keyed by the blob, not the branch HEAD: unrelated
        commits on top of a still-broken map must not re-alert (review)."""
        from app.services.browser_feature_map import MAP_PATH

        commit = (plan.source_commit or "")[:7] or "?"
        logger.warning("[BrowserTest] Project #%d: invalid feature map at %s (%s) — holding "
                       "verification until the map is fixed", project_id, commit, plan.detail)
        key = plan.map_blob or plan.detail
        if self._map_alerted.get(project_id) == key:
            return
        from app.services.telegram_alert_service import telegram_alert_service
        sent = await telegram_alert_service.send(
            f"⚠️ {project_name} (#{project_id}) 기능 지도 형식 오류 — 자동 브라우저 검수 보류\n"
            f"{MAP_PATH} (커밋 {commit}): {plan.detail}\n"
            "지도가 잘못되면 검수를 통과시킬 수 없어 브라우저를 돌리지 않습니다. "
            "지도를 고쳐 커밋하면 다음 주기에 자동 검수가 재개됩니다."
        )
        if sent:
            self._map_alerted[project_id] = key

    def _note_skip(self, project_id: int, reason: str, benign: bool = True) -> None:
        """이 프로젝트가 걸린 게이트를 기록한다(배포 트리거의 헛방 로그용).

        `benign=True` 는 **정상 운영에서 흔히 일어나는** 스킵이다 — 티켓이 연달아 들어오면
        앞선 배포는 뜰 때쯤 이미 낡은 커밋이 되고, 그걸 검수하면 오탐이 난다. 실측
        (2026-08-12 13:29~13:57, 티켓 4건 연속): 트리거 4회 중 2회가 이 경우였다.
        `benign=False` 는 사람이 볼 만한 상태(도메인 미도달, Coolify 상태 이상)다.
        """
        self._skip_reasons[project_id] = (reason, benign)

    async def _run_after_deploy(self, project_id: int) -> None:
        """`run_once` 는 자기 예외를 전부 삼키므로(위 except) 여기서 또 감싸지 않는다."""
        logger.info(
            "[BrowserTest] Deploy-triggered run for #%d (skipping the poll wait)",
            project_id,
        )
        self._skip_reasons.pop(project_id, None)   # 지난 사이클의 사유를 물려받지 않는다
        started = await self.run_once(only_project_id=project_id)
        if started:
            return

        # 트리거가 발화한 것과 검수가 시작된 것은 다른 사실이다. 이 줄이 없으면 게이트에
        # 걸려 아무 일도 안 난 경우가 성공과 구분되지 않는다.
        #
        # ⚠️ **레벨은 사유가 정한다.** 헛방의 대부분은 정상이다(실측: 25분간 3회 중 2회,
        # 둘 다 "앞선 배포가 이미 낡은 커밋"). 그걸 전부 WARNING 으로 올리면 진짜 이상한
        # 상태 — 도메인이 안 뜬다, Coolify 가 running 이 아니다 — 가 같은 색으로 묻힌다.
        # 사유를 모르는 경우도 WARNING 인데, 그건 새 게이트가 기록 없이 추가됐다는 신호라
        # 사람이 봐야 한다.
        reason, benign = self._skip_reasons.get(project_id, (None, False))
        logger.log(
            logging.INFO if benign else logging.WARNING,
            "[BrowserTest] Deploy-triggered run for #%d started nothing: %s "
            "(10분 주기 폴링이 다음 tick 에 다시 본다)",
            project_id,
            reason or "사유 미기록 — 게이트가 사유를 남기지 않았다",
        )

    # ========== Eligible Project Discovery ==========

    async def _get_eligible_projects(
        self, only_project_id: Optional[int] = None
    ) -> List[tuple]:
        """Find projects eligible for browser testing."""
        from app.models import async_session_maker, Project, Ticket
        from app.models.ticket import TicketStatus
        from app.services.cd_client_service import dev_app_origin
        from app.services.coolify_service import coolify_service, CoolifyService
        from app.services.deploy_mode import browser_test_target
        from app.services.failure_gate import has_blocking_failure
        from app.services.file_storage_service import FileStorageService
        from sqlalchemy import select, func, and_

        # ⚠️ 이번 사이클의 도달성 판정만 남긴다. 안 비우면 프로브가 early-return 하거나
        # 죽은 뒤에도 게이트가 **직전 사이클 값**으로 통과시킨다.
        self._domain_ok.clear()
        # 로컬 모드(`CD_MODE=local`): 대상은 Coolify dev 앱이 아니라 티켓 파이프라인이 이
        # 호스트에 띄운 로컬 배포(`local_deployments`)다. 자격 게이트는 아래 같은 루프를
        # 그대로 탄다 — Coolify 에만 있는 것(정체 프로브, app_uuid, dev 도메인)만 빠지고
        # "최신 커밋이 배포됐다"는 배포 기록의 커밋으로 판정한다.
        local = browser_test_target() == "local"
        local_apps: Dict[int, dict] = {}
        dev_ip = ""
        if not local:
            # ⚠️ 쿼리보다도 **앞선** early return 이다 — 여기서 사유를 안 남기면 트리거는
            # "사유 미기록"(= 사유를 안 남기는 새 게이트가 생겼다는 신호)을 찍는다. 원인은
            # 설정 누락인데 문구는 코드 결함을 가리키게 된다(#215 리뷰 잔가지 2).
            dev_ip = FileStorageService().get_setting("dev_server_ip") or ""
            if not dev_ip:
                if only_project_id is not None:
                    self._note_skip(
                        only_project_id, "dev_server_ip 설정이 비어 있다", benign=False
                    )
                return []

        eligible = []

        try:
            dev_running = set()
            dev_app_uuid: Dict[int, str] = {}
            if local:
                from app.services.local_deploy_service import local_deploy_service
                local_apps = await local_deploy_service.serving_apps()
                dev_running = set(local_apps)
            # Batch fetch all Coolify apps
            all_apps = [] if local else await coolify_service.list_project_apps()
            for app in all_apps:
                if not isinstance(app, dict):
                    continue
                name = app.get("name", "")
                status = app.get("status", "")
                if name.startswith("jang2su-dev-p") and status.startswith("running"):
                    try:
                        pid = int(name.replace("jang2su-dev-p", ""))
                        dev_running.add(pid)
                        uuid = app.get("uuid", "")
                        if uuid:
                            dev_app_uuid[pid] = uuid
                    except ValueError:
                        pass

            if not dev_running:
                # 알파는 dev 앱이 여러 개라 드문 경로지만, 걸리면 Coolify 조회 실패거나
                # dev 앱이 전부 죽은 상태다 — 어느 쪽이든 사람이 볼 일이다. (사유는 트리거
                # 경로에서만 남는다 — 폴링에서 로컬 배포가 하나도 없는 건 평상시다.)
                if only_project_id is not None:
                    self._note_skip(
                        only_project_id,
                        "떠 있는 로컬 배포가 하나도 없다" if local
                        else "running 상태인 Coolify dev 앱이 하나도 없다",
                        # only_project_id = 방금 성공한 배포의 트리거 — 거기서 앱이 안 보이면
                        # 정상이 아니다(호스트 이름이 바뀌었거나 앱이 곧바로 죽었다)
                        benign=False,
                    )
                return []

            async with async_session_maker() as db:
                result = await db.execute(
                    select(Project).where(
                        and_(
                            Project.is_active == True,
                            Project.is_verified == False,
                            Project.project_type == "web",
                        )
                    )
                )
                projects = result.scalars().all()

                # ⚠️ **자격 판정은 루프에서만 하는 게 아니다** — 위 `select` 자체가
                # `is_active` / `is_verified == False` / `project_type == 'web'` 로 이미
                # 거른다. 거기서 빠진 프로젝트는 루프에 들어오지 않으므로 `_note_skip` 을
                # 부를 자리가 없고, 트리거는 그 침묵을 "사유 미기록"(= 사유를 안 남기는 새
                # 게이트가 생겼다는 신호)으로 읽는다. 즉 **결함이 없는 상황을 결함으로
                # 가리킨다**. 도달 경로가 실제로 있다: 앞선 폴링 검수가 파이프라인의
                # `is_verified=False` 리셋보다 뒤에 통과하면 트리거 시점엔 True 이고,
                # 그 검수가 이미 끝났으면 `_testing_project_ids` 그물에도 안 걸린다.
                # 그래서 여기서 먼저 채우고, 루프 게이트가 더 구체적인 사유로 덮어쓴다.
                if only_project_id is not None and not any(
                    p.id == only_project_id for p in projects
                ):
                    await self._note_query_stage_skip(db, only_project_id)

                for project in projects:
                    # Deploy-triggered run: consider only the project that just
                    # deployed. Every rule below still applies to it unchanged.
                    if only_project_id is not None and project.id != only_project_id:
                        continue

                    # Must have dev running
                    if project.id not in dev_running:
                        # 배포 직후 트리거에서 특히 헷갈리는 침묵이다 — 방금 /api/health
                        # 200 을 받았는데 Coolify status 가 아직 running 이 아닐 수 있다.
                        # 로컬은 배포하지 않은(또는 내려 둔) 프로젝트가 평상시다.
                        self._note_skip(
                            project.id,
                            "로컬 배포가 떠 있지 않다" if local
                            else "Coolify dev 앱이 아직 running 이 아니다",
                            benign=local and only_project_id is None,
                        )
                        continue

                    # Skip if already testing
                    if project.id in self._testing_project_ids:
                        self._note_skip(project.id, "이미 검수 중")
                        continue

                    # Auto-cancel stale [Browser Test] FAILED tickets before checking
                    await self._auto_cancel_stale_browser_test_tickets(db, project.id)

                    # ⚠️ **정체 판정은 자격 판정보다 먼저 한다.** 아래 게이트는 하나라도
                    # 걸리면 그 프로젝트를 건너뛰는데, 그중 "진행 중 티켓 N건"은 정상
                    # 운영에서 늘 걸린다. 정체 시계를 그 뒤에 두면, 배포가 계속 실패하면서
                    # 티켓도 계속 도는 조합에서 시계가 **영영 시작되지 않는다**. 2026-08-20
                    # 사고가 잡힌 것은 21:31 에 마지막 티켓이 끝나 큐가 비었기 때문이지
                    # 설계 덕이 아니다. 프로브는 자격을 바꾸지 않는다 — 관측만 한다.
                    if not local:
                        await self._probe_stall(project, dev_app_uuid.get(project.id), dev_ip)

                    # 진행 중인 작업이 있으면 건너뛴다 — 코드가 계속 바뀌는 중에 테스트하면
                    # 오탐이 난다. **FAILED 는 여기 넣지 않는다**: 실패한 티켓은 '진행 중'이
                    # 아니라 멈춰 있는 상태다.
                    active_count = await db.execute(
                        select(func.count(Ticket.id)).where(
                            and_(
                                Ticket.project_id == project.id,
                                Ticket.status.in_([
                                    TicketStatus.REGISTERED,
                                    TicketStatus.PROCESSING,
                                ])
                            )
                        )
                    )
                    active_n = active_count.scalar() or 0
                    if active_n > 0:
                        self._note_skip(project.id, f"진행 중 티켓 {active_n}건")
                        continue

                    # 실패 차단은 PR #118 이 정한 규칙 하나로 판정한다(app/services/failure_gate.py):
                    # 최신 완료 티켓보다 **새로운** 실패만 막는다. 예전에는 오래된 실패 한 건이
                    # 검수를 영구히 멈춰 `is_verified` 가 못 켜지고 prod 배포 게이트가 닫혀 있었다.
                    # park(`fix_unverified`)은 나이와 무관하게 항상 막는다 — 사람 호출이므로.
                    if await has_blocking_failure(db, project.id):
                        self._note_skip(project.id, "차단 중인 실패 티켓")
                        continue

                    # Verify the latest git commit is actually deployed and live.
                    # Prevents false positives when Browser Test runs during the
                    # deploy propagation window (new container still building).
                    if local:
                        live = await self._is_deployed_commit_head(
                            project.id, local_apps[project.id]["commit"],
                            project.repository_url, project.repository_branch,
                        )
                    else:
                        app_uuid = dev_app_uuid.get(project.id)
                        if not app_uuid:
                            self._note_skip(project.id, "Coolify app_uuid 를 모른다", benign=False)
                            continue
                        live = await self._is_latest_deploy_live(
                            project.id, app_uuid, project.repository_url, project.repository_branch
                        )
                    if not live:
                        # 사유는 `_is_latest_deploy_live` 가 이미 로그로 남긴다(커밋 불일치 /
                        # 배포 진행 중). 여기서는 트리거 한 줄에 실을 요약만 기록한다.
                        self._note_skip(project.id, "최신 배포가 아직 live 가 아니다")
                        continue

                    # 접속 origin 은 **배포가 NEXTAUTH_URL 로 박는 값과 같은 규칙**으로 고른다
                    # (`dev_app_origin` 한 함수). 앱의 csrf.ts 는 그 origin 의 host 만
                    # 신뢰하므로, 두 판단이 갈라지면 로그인이 통째로 403 이 된다.
                    # 로컬 앱은 배포가 NEXTAUTH_URL 로 `http://localhost:<port>` 를 박는다
                    # (`local_app_db.app_env`) — 같은 origin 으로 접속한다.
                    if local:
                        dev_url = local_apps[project.id]["url"]
                    else:
                        port = CoolifyService.dev_port(project.id)
                        dev_url = dev_app_origin(project.dev_domain, dev_ip, port)

                    # 도메인이 있는 앱은 **도메인으로만** 테스트한다 — 안 뜬다고 IP 로
                    # 내려가면 로그인이 막힌 채로 10분마다 opus 를 태우는 오늘의 실패
                    # 모드가 그대로 재현된다(실측 14회 / 약 2시간). 불확실하면 이번
                    # 사이클을 건너뛴다 — `_is_latest_deploy_live` 와 같은 fail-closed.
                    # 도달성은 `_probe_stall` 이 이번 사이클에 이미 재봤다 — 그 결과를 쓴다.
                    # 다시 부르면 HTTP 호출도 WARNING 로그도 두 번씩 난다.
                    # 기본값 **False** = fail-closed. 프로브가 재지 못했다면 "닿는다"가
                    # 아니라 "모른다"이고, 모르면 건너뛰는 것이 이 게이트의 원래 의미다
                    # (IP 폴백은 로그인 403 을 부른다). 배포가 아직 종결 전이라 프로브가
                    # 도메인을 재지 않은 경우는 바로 위 `_is_latest_deploy_live` 가 이미
                    # 막으므로 이 기본값 때문에 놓치는 정상 케이스는 없다.
                    # 로컬 앱에는 dev 도메인이 없다 — 클라우드 시절 값이 남아 있어도 무관하다.
                    if not local and (project.dev_domain or "").strip() and not self._domain_ok.get(
                        project.id, False
                    ):
                        self._note_skip(project.id, "dev 도메인에 닿지 않는다", benign=False)
                        continue

                    # Get project description from latest ticket
                    latest_ticket = await db.execute(
                        select(Ticket).where(Ticket.project_id == project.id)
                        .order_by(Ticket.created_time.desc()).limit(1)
                    )
                    ticket = latest_ticket.scalar_one_or_none()
                    description = ticket.description if ticket else project.name

                    eligible.append((
                        project.id,
                        project.name,
                        dev_url,
                        description,
                        project.repository_url or "",
                        project.repository_branch or "",
                        project.last_tested_commit,
                    ))

        except Exception as e:
            logger.error("[BrowserTest] Error finding eligible projects: %s", e, exc_info=True)

        return eligible

    # ========== Deploy Propagation Verification ==========

    async def _is_dev_url_serving(self, project_id: int, url: str) -> bool:
        """커스텀 dev 도메인이 실제로 응답하는지 확인한다(연결 가능 여부만).

        ⚠️ **HTTP 상태코드로 판정하지 않는다** — 실측상 dev 앱 7개 중 5개가 `/` 에서
        `307`(로그인 리다이렉트)을 주고, 401/403 도 정상이다. "앱이 살아 있다"의 반대는
        4xx/5xx 가 아니라 **연결이 안 되는 것**(DNS 미전파, Traefik 라우팅 없음, DNS-01
        인증서 미발급으로 인한 TLS 실패, 타임아웃)이다. 그래서 예외만 False 로 본다.
        """
        import httpx

        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
                await client.get(url)
            return True
        except Exception as e:  # noqa: BLE001 - 어떤 실패든 "닿지 않는다"로 본다
            logger.warning(
                "[BrowserTest] Skip #%d: dev domain %s not reachable (%s) — "
                "IP 폴백은 로그인 403 을 부르므로 이번 사이클을 건너뛴다",
                project_id, url, e,
            )
            return False

    async def _is_latest_deploy_live(
        self, project_id: int, app_uuid: str, repo_url: str, repo_branch: str
    ) -> bool:
        """Verify Coolify's latest deployment is finished AND matches repo HEAD.

        Protects Browser Test from hitting stale content during deploy propagation.
        Any uncertainty (API failure, missing data) → return False (skip, safe direction).
        """
        from app.services.coolify_service import coolify_service

        # Step 1: Latest deployment must exist and be finished
        try:
            deployment = await coolify_service.get_latest_deployment(app_uuid)
        except Exception as e:
            logger.info(
                "[BrowserTest] Skip #%d: get_latest_deployment failed: %s",
                project_id, e,
            )
            return False
        if not deployment:
            logger.info(
                "[BrowserTest] Skip #%d: no deployment info from Coolify",
                project_id,
            )
            return False

        status = (deployment.get("status") or "").lower()
        if status != "finished":
            logger.info(
                "[BrowserTest] Skip #%d: latest deploy status=%s (not finished)",
                project_id, status or "unknown",
            )
            return False

        deployed_commit = (deployment.get("commit_full") or "").strip()
        if not deployed_commit:
            logger.info(
                "[BrowserTest] Skip #%d: deployment has no commit hash",
                project_id,
            )
            return False

        # Step 2: Deployed commit must match remote branch HEAD (git ls-remote)
        return await self._is_deployed_commit_head(project_id, deployed_commit, repo_url, repo_branch)

    async def _is_deployed_commit_head(
        self, project_id: int, deployed_commit: str, repo_url: str, repo_branch: str
    ) -> bool:
        """The deployed commit is the branch's current HEAD (git ls-remote). Unknown → False."""
        if not deployed_commit:
            logger.info("[BrowserTest] Skip #%d: deployment has no commit hash", project_id)
            return False
        repo_head = await self._get_remote_head_commit(repo_url, repo_branch)
        if not repo_head:
            logger.info(
                "[BrowserTest] Skip #%d: could not read remote HEAD for %s@%s",
                project_id, repo_url, repo_branch,
            )
            return False

        if deployed_commit[:7] != repo_head[:7]:
            logger.info(
                "[BrowserTest] Skip #%d: deployed commit %s != repo HEAD %s",
                project_id, deployed_commit[:7], repo_head[:7],
            )
            return False

        return True

    async def _build_diff_context(
        self,
        project_id: int,
        repo_url: str,
        repo_branch: str,
        last_tested_commit: Optional[str],
        new_head_commit: str,
        *, full_scan: bool = False,
    ) -> Optional[Dict[str, object]]:
        """Build diff scope and load the feature map from the target commit.

        Returns dict with:
          - "file_list": List[str] — changed file paths
          - "diff_text": str — truncated diff content
          - "base_commit": str — commit compared against
          - "head_commit": str — current HEAD
          - "skip_reason": Optional[str] — if set, caller should skip the test entirely

        With full_scan, load all mapped scenarios without resolving a diff base.
        Returns None on Git/clone failure (diff callers skip; full callers block completion).
        """
        if not repo_url or not repo_branch or not new_head_commit:
            return None

        # Short-circuit when nothing has moved since the last verification.
        if not full_scan and last_tested_commit and last_tested_commit == new_head_commit:
            return {
                "file_list": [],
                "diff_text": "",
                "base_commit": last_tested_commit,
                "head_commit": new_head_commit,
                "skip_reason": "no new commits since last verification",
            }

        # Shallow-clone to a temporary directory to fetch the required history range
        tmp_dir = Path(tempfile.mkdtemp(prefix=f"btdiff_{project_id}_"))
        try:
            # Clone only the branch with enough history
            clone_proc = await asyncio.create_subprocess_exec(
                "git", "clone", "--quiet", "--branch", repo_branch, "--depth", "50",
                repo_url, str(tmp_dir / "repo"),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, clone_err = await asyncio.wait_for(clone_proc.communicate(), timeout=60)
            if clone_proc.returncode != 0:
                logger.warning(
                    "[BrowserTest] Project #%d diff clone failed: %s",
                    project_id, clone_err.decode(errors="replace")[:200],
                )
                return None

            repo_dir = tmp_dir / "repo"
            if full_scan:
                return {"head_commit": new_head_commit, "feature_plan": await load_feature_plan(
                    repo_dir, new_head_commit, [], mode="full"
                )}

            # Determine base commit:
            # - last_tested_commit if set (unshallow if not in the depth=50 clone)
            # - Otherwise walk back to find the most recent commit that touched
            #   a production file, so cache-only commits the post-commit
            #   pipeline pushes on top of feature commits don't shadow the
            #   feature change on a first run.
            if last_tested_commit:
                base_commit = last_tested_commit
                check_proc = await asyncio.create_subprocess_exec(
                    "git", "cat-file", "-e", base_commit,
                    cwd=str(repo_dir),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await check_proc.communicate()
                # Unshallow to get full history. Only a history we KNOW is complete may
                # say "the commit is not in it" — a failed fetch (network, auth) leaves the
                # clone shallow, and falling back then would silently shrink the diff to the
                # last production commit and mark everything between verified (review repro).
                if check_proc.returncode != 0 and await self._unshallow(repo_dir):
                    recheck = await asyncio.create_subprocess_exec(
                        "git", "cat-file", "-e", base_commit,
                        cwd=str(repo_dir),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    await recheck.communicate()
                    if recheck.returncode != 0:
                        # 전체 이력에도 없다 = 저장소를 옮겼다(2026-10 WooDangTT → 개인 저장소,
                        # memo-app 은 사본에서 복구해 이력이 다르다). 그대로 두면 diff 가
                        # "Invalid revision range" 로 실패해 **매 사이클 건너뛰고 영영 검수되지
                        # 않는다**(실측 #206). 첫 검수처럼 기준을 다시 잡는다.
                        logger.warning(
                            "[BrowserTest] Project #%d: last tested commit %s is not in the "
                            "repository's history (moved repo?) — treating as a first run",
                            project_id, base_commit[:7],
                        )
                        base_commit = await self._find_first_run_base(
                            repo_dir, new_head_commit, project_id
                        )
            else:
                base_commit = await self._find_first_run_base(
                    repo_dir, new_head_commit, project_id
                )

            # Get changed file list
            diff_range = f"{base_commit}..{new_head_commit}"
            name_proc = await asyncio.create_subprocess_exec(
                "git", "diff", "--name-only", "--no-renames", "-z", diff_range,
                cwd=str(repo_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            name_stdout, name_err = await asyncio.wait_for(name_proc.communicate(), timeout=30)
            if name_proc.returncode != 0:
                logger.warning(
                    "[BrowserTest] Project #%d diff --name-only failed: %s",
                    project_id, name_err.decode(errors="replace")[:200],
                )
                return None

            file_list = [f for f in name_stdout.decode(errors="replace").split("\0") if f]

            if not file_list:
                return {
                    "file_list": [],
                    "diff_text": "",
                    "base_commit": base_commit,
                    "head_commit": new_head_commit,
                    "skip_reason": "diff has no file changes",
                }

            # Check if only non-production files changed (tests, docs, project_structure)
            production_files = [f for f in file_list if _is_production_file(f)]
            if not production_files:
                return {
                    "file_list": file_list,
                    "diff_text": "",
                    "base_commit": base_commit,
                    "head_commit": new_head_commit,
                    "skip_reason": f"only non-production files changed ({len(file_list)} files: tests/docs/cache)",
                }

            # ⚠️ diff 는 **운영 파일로 한정**해서 만든다(`-- production_files`).
            # 종전에는 `_is_production_file` 을 "전부 비운영이면 사이클을 건너뛴다" 는
            # 게이트로만 쓰고, diff 내용에는 테스트 파일이 그대로 실렸다. 그래서 에이전트가
            # 화면이 아니라 **테스트 파일을 읽고** 버그를 판정하는 일이 생겼다.
            #
            # 실측(2026-08-03, #3124): 이미 삭제된 버튼(`.calBtn`)을 두고 "규칙이 사라졌다"고
            # 신고했고, 근거로 `src/test/design-tokens.test.ts` 의 정규식을 인용했다. 재현 절차에
            # "버튼을 확인하라" 고 써 놓고도 그 버튼은 DOM 에 없었다 — 화면을 보지 않았다는 뜻이다.
            # 게다가 그 테스트는 이미 정정된 뒤였다. 코드리뷰(`code_review_service`)는 처음부터
            # 거른 파일 목록으로만 diff 를 뜨는데, 여기만 그러지 않고 있었다.
            diff_proc = await asyncio.create_subprocess_exec(
                "git", "diff", "--stat", diff_range, "--", *production_files,
                cwd=str(repo_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            diff_stdout, _ = await asyncio.wait_for(diff_proc.communicate(), timeout=30)
            diff_stat = diff_stdout.decode(errors="replace")[:2000]

            return {
                # 프롬프트에 실리는 목록도 운영 파일만 — 테스트 파일 이름이 보이면
                # 에이전트가 그걸 근거 삼으려 한다.
                "file_list": production_files,
                "production_files": production_files,
                "feature_plan": await load_feature_plan(repo_dir, new_head_commit, production_files),
                "diff_text": diff_stat,
                "base_commit": base_commit,
                "head_commit": new_head_commit,
                "skip_reason": None,
            }

        except asyncio.TimeoutError:
            logger.warning("[BrowserTest] Project #%d diff context timeout", project_id)
            return None
        except Exception as e:
            logger.warning("[BrowserTest] Project #%d diff context error: %s", project_id, e)
            return None
        finally:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)

    @staticmethod
    async def _local_deployment(project_id: int) -> Optional[dict]:
        """In local mode, the project's serving deployment (url / commit / deployment_id /
        started_at) — None otherwise, `{}` when it is not up. Compared before/after a run to spot
        a redeploy (`started_at` is what changes on a same-commit redeploy — live repro)."""
        from app.services.deploy_mode import browser_test_target
        if browser_test_target() != "local":
            return None
        from app.services.local_deploy_service import local_deploy_service
        try:
            return (await local_deploy_service.serving_apps()).get(project_id) or {}
        except Exception as e:  # noqa: BLE001 - unknown is treated as "changed" below
            logger.warning("[BrowserTest] Project #%d: local deployment lookup failed: %s", project_id, e)
            return {"lookup_failed": True}

    @staticmethod
    async def _unshallow(repo_dir: Path) -> bool:
        """Fetch the full history. True when the clone now has (or already had) all of it."""
        proc = await asyncio.create_subprocess_exec(
            "git", "fetch", "--unshallow",
            cwd=str(repo_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=60)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            return False
        # a local-path clone ignores --depth, so it is already complete
        return proc.returncode == 0 or b"on a complete repository" in err

    async def _find_first_run_base(
        self,
        repo_dir: Path,
        head_commit: str,
        project_id: int,
        max_lookback: int = _FIRST_RUN_BASE_LOOKBACK,
    ) -> str:
        """Pick a first-run diff base that contains a real production change.

        On the first browser test cycle for a project ``last_tested_commit``
        is NULL, so the previous behaviour fell back to ``HEAD~1``. That
        misses the actual feature commit whenever the post-commit pipeline
        has pushed a cache-only commit (e.g. ``project_structure.md``) on
        top of it: the diff is reduced to the cache file and the test is
        marked verified without exercising the new code.

        Walk back up to ``max_lookback`` commits looking for the most recent
        commit whose tree-diff touches a production file. Use that commit's
        parent as the base so the resulting ``base..HEAD`` range covers the
        feature change. Fall back to ``HEAD~1`` if no production change is
        found in the lookback window.
        """
        log_proc = await asyncio.create_subprocess_exec(
            "git", "log", f"--max-count={max_lookback}", "--format=%H", head_commit,
            cwd=str(repo_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        log_stdout, _ = await asyncio.wait_for(log_proc.communicate(), timeout=15)
        commits = [c.strip() for c in log_stdout.decode(errors="replace").splitlines() if c.strip()]

        for commit in commits:
            files_proc = await asyncio.create_subprocess_exec(
                "git", "diff-tree", "--no-commit-id", "--name-only", "-r", commit,
                cwd=str(repo_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            files_stdout, _ = await asyncio.wait_for(files_proc.communicate(), timeout=15)
            files = [f.strip() for f in files_stdout.decode(errors="replace").splitlines() if f.strip()]
            if any(_is_production_file(f) for f in files):
                logger.info(
                    "[BrowserTest] Project #%d first-run base: parent of %s (production change found)",
                    project_id, commit[:8],
                )
                return f"{commit}~1"

        logger.info(
            "[BrowserTest] Project #%d first-run base: no production change in last %d commits, falling back to HEAD~1",
            project_id, max_lookback,
        )
        return f"{head_commit}~1"

    async def _get_remote_head_commit(self, repo_url: str, repo_branch: str) -> str:
        """Fetch the HEAD commit of a remote branch via `git ls-remote`. No clone."""
        if not repo_url or not repo_branch:
            return ""
        try:
            proc = await asyncio.create_subprocess_exec(
                "git", "ls-remote", repo_url, repo_branch,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
            if proc.returncode != 0:
                return ""
            line = stdout.decode(errors="replace").strip()
            return line.split()[0] if line else ""
        except asyncio.TimeoutError:
            return ""
        except Exception as e:
            logger.debug("[BrowserTest] git ls-remote failed: %s", e)
            return ""

    # ========== Test Single Project ==========

    async def _test_project(
        self,
        project_id: int,
        project_name: str,
        dev_url: str,
        description: str,
        mode: str = "diff",
        repo_url: str = "",
        repo_branch: str = "",
        last_tested_commit: Optional[str] = None,
    ):
        """Test a single project with Playwright MCP.

        mode:
          - "diff": Test only pages/flows affected by changes since last_tested_commit (default, fast)
          - "full": Test the entire app (slow, used by manual trigger)
        """
        async with self._semaphore:
            if project_id in self._testing_project_ids:
                return

            self._testing_project_ids.add(project_id)
            try:
                if mode != "full" and not await self._allow_parse_retry(project_id, project_name):
                    self._testing_project_ids.discard(project_id)
                    return
            except Exception:
                # An unreadable retry budget must not authorize another model run.
                logger.exception("[BrowserTest] Could not read retry state for project #%d", project_id)
                self._testing_project_ids.discard(project_id)
                return
            logger.info(
                "[BrowserTest] Starting test: %s (#%d) at %s [mode=%s]",
                project_name, project_id, dev_url, mode,
            )
            local_before = await self._local_deployment(project_id)

            # Update last_browser_test_time
            await self._update_test_time(project_id)

            # Resolve diff scope; full mode separately loads all mapped scenarios below.
            diff_context: Optional[Dict[str, object]] = None
            new_head_commit: str = ""
            if mode == "diff":
                new_head_commit = await self._get_remote_head_commit(repo_url, repo_branch)
                if not new_head_commit:
                    logger.info(
                        "[BrowserTest] Project #%d diff mode: could not read remote HEAD — skipping cycle",
                        project_id,
                    )
                    self._testing_project_ids.discard(project_id)
                    return
                diff_context = await self._build_diff_context(
                    project_id, repo_url, repo_branch, last_tested_commit, new_head_commit
                )
                if diff_context is None:
                    # Diff context failed to build (clone/git errors) — skip this cycle rather than
                    # fall back to a full scan. Next cycle will retry.
                    logger.info(
                        "[BrowserTest] Project #%d diff mode: diff context build failed — skipping cycle (will retry next)",
                        project_id,
                    )
                    self._testing_project_ids.discard(project_id)
                    return
                if diff_context.get("skip_reason"):
                    logger.info(
                        "[BrowserTest] Project #%d diff scope empty: %s — skipping test, marking verified",
                        project_id, diff_context["skip_reason"],
                    )
                    if new_head_commit:
                        await self._mark_verified(project_id, new_head_commit)
                    self._testing_project_ids.discard(project_id)
                    return

            if mode == "full" and repo_url and repo_branch:
                map_commit = await self._get_remote_head_commit(repo_url, repo_branch)
                diff_context = await self._build_diff_context(
                    project_id, repo_url, repo_branch, None, map_commit, full_scan=True
                )
            feature_plan = (diff_context or {}).get("feature_plan")
            if feature_plan is None:
                feature_plan = select_features(
                    [], (diff_context or {}).get("production_files", []), mode=mode,
                    status="unavailable" if repo_url else "not_configured",
                    detail="Repository feature map could not be resolved",
                )
            if feature_plan.status == "invalid":
                # ⚠️ 잘못된 지도는 지도를 고치는 커밋 전까지 그대로라 이 판은 통과가 불가능하다 — 브라우저를
                # 돌리지 않는다. 종전에는 돌려서 버그 없는 보고서를 '미완료'로 세었고, 3판(모델 실행 3회) 뒤
                # "검증 보고 해석 실패 또는 미완료"라는 엉뚱한 문구로 멈췄다(리뷰).
                # 읽기 실패(unavailable)는 보류하지 않는다 — 일시적이고, 수동 전체 검수(git 실패·브랜치 없음)가
                # `started` 를 돌려준 뒤 흔적 없이 사라지면 안 된다(리뷰 재현). 그쪽은 종전대로 돌린다.
                try:
                    await self._hold_for_feature_map(project_id, project_name, feature_plan)
                    await self._reset_test_time(project_id)
                finally:
                    self._testing_project_ids.discard(project_id)
                return

            mcp_config_file = None
            artifact_dir: Optional[Path] = None
            cleanup_snapshot: Optional[Dict[str, int]] = None
            # 이 판의 산출물을 남길 이유. None 이면 종전대로 버린다. 검수 통과(0건)만
            # None 으로 끝난다 — 나머지는 전부 사람이 다시 볼 수 있는 판이다.
            retain_reason: Optional[str] = None
            try:
                # Create MCP config.
                #
                # ⚠️ `--output-dir` 이 없으면 산출물이 **CLI 의 cwd**, 즉 모든 prompt-only
                # 단계가 공유하는 `_prompt_only` 에 떨어진다. 그 디렉토리는 비어 있어야만
                # 쓸모가 있다. 실측(2026-08-12, CLI 트랜스크립트 1,965세션):
                #   - 에이전트는 파일명을 **직접 짓는다**(`interview-section.png`,
                #     `weekly-plan-tab.png` …) — 고유 이름 225개 중 옛 정리 규칙
                #     (`screenshot*`/`snapshot*` 접두사)에 걸리는 건 **3개**뿐이었다.
                #   - 39건 중 18건은 파일명을 아예 안 넘겨 MCP 가 `.playwright-mcp/`
                #     **디렉토리**에 `page-*.png` + `page-*.yml` 로 쌓는다 — 최상위 파일만
                #     보던 옛 규칙은 이걸 통째로 지나쳤다.
                # 그래서 이름을 맞히려 하지 않고 **경로를 격리**한다: 실행 전용 디렉토리를
                # 주고 끝나면 통째로 지운다. 산출물은 실행 중 에이전트가 자기 눈으로 볼
                # 뿐(Read) 팩토리 코드가 사후에 읽는 곳이 없으므로 삭제해도 안전하다.
                artifact_dir = Path(tempfile.mkdtemp(
                    prefix=f"{self._ARTIFACT_DIR_PREFIX}{project_id}_"
                ))
                mcp_config = {
                    "mcpServers": {
                        "playwright": {
                            "command": "npx",
                            "args": [
                                "@playwright/mcp@latest", "--headless",
                                "--output-dir", str(artifact_dir),
                            ],
                        }
                    }
                }
                mcp_config_file = Path(tempfile.mktemp(suffix=".json", prefix="mcp_"))
                mcp_config_file.write_text(json.dumps(mcp_config))

                # Fetch existing bug titles to avoid duplicate reports
                existing_bug_titles = await self._get_existing_bug_titles(project_id)

                # Build prompt
                # This run's data marker: the agent puts it in every text it types, and the
                # cleanup below deletes only rows carrying it (see `_cleanup_test_data`).
                data_marker = new_data_marker()
                prompt = self._build_test_prompt(
                    project_id, project_name, dev_url, description, existing_bug_titles,
                    mode=mode, diff_context=diff_context,
                ) + feature_plan.prompt() + data_marker_section(data_marker)

                logger.info("[BrowserTest] Project #%d prompt size: %d bytes", project_id, len(prompt.encode("utf-8")))

                # Snapshot each data table's MAX(id) right before the E2E run so any
                # rows the test creates (e.g. a "テスト 太郎" elderly intake) can be
                # removed afterwards. Best-effort: None disables cleanup for this run.
                cleanup_snapshot = await self._snapshot_table_ids(project_id)
                if cleanup_snapshot is not None:
                    cleanup_snapshot["marker"] = data_marker

                report_context = {
                    "schema_version": 1, "run_id": artifact_dir.name,
                    "started_at": datetime.now(ZoneInfo("Asia/Seoul")).isoformat(),
                    "environment": "dev", "mode": mode, "dev_url": dev_url,
                    # Diff HEAD is the intended target, not independent proof of
                    # the running container. Full scans have no resolved target.
                    "target_commit": new_head_commit or None,
                    "base_commit": (diff_context or {}).get("base_commit"),
                    "required_checks": list(required_checks(mode)) + feature_plan.required_ids,
                    "feature_plan": feature_plan.record(),
                }
                result = await self._run_browser_test_phase(
                    project_id=project_id,
                    mode=mode,
                    prompt=prompt,
                    mcp_config_path=str(mcp_config_file),
                )
                # ⚠️ 로컬 재배포는 옛 앱을 **먼저 내리고** 클론·빌드한다(Coolify 는 새 컨테이너가
                # 뜬 뒤 교체). 검수(최대 30분) 도중 다음 티켓의 파이프라인이 재배포하면 에이전트는
                # 연결 거부를 보고 — 가짜 버그 티켓이나, 버그 없는 blocked 로 재시도 예산을 깎는다
                # (3회면 자동 검수 중지). 그 판은 **이 배포에 대한 관측이 아니므로** 버린다.
                if local_before is not None and await self._local_deployment(project_id) != local_before:
                    retain_reason = "deploy_changed"
                    logger.warning(
                        "[BrowserTest] Project #%d: the local deployment changed during the run "
                        "— discarding the result (no verify, no bugs, no retry strike)",
                        project_id,
                    )
                    self._save_verification_report(project_id, {
                        **report_context, "status": "deploy_changed", "checks": [], "bugs": None,
                        "unmet_requirements": ["deploy_changed"], "verification_gate": "blocked",
                    }, artifact_dir)
                    await self._reset_test_time(project_id)
                    return
                if not result:
                    # 답을 못 받았다(워치독 타임아웃 / 빈 응답 / CLI 오류). 이 판이
                    # 정확히 오늘 조사가 필요했던 모양이다 — 산출물을 남긴다.
                    retain_reason = "no_result"
                    self._save_verification_report(project_id, {
                        **report_context, "status": "no_result", "checks": [], "bugs": None,
                        "unmet_requirements": ["no_response"], "verification_gate": "blocked",
                    }, artifact_dir)
                    await self._reset_test_time(project_id)
                    return

                try:
                    report = parse_report(result)
                except BrowserTestResultError as e:
                    retain_reason = "parse_error"
                    logger.warning(
                        "[BrowserTest] Project #%d: invalid test report (%s) — NOT verifying",
                        project_id, e,
                    )
                    self._save_verification_report(project_id, {
                        **report_context, "status": "invalid", "checks": [], "bugs": None,
                        "unmet_requirements": [str(e)], "verification_gate": "blocked",
                    }, artifact_dir)
                    await self._record_parse_failure(project_id)
                    await self._reset_test_time(project_id)
                    await self._allow_parse_retry(project_id, project_name)
                    return

                bugs = report.bugs
                unmet = report.unmet_requirements(
                    mode, extra_required=feature_plan.required_ids,
                    allow_not_applicable=(FALLBACK_CHECK,),
                ) + feature_plan.blockers
                bug_actions = {"created": 0, "recurred": 0, "parked": 0, "suppressed": 0}
                if bugs:
                    retain_reason = "bugs_found"
                    # Observed bugs remain actionable even when testing was blocked
                    # or an older agent returned only the legacy bug array.
                    bug_actions = await self._create_bug_tickets(project_id, bugs)
                can_verify = not unmet and self.should_mark_verified(
                    bug_actions["created"], bug_actions["recurred"] + bug_actions["parked"],
                    bug_actions.get("suppressed", 0),
                )
                self._save_verification_report(project_id, {
                    **report_context,
                    "status": report.status, "legacy": report.legacy,
                    "checks": report.checks, "bugs": bugs, "bug_actions": bug_actions,
                    "unmet_requirements": unmet,
                    "verification_gate": "passed" if can_verify else "blocked",
                }, artifact_dir)
                if unmet and not bugs:
                    # Nothing to fix and nothing proven: the agent could not (or did not)
                    # finish — login blocked, checks not run, a failed check with no bug
                    # filed, the legacy bare array. That is what the durable budget is for:
                    # it must not become an unlimited model-call loop.
                    #
                    # ⚠️ A report WITH bugs never lands here. A real bug makes its check
                    # `failed`; counting that as a failure paused auto-verification after the
                    # third fix-and-retest round of an ordinary bug loop and sent "검수 중지"
                    # (review repro). Those runs belong to the bug flow — tickets, dedup,
                    # park — which already bounds itself: an open ticket skips the project,
                    # a park blocks it.
                    retain_reason = "incomplete_report"
                    logger.warning(
                        "[BrowserTest] Project #%d: incomplete verification (%s) — NOT verifying",
                        project_id, ", ".join(unmet),
                    )
                    await self._record_parse_failure(project_id)
                    await self._reset_test_time(project_id)
                    await self._allow_parse_retry(project_id, project_name)
                    return
                await self._clear_parse_failures(project_id)
                if can_verify:
                    await self._mark_verified(project_id, new_head_commit or None)
                    logger.info("[BrowserTest] Project #%d VERIFIED (required checks passed)", project_id)
                else:
                    logger.info(
                        "[BrowserTest] Project #%d: NOT verifying — %s",
                        project_id, ", ".join(unmet) if unmet else "bug disposition",
                    )
                # NOTE: code review is decoupled — it runs off-peak on the CURRENT diff
                # (code_review_service.run_scheduled_review), keyed off
                # last_reviewed_commit != last_tested_commit. See Code Review section.

            except Exception as e:
                retain_reason = "error"
                logger.error("[BrowserTest] Error testing project #%d: %s", project_id, e)
                await self._reset_test_time(project_id)
                if isinstance(e, OSError):
                    # A full/unwritable report disk must not spend model calls
                    # forever while no durable verification record can be made.
                    await self._record_parse_failure(project_id)
                    await self._allow_parse_retry(project_id, project_name)

                # Check for rate limit
                if "rate" in str(e).lower() or "429" in str(e):
                    logger.warning("[BrowserTest] Rate limit detected, stopping cycle")
                    return

            finally:
                self._testing_project_ids.discard(project_id)
                if mcp_config_file and mcp_config_file.exists():
                    mcp_config_file.unlink()
                # 이 실행이 만든 산출물 디렉토리를 처분한다(이름을 맞힐 필요가 없다).
                # 검수 통과 판은 종전대로 삭제, 실패·버그신고 판은 디스크로 옮겨 보존한다.
                self._finish_artifact_dir(artifact_dir, project_id, retain_reason)
                # 백스톱 — 지우는 대상이 **다르다**: 위는 이 실행 전용 디렉터리이고,
                # 이건 `--output-dir` 이 안 먹었을 때(MCP 인자 표면 변경 등) 산출물이
                # 떨어지는 **공용 prompt-only cwd** 다. 실행이 끝난 뒤라서 에이전트가
                # 보던 파일을 뺏지 않는다(에이전트는 실행 중 자기 스크린샷을 Read 한다).
                self._cleanup_artifacts()
                # Remove DB rows the E2E run created (dev DB only, best-effort).
                # Runs on every path where the test actually started (verified,
                # bugs-found, or error) — only skipped when no snapshot was taken
                # (early skip/return before the run, or snapshot failure).
                if cleanup_snapshot is not None:
                    await self._cleanup_test_data(project_id, cleanup_snapshot)

    # ========== Test Data Cleanup ==========

    # Tables never touched by cleanup (in addition to the `m_*` master prefix):
    # schema/migration bookkeeping that the deploy boot — not the test — writes.
    _CLEANUP_EXCLUDE_TABLES = {"schema_migrations", "_migrations", "migrations"}

    # String column types checked when matching the E2E account's email as DATA
    # (see `_find_account_tables` — never match by column NAME).
    _ACCOUNT_MATCH_COLUMN_TYPES = (
        "varchar", "char", "text", "tinytext", "mediumtext", "longtext",
    )

    @staticmethod
    def _owner_column_candidates(account_table: str) -> List[str]:
        """Column names likely to hold a foreign key to `account_table`'s `id`.

        There are no DB-level FK constraints in generated projects (app-level
        only — see CLAUDE.md), so this is a naming-convention guess, not a
        metadata lookup. The project guides (payment_integration_guide.md,
        social_login_guide.md) consistently reference the accounts table's id
        via a `<singular>_id` column, and via the generic `user_id` whenever
        the accounts table's name contains "user" (covers both `users` and
        `admin_users`-style tables).
        """
        singular = account_table[:-1] if account_table.endswith("s") else account_table
        candidates = [f"{singular}_id"]
        if singular.endswith("_user"):
            prefix = singular[: -len("_user")]
            if prefix:
                candidates.append(f"{prefix}_id")
        if "user" in account_table and "user_id" not in candidates:
            candidates.append("user_id")
        return candidates

    async def _find_account_tables(
        self, project_id: int, cur, id_tables: List[str], string_cols: Dict[str, List[str]]
    ) -> Dict[str, int]:
        """Detect which `id_tables` hold the project's E2E account as DATA, and
        return each one's own row id for that account.

        Matches by VALUE (the E2E account's actual email appearing in some
        string column), never by column NAME — `email`-named-column detection
        was tried and rejected (ticket #1499): it misses tables that store the
        address under a different name and wrongly flags tables that happen to
        have an unrelated `email` column, in both directions on real data.

        The login instructions (`_login_section`) forbid the E2E agent from
        signing up — it only ever logs in with a pre-provisioned account — so
        any table matching this account's email is necessarily an accounts
        table, never a row the test itself created.

        Returns {} if no E2E credentials are configured for this project (then
        there is nothing to match against, and no test login can occur either).
        """
        cred = _load_test_credentials(project_id)
        if not cred:
            return {}
        email = cred[0]
        account_ids: Dict[str, int] = {}
        for tbl in id_tables:
            cols = string_cols.get(tbl)
            if not cols:
                continue
            where = " OR ".join(f"`{c}` = %s" for c in cols)
            try:
                await cur.execute(
                    f"SELECT id FROM `{tbl}` WHERE {where} LIMIT 1", tuple([email] * len(cols))
                )
                row = await cur.fetchone()
            except Exception:
                continue
            if row:
                account_ids[tbl] = row[0]
        return account_ids

    async def _snapshot_table_ids(self, project_id: int) -> Optional[Dict[str, object]]:
        """Snapshot cleanup-eligible tables' MAX(id) and pre-compute what a
        later `_cleanup_test_data` pass needs to scope deletes to rows the E2E
        run actually created. Best-effort: returns None on any failure, which
        disables cleanup for this run (never blocks or fails the browser test).

        Returns:
          - "max_ids": {table: max_id} for every `id`-keyed data table
            EXCLUDING account tables (see `_find_account_tables`) and the
            `m_*`/bookkeeping exclusions. Account tables never appear here at
            all, so `_cleanup_test_data` can never sweep them regardless of id
            — the E2E agent cannot sign up, so any row here newer than the
            snapshot is a real person's account (ticket #1499).
          - "owner_columns": {table: column_name} — for data tables where a
            column name matches `_owner_column_candidates()` for some detected
            account table, restricting cleanup to rows owned by the E2E
            account itself. Tables without a match are cleaned by `id > snapshot`
            AND the run's data marker in a text column (2026-10-09 — see
            `_cleanup_test_data`).
          - "owner_account_table": {table: account_table} — which detected
            account table each entry in "owner_columns" refers to.
          - "account_ids": {account_table: e2e_account_row_id}.
        """
        from app.services.db_ops_service import DbOpsService
        try:
            conn = await DbOpsService._connect(project_id)
        except Exception as e:
            logger.warning(
                "[BrowserTest] Project #%d: snapshot connect failed, cleanup disabled: %s",
                project_id, e,
            )
            return None
        try:
            async with conn.cursor() as cur:
                # Base tables that have an integer `id` column (skip junction tables
                # without a simple PK — the E2E flows that fill them rarely complete).
                await cur.execute(
                    "SELECT t.TABLE_NAME FROM information_schema.TABLES t "
                    "JOIN information_schema.COLUMNS c "
                    "  ON c.TABLE_SCHEMA = t.TABLE_SCHEMA AND c.TABLE_NAME = t.TABLE_NAME "
                    "WHERE t.TABLE_SCHEMA = DATABASE() AND t.TABLE_TYPE = 'BASE TABLE' "
                    "  AND c.COLUMN_NAME = 'id'"
                )
                id_tables = [
                    row[0] for row in await cur.fetchall()
                    if not row[0].startswith("m_") and row[0] not in self._CLEANUP_EXCLUDE_TABLES
                ]

                type_placeholders = ",".join(["%s"] * len(self._ACCOUNT_MATCH_COLUMN_TYPES))
                await cur.execute(
                    "SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS "
                    f"WHERE TABLE_SCHEMA = DATABASE() AND DATA_TYPE IN ({type_placeholders})",
                    self._ACCOUNT_MATCH_COLUMN_TYPES,
                )
                string_cols: Dict[str, List[str]] = {}
                for tbl, col in await cur.fetchall():
                    string_cols.setdefault(tbl, []).append(col)

                account_ids = await self._find_account_tables(project_id, cur, id_tables, string_cols)
                data_tables = [t for t in id_tables if t not in account_ids]

                owner_columns: Dict[str, str] = {}
                owner_account_table: Dict[str, str] = {}
                candidate_to_account: Dict[str, str] = {}
                for acc_tbl in account_ids:
                    for cand in self._owner_column_candidates(acc_tbl):
                        candidate_to_account.setdefault(cand, acc_tbl)
                if candidate_to_account:
                    placeholders = ",".join(["%s"] * len(candidate_to_account))
                    await cur.execute(
                        "SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS "
                        f"WHERE TABLE_SCHEMA = DATABASE() AND COLUMN_NAME IN ({placeholders})",
                        tuple(candidate_to_account.keys()),
                    )
                    data_tables_set = set(data_tables)
                    for tbl, col in await cur.fetchall():
                        if tbl in data_tables_set and tbl not in owner_columns:
                            owner_columns[tbl] = col
                            owner_account_table[tbl] = candidate_to_account[col]

                max_ids: Dict[str, int] = {}
                for tbl in data_tables:
                    await cur.execute(f"SELECT COALESCE(MAX(id), 0) FROM `{tbl}`")
                    max_ids[tbl] = (await cur.fetchone())[0]

            if account_ids:
                logger.info(
                    "[BrowserTest] Project #%d: account table(s) excluded from cleanup: %s "
                    "(owner columns detected for scoped cleanup: %s)",
                    project_id, sorted(account_ids), owner_columns,
                )
            return {
                "max_ids": max_ids,
                "owner_columns": owner_columns,
                "owner_account_table": owner_account_table,
                "account_ids": account_ids,
                # text columns of each data table — where the run's data marker is looked for
                "text_columns": {t: string_cols.get(t, []) for t in data_tables},
            }
        except Exception as e:
            logger.warning(
                "[BrowserTest] Project #%d: snapshot failed, cleanup disabled: %s",
                project_id, e,
            )
            return None
        finally:
            conn.close()

    @staticmethod
    def _child_column_names(parent: str) -> List[str]:
        """`<singular>_id` / `<singular>Id` names a row pointing at `parent` would use — the
        generated apps mostly declare no FOREIGN KEY (guides), so declared FKs alone miss them."""
        bases = {parent}
        if parent.endswith("ies"):
            bases.add(parent[:-3] + "y")
        elif parent.endswith(("ses", "xes", "ches", "shes")):
            bases.add(parent[:-2])
        elif parent.endswith("s"):
            bases.add(parent[:-1])
        names = []
        for b in sorted(bases):
            camel = re.sub(r"_([a-z])", lambda m: m.group(1).upper(), b)
            names += [f"{b}_id", f"{camel}Id"]
        return list(dict.fromkeys(names))

    async def _delete_child_rows(self, cur, removed: Dict[str, List[int]], snapshot: Dict[str, object],
                                 excluded: set) -> Dict[str, List[int]]:
        """Delete rows that reference rows deleted in this cleanup — by a declared FOREIGN KEY
        to `<parent>.id`, or by the `<singular parent>_id` naming convention — and their own
        children (depth 5).

        🔴 Pointing at test data does NOT make a row test data (review, reproduced): the agent may
        UPDATE a real memo into a marked folder, and another user may comment on a marked memo.
        So a child goes only when it is ALSO newer than the snapshot (`id > max_ids[child]` —
        only tables the snapshot measured) and, where the child has an owner column, owned by
        the E2E account. Tables without an `id` (junctions) cannot be told apart and stay.
        Account tables, `m_` master tables and excluded tables are never touched."""
        max_ids: Dict[str, int] = snapshot.get("max_ids") or {}
        owner_columns: Dict[str, str] = snapshot.get("owner_columns") or {}
        owner_account_table: Dict[str, str] = snapshot.get("owner_account_table") or {}
        account_ids: Dict[str, int] = snapshot.get("account_ids") or {}
        out: Dict[str, List[int]] = {}
        frontier = {t: list(ids) for t, ids in removed.items() if ids}
        for _ in range(5):                      # depth cap: memo → tag → … is short
            if not frontier:
                break
            nxt: Dict[str, List[int]] = {}
            for parent, parent_ids in frontier.items():
                await cur.execute(
                    "SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE "
                    "WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_SCHEMA = DATABASE() "
                    "AND REFERENCED_TABLE_NAME = %s AND REFERENCED_COLUMN_NAME = 'id'", (parent,))
                refs = {(t, c) for t, c in await cur.fetchall()}
                names = self._child_column_names(parent)
                placeholders = ",".join(["%s"] * len(names))
                await cur.execute(
                    "SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS "
                    f"WHERE TABLE_SCHEMA = DATABASE() AND COLUMN_NAME IN ({placeholders})",
                    tuple(names))
                refs |= {(t, c) for t, c in await cur.fetchall()}
                for child, col in sorted(refs):
                    if child == parent or child in excluded or child.startswith("m_") or child not in max_ids:
                        continue
                    where = f"`{col}` IN ({','.join(['%s'] * len(parent_ids))}) AND id > %s"
                    params: list = [*parent_ids, max_ids[child]]
                    owner_col = owner_columns.get(child)
                    if owner_col:
                        acc_tbl = owner_account_table.get(child)
                        owner_id = account_ids.get(acc_tbl) if acc_tbl else None
                        if owner_id is None:
                            continue
                        where += f" AND `{owner_col}` = %s"
                        params.append(owner_id)
                    await cur.execute(f"SELECT id FROM `{child}` WHERE {where}", tuple(params))
                    ids = [r[0] for r in await cur.fetchall()]
                    if not ids:
                        continue
                    await cur.execute(f"DELETE FROM `{child}` WHERE id IN ({','.join(['%s'] * len(ids))})",
                                      tuple(ids))
                    out.setdefault(child, []).extend(ids)
                    nxt.setdefault(child, []).extend(ids)
            frontier = nxt
        return out

    async def _cleanup_test_data(self, project_id: int, snapshot: Dict[str, object]) -> None:
        """Delete rows created during the test, in one transaction with FK
        checks disabled (so delete order is irrelevant). Best-effort: errors
        are logged and never propagated. Connects to the **dev** DB only (via
        DbOpsService, hardcoded dev).

        For each table in `snapshot["max_ids"]` (account tables are never in
        there — see `_snapshot_table_ids`), a detected owner column
        additionally restricts the delete to rows owned by the E2E account
        itself; tables without a detected owner column delete only rows newer
        than the snapshot whose text columns carry this run's data marker
        (`snapshot["marker"]`) — never by id range alone, which swept rows a
        person made during the run (2026-10-09). Row ids are logged BEFORE the delete
        (ticket #1499 — table+count alone made both prior incidents
        impossible to pin down after the fact without a raw DB diff).
        """
        max_ids: Dict[str, int] = snapshot.get("max_ids") or {}
        if not max_ids:
            return
        owner_columns: Dict[str, str] = snapshot.get("owner_columns") or {}
        owner_account_table: Dict[str, str] = snapshot.get("owner_account_table") or {}
        account_ids: Dict[str, int] = snapshot.get("account_ids") or {}
        text_columns: Dict[str, List[str]] = snapshot.get("text_columns") or {}
        marker = snapshot.get("marker")
        left: Dict[str, str] = {}
        from app.services.db_ops_service import DbOpsService
        try:
            conn = await DbOpsService._connect(project_id)
        except Exception as e:
            logger.warning("[BrowserTest] Project #%d: cleanup connect failed: %s", project_id, e)
            return
        try:
            removed: Dict[str, List[int]] = {}
            async with conn.cursor() as cur:
                await conn.begin()
                await cur.execute("SET FOREIGN_KEY_CHECKS = 0")
                try:
                    for tbl, max_id in max_ids.items():
                        owner_col = owner_columns.get(tbl)
                        where = "id > %s"
                        params: list = [max_id]
                        if not owner_col:
                            # 🔴 No owner column: "newer than the snapshot" is NOT "made by the
                            # test" — a person using the dev app meanwhile made rows too, and they
                            # were deleted (2026-10-09, a memo added during the run). Only rows
                            # whose text carries this run's marker go; a table with no text
                            # column (or a run without a marker) is left alone.
                            cols = text_columns.get(tbl) or []
                            if not marker or not cols:
                                left[tbl] = "no marker" if not marker else "no text column"
                                continue
                            where += " AND (" + " OR ".join(f"`{c}` LIKE %s" for c in cols) + ")"
                            params += [f"%{marker}%"] * len(cols)
                        if owner_col:
                            acc_tbl = owner_account_table.get(tbl)
                            owner_id = account_ids.get(acc_tbl) if acc_tbl else None
                            if owner_id is None:
                                # Owner column detected but no e2e account id to
                                # scope it to this run — skip rather than guess.
                                continue
                            where += f" AND `{owner_col}` = %s"
                            params.append(owner_id)
                        await cur.execute(f"SELECT id FROM `{tbl}` WHERE {where}", tuple(params))
                        ids = [r[0] for r in await cur.fetchall()]
                        if not owner_col:
                            # new rows WITHOUT the marker stay (a person's, or the agent forgot) —
                            # say how many, so a growing test-data residue is visible
                            await cur.execute(f"SELECT COUNT(*) FROM `{tbl}` WHERE id > %s", (max_id,))
                            unmarked = int((await cur.fetchone() or (0,))[0] or 0) - len(ids)
                            if unmarked > 0:
                                left[tbl] = f"{unmarked} new row(s) without the marker"
                        if not ids:
                            continue
                        removed[tbl] = ids
                        id_placeholders = ",".join(["%s"] * len(ids))
                        await cur.execute(
                            f"DELETE FROM `{tbl}` WHERE id IN ({id_placeholders})", tuple(ids)
                        )
                    # rows that only POINT at what was just deleted (a memo's tags, an order's
                    # lines) carry no marker of their own and were left orphaned (review)
                    # in a savepoint: a failure here must not undo the marked rows' delete
                    excluded = set(account_ids) | set(self._CLEANUP_EXCLUDE_TABLES)
                    await cur.execute("SAVEPOINT e2e_children")
                    try:
                        for tbl, ids in (await self._delete_child_rows(cur, removed, snapshot, excluded)).items():
                            removed.setdefault(tbl, []).extend(ids)
                    except Exception as e:  # noqa: BLE001
                        await cur.execute("ROLLBACK TO SAVEPOINT e2e_children")
                        logger.warning("[BrowserTest] Project #%d: child-row cleanup skipped: %s", project_id, e)
                finally:
                    await cur.execute("SET FOREIGN_KEY_CHECKS = 1")
                await conn.commit()
            if removed:
                logger.info(
                    "[BrowserTest] Project #%d: cleaned up %d E2E test row(s): %s",
                    project_id, sum(len(v) for v in removed.values()), removed,
                )
            else:
                logger.info("[BrowserTest] Project #%d: no E2E test data to clean up", project_id)
            if left:
                logger.info("[BrowserTest] Project #%d: tables not cleaned (rows here cannot be told "
                            "apart from real data): %s", project_id, left)
        except Exception as e:
            try:
                await conn.rollback()
            except Exception:
                pass
            logger.warning("[BrowserTest] Project #%d: test data cleanup failed: %s", project_id, e)
        finally:
            conn.close()

    # ========== Test Prompt ==========

    @staticmethod
    async def _get_existing_bug_titles(project_id: int) -> list:
        from app.models import async_session_maker
        from app.models.ticket import Ticket, TicketStatus
        from sqlalchemy import select
        async with async_session_maker() as db:
            result = await db.execute(
                select(Ticket.title).where(
                    Ticket.project_id == project_id,
                    Ticket.title.contains("[Browser Test]"),
                    # ⚠️ FAILED·CANCELED 도 포함한다. 이 목록은 프롬프트의
                    # "## Known Bugs (ALREADY REPORTED — DO NOT report these again)" 로
                    # 들어가는데, **오탐으로 판정돼 취소된 건이야말로 다시 올라오면 안 되는
                    # 것**이다. 종전에는 REGISTERED/PROCESSING/COMPLETED 만 봐서, 취소된
                    # 오탐이 목록에서 사라지고 에이전트가 매번 "새로운 발견" 으로 믿고 다시
                    # 신고했다.
                    #
                    # 실측(2026-08-03, 프로젝트 91): 같은 오탐이 54분 동안 6번 등록됐다
                    # (#3124~#3129). 사후에 걸러내는 장치(재발 카운터·park)는 PR #182 로
                    # 고쳤지만, **애초에 만들지 않게 하는 지점은 여기**다.
                    Ticket.status.in_([
                        TicketStatus.REGISTERED, TicketStatus.PROCESSING,
                        TicketStatus.COMPLETED, TicketStatus.FAILED, TicketStatus.CANCELED,
                    ]),
                )
            )
            return [row[0].replace("[Browser Test] ", "") for row in result.all()]

    def _external_login_rule(self, dev_url: str = "") -> str:
        """The one rule that must hold whether or not a test account is configured.

        This test runs every 10 minutes. When the app's only way in is a social provider,
        the agent used to click that button and drive the provider's OWN sign-in page —
        so the provider saw a datacenter IP replaying its login flow around the clock.
        Kakao banned the shared dev account (dev_common@example.com) for it on 2026-07-28.
        The ban lands on the ACCOUNT, so it takes out every project and every person that
        shares it, and only the provider can lift it. Never worth a test run.
        """
        origin = f"`{dev_url}`" if dev_url else "the app's own origin"
        return (
            f"- **Stay on {origin} — never open an identity provider's site.** If the only way in is "
            "social sign-in (Kakao, Google, LINE, Naver, Apple, GitHub, Facebook, …), do **NOT** click "
            "those buttons. This test runs on a schedule, and replaying a provider's sign-in flow from "
            "this server gets the shared test account banned by that provider — which locks real people "
            "out of every project using it. Report ONE bug "
            '"E2E login blocked: external OAuth only" and stop.'
        )

    def _login_section(self, project_id: int, dev_url: str = "") -> str:
        """Login instructions using the project's persistent E2E account (UI only)."""
        cred = _load_test_credentials(project_id)
        external_rule = self._external_login_rule(dev_url)
        if cred:
            email, pw = cred
            from app.services.llm_trace import register_secret

            register_secret(pw)                   # it goes into the prompt → mask it in traces
            return f"""If the app shows a login screen, log in FIRST — **through the app UI only**:
- Open the login page, enter Email: `{email}`, Password: `{pw}`, and submit.
- This account is already email-verified, so **do NOT sign up** (signup needs an email code you cannot receive).
- **Use the browser only — do NOT touch the database, filesystem, or shell.** If login fails, report ONE bug "E2E login failed" and stop; do not try any other way in.
{external_rule}
- If the app needs no login, skip this."""
        return f"""If the app requires login, no E2E test account is configured for this project — report "no E2E test account configured" and stop. Do NOT access the database or shell.
{external_rule}"""

    def _build_test_prompt(
        self,
        project_id: int,
        project_name: str,
        dev_url: str,
        description: str,
        existing_bugs: list = None,
        mode: str = "full",
        diff_context: Optional[Dict[str, object]] = None,
    ) -> str:
        known_bugs_section = ""
        if existing_bugs:
            bug_list = "\n".join(f"- {b}" for b in existing_bugs[-20:])
            known_bugs_section = f"""
## Known Bugs (ALREADY REPORTED — DO NOT report these again)
The following bugs have already been reported. Do NOT include them in your output even if you still observe them.
{bug_list}
"""

        # Diff mode: build a scoped prompt that focuses only on changed files
        if mode == "diff" and diff_context and not diff_context.get("skip_reason"):
            return self._build_diff_prompt(
                project_id, project_name, dev_url, description, known_bugs_section, diff_context
            )

        return f"""# Browser E2E Test for Deployed Project

## Project Info
- Project Name: {project_name}
- Deploy URL: {dev_url}
- Description: {description}
{known_bugs_section}

## Instructions

You have access to Playwright browser automation tools via MCP (headless Chromium).
Test the deployed web application at the given URL and find bugs.

**IMPORTANT: Do NOT fix any code. Only TEST and REPORT bugs.**

**REPORT ONLY WHAT YOU OBSERVED ON THE SCREEN.**
- Every bug you file MUST be something you saw in the browser — a wrong value, a broken
  layout, a console error, a failed interaction. If you did not observe it, do not file it.
- Do NOT infer bugs from source code, CSS files, or test files. "This rule is missing from
  the stylesheet" or "a unit test asserts X" is NOT a browser-test finding — other layers
  own that, and their expectations may already have been updated on purpose.
- **If the element you are about to report does not exist on the page, that is not a bug.**
  A removed button/field is usually a deliberate change, not a regression. Verify the
  element is actually present and misbehaving before reporting anything about it.
- Your reproduction steps must be steps you actually performed. Never write steps you did
  not execute.

### Step 1: Open the page
1. Use `browser_navigate` to go to {dev_url}
2. Wait for the page to fully load

### Step 1b: Login if required
{self._login_section(project_id, dev_url)}

### Step 2: Layout, Visual Integrity & Design Quality Check (MANDATORY)

#### 2a. Take screenshots
1. `browser_screenshot` at desktop size (1280x720)
2. `browser_resize` to 375x812 (mobile) → `browser_screenshot`
3. `browser_resize` back to 1280x720

#### 2b. CRITICAL layout breakage (always report)
- CSS completely broken (raw unstyled HTML)
- Blank/white page
- Overlapping/unreadable elements
- Navigation missing or collapsed
- Major content overflow / horizontal scrollbar
- Critical elements invisible or cut off
- Grid/flex layout broken

#### 2c. Design quality issues (report as bugs)
Compare against polished modern SPA standards (Notion, Linear, Vercel):

**Section Spacing & Padding:**
- All major sections must have equal and generous vertical spacing
- Consistent horizontal padding on all text blocks
- Card grids evenly spaced

**Text Alignment Consistency:**
- Within a single section, all text must follow same alignment pattern
- Subtitle centered under heading, not off to one side

**Visual Hierarchy & Polish:**
- Hero section must have visual distinction (gradient, background color, image)
- Cards must have depth (box-shadow or border + background contrast)
- Sections must be visually separated (different backgrounds, dividers, or spacing)

**Consistency:**
- All same-level buttons use same style
- Font sizes follow clear hierarchy (h1 > h2 > h3 > body)

**Mobile (375px):**
- Navigation must collapse to hamburger menu
- No horizontal overflow/scrollbar
- Text readable (min ~14px), buttons tappable (min ~44px)

#### 2d. UI Flickering / Infinite Re-render Check (MANDATORY)
1. Take screenshot A after page load
2. Wait 2 seconds
3. Take screenshot B
4. Compare — if content visibly changes (elements appearing/disappearing, spinners not resolving), report as HIGH PRIORITY flickering bug
5. Check `browser_console_messages` for "Maximum update depth exceeded" or rapid repeated entries

### Step 3: Console Errors (MANDATORY)
1. `browser_console_messages` with `onlyErrors: true`
2. `browser_console_messages` with pattern "error|Error|fail|Failed|ERR|Uncaught|Unhandled"
3. Report console errors as bugs (except third-party analytics/tracking scripts)

### Step 4: SYSTEMATIC Element Discovery & Exhaustive Testing

#### 4a. Discover ALL interactive elements
Use `browser_snapshot` to make COMPLETE inventory:
- All navigation links, buttons, forms, clickable cards, tabs, accordions, dropdowns, modals triggers

#### 4b. Navigate to EVERY page
- Click every navigation link one by one
- Take screenshot of each page, discover new elements
- Report blank pages, error pages, 404s as bugs

#### 4c. Test EVERY interactive element one by one
**For every button:** Click → wait 2-3s → check result (modal? navigation? data change?)
**For every form:** Fill all fields with realistic data → submit → verify feedback/result
**For every multi-step flow:** Complete ALL steps to final result (do NOT stop halfway)
**For every tab/accordion/dropdown:** Click each item → verify content loads
**For every search/filter:** Enter query → verify results appear
**For every toggle/switch:** Toggle on/off → verify state change in UI

#### 4d. Post-test Error Sweep (MANDATORY)
After ALL element testing:
1. `browser_console_messages` with `onlyErrors: true` — collect all accumulated JS errors
2. Report any errors found as bugs (except third-party)

### Step 5: Report Bugs

**Output format - MANDATORY**:

{_BUG_OUTPUT_FORMAT}
Required check IDs for this run: {", ".join(required_checks("full"))}

**Rules**:
- Report layout/CSS issues, design quality issues, broken features, JS errors
- Do NOT report third-party service issues (analytics, ads)
- Do NOT report business logic or design decisions as bugs
- Do NOT suggest changing thresholds, limits, or parameters
- Write bug titles and descriptions in English
- TEST EVERY ELEMENT — do not skip any
- COMPLETE EVERY FLOW — go all the way to the final result
"""

    def _build_diff_prompt(
        self,
        project_id: int,
        project_name: str,
        dev_url: str,
        description: str,
        known_bugs_section: str,
        diff_context: Dict[str, object],
    ) -> str:
        """Scoped diff-focused prompt — only tests pages/flows affected by recent changes."""
        file_list = diff_context.get("file_list", []) or []
        production_files = diff_context.get("production_files", file_list) or file_list
        diff_stat = diff_context.get("diff_text", "") or ""
        base_commit = str(diff_context.get("base_commit", ""))[:12]
        head_commit = str(diff_context.get("head_commit", ""))[:12]

        files_section = "\n".join(f"- `{f}`" for f in production_files[:40])
        if len(production_files) > 40:
            files_section += f"\n- ... and {len(production_files) - 40} more"

        return f"""# Browser E2E Test — SCOPED to recent changes

## Project Info
- Project Name: {project_name}
- Deploy URL: {dev_url}
- Description: {description}
{known_bugs_section}

## Recent Changes (base {base_commit} → HEAD {head_commit})

Files changed:
{files_section}

Diff stat:
```
{diff_stat}
```

## Instructions

You have access to Playwright browser automation tools via MCP (headless Chromium).
**This is a SCOPED test — test only the parts of the app affected by the files listed above.**

**IMPORTANT: Do NOT fix any code. Only TEST and REPORT bugs.**

**REPORT ONLY WHAT YOU OBSERVED ON THE SCREEN.**
- Every bug you file MUST be something you saw in the browser — a wrong value, a broken
  layout, a console error, a failed interaction. If you did not observe it, do not file it.
- Do NOT infer bugs from source code, CSS files, or test files. "This rule is missing from
  the stylesheet" or "a unit test asserts X" is NOT a browser-test finding — other layers
  own that, and their expectations may already have been updated on purpose.
- **If the element you are about to report does not exist on the page, that is not a bug.**
  A removed button/field is usually a deliberate change, not a regression. Verify the
  element is actually present and misbehaving before reporting anything about it.
- Your reproduction steps must be steps you actually performed. Never write steps you did
  not execute.

### Step 1: Identify target pages from the changed files
Examine each changed file and determine what user-facing page/flow it affects:

- **If a file under `public/*.html` changed** → the target page is `{dev_url}/<filename>` (e.g., `public/foo.html` → `{dev_url}/foo.html`)
- **If a file under `src/app/` changed** → map to the Next.js route (e.g., `src/app/dashboard/page.tsx` → `{dev_url}/dashboard`)
- **If a React component under `src/components/` or `src/app/**/_components/` changed** → you may not know which pages import it. In that case, inspect the file's exports/imports briefly, OR test the home page + any page mentioned in the component's JSDoc/path hints
- **If a config/util file under `src/lib/`, `src/utils/`, `src/services/` changed** → test the most relevant user-facing page (home, dashboard, or the page whose name matches the util)
- **If only API routes under `src/app/api/` changed** → test the pages that call those routes (you may need to navigate the site to find them)
- **TypeScript SPA + API layout** (`web/` + `api/` at the repo root): a screen `web/src/pages/XxxPage.tsx` → the path its `<Route>` gives it in `web/src/App.tsx` (read that file); `web/src/components/` → the pages that use the component; an API file under `api/src/routes/` or `api/src/lib/` → the screens that call it (look for `api('/…')` calls in `web/src`)

**List your target pages explicitly at the start** before navigating.

### Step 1b: Login (do this ONCE before testing the target pages)
{self._login_section(project_id, dev_url)}

### Step 2: Navigate and test
For each target page (keep it tight — aim for 2-5 key interactions per page):

1. `browser_navigate` to the page
2. Wait for full load
3. (Login was already done in Step 1b — only re-login if the session was lost)
4. Take a desktop screenshot (1280x720)
5. Test the **specific functionality the changed files affect** — e.g., if a chip-selector component changed, go find the chip UI and test its selection/toggle/filter behavior
6. Check `browser_console_messages` for errors

### Step 3: CRITICAL layout check (only on target pages)
Report only obvious breakage: unstyled HTML, blank page, overlapping elements, missing navigation, major overflow. Do NOT apply subjective design-quality criteria (spacing, hierarchy, polish) — those are out of scope for diff mode.

### Step 4: Report
**Only report bugs that are plausibly caused by or related to the changed files.**
Do NOT go exploring other parts of the app looking for unrelated bugs — that is the manual "Full Scan" mode's job.

### Output format (MANDATORY)

{_BUG_OUTPUT_FORMAT}
Required check IDs for this run: {", ".join(required_checks("diff"))}

**Rules**:
- Write bug titles and descriptions in English
- Report only bugs on pages/flows linked to the changed files
- Do NOT report pre-existing bugs on unrelated pages
- Do NOT report third-party service issues (analytics, ads)
- Do NOT report subjective design quality issues
"""

    # ========== Result Parsing ==========

    @staticmethod
    def _parse_bugs_from_result(result: str) -> List[dict]:
        """Compatibility accessor; verification must inspect the whole report."""
        return parse_report(result).bugs

    def _save_verification_report(self, project_id: int, record: dict, artifact_dir: Path) -> None:
        """Keep one latest summary per project; failed runs retain their copy too.

        Save before opening the verification gate. A write failure must not leave
        a verified project with no readable record of its verification basis.
        The gate result is a prerequisite decision, not a claim that the DB update
        succeeded or that the model's observations were independently attested.
        """
        from app.services.llm_trace import redact

        def scrub(value):
            if isinstance(value, str):
                return redact(value)
            if isinstance(value, list):
                return [scrub(item) for item in value]
            if isinstance(value, dict):
                return {key: scrub(item) for key, item in value.items()}
            return value

        content = json.dumps(scrub({
            **record, "project_id": project_id,
            "recorded_at": datetime.now(ZoneInfo("Asia/Seoul")).isoformat(),
        }), ensure_ascii=False, indent=2)
        self._REPORT_ROOT.mkdir(parents=True, exist_ok=True)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self._REPORT_ROOT,
                                             suffix=".tmp", delete=False) as output:
                temp_path = Path(output.name)
                output.write(content)
            os.replace(temp_path, self._REPORT_ROOT / f"p{project_id}.json")
            (artifact_dir / "verification_report.json").write_text(content, encoding="utf-8")
            logger.info("[BrowserTest] Project #%d report saved: %s", project_id,
                        self._REPORT_ROOT / f"p{project_id}.json")
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    # ========== DB Operations ==========

    async def _allow_parse_retry(self, project_id: int, project_name: str) -> bool:
        """Persistently pause automatic retries; retry only the alert if delivery fails.

        A manual full scan may bypass the pause. Only a report with all required checks passed clears it;
        deployment and process restarts do not replenish the budget.
        """
        from app.models import async_session_maker, Project
        from sqlalchemy import select, update
        from app.services.telegram_alert_service import telegram_alert_service

        async with async_session_maker() as db:
            project = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
            if project is None:
                return False
            count = project.browser_parse_failures or 0
            alerted = project.browser_parse_alerted
        if count < self.MAX_PARSE_FAILURES:
            return True
        self._note_skip(project_id, f"검증 보고 {count}회 실패·미완료 — 수동 전체 검수 필요", benign=False)
        if not alerted:
            sent = await telegram_alert_service.send(
                f"⚠️ {project_name} (#{project_id}) 자동 브라우저 검수 중지\n"
                f"검증 보고가 연속 {count}회 해석 실패 또는 미완료입니다. 검수 통과로 처리하지 않았습니다.\n"
                "ai_outputs/browser_test_reports/의 최신 보고서와 browser_test_artifacts/의 산출물을 확인하고, "
                "원인 수정 후 설정의 프로젝트 목록에서 전체 검수 버튼을 실행하세요. "
                "필수 검증을 완료한 보고서를 받으면 자동 검수가 재개됩니다."
            )
            if sent:
                async with async_session_maker() as db:
                    await db.execute(update(Project).where(
                        Project.id == project_id, Project.browser_parse_failures >= self.MAX_PARSE_FAILURES,
                    ).values(browser_parse_alerted=True))
                    await db.commit()
        return False

    async def _record_parse_failure(self, project_id: int) -> None:
        from app.models import async_session_maker, Project
        from sqlalchemy import select
        async with async_session_maker() as db:
            project = (await db.execute(
                select(Project).where(Project.id == project_id).with_for_update()
            )).scalar_one_or_none()
            if project:
                project.browser_parse_failures = min(
                    (project.browser_parse_failures or 0) + 1, self.MAX_PARSE_FAILURES,
                )
                project.is_verified = False
                await db.commit()

    @staticmethod
    async def _clear_parse_failures(project_id: int) -> None:
        from app.models import async_session_maker, Project
        from sqlalchemy import update
        async with async_session_maker() as db:
            await db.execute(update(Project).where(Project.id == project_id).values(
                browser_parse_failures=0, browser_parse_alerted=False,
            ))
            await db.commit()

    @staticmethod
    def backlog_cap_message(project_id: int, backlog_at_decision: int,
                            carried_in: int, raw_title: str) -> str:
        """적체 상한 경고 문장. **순수 함수라 인자 순서를 테스트로 고정할 수 있다.**

        신고된 버그가 정확히 이 문장 안에 있었다(배치 시작값을 찍어 "0 unfinished 인데
        cap" 으로 읽혔다). 포맷 인자를 서로 바꿔도 판정 테스트는 전부 통과하므로, 문장
        자체를 단언할 수 있는 자리가 필요하다.

        `backlog_at_decision` = 이 판정 시점의 살아 있는 적체,
        `carried_in` = 사이클 시작 시점의 미해결 수(이월분). 차이가 이번 사이클 발행분이다.
        """
        return (
            "[BrowserTest] Project #{} unresolved backlog at cap "
            "({} unfinished: {} carried into this cycle + {} filed in it, cap {}/{}h) "
            "— not filing: {}".format(
                project_id, backlog_at_decision, carried_in,
                max(0, backlog_at_decision - carried_in),
                BrowserTestService.MAX_UNRESOLVED_IN_WINDOW,
                BrowserTestService.ISSUE_WINDOW_HOURS, raw_title[:60],
            )
        )

    @staticmethod
    async def _mark_verified(project_id: int, verified_commit: Optional[str] = None):
        from app.models import async_session_maker, Project
        from sqlalchemy import select
        async with async_session_maker() as db:
            result = await db.execute(select(Project).where(Project.id == project_id))
            project = result.scalar_one_or_none()
            if project:
                project.is_verified = True
                if verified_commit:
                    project.last_tested_commit = verified_commit
                await db.commit()

    @staticmethod
    async def _update_test_time(project_id: int):
        from app.models import async_session_maker, Project
        from sqlalchemy import select
        async with async_session_maker() as db:
            result = await db.execute(select(Project).where(Project.id == project_id))
            project = result.scalar_one_or_none()
            if project:
                project.is_verified = False
                project.last_browser_test_time = datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)
                await db.commit()

    @staticmethod
    async def _reset_test_time(project_id: int):
        from app.models import async_session_maker, Project
        from sqlalchemy import select
        async with async_session_maker() as db:
            result = await db.execute(select(Project).where(Project.id == project_id))
            project = result.scalar_one_or_none()
            if project:
                project.last_browser_test_time = None
                await db.commit()

    @staticmethod
    def _title_matches(new_title: str, existing_title: str) -> bool:
        """Keyword-overlap similarity ≥ 0.6 → treat as the same underlying bug.

        ⚠️ **이 임계값을 낮추거나 "기호(식별자·경로) 유사도"로 갈아타지 말 것.** 재발
        19건(p90 `buildQuery`)을 잡으려고 제목에서 식별자·URL 경로만 뽑아 containment
        ≥0.7 로 묶는 규칙을 만들어 실측했다. 라벨한 가족 기준으로는 재현이 25% → 87% 로
        올랐고 오탐도 0/3 이었는데, **새로 묶이는 157쌍을 전수로 확인하니 대부분이 서로
        다른 버그였다** — 같은 페이지·같은 컴포넌트라는 이유로 묶인 것이다:

            /legal-commerce        "홈에 링크가 없다"        × "제목이 안 보인다"
            FacilitySearchModal    "50건 잘림 표시 없음"     × "드롭다운이 두 줄로 감김"
            /nurse                 "401 이 뜬다"             × "위조 쿠키로 타 간호사 PHI 노출"

        마지막 줄이 이 규칙을 기각한 이유다 — 보안 신고가 일반 버그의 중복으로 조용히
        억제된다. 제목은 증상을 산문으로 적고 산문이 바로 매 사이클 변하는 부분이라,
        제목만으로 재현을 올리려는 시도는 정밀도를 내주는 것 외에 방법이 없다.
        재발을 실제로 잡는 것은 `_error_signature` 다.
        """
        a = set(new_title.lower().split())
        b = set(existing_title.lower().split())
        if not a or not b:
            return False
        return len(a & b) / min(len(a), len(b)) >= 0.6

    # 콘솔 원문에서 실행마다 달라지는 부분.
    #
    # ⚠️ **순서가 계약이다.** 번들러 접두 벗기기(`(0 , _client.buildQuery)` → `buildQuery`)를
    # 숫자 제거보다 **먼저** 해야 한다. 반대로 하면 앞의 `0` 이 먼저 지워져 `( , _client.…)`
    # 가 되고 패턴이 안 맞아 `_client` 와 `_client2` 가 서로 다른 키가 된다.
    _SIG_VOLATILE = [
        (re.compile(r"^\s*uncaught\s+", re.I), ""),         # "Uncaught TypeError:" ↔ "TypeError:"
        (re.compile(r"\(\s*\d+\s*,\s*[^)]*?\.([A-Za-z_][A-Za-z0-9_]*)\s*\)"), r"\1"),
        (re.compile(r"https?://[^\s'\"]+"), " "),           # origin/포트/쿼리
        (re.compile(r"\b[0-9a-f]{6,}\b", re.I), " "),       # 번들 해시·uuid 조각
        (re.compile(r":\d+:\d+"), " "),                     # :line:col
        (re.compile(r"\b\d+\b"), " "),                      # 남은 숫자
        (re.compile(r"[`'\"‘’“”]"), " "),
        (re.compile(r"\s+"), " "),
    ]

    @staticmethod
    def _normalize_error(text: str) -> str:
        """콘솔 원문 → 실행 간 안정적인 키. 실패하면 빈 문자열."""
        first = ""
        for line in str(text or "").splitlines():
            if line.strip():
                first = line.strip()
                break
        if not first:
            return ""
        for rx, repl in BrowserTestService._SIG_VOLATILE:
            first = rx.sub(repl, first)
        first = first.strip().lower()
        # 너무 짧으면(예: "error") 키로 쓰기에 변별력이 없다.
        return first[:180] if len(first) >= 12 else ""

    _CONSOLE_BLOCK_RE = re.compile(
        r"\*\*콘솔/네트워크 원문\*\*:\s*\n```\n(.*?)\n```", re.DOTALL
    )

    @staticmethod
    def _error_signature(source) -> str:
        """이 버그의 **결정적** 재발 키. 없으면 빈 문자열.

        제목(산문)과 달리 런타임 오류 원문은 같은 버그에서 바이트 단위로 반복된다. 그래서
        정밀도가 구조적으로 보장된다 — 두 신고의 정규화된 오류가 같으면 같은 버그다.

        ⚠️ **오늘 이 키의 커버리지는 사실상 0 이다.** 라이브 DB 의 `[Browser Test]`
        **575건 중 콘솔 블록이 있는 것은 1건**이고, `observed.console` 이 생긴 PR #184
        이후로도 **14건 중 1건(7%)** 이다. 인용된 p90 19건도 전부 서명이 없다 — 그러니
        **지금 그 파일업을 실제로 막는 것은 이 서명이 아니라 발행 레이트 상한**이다.
        이 키는 모델이 콘솔 원문을 채우기 시작하면 그때부터 듣는 장치다.

        ⚠️ **제목 규칙을 대체하지 않고 보완한다.** 레이아웃·문구 같은 UI 버그에는 콘솔
        원문이 원리적으로 없다. 그래서 이 키는 있을 때만 **추가로** 묶고, 서로 다를 때
        제목 판정을 뒤집지는 않는다(뒤집으면 정밀도가 아니라 재현을 잃는다).

        dict(신고) 와 str(기존 티켓 본문) 을 모두 받는다.
        """
        try:
            if isinstance(source, dict):
                observed = source.get("observed")
                raw = observed.get("console") if isinstance(observed, dict) else None
            else:
                m = BrowserTestService._CONSOLE_BLOCK_RE.search(str(source or ""))
                raw = m.group(1) if m else None
            return BrowserTestService._normalize_error(raw) if raw else ""
        except Exception:  # noqa: BLE001 — 판정 보조가 사이클을 깨면 안 된다
            return ""

    @staticmethod
    def _same_bug(new_title: str, new_sig: str, other_title: str, other_sig: str) -> bool:
        """같은 버그인가. 오류 서명이 양쪽에 있고 같으면 확정, 아니면 제목 규칙."""
        if new_sig and other_sig and new_sig == other_sig:
            return True
        return BrowserTestService._title_matches(new_title, other_title)

    @staticmethod
    def _count_prior_attempts(new_title: str, done_titles: List[str],
                              new_sig: str = "", sig_by_title: dict = None) -> int:
        """How many prior [Browser Test] tickets (completed/failed/canceled) are the same
        bug — i.e. how many fix attempts have already been made for this recurring bug.
        Count-based so completed ticket history stays IMMUTABLE (Alternative C).

        ⚠️ 오류 서명을 dedup 에만 먹이고 여기 안 먹이면 재발이 **조용히 억제**될 뿐
        신호가 안 올라온다 — 3회에서 사람을 부르는 park(`fix_unverified`)이 이 카운터에
        걸려 있기 때문이다. p90 19건은 "1건 + 18번 조용한 억제"가 되었을 뿐 여전히
        고쳐지지 않았을 것이다.
        """
        sigs = sig_by_title or {}
        return sum(
            1 for t in done_titles
            if BrowserTestService._same_bug(new_title, new_sig, t, sigs.get(t, ""))
        )

    @staticmethod
    async def _is_duplicate_bug(db, project_id: int, new_title: str, existing_titles: List[str],
                                new_sig: str = "", sig_by_title: dict = None) -> bool:
        """Check if a bug is the same as an existing ticket (error signature, else title)."""
        sigs = sig_by_title or {}
        return any(
            BrowserTestService._same_bug(new_title, new_sig, t, sigs.get(t, ""))
            for t in existing_titles
        )

    @staticmethod
    def should_mark_verified(created: int, persistent: int, suppressed: int) -> bool:
        """이번 사이클의 결과로 프로젝트를 '검수완료'로 올려도 되는가. **순수 함수**.

        `is_verified` 는 prod 배포 게이트를 여는 값이므로(project_intake_service.
        deploy_gates), 이 판정이 이 서비스에서 가장 위험한 한 줄이다. 분리해 두면
        로그 문구를 바꿔도 계약이 깨지지 않는다.

        - suppressed > 0 : 방금 관측됐는데 park 대기 중이라 티켓을 안 만든 버그가 있다.
                           **절대 검수완료로 넘기지 않는다** — 화면에서 다시 본 버그를
                           안고 배포 가능 상태가 된다.
        - persistent > 0 : 이전 수정이 유지되지 않았다(재발/park). 검수 아님.
        - created > 0    : 새 버그를 등록했다. 검수 아님.
        - 전부 0         : 관측된 버그가 모두 이미 열린 티켓의 중복 → 검수완료.
        """
        if suppressed > 0:
            return False
        return created == 0 and persistent == 0

    @staticmethod
    def decide_bug_actions(bugs, open_titles, done_titles, live_parked_titles, max_attempts,
                           sig_by_title=None, unresolved_in_window=0, max_unresolved=None):
        """관측된 버그들 → 처리 결정. **순수 함수** (DB·IO 없음).

        `deploy_gates` / `failure_gate.blocking_failure` 와 같은 이유로 분리했다 — 이
        판정이 이 서비스에서 가장 미묘한 부분인데, DB 루프 안에 묻혀 있으면 소스 문자열
        단언 말고는 검증할 방법이 없다.

        결정 순서가 곧 우선순위다:
          1. 이미 열린 티켓이 있다        → skip_open (처리 중이므로 중복 생성 안 함)
          2. 살아 있는 park 이 있다        → suppress (사람 응답 대기 — 검수완료 금지)
          3. 첫 관측                       → create
          4. 예산 내 재발                  → recur (새 연결 티켓, 이력 보존)
          5. 예산 소진                     → park (사람 호출)

        2번을 3~5번보다 **앞에** 두는 것이 요점이다. park 이 살아 있는 동안에는 시도
        횟수와 무관하게 아무 티켓도 만들지 않는다. 반대로 park 이 없으면(사람이 취소했든
        아직 안 세웠든) 5번이 park 을 **다시 세운다** — 그래야 프로젝트가 눈에 보이는
        티켓 하나로 막히고, 티켓도 신호도 없이 10분마다 재테스트만 도는 상태가 없어진다.
        """
        from dataclasses import dataclass

        @dataclass
        class _Decision:
            action: str
            bug: dict
            title: str
            raw_title: str
            attempts: int = 0
            # 이 판정을 내릴 때의 **살아 있는** 적체값. 호출부 로그가 이걸 찍어야 한다 —
            # 배치 시작 시점의 `unresolved_in_window` 를 찍으면 같은 사이클에서 발행한
            # 건이 예산을 먹은 경우 "0 unfinished 인데 cap" 이라는 모순으로 읽힌다
            # (실측 2026-08-10 11:04 #70: 7건 발견 → 5건 발행 → 6·7번째 파킹인데
            # 로그는 0 을 찍었다). 그 표기 때문에 이 경보의 오탐 판정법 자체를 쓸 수 없었다.
            #
            # ⚠️ 이름 그대로 **판정 시점**의 값이므로 모든 갈래에서 채운다. 일부만 채우면
            # 기본값 0 이 "적체 0" 으로 읽히는데 실제로는 "안 쟀음" 이다.
            backlog_at_decision: int = 0

        open_seen = list(open_titles or [])
        parked_seen = list(live_parked_titles or [])
        sigs = dict(sig_by_title or {})
        decisions = []
        backlog = int(unresolved_in_window or 0)
        budget = (BrowserTestService.MAX_UNRESOLVED_IN_WINDOW
                  if max_unresolved is None else max_unresolved)

        for bug in bugs or []:
            raw_title = bug.get("title", "Unknown bug")
            full_title = f"[Browser Test] {raw_title}"[:200]
            sig = BrowserTestService._error_signature(bug)

            def same(t, _title=full_title, _sig=sig):
                return BrowserTestService._same_bug(_title, _sig, t, sigs.get(t, ""))

            if any(same(t) for t in open_seen):
                decisions.append(_Decision("skip_open", bug, full_title, raw_title,
                                           backlog_at_decision=backlog))
                continue

            if any(same(t) for t in parked_seen):
                decisions.append(_Decision("suppress", bug, full_title, raw_title,
                                           backlog_at_decision=backlog))
                continue

            attempts = BrowserTestService._count_prior_attempts(
                full_title, done_titles or [], sig, sigs
            )

            # ⚠️ **park 은 적체 상한보다 앞이다. 순서가 계약이다.**
            #
            # 두 "예산"의 이름이 비슷해서 덮인 줄로 오해하기 쉬운데, 남기는 것이 다르다:
            #   park          FAILED(fix_unverified) → 프로젝트가 자격에서 빠져 **E2E 가 멈춘다**
            #   backlog_park  아무것도 안 남긴다 → 10분마다 계속 돈다
            #
            # 적체 검사를 먼저 두면, 적체가 쌓인 상황에서만 3진 아웃이 막힌다. 그런데
            # 적체가 쌓이는 상황은 **정의상 재발이 반복되는 상황**이라, 사람을 불러야 할
            # 바로 그때에만 호출이 사라진다 — 인용한 p90 19건이 정확히 그 모양이다.
            # 이 시리즈가 containment 규칙을 기각한 논리("조용히 억제하지 말고 사람을
            # 불러라")가 여기서만 뒤집히면 안 된다.
            #
            # park 을 통과시켜도 파일업이 되지 않는다: 그 제목은 다음 사이클부터
            # `live_parked_titles` 로 잡혀 suppress 되고, 프로젝트 자체가 자격에서 빠진다.
            if attempts >= max_attempts:
                action = "park"
            elif backlog >= budget:
                action = "backlog_park"
            elif attempts == 0:
                action = "create"
            else:
                action = "recur"

            decisions.append(_Decision(action, bug, full_title, raw_title, attempts,
                                       backlog_at_decision=backlog))
            if action in ("park", "backlog_park"):
                parked_seen.append(full_title)
            else:
                open_seen.append(full_title)
                # 방금 발행한 것도 아직 완료가 아니므로 적체에 더한다.
                backlog += 1
            if sig:
                sigs[full_title] = sig

        return decisions

    @staticmethod
    def _compose_bug_description(bug: dict) -> str:
        """신고(dict) → 티켓 본문. 관측을 1차 사실로, 원인 추정을 가설로 표시한다.

        구 형식(`description` 자유텍스트)도 그대로 받는다 — 모델이 옛 형식으로 답하거나
        재생 테스트가 옛 데이터를 쓰는 경우가 있어, 형식 흔들림으로 신고를 잃지 않는다.
        """
        observed = bug.get("observed")
        legacy = str(bug.get("description") or "").strip()

        if not isinstance(observed, dict) or not any(
            str(observed.get(k) or "").strip() for k in ("url", "what_you_saw", "console", "steps")
        ):
            # 구 형식 — 본문은 그대로 두고 수정 규율만 덧붙인다.
            return (legacy or "No description") + BrowserTestService._FIXER_DISCIPLINE

        def _field(key: str) -> str:
            return str(observed.get(key) or "").strip()

        parts = ["## 🔴 관측된 현상 (1차 사실 — 배포된 앱에서 직접 확인)"]
        if _field("url"):
            parts.append(f"- **URL**: {_field('url')}")
        if _field("what_you_saw"):
            parts.append(f"- **화면에서 본 것**: {_field('what_you_saw')}")
        if _field("console"):
            parts.append(f"- **콘솔/네트워크 원문**:\n```\n{_field('console')}\n```")
        if _field("steps"):
            parts.append(f"\n**재현 절차 (실제로 수행한 것)**\n{_field('steps')}")

        expected = str(bug.get("expected") or "").strip()
        if expected:
            parts.append(f"\n**기대 동작**: {expected}")

        suspected = str(bug.get("suspected_cause") or "").strip()
        if suspected:
            parts.append(
                "\n## ⚠️ 원인 추정 (검증되지 않음 — 참고용)\n"
                f"{suspected}\n\n"
                "위 추정은 테스트 에이전트의 **가설**이며 확인된 사실이 아니다."
            )

        if legacy:
            parts.append(f"\n---\n{legacy}")

        return "\n".join(parts) + BrowserTestService._FIXER_DISCIPLINE

    # 수정자에게 붙는 고정 규율. 관측과 추측을 가른 것(P2)이 실효를 가지려면, 수정자가
    # 둘을 어떻게 다뤄야 하는지까지 명시해야 한다 — 이 문단이 없으면 수정자는 예전처럼
    # 추측만 반증하고 "고칠 것 없음"으로 종결한다(p90 19건이 전부 그랬다).
    _FIXER_DISCIPLINE = """

---
### 이 티켓을 고칠 때 지켜야 할 것

- **관측이 1차 사실이고, 원인 추정은 가설이다.** 추정이 틀렸다는 것이 관측이 틀렸다는
  뜻은 아니다. 추정만 반증하고 "고칠 것 없음"으로 끝내지 말 것 — 추정이 틀렸다면
  **관측을 설명하는 다른 원인을 찾아라.**
- 관측이 사실인지부터 확인하라. 관측된 URL·콘솔 원문이 지금 코드에서 어떻게 발생할 수
  있는지 호출 경로를 따라가라.
- **소스는 정상인데 관측이 사실인 경우가 있다.** 배포 산출물(빌드 캐시·번들 분할·
  환경변수·구버전 컨테이너) 문제일 수 있다. 이때는 소스를 억지로 고치지 말고, 작업
  요약에 **`DEPLOY_ARTIFACT_SUSPECTED` 만 적힌 줄**을 하나 넣어라 — 그 줄에는 다른
  글자를 붙이지 말고, 근거(정상임을 확인한 파일·행, 관측이 소스로 설명되지 않는 이유)는
  그 다음 줄부터 적는다. 그건 실패가 아니라 **정확한 진단**이다.
- 관측된 요소가 화면에 아예 없다면 의도된 제거일 수 있다. 그때는 그 사실을 근거와 함께
  보고하라(없는 것을 되살리지 말 것)."""

    @staticmethod
    async def _create_bug_tickets(project_id: int, bugs: List[dict]):
        from app.models import async_session_maker, Ticket
        from app.models.ticket import TicketCategory, TicketStatus
        from app.services.failure_gate import ALWAYS_BLOCKING_FAILURE_KINDS
        from sqlalchemy import func, select

        async with async_session_maker() as db:
            # Open bug tickets (still queued/working): a match = already tracked → skip.
            open_result = await db.execute(
                select(Ticket.title).where(
                    Ticket.project_id == project_id,
                    Ticket.category == TicketCategory.BUG,
                    Ticket.status.in_([TicketStatus.REGISTERED, TicketStatus.PROCESSING]),
                )
            )
            open_titles = [row[0] for row in open_result.all()]

            # Done [Browser Test] tickets (COMPLETED or FAILED): a match = a prior fix
            # did NOT hold (recurrence). We count them to bound retries WITHOUT ever
            # mutating a completed ticket — completed tickets are an immutable work-history
            # record (Alternative C, revised). Each recurrence spawns a NEW linked ticket.
            # ⚠️ CANCELED 를 반드시 포함한다. 이 목록이 재시도 예산(3회)을 세는 근거인데,
            # `_auto_cancel_stale_browser_test_tickets` 가 매 사이클 FAILED → CANCELED 로
            # 바꾸기 때문에, CANCELED 를 빼면 **카운터가 매번 0 으로 리셋되어 3진 아웃이
            # 한 번도 발동하지 못한다**. 그러면 같은 오탐이 영원히 "신규 버그" 로 재발행된다.
            #
            # 실측(2026-08-03, 프로젝트 91): 같은 버그가 43분 동안 4번 등록됐고
            # (#3124 19:51 → #3125 20:02 → #3126 20:15 → #3127 20:25) 네 건 모두
            # fix_verify_attempts=0 이었다. 제목 겹침은 0.714 로 임계값(0.6)을 넘었으므로,
            # CANCELED 만 포함됐다면 두 번째부터 재발로 잡혀 3회에서 멈췄을 상황이다.
            #
            # 사람이 "이건 오탐" 이라며 취소한 건도 여기 포함된다 — 그게 맞다. 사람이 아니라고
            # 판단한 버그일수록 다시 올라오면 안 된다.
            done_result = await db.execute(
                select(Ticket.title, Ticket.status, Ticket.failure_kind).where(
                    Ticket.project_id == project_id,
                    Ticket.category == TicketCategory.BUG,
                    Ticket.status.in_([
                        TicketStatus.COMPLETED, TicketStatus.FAILED, TicketStatus.CANCELED,
                    ]),
                    Ticket.title.like("[Browser Test]%"),
                )
            )
            done_rows = done_result.all()
            done_titles = [r[0] for r in done_rows]

            # **살아 있는** park 만 억제 근거로 쓴다 — 취소된 park 은 여기 들어오지 않는다.
            #
            # 예전에는 CANCELED 도 park 으로 쳤다. 자동 취소가 park 을 FAILED → CANCELED 로
            # 바꿔 버렸기 때문에 그러지 않으면 park 이 무의미했던 것인데, 이 PR 에서 자동
            # 취소가 park 을 건드리지 않게 됐으므로 그 근거가 사라졌다. 그대로 두면 **출구
            # 없는 무한 루프**가 된다: 사람이 park 을 취소 → 다음 사이클에 프로젝트가 자격을
            # 통과 → E2E 가 같은 버그를 다시 관측 → 취소된 제목이 park 으로 매치되어 티켓도
            # 신호도 없이 억제 → 10분 뒤 동일 반복. is_verified 는 영영 안 켜지고(= prod
            # 게이트가 이유 없이 닫힘) Playwright+CLI 풀 실행만 10분마다 영구히 돈다.
            #
            # 이제 park 이 없으면 아래 2c 가 park 을 **다시 세운다**. 그러면 프로젝트는
            # 눈에 보이는 FAILED 티켓 하나로 막히고 루프는 거기서 멈춘다. 사람의 탈출구는
            # 취소가 아니라 (a) 실제 수정 또는 (b) 수동 검수완료(`POST /api/admin/projects/
            # {id}/verify`)다 — 검수완료는 자격 조건(is_verified==False)에서 빠지므로 확실히
            # 끝난다.
            #
            # ⚠️ `done_titles`(재시도 예산 카운터)는 CANCELED 를 계속 포함한다 — PR #183 의
            # 수정이며 성격이 다르다. 그건 "몇 번 시도했나"를 세는 것이고, 이건 "지금 사람
            # 응답을 기다리는 티켓이 있나"를 보는 것이다.
            live_parked_titles = [
                r[0] for r in done_rows
                if r[1] == TicketStatus.FAILED and r[2] in ALWAYS_BLOCKING_FAILURE_KINDS
            ]

            # 오류 서명 색인. 기존 티켓의 콘솔 원문은 본문의 펜스 블록에 들어 있다
            # (`_compose_bug_description`). 제목이 매 사이클 다시 쓰여도 이 값은 안 변한다.
            sig_rows = await db.execute(
                select(Ticket.title, Ticket.description).where(
                    Ticket.project_id == project_id,
                    Ticket.category == TicketCategory.BUG,
                    Ticket.title.like("[Browser Test]%"),
                )
            )
            sig_by_title = {}
            for _t, _d in sig_rows.all():
                _sig = BrowserTestService._error_signature(_d)
                if _sig:
                    sig_by_title[_t] = _sig

            # 최근 창 안에 발행해 놓고 **완료로 끝나지 않은** [Browser Test] 수.
            #
            # COMPLETED 만 뺀다. CANCELED 는 반드시 포함한다 — 자동 취소가 매 사이클
            # FAILED 를 CANCELED 로 지우므로, 빼면 카운터가 항상 0 이 되어 상한이 한 번도
            # 발동하지 못한다. MAX_UNRESOLVED_IN_WINDOW 주석 참조.
            from datetime import timedelta
            since = datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None) - timedelta(
                hours=BrowserTestService.ISSUE_WINDOW_HOURS
            )
            backlog_row = await db.execute(
                select(func.count()).select_from(Ticket).where(
                    Ticket.project_id == project_id,
                    Ticket.title.like("[Browser Test]%"),
                    Ticket.created_time >= since,
                    Ticket.status != TicketStatus.COMPLETED,
                )
            )
            unresolved_in_window = int(backlog_row.scalar() or 0)

            MAX = BrowserTestService.MAX_FIX_VERIFY_ATTEMPTS
            created = recurred = parked = skipped = suppressed = backlog_parked = 0

            # local import: 이 모듈은 claude_service 를 지연 import 한다(순환 회피, 위 255행)
            from .claude_service import warn_on_long_titles

            for decision in BrowserTestService.decide_bug_actions(
                bugs, open_titles, done_titles, live_parked_titles, MAX,
                sig_by_title=sig_by_title, unresolved_in_window=unresolved_in_window,
            ):
                bug, title = decision.bug, decision.title
                attempts = decision.attempts
                desc = BrowserTestService._compose_bug_description(bug)

                # 제목 길이 계측(경고만, 티켓은 그대로) — 실측 2026-08-20~09-01 에서 70자
                # 초과 128건 중 `[Browser Test]` 가 40건(31%)이고 그 계열 자체의 초과율은
                # **91%** 다. 프롬프트는 이 서비스의 몫이라 여기서 고치지 않지만, 계측까지
                # 빼면 `TICKET_TITLE_*` 를 다시 고를 때 **가장 심한 모집단이 빠진 분포**를
                # 보게 된다. ⚠️ 티켓을 실제로 만드는 갈래에서만 잰다 — skip/suppress 까지
                # 세면 같은 제목이 10분마다 다시 계상돼 분포가 부풀려진다.
                if decision.action in ("create", "recur", "park"):
                    warn_on_long_titles([{"title": title}], project_id)

                if decision.action == "skip_open":
                    logger.info("[BrowserTest] Skipped (already open): %s", decision.raw_title[:60])
                    skipped += 1

                elif decision.action == "suppress":
                    # 방금 화면에서 **다시 관측된** 버그인데, 살아 있는 park 이 사람 응답을
                    # 기다리는 중이라 티켓을 또 만들지 않는다. `skipped` 와 절대 합치면 안 된다 —
                    # `skipped` 는 호출부에서 검수완료로 이어지는데 이건 정반대 상황이다.
                    suppressed += 1
                    logger.warning(
                        "[BrowserTest] Observed again but suppressed (park awaiting human): %s",
                        decision.raw_title[:60],
                    )

                elif decision.action == "create":
                    db.add(Ticket(
                        title=title, description=desc, project_id=project_id,
                        category=TicketCategory.BUG, status=TicketStatus.REGISTERED,
                        # ⚠️ **모델을 반드시 박는다** — 비우면 `settings.claude_model`
                        # ("default")로 떨어져 `--model` 인자가 안 붙고 CLI 가 `claude-sonnet-5`
                        # 를 고른다. 근거·측정법은 `code_review_service._register_tickets` 의
                        # 같은 자리에 있다(요약: CLI `--model` 인자로 조인하면 n=828 예외 0,
                        # 배율 중앙 sonnet-4-6 0.608 / opus-5 0.745 / sonnet-5 0.807).
                        # 모델을 비우는 곳은 이 서비스와 코드리뷰 둘뿐이었다.
                        # UI 결함 수정이라 sonnet 으로 박는다 — 배율도 가장 싸다.
                        recommended_model="sonnet",
                    ))
                    created += 1

                elif decision.action == "recur":
                    # 이전 완료 티켓은 건드리지 않는다(이력 보존, Alternative C) — 같은 제목을
                    # 공유하는 새 티켓이 사슬을 잇는다.
                    link_note = (
                        f"\n\n---\n[재발 {attempts + 1}/{MAX}] 이전 수정이 배포됐지만 배포 코드에서 "
                        "이 버그가 다시 관측되었습니다. 동일 제목의 이전 [Browser Test] 티켓(이전 시도)들을 참고하세요."
                    )
                    db.add(Ticket(
                        title=title, description=desc + link_note, project_id=project_id,
                        category=TicketCategory.BUG, status=TicketStatus.REGISTERED,
                        fix_verify_attempts=attempts + 1,
                        recommended_model="sonnet",
                    ))
                    recurred += 1
                    logger.info("[BrowserTest] Recurrence → new linked ticket (attempt %d/%d): %s",
                                attempts + 1, MAX, decision.raw_title[:50])

                elif decision.action == "park":
                    park_note = (
                        f"\n\n---\n🔁 자동 재시도 중단: 이 버그는 수정·배포 후에도 {MAX}회 재발했습니다. "
                        "사람이 검토해야 합니다. 동일 제목의 이전 [Browser Test] 티켓(시도 이력)을 참고하세요."
                    )
                    db.add(Ticket(
                        title=title, description=desc + park_note, project_id=project_id,
                        category=TicketCategory.BUG, status=TicketStatus.FAILED,
                        failure_kind="fix_unverified",
                        failure_reason=f"🔁 재검증 반복 실패: 수정·배포 후에도 {MAX}회 재발 — 자동 재시도 중단, 사람 검토 필요.",
                        fix_verify_attempts=attempts,
                        # ⚠️ **park 은 FAILED 라 지금은 안 돈다. 그래도 모델을 박는다.**
                        # 이 티켓은 사람 보라고 만든 것이고, 사람이 본 다음 하는 가장 흔한
                        # 행동이 재등록이다. 그런데 `tickets.re_register_ticket`(api/tickets.py)
                        # 은 status·retry_count·failure_* 만 손대고 `recommended_model` 은
                        # **그대로 둔다** — 비어 있으면 그 순간 `--model` 없음 → sonnet-5 로
                        # 돌아, 이 PR 이 없앤 추첨이 사람 손을 거쳐 되돌아온다.
                        # (자동 재등록은 `fix_unverified` 가 `_NO_AUTO_RETRY_FAILURE_KINDS`
                        #  에 있어 빠지므로, 새는 경로는 사람이 누르는 재등록 하나다.)
                        # 지금 비용은 0 이고(안 돈다), 값을 하는 것은 재등록되는 순간이다.
                        # ⚠️ 「모델이 있으면 돌 티켓으로 오해된다」는 근거로 비워 뒀었는데
                        # 틀렸다 — **도는지 여부를 말하는 것은 `status` 다.**
                        recommended_model="sonnet",
                    ))
                    parked += 1
                    logger.warning("[BrowserTest] Recurrence budget exhausted → parked human-review ticket: %s",
                                   decision.raw_title[:50])

                elif decision.action == "backlog_park":
                    # 미해결 적체 상한. **티켓을 만들지 않는다** — 이 상한의 존재 이유가
                    # "고쳐지지 않는 신고가 쌓이는 것"이므로 여기서 또 티켓을 만들면 형태만
                    # 바뀐 같은 적체가 된다.
                    #
                    # 신호는 둘이다: 이 경고 로그와, `suppressed` 로 세어
                    # `should_mark_verified` 가 **검수완료를 막는 것**(= prod 배포 게이트가
                    # 닫힌 채로 있음). 그리고 그 상태는 **스스로 풀린다** — 창이 흘러가거나
                    # 앞선 신고가 완료되면 예산이 돌아온다. 사람이 지워야 하는 티켓을 남기지
                    # 않는다(#118 의 교훈: 남은 실패 한 건이 검수를 영구히 멈췄다).
                    #
                    # ⚠️ 드롭이 아니라 **지연**이다. `last_tested_commit` 은 `_mark_verified`
                    # 안에서만 전진하는데 억제되면 `should_mark_verified` 가 False 라 호출되지
                    # 않는다 → diff 기준이 그대로 → 다음 사이클에 같은 범위를 다시 본다.
                    #
                    # ⚠️ **오탐 서명**: 이 경고가 찍혔는데 그 프로젝트의 최근 [Browser Test]
                    # 가 **대부분 COMPLETED** 라면 오탐이다 — 끝내 완료 안 된 소수가 24시간
                    # 창의 영구 바닥이 되어 여유를 먹은 것이다(실측 p64: 74건 중 CANCELED 4
                    # 건이 바닥이 되어 적체 4에 46회 앉아 있었다). 그때는 그 미완료 티켓을
                    # 처리(수정 또는 취소 사유 확정)하는 것이 상한값을 올리는 것보다 맞다.
                    backlog_parked += 1
                    logger.warning("%s", BrowserTestService.backlog_cap_message(
                        project_id, decision.backlog_at_decision, unresolved_in_window,
                        decision.raw_title,
                    ))

            await db.commit()
            if skipped or recurred or parked or suppressed or backlog_parked:
                logger.info(
                    "[BrowserTest] Project #%d: %d created, %d recurred, %d parked, "
                    "%d deduped, %d suppressed, %d backlog-capped",
                    project_id, created, recurred, parked, skipped, suppressed, backlog_parked,
                )
            # backlog_parked 는 suppressed 로 합산한다 — 방금 화면에서 본 버그를 티켓 없이
            # 넘긴 상황이라 `should_mark_verified` 의 계약("억제된 관측이 있으면 검수완료
            # 금지")이 그대로 적용돼야 한다.
            return {"created": created, "recurred": recurred, "parked": parked,
                    "suppressed": suppressed + backlog_parked, "backlog_capped": backlog_parked}

    # ========== Stale Ticket Cleanup ==========

    @staticmethod
    async def _auto_cancel_stale_browser_test_tickets(db, project_id: int) -> int:
        """Auto-cancel [Browser Test] FAILED tickets before verification check.

        Safe because:
        - Only touches system-generated tickets ([Browser Test] prefix)
        - If bug still exists, next verification cycle will re-discover it
        - User-created FAILED tickets are never touched

        ⚠️ **park(`fix_unverified`)은 절대 취소하지 않는다.** 그건 "고치다 실패했다"가
        아니라 이 서비스가 **사람을 호출한 것**이다(수정·배포 후에도 3회 재발). 제목
        접두사만 보고 싸잡아 취소하면 호출이 다음 사이클에 사라지고, `_create_bug_tickets`
        는 그 버그를 parked 중복으로 건너뛰므로 **관측된 버그가 살아 있는데 프로젝트가
        검수완료로 찍힌다**. 그 값(`is_verified`)이 prod 배포 게이트를 연다.
        "버그가 남아 있으면 다음 사이클에 다시 발견된다"는 이 함수의 전제가 park 에는
        성립하지 않는다 — park 된 제목은 재발행 대상에서 영구 제외되기 때문이다.
        """
        from app.models import Ticket
        from app.models.ticket import TicketStatus
        from sqlalchemy import or_, select
        from app.services.failure_gate import ALWAYS_BLOCKING_FAILURE_KINDS

        result = await db.execute(
            select(Ticket).where(
                Ticket.project_id == project_id,
                Ticket.status == TicketStatus.FAILED,
                Ticket.title.like("[Browser Test]%"),
                or_(
                    Ticket.failure_kind.is_(None),
                    Ticket.failure_kind.notin_(tuple(ALWAYS_BLOCKING_FAILURE_KINDS)),
                ),
            )
        )
        stale = result.scalars().all()

        for ticket in stale:
            ticket.status = TicketStatus.CANCELED

        if stale:
            await db.commit()
            logger.info("[BrowserTest] Auto-canceled %d stale browser test ticket(s) for project #%d",
                        len(stale), project_id)

        return len(stale)

    # ========== Environment ==========

    @staticmethod
    def _get_clean_env() -> dict:
        """Remove CLAUDECODE env var to prevent nested session issues."""
        env = os.environ.copy()
        env.pop("CLAUDECODE", None)
        return env

    # ========== Process Management ==========

    def _kill_process_group(self, process: asyncio.subprocess.Process):
        """Kill process and its entire process group."""
        try:
            pgid = os.getpgid(process.pid)
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                process.kill()
            except ProcessLookupError:
                pass

    def cleanup_orphan_processes(self):
        """Kill any orphaned Playwright/Chromium processes from previous runs."""
        import subprocess
        try:
            result = subprocess.run(
                ["pkill", "-f", "playwright.*headless"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode == 0:
                logger.info("[BrowserTest] Cleaned up orphan Playwright processes")
        except Exception:
            pass

    async def reset_interrupted_tests(self):
        """Reset last_browser_test_time for projects that were mid-test when server stopped."""
        from app.models import async_session_maker, Project
        from sqlalchemy import select
        try:
            async with async_session_maker() as db:
                result = await db.execute(
                    select(Project).where(Project.last_browser_test_time.isnot(None))
                )
                projects = result.scalars().all()
                for project in projects:
                    project.last_browser_test_time = None
                if projects:
                    await db.commit()
                    logger.info("[BrowserTest] Reset %d interrupted test(s)", len(projects))
        except Exception as e:
            logger.warning("[BrowserTest] Failed to reset interrupted tests: %s", e)

    async def shutdown(self):
        """Kill all active test processes on server shutdown."""
        for pid, process in list(self._active_processes.items()):
            logger.info("[BrowserTest] Killing test process for project #%d", pid)
            self._kill_process_group(process)
        self._active_processes.clear()
        self._testing_project_ids.clear()

    # Playwright MCP 산출물의 실제 모양(실측, CLI 트랜스크립트 1,965세션):
    #   - 에이전트가 지은 이름의 이미지 — `interview-section.png`, `weekly-plan-tab.png`
    #   - 파일명을 안 넘긴 경우 MCP 가 만드는 `.playwright-mcp/` **디렉토리**
    #     (`page-<ISO8601>.png` + 같은 이름의 `.yml` 접근성 스냅샷)
    # ⚠️ **이름으로 판별하지 않는다** — 이름은 에이전트가 짓는다. 옛 규칙
    # (`screenshot*`/`snapshot*` 접두사)은 고유 이름 225개 중 **3개**만 잡았고
    # `.playwright-mcp/` 는 하나도 못 잡았다. 그래서 "이 디렉토리는 비어 있어야 한다"는
    # 전제 그대로, **확장자만** 보고 걷는다.
    # `.md` 는 일부러 뺐다 — Playwright 는 `.md` 를 만들지 않고(이미지 + `.yml` 접근성
    # 스냅샷), 브라우저 테스트는 `Write` 툴이 막혀 있어 에이전트도 못 만든다. 공용
    # 디렉터리에서 `.md` 를 지우면 그건 남의 것을 지우는 것이다.
    _ARTIFACT_SUFFIXES = {".png", ".yml", ".yaml", ".jpeg", ".jpg"}
    _ARTIFACT_DIR_NAME = ".playwright-mcp"
    _ARTIFACT_DIR_PREFIX = "bt_artifacts_"

    # 실패하거나 버그를 신고한 실행의 산출물만 보존하는 자리.
    #
    # ⚠️ **`/tmp` 로는 안 된다.** alpha 의 `/tmp` 는 tmpfs(RAM 7.8G)라 거기 남기면
    # 디스크가 아니라 메모리를 먹는다(위 `cleanup_orphan_artifact_dirs` 주석의 실측).
    # `ai_outputs/` 는 실제 디스크(62G 여유)이고 이미 gitignore 대상이며, 같은 실행의
    # PTY 세션 기록(`ai_outputs/pty_sessions/`)이 있는 자리라 조사할 때 한 곳만 보면 된다.
    _RETAINED_ARTIFACT_ROOT = (
        Path(__file__).resolve().parent.parent.parent / "ai_outputs" / "browser_test_artifacts"
    )
    # 무한정 쌓지 않는다. 넷 다 걸고, 지운 개수는 로그로 남긴다(조용히 자르지 않는다).
    _RETAINED_MAX_RUNS = 20
    _RETAINED_TTL_DAYS = 7
    # ⚠️ 전역 상한만 두면 **시끄러운 프로젝트 하나가 슬롯을 다 먹는다**(리뷰 #218 재현:
    # p90 이 20개를 채우자 나머지 4개 프로젝트가 전멸). 조사가 필요한 건 보통 "그 프로젝트"
    # 가 아니라 "지금 이상한 프로젝트" 라서, 프로젝트별로도 자리를 남겨 둔다.
    _RETAINED_MAX_RUNS_PER_PROJECT = 5
    # 디스크를 먹는 건 개수가 아니라 바이트다. 판당 크기를 측정해 둔 적이 없으므로
    # 이 값은 **정상 운영에서는 걸리지 않을 백스톱**으로 잡았다(스크린샷 몇 MB × 20판).
    # 걸리면 로그에 남으므로, 실제로 걸리거든 그때 실측해서 조정하면 된다.
    _RETAINED_MAX_TOTAL_BYTES = 1 * 1024 ** 3  # 1GB

    @staticmethod
    def _sweep_artifacts(target: Path) -> int:
        """Collect Playwright artifacts left directly under `target`.

        `target` 는 **비어 있어야 하는** 디렉토리(prompt-only cwd)라는 전제 위에서만
        안전하다 — 그래서 호출부가 둘뿐이다(`_cleanup_artifacts`, 그리고 기동 시
        `cleanup_legacy_artifacts`). 임의 디렉토리에 대고 부르면 안 된다.
        """
        count = 0
        try:
            resolved = target.resolve()
        except Exception:
            return 0

        # `.playwright-mcp/` 통째로
        try:
            nested = resolved / BrowserTestService._ARTIFACT_DIR_NAME
            if nested.is_dir():
                shutil.rmtree(nested, ignore_errors=True)
                count += 1
        except Exception:
            pass

        try:
            entries = list(resolved.iterdir())
        except Exception:
            return count
        for f in entries:
            try:
                if f.is_file() and f.suffix.lower() in BrowserTestService._ARTIFACT_SUFFIXES:
                    f.unlink()
                    count += 1
            except Exception:
                pass
        return count

    @staticmethod
    def _remove_artifact_dir(artifact_dir: Optional[Path]) -> None:
        """Delete this run's private artifact dir. Best-effort, never raises."""
        if not artifact_dir:
            return
        try:
            shutil.rmtree(artifact_dir, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass

    def _finish_artifact_dir(
        self,
        artifact_dir: Optional[Path],
        project_id: int,
        retain_reason: Optional[str],
    ) -> Optional[Path]:
        """실행이 끝났다 — 산출물을 버리거나(`retain_reason=None`) 보존한다.

        ⚠️ **왜 전부 버리지 않게 됐나.** 격리를 도입할 때의 근거는 "팩토리 코드가 사후에
        읽는 곳이 없으므로 삭제해도 안전하다" 였다. 읽는 주체를 **코드로만** 셌던 것이
        틀렸다 — 검수가 이상하게 끝나면 **사람이 읽는다**. 실측(2026-08-14 #70): 18:31 에
        `/api/elderly/analyze-image` 401 을 맞고 로그인 화면에서 26분 멈춘 판을 조사하는데,
        원인을 가릴 유일한 증거가 `console-*.log` 와 `page-*.yml` 이었고 19:06 에 판이
        끝나면서 **조사 중에 통째로 사라졌다**. 같은 날 오탐 티켓 #3343 도 콘솔 원문
        (OpenAI `image_parse_error`)으로 판정했는데, 그 역시 살아 있는 판에서 겨우 건졌다.

        그렇다고 전부 남기면 10분마다 도는 실행이 디스크를 채운다. 그래서 **버릴 수 없는
        판만** 남긴다 — 실패했거나(`no_result`/`parse_error`/`incomplete_report`/`error`) 버그를 신고한(`bugs_found`) 판.
        통과 판의 원본 산출물은 지우되, 프로젝트별 최신 verification report는 별도 보존한다.

        보존은 복사가 아니라 **이동**이다: 원본이 tmpfs(RAM)에 있으므로 옮겨야 RAM 이
        풀린다. 어떤 실패도 검수 결과에 영향을 주지 않는다(전부 삼키고 로그만 남긴다).
        """
        if not artifact_dir or not retain_reason:
            self._remove_artifact_dir(artifact_dir)
            return None

        retained: Optional[Path] = None
        dest: Optional[Path] = None
        try:
            if not artifact_dir.is_dir() or not any(artifact_dir.iterdir()):
                # 빈 디렉터리를 남기면 보존 슬롯만 먹고 조사에는 쓸모가 없다.
                self._remove_artifact_dir(artifact_dir)
                return None

            self._RETAINED_ARTIFACT_ROOT.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y%m%d-%H%M%S")
            dest = self._RETAINED_ARTIFACT_ROOT / f"p{project_id}_{stamp}_{retain_reason}"
            # 같은 초에 두 판이 끝나도 덮어쓰지 않는다.
            suffix = 1
            while dest.exists():
                dest = self._RETAINED_ARTIFACT_ROOT / f"p{project_id}_{stamp}_{retain_reason}_{suffix}"
                suffix += 1

            shutil.move(str(artifact_dir), str(dest))
            # ⚠️ **보존 시각을 직접 찍는다.** `shutil.move` 는 디렉터리 mtime 을 **보존**한다
            # (같은 파일시스템의 rename 도, 크로스디바이스 copytree 폴백도 — 리뷰 #218 에서
            # 양쪽 확인). 그러면 mtime 은 "언제 보존했나" 가 아니라 "에이전트가 마지막으로
            # 뭔가 쓴 게 언제인가" 가 되고, 정리 순서가 그 값으로 정해지는 순간 **이 PR 이
            # 남기려던 종류의 판이 가장 먼저 쫓겨난다**: 멈춘 판은 idle 감지가 꺼져 있어
            # (위 MAX_CONCURRENT_TESTS 주석) 마지막 쓰기 이후 워치독 상한을 통째로 채우고
            # 끝나므로, 같은 시각에 끝난 정상 판보다 mtime 이 45~90분 낡아 보인다. 이 PR 의
            # 동기가 된 판이 정확히 그 모양이다(18:31 정지 → 19:06 워치독 timeout).
            os.utime(dest, None)
            retained = dest
            logger.warning(
                "[BrowserTest] Project #%d: kept %s artifacts for inspection at %s (%s)",
                project_id, retain_reason, dest, self._format_dir_size(dest),
            )
        except Exception as e:  # noqa: BLE001 — 보존 실패가 검수를 깨지 않는다
            logger.warning(
                "[BrowserTest] Project #%d: failed to keep artifacts (%s): %s",
                project_id, retain_reason, e,
            )
            # ⚠️ **반쪽 보존물을 남기지 않는다** (리뷰 #218 2차, 실행으로 확인).
            # `shutil.move` 는 크로스디바이스면 copytree 폴백이라 도중에 실패하면
            # `dest` 가 **일부만 복사된 채로** 남는다 — alpha 는 tmpfs(/tmp) → 디스크
            # (ai_outputs) 이므로 그 폴백이 **기본 경로**이고, 따라서 이게 그 환경의
            # 기본 실패 모양이다. 이름이 정상 보존물과 똑같아서 조사하는 사람이 반쪽인
            # 줄 모르고, 슬롯을 먹고, 이 경로엔 prune 이 안 붙어 있어 실패가 반복되면
            # 쌓인다. 원본과 함께 지운다 — 반쪽 증거는 증거가 아니다.
            self._remove_artifact_dir(dest)
            self._remove_artifact_dir(artifact_dir)
            return None
        finally:
            # 원본은 어느 경로로든 남지 않아야 한다(이동에 실패했다면 위에서 지웠다).
            if artifact_dir.exists():
                self._remove_artifact_dir(artifact_dir)

        self.prune_retained_artifacts()
        return retained

    @staticmethod
    def _dir_size_bytes(path: Path) -> Optional[int]:
        """디렉터리 총 바이트. 못 재면 None(호출부가 '모른다'로 다뤄야 한다)."""
        try:
            return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _format_bytes(total: Optional[int]) -> str:
        """보존한 것이 얼마나 큰지 로그에 남긴다. 못 재면 'size unknown'."""
        if total is None:
            return "size unknown"
        size = float(total)
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024 or unit == "GB":
                return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
            size /= 1024
        return "size unknown"

    def _format_dir_size(self, path: Path) -> str:
        return self._format_bytes(self._dir_size_bytes(path))

    @staticmethod
    def _retained_project_key(name: str) -> str:
        """보존 디렉터리 이름(`p70_20260814-190647_no_result`)에서 프로젝트 자리를 뽑는다.

        모양이 다른 이름은 자기 이름 전체를 키로 쓴다 — 알 수 없는 것들을 한 그룹으로
        묶어 서로 밀어내게 만들면, 그게 곧 조용한 삭제다.
        """
        head = name.split("_", 1)[0]
        return head if head.startswith("p") and head[1:].isdigit() else name

    def prune_retained_artifacts(self) -> int:
        """보존분을 TTL + 개수(전역/프로젝트별) + 총 바이트로 자른다. 기동 시에도 한 번 돈다.

        ⚠️ 자른 것은 **반드시 로그로 남긴다**. 조용히 자르면 나중에 조사하는 사람이
        "그 판은 보존 대상이 아니었나 보다" 로 읽는다 — 실제로는 우리가 지운 것이다.
        그래서 사유별 개수를 따로 센다(무엇 때문에 잘렸는지가 곧 상한 조정의 근거다).

        정렬 키는 mtime 이고, 그 값은 `_finish_artifact_dir` 이 보존 시점에 직접 찍는다
        (`os.utime`). `shutil.move` 가 원본 mtime 을 그대로 옮기기 때문인데, 그러면
        **멈춘 판이 가장 낡아 보여 제일 먼저 쫓겨난다** — 자세한 건 그쪽 주석 참고.
        """
        removed = 0
        reasons = {"ttl": 0, "global_cap": 0, "project_cap": 0, "bytes": 0}
        try:
            root = self._RETAINED_ARTIFACT_ROOT
            if not root.is_dir():
                return 0
            dirs = sorted(
                (d for d in root.iterdir() if d.is_dir()),
                key=lambda d: d.stat().st_mtime,
                reverse=True,
            )
            cutoff = datetime.now().timestamp() - self._RETAINED_TTL_DAYS * 86400
            keep: List[Path] = []
            per_project: Dict[str, int] = {}
            kept_bytes = 0
            for d in dirs:
                key = self._retained_project_key(d.name)
                size = self._dir_size_bytes(d)
                # 못 잰 것은 0 으로 친다 — 재기 실패를 이유로 증거를 버리지 않는다.
                size = 0 if size is None else size

                if d.stat().st_mtime < cutoff:
                    reason = "ttl"
                elif len(keep) >= self._RETAINED_MAX_RUNS:
                    reason = "global_cap"
                elif per_project.get(key, 0) >= self._RETAINED_MAX_RUNS_PER_PROJECT:
                    reason = "project_cap"
                elif kept_bytes + size > self._RETAINED_MAX_TOTAL_BYTES and keep:
                    # `and keep`: 첫 판이 상한보다 크더라도 하나는 남긴다 — 전부 버리면
                    # 보존 기능 자체가 없는 것과 같다.
                    reason = "bytes"
                else:
                    keep.append(d)
                    per_project[key] = per_project.get(key, 0) + 1
                    kept_bytes += size
                    continue

                shutil.rmtree(d, ignore_errors=True)
                if not d.exists():
                    removed += 1
                    reasons[reason] += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("[BrowserTest] Retained-artifact prune failed: %s", e)
            return removed
        if removed:
            logger.info(
                "[BrowserTest] Pruned %d retained artifact dir(s) "
                "(ttl=%d global_cap=%d project_cap=%d bytes=%d); "
                "keeping %d dir(s), %s",
                removed, reasons["ttl"], reasons["global_cap"],
                reasons["project_cap"], reasons["bytes"],
                len(keep), self._format_bytes(kept_bytes),
            )
        return removed

    def cleanup_orphan_artifact_dirs(self) -> int:
        """Collect run dirs a previous process left behind. Startup only.

        ⚠️ **산출물을 격리하면서 회수기를 잃을 뻔했다.** 실행 디렉터리는 `finally` 에서만
        지워지는데, 재시작이 **실행 중**에 걸리면 그 `finally` 는 영영 돌지 않는다. 종전에는
        산출물이 공용 `_prompt_only` 로 샜고 그건 기동 스윕(`reset_prompt_only_dir`)이
        걷어줬으니, 새는 자리를 옮기면서 회수 주체가 없어지는 셈이다. 그래서 옮긴 자리에도
        같은 관용구를 둔다 — **일회성 회수는 startup 에**(`cleanup_legacy_workspaces`,
        `cleanup_orphan_processes`, `reset_interrupted_tests` 와 같은 자리).

        `/tmp` 가 alpha 에서는 **tmpfs** 라 남은 산출물이 디스크가 아니라 RAM 을 먹는다
        (실측 7.8G 중 여유가 1.1G 까지 내려간 적이 있다). 장당 20~50KB 로 양은 작지만,
        회수기가 아예 없는 것과는 다르다.

        기동 시점에는 우리 실행이 하나도 없다는 전제 위에 있다 — `cleanup_all_workspaces()`
        나 `reset_interrupted_tests()` 와 같은 전제다. **그 전제를 실제로 지키는 건
        `start.sh` 의 8888 단일 바인딩**이다(두 번째 인스턴스는 포트를 못 잡는다). 그래서
        여기서 지우는 것은 언제나 죽은 프로세스의 잔재다.

        우리가 만든 접두사(`bt_artifacts_`)의 **디렉터리만**, temp 루트 **바로 아래**에서만
        지운다 — 같은 자리에 살아 있는 `jest_rs`(jest 캐시), `claude-1000`(CLI 런타임),
        사람이 만든 클론이 있다.
        """
        removed = 0
        try:
            root = Path(tempfile.gettempdir())
            for entry in root.glob(f"{self._ARTIFACT_DIR_PREFIX}*"):
                if not entry.is_dir():
                    continue
                # `ignore_errors=True` 는 실패해도 조용하다 — 지워졌는지 확인하고 센다.
                # 안 그러면 "N개 회수" 로그가 실제로는 하나도 못 지운 상태와 구별되지 않는다.
                shutil.rmtree(entry, ignore_errors=True)
                if not entry.exists():
                    removed += 1
        except Exception as e:  # noqa: BLE001 — 회수 실패가 기동을 막지 않는다
            logger.warning("[BrowserTest] Orphan artifact dir sweep failed: %s", e)
            return removed
        if removed:
            logger.info(
                "[BrowserTest] Removed %d orphaned artifact dir(s) left by a previous run",
                removed,
            )
        return removed

    def _cleanup_artifacts(self):
        """Remove the Playwright screenshot/snapshot files the run drops in its cwd.

        The MCP server inherits the CLI process's cwd, so these land wherever
        ``_run_browser_test_phase`` pointed the phase — the shared prompt-only dir, NOT
        the factory process's cwd. Cleaning ``Path.cwd()`` (as this did before the clones
        moved out of the repo) would silently stop collecting anything, and the test runs
        every 10 minutes: the directory introduced precisely to be empty would fill with
        screenshots that every other prompt-only phase then shares.

        Per-run, so it sweeps ONLY that dir. The pre-move repo-root location is handled
        once at startup — see :meth:`cleanup_legacy_artifacts`.
        """
        self._sweep_artifacts(Path(workspace_paths.prompt_only_cwd()))

    def cleanup_legacy_artifacts(self) -> int:
        """Collect the `.playwright-mcp/` dir a PRE-MOVE process left in the repo root.

        Startup only, and belongs next to ``cleanup_legacy_workspaces()`` — nothing has
        written there since the clones moved out of the repo (2026-07-28).

        ⚠️ **Only the tool-owned `.playwright-mcp/` directory, never loose files.**
        `_sweep_artifacts` deletes by extension, which is safe only where the directory
        is *supposed* to be empty — the repo root is the opposite of that. Today no
        tracked `.png`/`.yml` sits at the root, but a future `docker-compose.yml` would
        then be deleted on every startup, which is precisely the failure the previous
        implementation's docstring warned about. Loose pre-move screenshots at the root
        (measured 2026-08-12: 871 files / 46 MB, all frozen since 07-28) are therefore
        left to a one-time manual cleanup, not to code that runs forever.

        Skipped if the active prompt-only dir resolves to the same place (an odd
        ``FACTORY_WORKSPACES_ROOT`` could do that); the per-run sweep owns that directory.
        """
        legacy = Path.cwd()
        try:
            if legacy.resolve() == Path(workspace_paths.prompt_only_cwd()).resolve():
                return 0
            nested = legacy.resolve() / self._ARTIFACT_DIR_NAME
            if not nested.is_dir():
                return 0
            shutil.rmtree(nested, ignore_errors=True)
        except Exception:  # noqa: BLE001
            return 0
        logger.info(
            "[BrowserTest] Removed the pre-move %s directory from the repo root",
            self._ARTIFACT_DIR_NAME,
        )
        return 1


browser_test_service = BrowserTestService()
