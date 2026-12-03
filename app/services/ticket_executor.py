import asyncio
import logging
from typing import List, Optional, Set, Dict, Any
from datetime import datetime
from pathlib import Path
from sqlalchemy import select, or_, text
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import async_session_maker, Ticket, TicketStatus, TicketCategory, Project, ProjectType, TicketAttachment
from app.services import ticket_claim
from app.services import push_probe
from app.services import run_fence
from app.services import ticket_resume
from app.services import ticket_branch
from app.services import codex_phase
from app.services.file_storage_service import file_storage_service
from app.core.config import settings
from .claude_service import (claude_service, RecentTicketsAnalysis, ClaudeRateLimitError,
                             ClaudeAuthError, ClaudePromptTooLongError)
from .execution_logger import execution_logger
from .isolated_git_service import isolated_git_service, IsolatedWorkspace
from app.services import boilerplate_injection_service
from app.services import prompt_usage_probe
from app.services.dependency_prewarm_service import prepare_for_ticket
from .bundle_utils import extract_bundle_id, BundleUtils
from .attachment_storage import attachment_storage, copy_ticket_attachments_to_workspace
from .email_notification_service import email_notification_service

logger = logging.getLogger(__name__)

# Similarity threshold for duplicate detection (0.0 ~ 1.0)

# Auto test execution idle threshold (seconds)
AUTO_TEST_IDLE_THRESHOLD = 60  # 1 minute

# Structured failure marker for a bug/spec ticket that produced no file change.
# Such a ticket is a "did-not-do-its-job" outcome, not a transient error: it is
# excluded from the hourly auto-re-register (recover_failed_tickets) and from the
# failure-notification email, so it doesn't churn or spam. Kept as a stable field
# (not failure_reason string matching) so the carve-out can't silently rot.
NO_CODE_CHANGE_KIND = "no_code_change"

# A db_operation ticket that failed AFTER committing part of its work (e.g. the
# clearing DELETE went through, then the CSV load failed). Re-running would replay the
# committed SQL, and non-idempotent SQL would be applied twice — so it needs a human.
DB_OP_PARTIAL_KIND = "db_op_partial"

# A db_operation ticket refused by a guardrail (DDL, protected table, counter-example
# block, out-of-scope generated pre-load SQL, unparseable CSV). The verdict is
# DETERMINISTIC — the same description re-run produces the same refusal — so the hourly
# sweep would re-fail it forever and mail the failure every hour. Needs a human edit.
DB_OP_REJECTED_KIND = "db_op_rejected"

# The assembled prompt overflowed the model's context window, so the CLI answered
# `Prompt is too long` and the AI never ran. Deterministic: the same ticket assembles
# the same prompt, so a replay overflows identically. Needs a human (or a smaller
# project_structure / fewer injected sections), not a retry.
PROMPT_TOO_LONG_KIND = "prompt_too_long"

# The AI loop-detector judged this ticket a repeat of a bug already attempted, so
# execution was stopped BEFORE it started. Previously left unmarked, which meant the
# hourly sweep re-registered it, it got dismissed again, and it mailed a failure every
# hour (measured on Ticket #2835: dismissed 08:50, re-registered, dismissed again 09:15).
BUG_LOOP_DISMISSED_KIND = "bug_loop_dismissed"

# CLI 가 세션/사용량 한도를 돌려줘 AI 가 **실행조차 되지 않은** 실패.
#
# 왜 필요한가(실측 2026-08-27): 18:13 에 `You've hit your session limit · resets 6:40pm` 이
# 걸려 #3675·#3676 이 죽었다. 둘 다 AI 가 한 줄도 못 돌린 인프라 사건인데 `failure_kind` 가
# NULL 로 남아 `evolution_immune` 이 **실패한 시도**로 셌고, 1시간 성공률이 2C/2F = 50% 로
# 찍혀 임계(60%)를 밑돌았다. 그래서 18:47 에 `[Immune] success_rate_drop_1h` 티켓(#3677)이
# 자동 생성됐다 — 올바로 분류했다면 67% 로 임계를 넘어 **애초에 만들어지지 않았을** 티켓이다.
# 그 티켓은 팩토리 자기 저장소(project 76)를 대상으로 돌아 프롬프트 벽(첫 턴 173,303 토큰)에
# 걸려 죽기를 3사이클 11회 반복했고, 그 실패들이 다시 성공률을 끌어내렸다. CLAUDE.md 가
# #2834/#2835 → #2837 로 기록해 둔 자기증식 루프와 같은 모양이며, 거기서 `prompt_too_long`
# 이 하던 역할을 여기서는 rate limit 이 한다.
#
# ⚠️ `prompt_too_long` 과 달리 **자동 재등록에서 빼지 않는다**(`_NO_AUTO_RETRY_FAILURE_KINDS`
# 비대상). 한도는 시간이 지나면 풀리므로 같은 티켓을 다시 돌리면 결과가 달라진다 — 매시
# 스윕은 `claude_service.ping()` 이 성공한 뒤에만 재등록하므로 그 게이트가 회복 신호다.
RATE_LIMIT_KIND = "rate_limit"

# CLI 인증이 끊겨 AI 가 실행되지 못한 실패. 위와 같은 이유로 「시도 아님」이지만,
# 재인증하면 결과가 달라지므로 자동 재등록 대상으로 남긴다(스윕의 `ping()` 게이트가
# 인증 복구를 그대로 확인해 준다 — 인증이 죽어 있는 동안은 스윕이 재등록하지 않는다).
AUTH_ERROR_KIND = "auth_error"

# 소스는 정상인데 배포된 앱에서는 현상이 재현되는 경우 — 빌드 캐시/번들 분할/환경변수/
# 구버전 컨테이너 같은 **배포 산출물** 문제다. 이건 "AI가 일을 안 했다"가 아니라 **정확한
# 진단**이므로 no_code_change 와 구분한다.
#
# 왜 필요한가(실측 p90 2026-07-31): `/admin/accounts` 가 런타임에서 크래시했고
# (`(0, _client.buildQuery) is not a function`) 소스는 정상이었다 — `buildQuery` 는
# `client.ts:64` 에 정상 export 돼 있고 import 도 옳았다. 그래서 수정 티켓 19건이 전부
# "고칠 것 없음"으로 떨어졌고, 시스템은 그걸 AI 의 태만으로 기록한 뒤 신고자를 침묵시켰다.
# 소스만 보는 수정자에게 이 결론은 **도달 가능한 유일한 정답**인데, 그걸 표현할 상태가
# 없었던 것이 문제였다. 재시도해도 소스는 그대로이므로 자동 재등록 대상에서 제외한다.
DEPLOY_ARTIFACT_KIND = "deploy_artifact_suspected"
# A factory ticket whose branch push / PR failed. Usually deterministic (non-GitHub remote, gh
# not authenticated) — the hourly sweep re-running it would repeat a full model run, a failure
# mail and a push every hour (review). Excluded from auto-retry.
FACTORY_PR_FAILED_KIND = "factory_pr_failed"

# 실행 요약에 이 표식이 있으면 위 진단으로 분류한다(browser_test_service._FIXER_DISCIPLINE
# 이 수정자에게 요구하는 문자열과 동일해야 한다).
DEPLOY_ARTIFACT_MARKER = "DEPLOY_ARTIFACT_SUSPECTED"


def _claims_deploy_artifact(execution_result: Optional[str]) -> bool:
    """작업 요약이 배포 산출물 진단을 **주장**하는가 — 줄머리 앵커로만 인정한다.

    ⚠️ 부분문자열 판정(`MARKER in text`)이면 안 된다. 이 마커는 모델이 **읽는 쪽에도
    두 번** 들어가기 때문이다 — 버그 티켓 본문(`_FIXER_DISCIPLINE`)과 강제 재시도
    지시문(`_NO_CHANGE_ESCALATION`). 즉 모델은 마커를 읽은 뒤 요약을 쓰므로,
    "DEPLOY_ARTIFACT_SUSPECTED 조건에는 해당하지 않습니다" 같은 **부정문 한 줄**이
    그대로 긍정 판정이 된다. 대가가 크다: 진짜 태만이 '정확한 진단'으로 기록되고,
    자동 재등록에서 빠지고, 메일도 안 나가 조용히 멈춘다 — 이 PR 이 없애려는 침묵을
    새 경로로 재생산한다.

    ⚠️ 줄머리 `startswith` 로도 부족하다 — 실측으로 걸린 반례:
    `"DEPLOY_ARTIFACT_SUSPECTED 조건에는 해당하지 않습니다."` 는 부정문인데 줄머리로
    시작한다. 그래서 **마커만 있는 줄**(strip 후 완전일치)만 인정한다. 근거는 다음
    줄부터 적게 지시문이 요구한다.

    오판 방향도 의도적이다. 거짓 양성은 곧 침묵(재등록 없음 + 조용한 종료)이지만,
    거짓 음성은 지금까지의 동작(`no_code_change` 로 사람이 봄)일 뿐이다. 그래서
    애매하면 인정하지 않는 쪽으로 기운다 — `claude_service._CLI_ERROR_RESPONSE_EXACT`
    가 흔한 문구에 완전일치를 쓰는 것과 같은 이유다.
    """
    if not execution_result:
        return False
    return any(
        line.strip() == DEPLOY_ARTIFACT_MARKER
        for line in execution_result.splitlines()
    )

# Failure kinds that represent a "needs a human", NOT a transient error: they must
# be excluded from the hourly auto-re-register (recover_failed_tickets) so they don't
# churn. no_code_change = a fix that produced no diff; fix_unverified = a Browser Test
# bug that kept recurring past the retry budget (see browser_test_service);
# db_op_partial = a partially-committed DB operation (replay would double-apply);
# db_op_rejected = a deterministically-refused DB operation (replay refuses identically);
# prompt_too_long / bug_loop_dismissed = the AI never ran and a replay wouldn't change that.
_NO_AUTO_RETRY_FAILURE_KINDS = {NO_CODE_CHANGE_KIND, "fix_unverified",
                                DB_OP_PARTIAL_KIND, DB_OP_REJECTED_KIND,
                                PROMPT_TOO_LONG_KIND, BUG_LOOP_DISMISSED_KIND,
                                DEPLOY_ARTIFACT_KIND, FACTORY_PR_FAILED_KIND,
                                # same reason as factory_pr_failed: the branch is pushed, only the
                                # PR is missing (gh login, permissions) — an hourly replay re-runs
                                # the whole model and mails again without fixing that
                                ticket_branch.FAILED,
                                push_probe.SELF_PUSHED_KIND}

# Failures where the AI never got to attempt the work. They are NOT evidence about the
# code, so they must not (a) count as a prior fix attempt for the bug-loop detector or
# (b) be filed as a "past failure lesson" in the knowledge base — both would teach the
# factory that a bug resists fixing when in fact nobody ever tried. Distinct from
# no_code_change, which IS a real attempt that produced nothing.
# self_pushed_unfinished = the run was cut off by a restart/dead worker (push_probe): infra,
# not evidence about the code.
_NON_ATTEMPT_FAILURE_KINDS = {PROMPT_TOO_LONG_KIND, BUG_LOOP_DISMISSED_KIND,
                              RATE_LIMIT_KIND, AUTH_ERROR_KIND, push_probe.SELF_PUSHED_KIND}

# 교훈 저장소(`_record_ticket_knowledge` → lesson_service)에 **코드에 대한 교훈**으로 남겨서는 안 되는 실패들.
#
# ⚠️ `_NON_ATTEMPT_FAILURE_KINDS` 를 그대로 쓰면 안 된다 — 그 집합의 뜻은 "AI 가 실행조차
# 되지 않았다"이고, `deploy_artifact_suspected` 는 **AI 가 실행됐고 조사까지 마친** 뒤의
# 결론이라 그 정의에 맞지 않는다(그래서 두 집합을 합치지 않고 여기서 더한다). 다른 축의
# 질문에 답하는 별개의 집합이다: "이 실패가 **코드에 대해** 무언가를 가르치는가?"
#
# `deploy_artifact_suspected` 의 답은 아니오다. 그 판정의 내용 자체가 **소스에는 결함이
# 없다**이기 때문이다(빌드 캐시·번들·환경변수·구버전 컨테이너 쪽 문제). 그걸 "과거 실패
# 사례"로 적어 두면 이후 티켓들이 유사 사례로 그것을 받아 "이 영역은 고쳐도 안 된다"는
# 잘못된 교훈을 얻는다 — 팩토리 인프라 사정이 프로젝트 코드의 평판이 되는 셈이다.
#
# ⚠️ 빈도는 낮다 — `failure_kind='deploy_artifact_suspected'` 로 DB 에 남아 있는 것은
# **#3512 하나**다(#3641 은 같은 경로로 종결됐으나 조사 중 삭제돼 tickets 에 없다).
# 그래서 이건 큰 구멍을 막는 변경이 아니라
# **방향이 일관되게 틀린 기록을 남기지 않는** 변경이다. 실측(2026-08-26): #3641 은
# `/api/auth/e2e-login 404` 를 신고했지만 라우트는 소스에 정상 존재했고(직전 티켓 #3640 이
# 만들었다) 배포 전파 경계에서 구 컨테이너가 관측된 건이었는데, `success=False` 로
# 지식베이스에 적혔다. (당시 저장소였던 JSON 사례 `data/ticket_knowledge.json` 은 2026-10-15
# 에 은퇴했다 — 지금은 같은 제외 조건이 교훈 저장소 앞에 선다.)
# `no_code_change` 는 여기 넣지 않는다 — 그건 진짜 시도가 아무것도
# 만들지 못한 것이라 코드에 대한 증거가 맞다.
_NOT_A_CODE_LESSON_KINDS = _NON_ATTEMPT_FAILURE_KINDS | {DEPLOY_ARTIFACT_KIND}


# ── 새 failure_kind 를 추가할 때 답해야 하는 세 축 (집합이 셋인 이유) ────────────────
#
#   축                          묻는 것                             넣으면 바뀌는 것
#   ─────────────────────────────────────────────────────────────────────────────────
#   _NO_AUTO_RETRY_...          같은 티켓을 다시 돌리면 결과가       매시 FAILED→REGISTERED
#                               달라질 수 있나?                      스윕에서 빠진다
#   _NON_ATTEMPT_...            AI 가 실행조차 못 했나?              세 채널에서 빠진다:
#                               (조사까지 했으면 아니오)             ① bug-loop 의 "이전 수정
#                                                                       시도" 카운트
#                                                                    ② evolution_immune 성공률
#                                                                    ③ evolution_guardian →
#                                                                       get_canary_metrics()
#                                                                       (롤백 잡은 2026-10-08
#                                                                       제거 — 아래 ⚠️)
#   _NOT_A_CODE_LESSON_...      이 실패가 **코드에 대해** 무언가를   지식베이스(과거 유사
#                               가르치나?                            사례)에 안 남는다
#
# 셋은 서로 독립이다. `deploy_artifact_suspected` 는 1·3 에 해당하고 2 에는 해당하지 않는다
# (AI 가 조사를 마친 결론이므로). 하나에 넣으면서 나머지를 안 따지면, 의도하지 않은 축의
# 판정이 조용히 바뀐다.
#
# ⚠️ 2번 축의 ③ 은 예전엔 셋 중 결과가 가장 자동적이었다 — 카나리아 잡
# (`scheduler._evolution_canary_check`)이 그 지표로 사람 개입 없이 배포를 되돌렸다. 그 잡은
# 카나리아를 만드는 경로가 사라져 휴면이었고, 2026-10-08 팩토리 PR 자동 적용
# (`factory_apply.py`, 재기동 헬스·스모크로 롤백)으로 대체되며 제거됐다. 지표를 다시 롤백에
# 연결한다면 바로 위 L477 의 근거가 그대로 적용된다: 프롬프트 오버플로로 멀쩡한 배포를
# 되돌리면, 프롬프트를 줄인 배포가 그것이 고치던 오버플로에 의해 롤백될 수 있다.


def _csv_partial_section(report_lines: Optional[list]) -> Optional[str]:
    """Markdown for CSV files that already committed before a later file failed."""
    if not report_lines:
        return None
    return ("## CSV bulk upsert (일부 파일만 반영됨)\n\n" + "\n".join(report_lines))

# ① Forced-retry directive: appended to a bug/spec ticket's description for ONE
# evidence-gated re-run when the first pass produced zero file changes. Generalized
# from the hand-written discipline that worked on ticket #2563; same style as
# conversation_service._CHAT_TICKET_GUARDRAILS. Deliberately does NOT say "you must
# change code no matter what" (that induces fabricated/harmful edits) — it demands
# either a file/line-cited proof that no change is needed, or a real fix.
_NO_CHANGE_ESCALATION = (
    "\n\n## 재작업 지시 (필수) — 변경 없음 감지됨\n"
    "직전 실행에서 파일을 하나도 변경하지 않았다. 수정 티켓에서 이것은 원칙적으로 미완료다. "
    "아래를 지켜 다시 수행하라.\n"
    "- **정적 판단 금지**: '가드가 있으니 괜찮다 / 코드상 문제없어 보인다'는 근거로 인정하지 않는다. "
    "호출 경로·데이터 흐름·이벤트 흐름을 실제 코드에서 파일·행 단위로 추적해 원인을 특정하라.\n"
    "- **무변경은 증명해야만 허용**: 요청 동작이 이미 정확히 구현돼 있다고 판단하면, "
    "그 사실을 해당 파일·행을 인용해 증명하라(추정 불가).\n"
    "- **그게 아니면 지금 구체적 수정을 구현하라**: 원인 지점에 최소 변경으로 대응한다.\n"
    "- **발명 금지 / 기존 동작 보존**: 실패를 면하려고 겉치레·엉뚱한 변경을 지어내지 말 것. "
    "이미 동작하는 코드를 깨뜨리지 말 것. 정말 원인을 못 정하겠으면 무엇이 막는지 명시해 보고하라(억지 변경 금지).\n"
    "- **소스가 정상인데 관측이 사실인 경우**: 배포된 앱에서 관측된 현상(런타임 오류·화면 깨짐)이 "
    "보고됐는데 소스를 추적한 결과 코드가 정상이라면, 배포 산출물(빌드 캐시·번들 분할·환경변수·"
    "구버전 컨테이너) 문제일 수 있다. 이때는 소스를 억지로 고치지 말고 요약에 "
    f"**`{DEPLOY_ARTIFACT_MARKER}` 만 적힌 줄**을 하나 넣어라(그 줄에 다른 글자를 붙이지 말 것 — "
    "설명·근거는 그 다음 줄부터). 근거로는 정상임을 확인한 파일·행과, 관측이 소스로 설명되지 "
    "않는 이유를 적는다. 그것은 실패가 아니라 정확한 진단으로 기록된다."
)


class TicketExecutor:
    def __init__(self):
        self._processing_ticket_ids: Set[int] = set()  # Track currently processing ticket IDs
        self._active_tasks: Set[asyncio.Task] = set()  # Track active executor tasks
        self._last_ticket_found_time: Optional[datetime] = None  # Last time a ticket was found
        self._auto_test_executed_since_last_ticket: bool = False  # Whether auto test was executed since last ticket
        self._auto_test_running: bool = False  # Whether auto test is currently running
        self._process_pending_lock: asyncio.Lock = asyncio.Lock()  # Prevent concurrent execution of process_pending_tickets
        # Who this instance is when it claims a ticket, and the renewal task per claim.
        # With one instance these are bookkeeping; with several they are what keeps two
        # executors off the same ticket (app/services/ticket_claim.py).
        self.worker_id: str = ticket_claim.worker_id()
        self._lease_tasks: Dict[int, asyncio.Task] = {}
        self._run_tasks: Dict[int, asyncio.Task] = {}   # ticket → its run, to stop a superseded one

    async def _check_required_inputs(self, db, ticket) -> bool:
        """Check if all required_inputs (credentials) are filled in API catalogs.

        Checks each required field against:
        1. ProjectApiKey for the ticket's project
        2. ApiCatalog shared key

        Returns True if all required fields have values.
        """
        from app.models.api_catalog import ApiCatalog
        from app.models.project_api_key import ProjectApiKey

        if not ticket.required_inputs:
            return True

        for input_req in ticket.required_inputs:
            catalog_id = input_req.get("catalog_id")
            if not catalog_id:
                continue

            # Get catalog
            cat_result = await db.execute(
                select(ApiCatalog).where(ApiCatalog.id == catalog_id)
            )
            catalog = cat_result.scalar_one_or_none()
            if not catalog:
                return False

            # Get project-level key
            proj_key_result = await db.execute(
                select(ProjectApiKey).where(
                    ProjectApiKey.project_id == ticket.project_id,
                    ProjectApiKey.api_catalog_id == catalog_id
                )
            )
            proj_key = proj_key_result.scalar_one_or_none()

            # Check: either project key or catalog key must exist
            has_key = bool(
                (proj_key and proj_key.api_key) or
                (catalog and catalog.api_key)
            )
            if not has_key:
                return False

        return True

    async def _resolve_api_keys_for_template(self, db, ticket, project_id) -> dict:
        """Resolve API keys from ticket's api_catalogs for prompt template variable injection.
        Priority: ticket custom_key > project_api_keys > catalog shared key.
        Returns dict like {'api_key': 'sk-...'} for template substitution."""
        if not ticket.api_catalogs:
            logger.info(f"Ticket {ticket.id}: no api_catalogs set")
            return {}

        from app.models import ApiCatalog, ProjectApiKey

        template_vars = {}
        for entry in ticket.api_catalogs:
            catalog_id = entry.get("catalog_id")
            custom_key = entry.get("custom_api_key")
            if not catalog_id:
                continue

            result = await db.execute(select(ApiCatalog).where(ApiCatalog.id == catalog_id))
            catalog = result.scalar_one_or_none()
            if not catalog:
                continue

            # Priority: ticket custom > project key > catalog shared
            api_key = custom_key
            if not api_key and project_id:
                pk_result = await db.execute(
                    select(ProjectApiKey).where(
                        ProjectApiKey.project_id == project_id,
                        ProjectApiKey.api_catalog_id == catalog_id
                    )
                )
                pk = pk_result.scalar_one_or_none()
                if pk:
                    api_key = pk.api_key
            if not api_key:
                api_key = catalog.api_key

            if api_key:
                # the key is substituted into the guide → the prompt → a trace: mask it there
                from app.services.llm_trace import register_secret

                register_secret(api_key)
                # Generic 'api_key' for first service, also SERVICE_NAME specific
                if "api_key" not in template_vars:
                    template_vars["api_key"] = api_key
                env_name = catalog.service_name.lower().replace(" ", "_").replace("-", "_") + "_api_key"
                template_vars[env_name] = api_key
                logger.info(f"Ticket {ticket.id}: resolved API key for {catalog.service_name} (source: {'custom' if custom_key else 'project' if api_key != catalog.api_key else 'catalog'})")

        logger.info(f"Ticket {ticket.id}: template_vars keys = {list(template_vars.keys())}")
        return template_vars

    async def _log_api_catalog_usage(self, db, ticket, project):
        """Record API catalog usage when a ticket uses API catalogs."""
        if not ticket.api_catalogs:
            return
        from app.models import ApiCatalogUsageLog
        try:
            for entry in ticket.api_catalogs:
                catalog_id = entry.get("catalog_id")
                if not catalog_id:
                    continue
                usage_log = ApiCatalogUsageLog(
                    catalog_id=catalog_id,
                    ticket_id=ticket.id,
                    project_id=project.id if project else None,
                )
                db.add(usage_log)
            await db.flush()
            logger.info(f"Ticket {ticket.id}: API catalog usage logged for {len(ticket.api_catalogs)} catalog(s)")
        except Exception as e:
            logger.warning(f"Ticket {ticket.id}: Failed to log API catalog usage: {e}")

    async def is_locked(self) -> bool:
        """Check if the executor is locked (file-based)."""
        return file_storage_service.is_locked("ticket_executor")

    async def _mark_model_running(self, db, ticket_id: int, *, running: bool, summary: Optional[str] = None):
        """`model_finished_at` = NULL while the model works, the DB's NOW() once it returned.
        Committed at once — it is what push_probe reads after a crash. The DB clock, like
        `claimed_at`, so both ends of the run are on one clock. Only on a row we still own:
        a run whose lease was taken over must not stamp the new run's row."""
        await db.execute(text(ticket_claim.MODEL_FINISHED_SQL if not running
                              else ticket_claim.MODEL_RUNNING_SQL),
                         {"ticket_id": ticket_id, "owner": self.worker_id})
        await db.commit()
        detail = None
        if not running:
            # the final tree first, then "done" — a journaled model/done always has its
            # final snapshot (when snapshots are on), so a later run can skip the model
            ctx = ticket_resume.current.get()
            if ctx is not None and ctx.snapshotter is not None:
                await ctx.snapshotter.take(final=True)
            detail = {"summary": (summary or "")[:ticket_resume.SUMMARY_CAP],
                      "session_id": ctx.session_id if ctx is not None else None}
        await run_fence.record("model", "intent" if running else "done", detail)

    async def _prepare_resume(self, ticket, working_dir: str):
        """Arm this run's snapshots and, if the previous run of this ticket was interrupted,
        restore what it left. Returns the Plan in effect (None = fresh start). Never fails
        the ticket: anything that does not work out is a fresh start, as before."""
        run = run_fence.current_run.get()
        if run is None or not ticket_resume.enabled():
            return None
        try:
            head = await asyncio.to_thread(ticket_resume._git, working_dir, "rev-parse", "HEAD")
            base = head.stdout.strip() if head.returncode == 0 else ""
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Ticket {ticket.id}: resume disabled for this run (no HEAD: {e})")
            return None
        if not base:
            return None
        try:
            ns = await ticket_resume.namespace()
        except Exception as e:  # noqa: BLE001 — no namespace, no snapshots: a fresh start as before
            logger.warning(f"Ticket {ticket.id}: resume disabled for this run (namespace: {e})")
            return None
        try:
            store = await asyncio.to_thread(ticket_resume.store_for,
                                            getattr(getattr(ticket, "project", None), "repository_url", None))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Ticket {ticket.id}: resume disabled for this run (snapshot store: {e})")
            return None
        if not store:
            return None
        ctx = ticket_resume.RunResume(run=run, snapshotter=ticket_resume.Snapshotter(working_dir, run, base,
                                                                                      namespace=ns, store=store))
        ticket_resume.current.set(ctx)
        plan = await ticket_resume.plan_for(ticket.id, run.generation)
        if plan is None:
            return None
        if not await ticket_resume.restore(working_dir, plan, ticket.id, namespace=ns, store=store):
            await execution_logger.log_ticket_warning(
                ticket.id, "Previous run was interrupted, but its snapshot could not be restored — starting over",
                {"from_generation": plan.from_generation, "mode": plan.mode})
            return None
        if plan.mode == ticket_resume.MID_MODEL:
            if plan.session_id and ticket_resume.transcript_exists(working_dir, plan.session_id):
                ctx.resume_session_id = plan.session_id
            else:
                ctx.restored_note = bool(plan.snapshot_sha)
        await run_fence.record("resume", "intent", {
            "mode": plan.mode, "from_generation": plan.from_generation, "snapshot": plan.snapshot_sha,
            "session": ctx.resume_session_id, "restored_note": ctx.restored_note})
        await execution_logger.log_ticket_warning(
            ticket.id,
            f"Resuming the interrupted run of generation {plan.from_generation} ({plan.mode}"
            + (", same conversation" if ctx.resume_session_id else
               (", new conversation over restored changes" if ctx.restored_note else "")) + ")",
            {"from_generation": plan.from_generation, "mode": plan.mode, "snapshot": plan.snapshot_sha})
        return plan

    def _resolve_abandoned_in_background(self, candidates):
        """Ask the remote about abandoned rows with no recorded push (`push_probe`), off the
        selection tick: a `git fetch` per row must not stop this instance from claiming.
        One resolver at a time — rows it is still deciding stay expired and are simply
        listed again next tick, then skipped here until it finishes."""
        running = getattr(self, "_abandoned_resolver", None)
        if running is not None and not running.done():
            return
        task = asyncio.create_task(
            ticket_claim.resolve_abandoned(candidates, session_maker=async_session_maker))

        def _report(t):
            if not t.cancelled() and t.exception() is not None:
                # the rows stay expired, so the next tick lists them again
                logger.error("[Claim] resolving abandoned rows failed — retried next tick: %r",
                             t.exception())

        task.add_done_callback(_report)
        self._abandoned_resolver = task

    async def recover_stuck_tickets(self):
        """Reset stuck PROCESSING tickets to REGISTERED on startup.

        ⚠️ Only rows this instance may speak for: its own claims, rows written before
        claims existed, and expired leases. A `PROCESSING` ticket held by ANOTHER live
        instance is running — resetting it on our restart would re-run it while it works,
        the same double-execution this whole path exists to prevent.
        """
        now = datetime.now()
        async with async_session_maker() as db:
            result = await db.execute(
                select(Ticket).where(Ticket.status == TicketStatus.PROCESSING)
            )
            all_processing = result.scalars().all()
            stuck_tickets = [
                t for t in all_processing
                if ticket_claim.recoverable_on_startup(t, owner=self.worker_id, now=now)
            ]
            skipped = len(all_processing) - len(stuck_tickets)
            if skipped:
                logger.info("Startup recovery left %d PROCESSING ticket(s) alone: claimed by another live instance", skipped)

            for ticket in stuck_tickets:
                if ticket.commit_hash:
                    # Push already completed — mark as COMPLETED instead of re-running
                    await run_fence.record("run", "done", {"outcome": "reconciled", "status": "COMPLETED"},
                                           run=run_fence.Run(ticket.id, int(ticket.run_generation or 0)))
                    ticket.status = TicketStatus.COMPLETED
                    ticket.executor_owner = None
                    ticket.lease_expires_at = None
                    await execution_logger.log_ticket_warning(
                        ticket.id,
                        f"Ticket marked COMPLETED on restart (commit already pushed: {ticket.commit_hash[:8]})",
                        {"previous_status": "processing", "commit_hash": ticket.commit_hash}
                    )
                    logger.warning(f"Stuck ticket {ticket.id} already pushed ({ticket.commit_hash[:8]}), marking COMPLETED")
                    continue
                # No recorded push is not "never pushed": the model may have pushed by itself,
                # or we died between push and recording it. Don't requeue here and don't ask
                # the remote inline (a slow remote would stall startup): expire the lease so
                # the first tick's reclaim hands it to `resolve_abandoned` (push_probe), which
                # requeues it only if the remote has nothing of this run.
                if ticket.claimed_at is not None:
                    expired = await db.execute(text(ticket_claim.EXPIRE_FOR_PROBE_SQL),
                                               {"ticket_id": ticket.id, "claimed_at": ticket.claimed_at})
                    if not ticket_claim._rowcount(expired):
                        continue  # re-claimed by another instance meanwhile — not ours
                    await execution_logger.log_ticket_warning(
                        ticket.id,
                        "Restart: no recorded push — checking the remote before re-running",
                        {"previous_status": "processing"}
                    )
                    logger.warning(f"Stuck ticket {ticket.id}: no recorded push, left for the remote check")
                    continue
                # a row claimed before claimed_at existed: the old behaviour
                ticket.status = TicketStatus.REGISTERED
                ticket.executor_owner = None
                ticket.lease_expires_at = None
                await execution_logger.log_ticket_warning(
                    ticket.id,
                    f"Ticket reset from PROCESSING to REGISTERED due to executor restart",
                    {"previous_status": "processing", "ticket_title": ticket.title}
                )
                logger.warning(f"Reset stuck ticket {ticket.id} from PROCESSING to REGISTERED")

            if stuck_tickets:
                await db.commit()
                await execution_logger.log_system_info(
                    f"Recovered {len(stuck_tickets)} stuck tickets on startup"
                )

    async def recover_failed_tickets(self) -> int:
        """Re-register all FAILED tickets back to REGISTERED status.

        Called by the health-check scheduler after confirming Claude CLI is responsive.
        Returns the number of recovered tickets.
        """
        async with async_session_maker() as db:
            # Exclude "needs a human" failures (no_code_change / fix_unverified):
            # re-running them just reproduces the same dead-end (churn). They wait for a
            # human to resolve/cancel instead.
            result = await db.execute(
                select(Ticket).where(
                    Ticket.status == TicketStatus.FAILED,
                    or_(Ticket.failure_kind.is_(None),
                        Ticket.failure_kind.notin_(_NO_AUTO_RETRY_FAILURE_KINDS)),
                )
            )
            failed_tickets = result.scalars().all()

            if not failed_tickets:
                return 0

            for ticket in failed_tickets:
                ticket.status = TicketStatus.REGISTERED
                ticket.retry_count = 0
                ticket.failure_reason = None
                logger.info(f"[HEALTH] Recovered failed ticket {ticket.id}: {ticket.title}")

            await db.commit()
            count = len(failed_tickets)
            await execution_logger.log_system_info(
                f"[HEALTH] Recovered {count} failed ticket(s) after Claude CLI health check"
            )
            self.reset_auto_test_state()
            return count

    @staticmethod
    def _no_change_requires_failure(category) -> bool:
        """Whether a ticket that produced no file change must be FAILED rather than
        silently marked COMPLETED.

        For code-change categories (bug/spec) "no change" means the ticket did not
        do its job, so it must surface as a failure for review (root-cause fix for
        "fixed" bug tickets that changed nothing → bug loops). Other categories keep
        the no-op pass-through; ``db_operation`` never reaches the code-commit path.
        """
        return category in (TicketCategory.BUG, TicketCategory.SPEC)

    @staticmethod
    async def _publish_commit(*, is_factory, working_dir, ticket, project, review, self_commit,
                              summary=None):
        """Publish the ticket's commit: `(success, commit_hash, url, error_reason)`.

        🔴 The factory's own repository gets a PR (`factory_pr`), never a push onto the branch
        the server runs. A branch-flow project pushes the ticket's work branch (the workspace is
        already on it — ticket_branch.py) and opens its PR; the url is then the PR's.
        Everything else pulls and pushes as before.
        """
        if is_factory:
            await TicketExecutor._fence_outside_effect("factory PR")
            from app.services.factory_pr import publish_factory_pr
            return await publish_factory_pr(
                working_dir=working_dir, ticket=ticket, base_branch=project.repository_branch,
                review=review, self_commit=self_commit,
            )

        async def _before_push(sha: str) -> None:
            # the exact commit about to land (after the pull's rebase/merge): push_probe can
            # then look for THIS sha instead of guessing from markers and clocks
            await TicketExecutor._fence_outside_effect("push")
            await run_fence.record("push", "intent", {"sha": sha})

        result = await isolated_git_service.pull_and_push(
            working_dir=working_dir, ticket_id=ticket.id, before_push=_before_push)
        if result[0] and result[1]:
            await run_fence.record("push", "done", {"sha": result[1]})
        if not (result[0] and ticket_branch.enabled(project)):
            return result

        # Branch flow: the work branch is on the remote now — record it (a re-run continues on
        # it), then the PR. A failed PR leaves the pushed branch in place for a person.
        ok, sha, commit_url, _ = result
        ticket.work_branch = ticket_branch.work_branch_of(ticket)
        # durable NOW (not at the executor's later commit) — the restart probe reads it
        await ticket_branch.record_work_branch(ticket.id, ticket.work_branch)
        await TicketExecutor._fence_outside_effect("pull request")
        pr_ok, pr_url, detail = await ticket_branch.ensure_pr(
            working_dir=working_dir, ticket=ticket, project=project, summary=summary)
        logger.info(f"[TicketBranch] ticket #{ticket.id} {ticket.work_branch}: {detail}")
        if not pr_ok:
            return False, sha, commit_url, ticket_branch.FAILED
        return True, sha, pr_url or commit_url, None

    @staticmethod
    async def _fence_outside_effect(what: str) -> None:
        """Right before an effect outside the database: stop if this run was superseded.
        (Database writes are fenced at commit — run_fence.install.)"""
        if not await run_fence.still_current():
            run = run_fence.current_run.get()
            raise run_fence.RunSuperseded(
                f"ticket {run.ticket_id if run else '?'}: claim superseded before {what}")

    @staticmethod
    def _is_evolution_project(project_id) -> bool:
        """이 티켓이 팩토리 자신을 고치는 티켓인가.

        판정은 `identity.is_factory_project`(`FACTORY_PROJECT_ID`) 하나다 —
        `failure_rca_service` · 자동 등록 · 파이프라인이 쓰는 것과 **같은 출처**여야
        "RCA 가 만든 티켓"과 "그 티켓이 받는 가이드"가 갈라지지 않는다.

        ⚠️ 실패하면 `False` 다. 설정이 없거나 깨졌을 때 자기수정 가이드를 못 받는 것은
        오늘까지의 동작이지만, 잘못 `True` 가 되면 **일반 프로젝트가 프로젝트 타입
        가이드를 통째로 잃는다**(위 호출부 주석 참조). 비대칭이 명확하다.
        """
        try:
            from app.core.identity import is_factory_project
            return is_factory_project(project_id)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[Evolution] project 판정 실패, False 로 진행: {e}")
            return False

    def _record_ticket_knowledge(self, ticket: Ticket, success: bool) -> None:
        """티켓 최종 결과를 교훈 저장소(lessons 테이블)로 넘긴다 — 추출은 백그라운드.

        db_operation 티켓은 데이터 작업이라 코드 학습 대상이 아니므로 제외.
        기록 실패가 티켓 처리를 절대 막지 않게 전체 try/except로 감싼다.
        (예전 JSON 사례 `ticket_knowledge.json` 은 은퇴했다 — docs/architecture/lessons.md 「JSON 사례 은퇴」.)
        """
        try:
            if ticket.category == TicketCategory.DB_OPERATION:
                return
            # 실행조차 못 한 실패는 코드에 대한 학습거리가 없다. 기록하면 "이 작업은 실패했다"는
            # 인프라 사고가 과거 사례로 주입돼, 다음 티켓이 멀쩡한 접근을 피하게 된다.
            if not success and getattr(ticket, "failure_kind", None) in _NOT_A_CODE_LESSON_KINDS:
                return
            from app.services import lesson_service
            lesson_service.schedule(ticket, success)
        except Exception as e:  # noqa: BLE001 — never block the ticket, but say so: this is the only learning path
            logger.warning(f"[Lessons] could not schedule lesson extraction for ticket {getattr(ticket, 'id', '?')}: {e}")

    async def _set_ticket_failed_if_not_canceled(self, db: AsyncSession, ticket: Ticket, failure_reason: str = None,
                                                  failure_kind: str = None, send_email: bool = True) -> bool:
        """
        Set ticket to FAILED status if it's not already CANCELED.
        Returns True if status was changed to FAILED, False if ticket was CANCELED.

        Uses a new session to check status to avoid MySQL REPEATABLE READ isolation issues
        where changes from other sessions (like stop_ticket) are not visible.

        Args:
            db: Database session
            ticket: Ticket object to update
            failure_reason: Optional reason for the failure

        A superseded run stops here (run_fence): what follows — the canary, the lesson, the
        failure mail, RCA — goes out through other sessions and the network, which the
        commit fence cannot reach.
        """
        await self._fence_outside_effect("failure handling")
        # Use a new session to check the latest committed status
        # This avoids REPEATABLE READ isolation issues where db.refresh()
        # can't see changes committed by other transactions
        async with async_session_maker() as check_db:
            result = await check_db.execute(select(Ticket).where(Ticket.id == ticket.id))
            fresh_ticket = result.scalar_one_or_none()

            if fresh_ticket and fresh_ticket.status == TicketStatus.CANCELED:
                logger.info(f"Ticket {ticket.id} was canceled by user, keeping CANCELED status")
                return False

        # Not canceled, set to FAILED
        ticket.status = TicketStatus.FAILED
        if failure_reason:
            ticket.failure_reason = failure_reason
        # Always (re)set the structured marker — None clears a stale marker when a
        # ticket that previously failed as no_code_change now fails for another reason.
        ticket.failure_kind = failure_kind
        # Record failed outcome for canary monitoring — EXCEPT when the AI never ran.
        # This feeds evolution_guardian.get_canary_metrics(), whose `degraded` flag
        # (>15% drop vs baseline over a 30-ticket window) makes the 5-minute canary job
        # AUTO-ROLL-BACK the evolution deployment, with no human in the loop. A burst of
        # prompt overflows would therefore revert a perfectly good deployment for an
        # infrastructure reason — the same self-amplifying loop this file already
        # excludes from the Immune success rate, in its sibling system. (Sharpest case:
        # a deployment that itself made prompts smaller could be rolled back by the
        # overflows it was fixing.) Excluding them leaves the window smaller, never
        # wrong: `get_canary_metrics` gates on `total < window_size`, so a canary just
        # waits for real outcomes instead of judging on fake ones.
        if failure_kind not in _NON_ATTEMPT_FAILURE_KINDS:
            try:
                from app.services.evolution_guardian import evolution_guardian
                evolution_guardian.record_ticket_outcome(
                    ticket_id=ticket.id,
                    project_id=ticket.project_id or 0,
                    success=False,
                    timestamp=datetime.now().isoformat()
                )
            except Exception:
                pass
        # 과거 지식베이스 기록 (최종 실패 학습용, db_operation 제외)
        self._record_ticket_knowledge(ticket, success=False)
        if send_email:
            asyncio.create_task(email_notification_service.send_failure_notification(ticket))
        # RCA: analyze failure root cause (fire-and-forget, only after max retries)
        if ticket.retry_count >= settings.max_retry_count:
            try:
                from app.services.failure_rca_service import failure_rca_service
                asyncio.create_task(failure_rca_service.analyze_and_act(ticket.id, failure_reason))
            except Exception:
                pass
        return True

    async def _set_ticket_registered_for_conflict(self, db: AsyncSession, ticket: Ticket, reason: str = "conflict") -> bool:
        """
        Set ticket back to REGISTERED status for retry (conflict or timeout).
        Returns True if status was changed to REGISTERED, False if ticket was CANCELED or max retries exceeded.

        Uses a new session to check status to avoid MySQL REPEATABLE READ isolation issues.

        Args:
            db: Database session
            ticket: Ticket object to update
            reason: Reason for retry ("conflict" or "timeout")
        """
        await self._fence_outside_effect("requeue")   # max-retry mail/lesson below (run_fence)
        # Use a new session to check the latest committed status
        async with async_session_maker() as check_db:
            result = await check_db.execute(select(Ticket).where(Ticket.id == ticket.id))
            fresh_ticket = result.scalar_one_or_none()

            if fresh_ticket and fresh_ticket.status == TicketStatus.CANCELED:
                logger.info(f"Ticket {ticket.id} was canceled by user, keeping CANCELED status")
                return False

        # Check if max retry count exceeded
        if ticket.retry_count >= settings.max_retry_count:
            logger.warning(f"Ticket {ticket.id} exceeded max retry count ({settings.max_retry_count}), marking as FAILED")
            ticket.status = TicketStatus.FAILED
            ticket.failure_reason = f"🚫 Max retry count exceeded: {reason} error occurred {settings.max_retry_count} consecutive times. Please re-register the ticket manually."
            await execution_logger.log_ticket_error(
                ticket.id,
                f"Max retry count exceeded ({settings.max_retry_count} times)",
                {"reason": reason, "retry_count": ticket.retry_count}
            )
            # 과거 지식베이스 기록 (재시도 소진 최종 실패 학습용, db_operation 제외)
            self._record_ticket_knowledge(ticket, success=False)
            asyncio.create_task(email_notification_service.send_failure_notification(ticket))
            # RCA: analyze failure root cause (fire-and-forget)
            try:
                from app.services.failure_rca_service import failure_rca_service
                asyncio.create_task(failure_rca_service.analyze_and_act(ticket.id, ticket.failure_reason))
            except Exception:
                pass
            return False

        # Not canceled and retry count OK - set to REGISTERED for retry
        ticket.status = TicketStatus.REGISTERED
        ticket.retry_count += 1
        logger.info(f"Ticket {ticket.id} reset to REGISTERED for {reason} retry (attempt {ticket.retry_count}/{settings.max_retry_count})")
        return True

    def get_active_executor_count(self) -> int:
        """Get the number of currently active executors"""
        # Clean up completed tasks
        self._active_tasks = {t for t in self._active_tasks if not t.done()}
        return len(self._active_tasks)

    def get_available_slots(self) -> int:
        """Get the number of available executor slots"""
        max_executors = settings.max_concurrent_executors
        active_count = self.get_active_executor_count()
        return max(0, max_executors - active_count)

    @staticmethod
    def _repo_key(ticket) -> tuple:
        """이 티켓이 커밋할 대상(저장소 + 브랜치). 동시 실행 충돌의 단위다.

        ⚠️ 키를 `project_id` 가 아니라 **(저장소, 브랜치)** 로 잡는 이유: 충돌은 push 대상
        브랜치에서 나지 프로젝트 행에서 나지 않는다. 지금은 활성 프로젝트 17개 중 repo+branch 를
        공유하는 쌍이 없어 둘이 같은 결과지만, 템플릿 파생처럼 같은 저장소를 쓰는 프로젝트가
        같은 브랜치를 가리키게 되면 project_id 키는 그 충돌을 놓친다. 비용은 같다.

        프로젝트/저장소 정보가 없으면 project_id 로 떨어진다(최소한 자기 자신끼리는 직렬화).
        """
        project = getattr(ticket, "project", None)
        url = (getattr(project, "repository_url", None) or "").strip().lower()
        branch = (getattr(project, "repository_branch", None) or "").strip()
        if ticket_branch.enabled(project):
            # branch flow: each ticket pushes its own work branch, so tickets of one project run
            # side by side; two tickets on the same work branch (a fix ticket) still serialize.
            # Collisions between branches surface at the merge, not here.
            branch = ticket_branch.work_branch_of(ticket)
        if not url:
            return ("project", ticket.project_id)
        url = url.rstrip("/")
        if url.endswith(".git"):
            url = url[:-4]
        return ("repo", url, branch)

    async def _busy_repo_keys(self, db) -> set:
        """지금 실행 중인 티켓들이 점유한 (저장소, 브랜치) 집합.

        DB 의 PROCESSING 을 근거로 삼는다 — `_processing_ticket_ids` 는 티켓 id 만 담고 있어
        프로젝트를 알 수 없고, 프로세스가 재시작돼도 DB 는 남기 때문이다(재시작 복구가
        PROCESSING → REGISTERED 로 되돌리므로 유령 점유가 남지도 않는다).
        """
        rows = (await db.execute(
            select(Ticket)
            .options(selectinload(Ticket.project))
            .where(Ticket.status == TicketStatus.PROCESSING)
        )).scalars().all()
        return {self._repo_key(t) for t in rows}

    async def stop_ticket(self, ticket_id: int) -> bool:
        """Stop the execution of a ticket by killing its AI CLI process and marking it as CANCELED"""
        if ticket_id not in self._processing_ticket_ids:
            logger.warning(f"Ticket {ticket_id} is not currently being processed")
            return False

        # First, update ticket status to CANCELED (BEFORE killing the process)
        # This ensures that when the AI process dies and _process_ticket catches the exception,
        # _set_ticket_failed_if_not_canceled will see CANCELED status and not override it
        async with async_session_maker() as db:
            result = await db.execute(select(Ticket).where(Ticket.id == ticket_id))
            ticket = result.scalar_one_or_none()
            if ticket:
                ticket.status = TicketStatus.CANCELED
                await db.commit()
                logger.info(f"Ticket {ticket_id} status changed to CANCELED")
                # a canceled run is not "interrupted": re-registering it must start fresh (ticket_resume)
                await run_fence.record("run", "done", {"outcome": "canceled"},
                                       run=run_fence.Run(ticket_id, int(ticket.run_generation or 0)))

        # Then try to cancel the AI CLI process via Claude provider
        cancelled = False
        cancelled |= await claude_service.cancel_ticket_execution(ticket_id)

        if cancelled:
            logger.info(f"Successfully stopped AI CLI process for ticket {ticket_id}")
        else:
            logger.warning(f"No active AI CLI process found for ticket {ticket_id}")

        await execution_logger.log_ticket_warning(
            ticket_id,
            "Ticket execution stopped by user",
            {}
        )

        return True  # Status was updated to CANCELED regardless of process cancellation

    async def process_pending_tickets(self):
        """Process all pending tickets with concurrent execution support"""
        # Prevent concurrent execution of this method to avoid race conditions
        async with self._process_pending_lock:
            # A draining worker claims nothing new; what it holds runs to the end, then it
            # leaves (worker_registry.py — the autoscaler's scale-down).
            from app.services import worker_registry
            if worker_registry.is_draining():
                return
            # Check how many slots are available
            available_slots = self.get_available_slots()
            if available_slots <= 0:
                return

            async with async_session_maker() as db:
                await self.unblock_waiting_tickets(db)

                # A worker that died mid-ticket left `PROCESSING` behind. Its lease is the
                # only safe signal that the claim is dead (restart recovery cannot tell —
                # the other instances' tickets are alive). Cheap UPDATE, runs every tick.
                reclaim = await ticket_claim.reclaim_expired_leases(db)
                if reclaim["candidates"]:
                    self._resolve_abandoned_in_background(reclaim["candidates"])

                # The account is rate-limited fleet-wide (llm_gateway). Claiming now would
                # only turn queued tickets into rate_limit failures that wait for the hourly
                # sweep — the exact pattern the gateway exists to stop. Leave them queued.
                from app.services import llm_gateway
                cooling = await llm_gateway.cooldown_active()
                if cooling:
                    if not getattr(self, "_cooldown_logged", None) == cooling[0]:
                        self._cooldown_logged = cooling[0]
                        logger.warning("LLM gateway cooldown until %s — not claiming tickets (%s)",
                                       cooling[0], (cooling[1] or "")[:120])
                    return

                # The repo-serialisation decision spans several rows, so it cannot live in
                # one row's WHERE clause — two instances must not *choose* at the same
                # time. This lock is held for the decision only, never for the run; if
                # another instance holds it we simply pick tickets on the next tick.
                # ⚠️ End the transaction FIRST: under REPEATABLE READ the reads above fixed
                # this session's snapshot, so without it the REGISTERED list and busy repos
                # read inside the lock could predate the claim the previous lock holder just
                # committed — and two tickets would run on one (repo, branch).
                await db.commit()
                async with ticket_claim.claim_lock(db) as decision_lock:
                    if not decision_lock:
                        logger.debug("Another executor instance is choosing tickets — skipping this tick")
                        return

                    # Get all registered tickets (ready to execute) - ordered by creation time
                    result = await db.execute(
                        select(Ticket)
                        .options(selectinload(Ticket.project))  # Load project relationship to avoid lazy loading
                        .where(Ticket.status == TicketStatus.REGISTERED)
                        .order_by(Ticket.created_time.asc())
                    )
                    registered_tickets = result.scalars().all()

                    if not registered_tickets:
                        # Check if we should trigger auto test execution
                        await self._check_and_trigger_auto_test_execution()
                        return

                    # 같은 저장소·브랜치를 건드리는 티켓은 한 번에 하나만 돌린다 (아래 상세)
                    busy_repos = await self._busy_repo_keys(db)

                    # Try to find tickets that can be executed (not blocked by duplicates or dependencies)
                    for ticket in registered_tickets:
                        if available_slots <= 0:
                            break

                        # Skip if already being processed
                        if ticket.id in self._processing_ticket_ids:
                            continue

                        # 이미 그 저장소·브랜치에서 티켓이 돌고 있으면 이번 티켓은 건너뛴다.
                        # break 가 아니라 continue 다 — 다른 프로젝트 티켓은 계속 뽑아야 한다.
                        repo_key = self._repo_key(ticket)
                        if repo_key in busy_repos:
                            logger.debug(
                                f"Ticket {ticket.id} deferred: {repo_key} already has a ticket running"
                            )
                            continue
                        busy_repos.add(repo_key)

                        # 1. Early lock: Add to processing set immediately to prevent race conditions
                        # This must happen before any async operations (DB queries, commits)
                        self._processing_ticket_ids.add(ticket.id)
                        logger.debug(f"Ticket {ticket.id} added to processing set (early lock)")

                        try:
                            # 2. The claim itself: a conditional UPDATE, so the DATABASE decides
                            # who owns this ticket. Losing is ordinary (another instance was
                            # faster, or the ticket left REGISTERED) — skip it, do not fail.
                            won = await ticket_claim.claim_ticket(db, ticket.id, owner=self.worker_id)
                            generation = won   # ≥ 1 when won: this run's fence (run_fence)
                            if not won:
                                self._processing_ticket_ids.discard(ticket.id)
                                busy_repos.discard(repo_key)
                                logger.info(f"Ticket {ticket.id} claim lost (another instance or no longer registered)")
                                continue
                            logger.info(f"Ticket {ticket.id} claimed by {self.worker_id} (status PROCESSING)")

                            # Now spawn the task (lock already acquired above)
                            self._spawn_ticket_processor(ticket.id, generation=generation)
                            available_slots -= 1

                        except Exception as e:
                            # Release lock on any error
                            self._processing_ticket_ids.discard(ticket.id)
                            busy_repos.discard(repo_key)
                            logger.error(f"Error processing ticket {ticket.id}: {e}")
                            raise

                    if available_slots == settings.max_concurrent_executors:
                        logger.info("All registered tickets are blocked or waiting")

    async def unblock_waiting_tickets(self, db) -> None:
        """WAITING → REGISTERED (or FAILED on a dead blocker). Idempotent DB transitions, so
        any instance may run it: the queue pump does on every worker, and the autoscaler's
        tick does too — with the fleet scaled to zero workers nothing else would, and a
        ticket whose blocker finished would wait for a worker that is never launched
        because nothing is REGISTERED (autoscaler.py)."""
        # === Dependency Management: Unblock WAITING tickets ===
        waiting_result = await db.execute(
            select(Ticket).where(Ticket.status == TicketStatus.WAITING)
        )
        waiting_tickets = waiting_result.scalars().all()
        waiting_changed = False

        for wt in waiting_tickets:
            # Check 1: Blocker ticket status
            if wt.blocked_by_ticket_id:
                blocker_result = await db.execute(
                    select(Ticket).where(Ticket.id == wt.blocked_by_ticket_id)
                )
                blocker = blocker_result.scalar_one_or_none()

                if not blocker:
                    # Blocker was deleted — unblock and clear dependency
                    wt.blocked_by_ticket_id = None
                    logger.info(f"Ticket {wt.id} unblocked: blocker was deleted")
                    # Fall through to required_inputs check
                elif blocker.status == TicketStatus.FAILED:
                    wt.status = TicketStatus.FAILED
                    wt.failure_reason = f"⛔ Blocked ticket #{wt.blocked_by_ticket_id} failed"
                    logger.warning(f"Ticket {wt.id} failed: blocker #{wt.blocked_by_ticket_id} failed (cascade)")
                    waiting_changed = True
                    continue
                elif blocker.status == TicketStatus.CANCELED:
                    wt.status = TicketStatus.FAILED
                    wt.failure_reason = f"⛔ Blocked ticket #{wt.blocked_by_ticket_id} was canceled"
                    logger.warning(f"Ticket {wt.id} failed: blocker #{wt.blocked_by_ticket_id} canceled (cascade)")
                    waiting_changed = True
                    continue
                elif blocker.status != TicketStatus.COMPLETED:
                    continue  # Still waiting for blocker

            # Check 2: Required inputs (credentials) filled
            if wt.required_inputs:
                inputs_ready = await self._check_required_inputs(db, wt)
                if not inputs_ready:
                    continue  # Still waiting for user input

            # All conditions met — unblock
            wt.status = TicketStatus.REGISTERED
            waiting_changed = True
            logger.info(f"Ticket {wt.id} unblocked: all dependencies satisfied")

        if waiting_changed:
            await db.commit()

    def _spawn_ticket_processor(self, ticket_id: int, *, generation: Optional[int] = None):
        """Spawn a new async task to process a ticket"""
        # Note: ticket_id should already be in _processing_ticket_ids (added by early lock)
        if ticket_id not in self._processing_ticket_ids:
            logger.warning(f"Ticket {ticket_id} not in processing set - adding now (should not happen)")
            self._processing_ticket_ids.add(ticket_id)

        task = asyncio.create_task(self._process_ticket_by_id(ticket_id, generation=generation))
        self._active_tasks.add(task)
        self._run_tasks[ticket_id] = task
        task.add_done_callback(lambda t: self._on_task_complete(t, ticket_id))
        self._lease_tasks[ticket_id] = asyncio.create_task(
            self._renew_lease_until_done(ticket_id, generation=generation))
        logger.info(f"Spawned executor for ticket {ticket_id} (active: {len(self._active_tasks)})")

    async def _renew_lease_until_done(self, ticket_id: int, *, generation: Optional[int] = None) -> None:
        """Hold the claim while the ticket runs.

        A ticket may legitimately take the full 30-minute `ai_timeout`, far longer than a
        lease — so the owner keeps saying "still mine". If this loop stops (process gone),
        the lease expires and another instance requeues the ticket, which is the point.

        Two things this loop used to get wrong (restart notes, problem #3):
        - **an error stopped it for good** — one DB blip and a live ticket's lease ran out,
          so it was requeued and ran twice. Now an error is retried on the next interval;
          only a definite "not ours any more" ends the loop.
        - **losing the claim stopped only the renewal** — the run kept going and wrote over
          its successor. Now a lost claim whose generation moved **stops the run**
          (`_stop_superseded_run`); its writes are fenced anyway (run_fence), this saves
          the model time and the push.
        """
        if not generation:
            return   # no claim to hold (a run started without one)
        interval = ticket_claim.renew_interval_seconds()
        while True:
            await asyncio.sleep(interval)
            try:
                async with async_session_maker() as db:
                    held = await ticket_claim.renew_lease(db, ticket_id, owner=self.worker_id,
                                                          generation=generation)
                    if held:
                        continue
                    live = (await db.execute(text(ticket_claim.CLAIMED_GENERATION_SQL),
                                             {"ticket_id": ticket_id})).scalar()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — retry next interval; never give up silently
                logger.warning(f"Ticket {ticket_id}: lease renewal failed ({e}) — retrying in {interval:.0f}s")
                continue
            if live is not None and int(live) != int(generation):
                logger.warning(f"Ticket {ticket_id}: claim generation {generation} superseded by {live} "
                               f"— stopping this run")
                await self._stop_superseded_run(ticket_id)
            else:
                # finished, canceled or requeued by this very run — nothing to renew
                logger.info(f"Ticket {ticket_id}: lease no longer held by {self.worker_id} — stopping renewal")
            return

    async def _stop_superseded_run(self, ticket_id: int) -> None:
        """Kill a run whose claim was taken over: its model process, then its task. Nothing
        is written for it — the row belongs to the new run (run_fence)."""
        try:
            await claude_service.cancel_ticket_execution(ticket_id)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Ticket {ticket_id}: cancelling the superseded run's process failed: {e}")
        task = self._run_tasks.get(ticket_id)
        if task is not None and not task.done():
            task.cancel()

    def _stop_lease_renewal(self, ticket_id: int) -> None:
        task = self._lease_tasks.pop(ticket_id, None)
        if task and not task.done():
            task.cancel()

    def _on_task_complete(self, task: asyncio.Task, ticket_id: int):
        """Callback when a ticket processing task completes"""
        self._stop_lease_renewal(ticket_id)
        if self._run_tasks.get(ticket_id) is task:
            self._run_tasks.pop(ticket_id, None)
        self._processing_ticket_ids.discard(ticket_id)
        self._active_tasks.discard(task)
        if task.cancelled():
            logger.warning(f"Ticket {ticket_id} run was cancelled")
        elif task.exception():
            logger.error(f"Ticket {ticket_id} processing failed with exception: {task.exception()}")
        else:
            logger.info(f"Ticket {ticket_id} processing completed (remaining active: {len(self._active_tasks)})")

        # Freed slot will be utilized by next scheduled run
        logger.info(f"Executor slot freed, next ticket will be picked up by scheduler")

    async def _process_ticket_by_id(self, ticket_id: int, *, generation: Optional[int] = None):
        """Process a ticket by its ID (wrapper for concurrent execution)

        With a claim `generation`, the run is fenced (run_fence): every commit of its
        session is refused once the row's generation moved on, and outside effects check
        first. A refused run stops right there — `RunSuperseded` is a BaseException, so
        the run's broad `except Exception` handlers don't swallow it and write a failure
        over the new run — and its workspace is still cleaned up by the `finally`s.
        """
        run = run_fence.Run(ticket_id, generation) if generation else None
        if run is not None:
            run_fence.current_run.set(run)   # task-local: this task's own context copy
        async with async_session_maker() as db:
            if run is not None:
                run_fence.install(db, run)
            try:
                result = await db.execute(
                    select(Ticket)
                    .options(selectinload(Ticket.project))  # Load project relationship
                    .where(Ticket.id == ticket_id)
                )
                ticket = result.scalar_one_or_none()
                if ticket:
                    await self._process_ticket(db, ticket)
                    if run is not None:
                        # it ended by itself (completed, failed, requeued): not resumable, and its
                        # snapshots are no longer needed (ticket_resume)
                        await run_fence.record("run", "done", {"outcome": "ended"}, run=run)
                        await run_fence.prune(run)   # earlier generations: nothing left to resume
                        if ticket_resume.enabled():
                            repo = getattr(getattr(ticket, "project", None), "repository_url", None)
                            asyncio.create_task(ticket_resume.cleanup_refs(repo, ticket_id, upto_generation=run.generation))
            except run_fence.RunSuperseded as e:
                logger.warning(f"Ticket {ticket_id}: {e} — run stopped, nothing written")
                try:
                    await db.rollback()
                except Exception:  # noqa: BLE001
                    pass
                await run_fence.record("run", "done", {"outcome": "superseded"}, run=run)
            finally:
                ctx = ticket_resume.current.get()
                if ctx is not None and ctx.snapshotter is not None:
                    ctx.snapshotter.close()   # this run's own index file

    async def _get_ticket_work_summary(self, db: AsyncSession, ticket_id: int) -> str:
        """Get the work summary from execution logs for a completed ticket"""
        # Get the most recent execution log with summary info
        result = await db.execute(
            select(ExecutionLog)
            .where(ExecutionLog.ticket_id == ticket_id)
            .order_by(ExecutionLog.created_time.desc())
            .limit(10)
        )
        logs = result.scalars().all()

        summaries = []
        for log in logs:
            if "실행 완료" in log.message or "완료" in log.message:
                summaries.append(log.message)
                if log.details:
                    summaries.append(str(log.details))

        return "\n".join(summaries) if summaries else ""

    def _get_ai_providers(self) -> List[str]:
        """Return ordered list of AI providers based on priority settings"""
        order: List[str] = []
        primary = settings.ai_primary_provider.lower() if settings.ai_primary_provider else ""
        fallback = settings.ai_fallback_provider.lower() if settings.ai_fallback_provider else ""

        # Add primary provider first (only Claude is supported)
        if primary == "claude":
            order.append(primary)

        # Add fallback provider if different from primary (only Claude is supported)
        if fallback == "claude" and fallback not in order:
            order.append(fallback)

        return order


    async def _db_op_csv_attachments(self, db: AsyncSession, ticket: Ticket) -> list:
        """CSV attachments on a db_operation ticket (empty list if none)."""
        from app.models import TicketAttachment

        rows_res = await db.execute(select(TicketAttachment).where(TicketAttachment.ticket_id == ticket.id))
        return [a for a in rows_res.scalars().all() if (a.original_filename or "").lower().endswith(".csv")]

    async def _db_op_csv_plans(self, ticket: Ticket, project: Project, csv_atts: list) -> list:
        """Parse each CSV and resolve its target table/columns. NO DB writes.

        Split out from the load so the caller knows which tables the CSV will populate
        BEFORE any SQL runs — that is what lets generated pre-load SQL be constrained to
        those tables (see DbOpsService.validate_csv_preload).
        """
        import csv as _csv
        import io as _io
        from app.services.db_ops_service import db_ops_service, DbOpsError, DbOpsRejected

        schema = await db_ops_service.get_schema_summary(project.id)
        intent = (ticket.description or "").strip() or (ticket.title or "")
        plans = []
        for a in csv_atts:
            raw = await attachment_storage.get(a.storage_path)
            if not raw:
                raise DbOpsRejected(f"첨부 CSV를 읽지 못했습니다: {a.original_filename}")
            text = raw.decode("utf-8-sig", errors="replace")
            all_rows = [r for r in _csv.reader(_io.StringIO(text)) if any((c or "").strip() for c in r)]
            if len(all_rows) < 2:
                raise DbOpsRejected(f"CSV에 데이터 행이 없습니다: {a.original_filename}")
            headers, data = all_rows[0], all_rows[1:]
            sample = [dict(zip(headers, r)) for r in data[:3]]
            plan = await claude_service.plan_csv_import(intent, schema, headers, sample, project.id)
            table = (plan.get("table") or "").strip()
            colmap = plan.get("column_map") or {}
            if not table or not colmap:
                raise DbOpsError(f"CSV '{a.original_filename}' → 대상 테이블/컬럼 매핑 실패 (스키마에 맞는 테이블 없음)")
            on_duplicate = plan.get("on_duplicate") or "update"
            if on_duplicate not in db_ops_service.ON_DUPLICATE_MODES:
                on_duplicate = "update"
            mapped = [(i, colmap[h]) for i, h in enumerate(headers) if h in colmap]
            idxs = [i for i, _ in mapped]
            cols = [tc for _, tc in mapped]
            # An empty CSV cell means "no value", so it must land as NULL — csv.reader
            # yields "" and inserting that stores the EMPTY STRING instead, which
            # `IS NULL` can never find. Ticket #2605 called this out explicitly ("空欄の
            # 行は NULL として保存する。空文字列 '' で入れてはならない") and it still
            # happened: its 47 prefecture rows landed as ''. Restricted to NULLABLE
            # columns — a NOT NULL column may legitimately store ''.
            nullable = await db_ops_service.nullable_columns(project.id, table)
            null_at = [n for n, c in enumerate(cols) if c in nullable]
            rows = [[(r[i] if i < len(r) else None) for i in idxs] for r in data]
            if null_at:
                for row in rows:
                    for n in null_at:
                        if row[n] == "":
                            row[n] = None
            plans.append({
                "attachment": a,
                "table": table,
                "cols": cols,
                "rows": rows,
                "on_duplicate": on_duplicate,
            })
        return plans

    async def _db_op_csv_load(self, ticket: Ticket, project: Project, plans: list,
                              report_lines: Optional[list] = None) -> str:
        """Bulk-insert the planned CSV rows into the dev DB in chunks and report.

        The SYSTEM streams the rows in chunks, so this scales to large files without an
        AI-generated mega-INSERT and without tying the load to app boot/deploy.

        Does NOT set ticket status/solution — the caller composes the final report,
        because a ticket may run SQL (e.g. a clearing DELETE) before the CSV load.

        `report_lines` (caller-owned list) accumulates one line per file as each file
        COMMITS, so a failure on file 2 of 2 still tells the operator that file 1 landed.
        """
        from app.services.db_ops_service import db_ops_service

        if report_lines is None:
            report_lines = []
        total = 0
        for p in plans:
            name = p["attachment"].original_filename
            await execution_logger.log_ticket_info(
                ticket.id, f"CSV bulk insert: {name} → {p['table']} "
                           f"({len(p['rows'])} rows, chunked, on_duplicate={p['on_duplicate']})",
                {"project_id": project.id, "columns": p["cols"], "on_duplicate": p["on_duplicate"]},
            )
            await self._fence_outside_effect("db operation CSV load")   # not idempotent: never twice
            n = await db_ops_service.bulk_insert(project.id, p["table"], p["cols"], p["rows"],
                                                 on_duplicate=p["on_duplicate"])
            mode_label = {"update": "upsert", "ignore": "insert-ignore",
                          "error": "insert"}.get(p["on_duplicate"], p["on_duplicate"])
            total += n
            report_lines.append(
                f"- `{name}` → `{p['table']}` ({', '.join(p['cols'])}): **{n}행** 반영({mode_label})")

        await execution_logger.log_ticket_info(ticket.id, "DB operation CSV import completed", {"total_rows": total})
        return (
            "## CSV bulk upsert 완료 (시스템단 · 청크 · dev DB 직접)\n\n"
            + "\n".join(report_lines)
            + f"\n\n총 {total}행 반영(신규 insert + 기존 update). (앱 배포/부팅과 무관하게 1회 적재)"
        )

    async def _process_db_operation_ticket(self, db: AsyncSession, ticket: Ticket, project: Project):
        """Run a DB-operation ticket directly against the project's dev DB.

        No isolated workspace, no AI code path — the SQL is taken from the
        ```sql fenced blocks in the ticket description and executed system-side
        (the workspace has no DB credentials). dev-only and auto-executed; a
        human-approval gate is reserved for a future prod capability. See
        DbOpsService.

        SQL and a CSV attachment are NOT mutually exclusive: a re-seed ticket
        ("clear the table, then load this CSV") carries both. SQL runs FIRST, then
        the CSV loads — the order the instruction is written in. Returning early on
        the CSV silently dropped the clearing DELETE and left old and new rows
        mixed, while the ticket reported COMPLETED (Ticket #2605).
        """
        from app.services.db_ops_service import db_ops_service, DbOpsError, DbOpsRejected

        # Both kept across a failure so already-committed work is still reported.
        sql_section = None
        csv_report_lines: list = []
        try:
            # CSV/data-file attachments → chunked, system-side bulk insert. This loads
            # bulk data ONCE, directly to the dev DB, decoupled from app deploy/boot
            # (unlike runDataImports/_doInit, which would block the app on every boot).
            csv_atts = await self._db_op_csv_attachments(db, ticket)

            # Resolve the CSV target table(s) BEFORE any SQL runs — generated pre-load
            # SQL is constrained to exactly these tables. No DB writes happen here.
            csv_plans = await self._db_op_csv_plans(ticket, project, csv_atts) if csv_atts else []
            csv_tables = [p["table"] for p in csv_plans]

            # SQL source: explicit ```sql blocks in the description (manual), OR — if
            # none — generate it at RUN TIME from the natural-language description
            # using the live dev DB schema (so the ticket stays SQL-free and the SQL
            # is schema-accurate). The SQL that runs is recorded in ticket.solution.
            intent = (ticket.description or "").strip() or (ticket.title or "")
            # Treat the text as explicit SQL ONLY if it actually contains a ```sql block.
            # Otherwise it is a natural-language intent → generate SQL at run time
            # (don't let extract_sql_statements run the prose as SQL).
            has_fence = "```sql" in intent.lower()
            if has_fence:
                # Every block now runs, so a block the text says NOT to run would run too.
                db_ops_service.check_negated_blocks(intent)
            statements = db_ops_service.extract_sql_statements(intent) if has_fence else []
            generated_sql = None
            if not statements:
                # With a CSV attached, generation is scoped to PRE-LOAD CLEANUP only —
                # the loader does the inserting. A re-seed instruction states its
                # "clear the table first" step in PROSE, not in a ```sql block, so
                # skipping generation here is what silently dropped it (Ticket #2605).
                schema = await db_ops_service.get_schema_summary(project.id)
                generated_sql = await claude_service.generate_db_operation_sql(
                    intent, schema, project.id, csv_preload=bool(csv_atts)
                )
                statements = db_ops_service.extract_sql_statements(generated_sql or "")
                if csv_atts and statements:
                    # A work instruction mentions other tables in passing, and the model
                    # will act on that ("tidy up the related caches too"). Nothing else
                    # bounds what it may destroy, so refuse anything that is not a
                    # DELETE/TRUNCATE of a table this CSV repopulates — refuse the WHOLE
                    # plan rather than filtering it, since running half a plan (dropping
                    # a backup INSERT but keeping its DELETE) is worse than running none.
                    db_ops_service.validate_csv_preload(statements, csv_tables)
                await execution_logger.log_ticket_info(
                    ticket.id, "DB operation: generated SQL from natural language at run time",
                    {"project_id": project.id, "csv_preload": bool(csv_atts),
                     "csv_tables": csv_tables, "generated_sql": (generated_sql or "")[:500]},
                )

            # With a CSV attached, an empty SQL result is legitimate ("just load it") —
            # the CSV load is the whole operation, so don't trip the empty-SQL guardrail.
            if statements or not csv_atts:
                analysis = db_ops_service.analyze(statements)
                db_ops_service.check_guardrails(analysis)  # raises on empty / DDL / protected-table

                await execution_logger.log_ticket_info(
                    ticket.id,
                    f"DB operation (dev): {len(analysis.statements)} statement(s), "
                    f"destructive={analysis.destructive}, tables={analysis.referenced_tables}",
                    {"project_id": project.id, "project_name": project.name, "generated": bool(generated_sql)},
                )

                # Dry-run (before counts) for the audit trail, then execute in one txn.
                before_counts = await db_ops_service.dry_run(project.id, analysis)
                plan = db_ops_service.build_plan_summary(analysis, before_counts)
                await self._fence_outside_effect("db operation")   # not idempotent: never twice
                result = await db_ops_service.execute(project.id, analysis)
                report = db_ops_service.build_result_summary(result)

                sql_ran = ";\n".join(s.sql for s in analysis.statements) + ";"
                sql_src = "AI가 자연어 요청에서 생성" if generated_sql else "티켓에 작성된 SQL"
                sql_section = f"## 실행한 SQL ({sql_src})\n```sql\n{sql_ran}\n```\n\n{plan}\n\n---\n\n{report}"

                await execution_logger.log_ticket_info(
                    ticket.id, "DB operation completed",
                    {"affected_rows": result.affected_rows, "before": result.before, "after": result.after},
                )

            # CSV load runs AFTER the SQL, so a clearing DELETE lands before the rows.
            csv_section = (await self._db_op_csv_load(ticket, project, csv_plans, csv_report_lines)
                           if csv_plans else None)

            ticket.solution = "\n\n---\n\n".join(s for s in (sql_section, csv_section) if s)
            ticket.status = TicketStatus.COMPLETED
            ticket.failure_reason = None
            await db.commit()
        except DbOpsError as e:
            await execution_logger.log_ticket_error(ticket.id, f"DB operation rejected: {e}", {})
            partial = self._record_partial_db_op(ticket, sql_section, csv_report_lines, e)
            await self._set_ticket_failed_if_not_canceled(
                db, ticket, f"DB operation rejected: {e}",
                # A guardrail verdict is deterministic — retrying re-refuses identically
                # and mails a failure every hour until someone edits the ticket.
                failure_kind=(DB_OP_PARTIAL_KIND if partial
                              else DB_OP_REJECTED_KIND if isinstance(e, DbOpsRejected)
                              else None),
            )
            await db.commit()
        except Exception as e:  # noqa: BLE001
            logger.exception("DB operation ticket %s failed", ticket.id)
            await execution_logger.log_ticket_error(ticket.id, f"DB operation error: {e}", {})
            partial = self._record_partial_db_op(ticket, sql_section, csv_report_lines, e)
            await self._set_ticket_failed_if_not_canceled(
                db, ticket, f"DB operation error: {e}",
                failure_kind=DB_OP_PARTIAL_KIND if partial else None,
            )
            await db.commit()

    @staticmethod
    def _record_partial_db_op(ticket: Ticket, sql_section: Optional[str],
                              csv_report_lines: Optional[list], exc: Exception) -> bool:
        """Record already-COMMITTED work when a later step fails. Returns True if any
        committed work was found (→ the ticket must NOT be auto-retried).

        The SQL step and the CSV load run on separate connections, each committing its
        own transaction (`bulk_insert` commits once per file), so the two cannot roll
        back together as written. A "clear the table, then load this CSV" ticket can
        therefore commit the clearing DELETE and then fail the load, leaving the table
        EMPTY — or commit file 1 of 2 and fail on file 2.

        This is a state the old code could not reach (a failure rolled everything back),
        so it must be kept out of the hourly FAILED→REGISTERED sweep: re-running would
        replay the already-committed SQL, and non-idempotent SQL (`UPDATE t SET n=n+1`,
        an INSERT with no unique key) would be applied twice.
        """
        committed = [s for s in (sql_section, _csv_partial_section(csv_report_lines)) if s]
        if not committed:
            return False
        ticket.solution = (
            "\n\n---\n\n".join(committed)
            + f"\n\n---\n\n## ⚠️ 이후 단계 실패 — 위 작업은 이미 커밋됨\n\n"
            f"실패 원인: {exc}\n\n"
            f"위에 기록된 단계는 별도 트랜잭션으로 **이미 반영**되었습니다(롤백되지 않음). "
            f"테이블이 비어 있거나 부분 상태일 수 있으니 현재 행 수를 먼저 확인하세요.\n\n"
            f"**이 티켓은 자동 재실행되지 않습니다** (`{DB_OP_PARTIAL_KIND}`) — 이미 커밋된 SQL을 "
            f"다시 실행하면 멱등하지 않은 구문이 중복 적용되기 때문입니다. "
            f"남은 단계만 담은 새 티켓으로 이어서 진행하세요."
        )
        return True

    async def _process_ticket(self, db: AsyncSession, ticket: Ticket):
        """Process a single ticket — every model call inside (the helper phases too) is
        attributed to it (`claude_service.ticket_scope`: session logs under ticket_<id>/,
        ledger rows with its ticket_id)."""
        from app.services.claude_service import ticket_scope

        with ticket_scope(ticket.id):
            return await self._process_ticket_in_scope(db, ticket)

    async def _process_ticket_in_scope(self, db: AsyncSession, ticket: Ticket):
        """Process a single ticket using isolated workspace"""
        workspace: Optional[IsolatedWorkspace] = None
        # ⚠️ 아래 둘은 워크스페이스 생성 뒤에 대입되지만 `finally` 의 관측이 읽는다.
        #   여기서 초기화해 두면 그 사이에서 실패한 티켓에서 NameError 가 애초에 안 나고,
        #   관측의 넓은 `except` 가 **진짜 버그를 삼킬 창**이 그만큼 줄어든다.
        working_dir: Optional[str] = None
        guide_names: List[str] = []
        resume_plan = None   # ticket_resume.Plan once the workspace exists

        try:
            logger.info(f"Processing ticket: {ticket.id} - {ticket.title}")
            await execution_logger.log_ticket_info(
                ticket.id,
                f"Started processing ticket: {ticket.title}",
                {"ticket_type": ticket.type.value}
            )

            # Note: ticket.status is already set to PROCESSING in process_pending_tickets
            # before spawning this task, so no need to update it here

            # Validate that the ticket has an assigned project
            if not ticket.project_id:
                error_message = "❌ Configuration error: No project assigned to the ticket. Please recreate the ticket or assign a project."
                await execution_logger.log_ticket_error(
                    ticket.id,
                    error_message,
                    {"ticket_type": ticket.type.value}
                )
                ticket.status = TicketStatus.FAILED
                ticket.failure_reason = error_message
                await self._fence_outside_effect("failure mail")
                asyncio.create_task(email_notification_service.send_failure_notification(ticket))
                await db.commit()
                return

            # Load project from database
            project_result = await db.execute(
                select(Project).where(Project.id == ticket.project_id)
            )
            project = project_result.scalar_one_or_none()

            if not project:
                error_message = f"❌ Configuration error: Project ID {ticket.project_id} not found. The project may have been deleted or does not exist."
                await execution_logger.log_ticket_error(
                    ticket.id,
                    error_message,
                    {"ticket_type": ticket.type.value}
                )
                ticket.status = TicketStatus.FAILED
                ticket.failure_reason = error_message
                await self._fence_outside_effect("failure mail")
                asyncio.create_task(email_notification_service.send_failure_notification(ticket))
                await db.commit()
                return

            # DB operation tickets bypass the workspace/AI code path entirely:
            # the factory connects directly to the project's dev DB and runs the
            # SQL system-side (the isolated workspace has no DB access). dev-only,
            # auto-executed — see DbOpsService.
            if ticket.category == TicketCategory.DB_OPERATION:
                await self._process_db_operation_ticket(db, ticket, project)
                return

            # Load connected project if exists
            connected_project = None
            if project.connected_project_id:
                connected_result = await db.execute(
                    select(Project).where(Project.id == project.connected_project_id)
                )
                connected_project = connected_result.scalar_one_or_none()

                if connected_project:
                    await execution_logger.log_ticket_info(
                        ticket.id,
                        f"Connected project found: {connected_project.name} (Type: {connected_project.project_type.value})",
                        {"connected_project_id": connected_project.id, "connected_project_name": connected_project.name}
                    )
                else:
                    await execution_logger.log_ticket_warning(
                        ticket.id,
                        f"Connected project ID {project.connected_project_id} not found. Using main project only.",
                        {"connected_project_id": project.connected_project_id}
                    )

            # Create isolated workspace for this ticket
            await execution_logger.log_ticket_info(
                ticket.id,
                "Creating isolated workspace (repository clone)...",
                {"ticket_type": ticket.type.value}
            )

            # Branch flow (ticket_branch.py): the ticket works on `ticket/{id}` (or its recorded
            # branch), never on the base branch. Decide BEFORE the clone what to clone.
            clone_plan = None
            if ticket_branch.enabled(project):
                exists = await asyncio.to_thread(
                    ticket_branch.remote_branch_exists, project.repository_url,
                    ticket_branch.work_branch_of(ticket))
                clone_plan = ticket_branch.plan_clone(ticket, project, exists)
                if clone_plan is None:
                    error_message = (
                        f"❌ Git Clone failed: could not ask the remote whether the work branch "
                        f"{ticket_branch.work_branch_of(ticket)} exists ({project.repository_url}).")
                    await execution_logger.log_ticket_error(ticket.id, error_message, {})
                    ticket.status = TicketStatus.FAILED
                    ticket.failure_reason = error_message
                    await db.commit()
                    return

            workspace = await isolated_git_service.create_isolated_workspace(
                ticket_id=ticket.id,
                project=project,
                connected_project=connected_project,
                branch=clone_plan.clone_branch if clone_plan else None,
            )

            if workspace and clone_plan and clone_plan.create_locally:
                # before the model runs: every later commit/push of this run goes to the work branch
                if not await asyncio.to_thread(
                        ticket_branch.checkout_work_branch, str(workspace.repo_dir), clone_plan.work_branch):
                    error_message = f"❌ 작업 브랜치 {clone_plan.work_branch} 를 만들지 못했습니다(로그의 [TicketBranch] 참조)."
                    await execution_logger.log_ticket_error(ticket.id, error_message, {})
                    ticket.status = TicketStatus.FAILED
                    ticket.failure_reason = error_message
                    await db.commit()
                    return   # the finally below removes the workspace

            if not workspace:
                error_message = f"❌ Git Clone failed: Failed to clone the project repository ({project.repository_url}). Please check the repository URL or branch ({project.repository_branch or 'default'})."
                await execution_logger.log_ticket_error(
                    ticket.id,
                    error_message,
                    {"ticket_type": ticket.type.value}
                )
                ticket.status = TicketStatus.FAILED
                ticket.failure_reason = error_message
                await self._fence_outside_effect("failure mail")
                asyncio.create_task(email_notification_service.send_failure_notification(ticket))
                await db.commit()
                return

            await execution_logger.log_ticket_info(
                ticket.id,
                f"Isolated workspace created: {workspace.base_dir}",
                {
                    "repo_dir": str(workspace.repo_dir) if workspace.repo_dir else None,
                    "project_id": workspace.project_id
                }
            )

            # Get working directory from isolated workspace
            working_dir = str(workspace.working_dir)
            # the branch this run commits on (safety check): the work branch in the branch flow
            target_branch = clone_plan.work_branch if clone_plan else project.repository_branch

            # Resume an interrupted previous run (ticket_resume): plan from its journal,
            # restore its snapshot on this fresh clone, and arm this run's snapshots.
            resume_plan = await self._prepare_resume(ticket, working_dir)

            # Use project type from database (accurate and efficient)
            # project.project_type is an enum (ProjectType), convert to string value
            project_type = project.project_type.value if hasattr(project.project_type, 'value') else project.project_type

            await execution_logger.log_ticket_info(
                ticket.id,
                f"Using project type from DB: {project_type}",
                {"project_type": project_type, "project_id": project.id, "project_name": project.name}
            )

            # Inject verified, project-agnostic boilerplate utils (scrypt password
            # hashing, CSRF guard, HIBP breach check, logger) into the cloned web
            # workspace — only-if-absent, best-effort. This delivers the pre-built
            # files to EVERY web project (incl. own-repo projects that never branch
            # from the jang2su-prototype template), so the AI imports them instead of
            # regenerating from the guide (the recurring-bug source). See
            # boilerplate_injection_service for the rationale + contract.
            # Next.js only: the files are the Next.js template's (src/lib/…); a TypeScript
            # SPA + API project has its own copies in its template (app/core/stacks.py)
            from app.core import stacks as _stacks
            # ⚠️ Not for a repo-guided project: a NULL stack reads as Next.js for type web
            # (`stacks.is_nextjs`), so an existing repository registered as web would get the
            # factory's Next.js files dropped into it.
            repo_guided = ticket_branch.repo_guided(project)
            injected_boilerplate = boilerplate_injection_service.inject_boilerplate(
                working_dir, project_type
            ) if _stacks.is_nextjs(project) and not repo_guided else []
            if injected_boilerplate:
                await execution_logger.log_ticket_info(
                    ticket.id,
                    f"Injected {len(injected_boilerplate)} pre-built boilerplate file(s)",
                    {"files": injected_boilerplate, "project_id": project.id}
                )

            # Prewarm node_modules so the MANDATORY self-verification step in
            # base_ticket_execution.md (`npx tsc --noEmit`) can actually run instead of
            # silently degrading to source-reading. See dependency_prewarm_service for the
            # #3906/#3909 incident this closes. Best-effort — never blocks the ticket.
            # WHERE it installs follows where the model's tools run (host / CLI sandbox
            # container / the SDK phase's own container prep) — `npm install` runs the
            # repo's model-written postinstall, so an isolated mode must not install on
            # the host. See dependency_prewarm_service.install_location.
            await prepare_for_ticket(ticket.id, working_dir, project_type, stack=getattr(project, "stack", None))

            # Check AI providers early (needed for context analysis)
            providers = self._get_ai_providers()
            provider_services = {
                "claude": claude_service,
            }

            if not providers:
                error_message = "❌ Configuration error: No AI provider (Claude) is configured. Please enable a Primary or Fallback AI provider on the Settings page."
                await execution_logger.log_ticket_error(
                    ticket.id,
                    error_message,
                    {}
                )
                ticket.status = TicketStatus.FAILED
                ticket.failure_reason = error_message
                await self._fence_outside_effect("failure mail")
                asyncio.create_task(email_notification_service.send_failure_notification(ticket))
                await db.commit()
                return

            # Fetch recent tickets for context analysis
            recent_tickets_data = await self._analyze_recent_tickets(db, ticket)

            if recent_tickets_data:
                await execution_logger.log_ticket_info(
                    ticket.id,
                    f"Fetched {len(recent_tickets_data)} recent tickets for context analysis",
                    {"ticket_ids": [t["ticket_id"] for t in recent_tickets_data]}
                )

            # Summarize recent tickets context + AI-based bug loop detection
            recent_tickets_context = ""
            if recent_tickets_data:
                primary_service = provider_services.get(providers[0])
                if primary_service:
                    await execution_logger.log_ticket_info(
                        ticket.id,
                        f"Summarizing recent tickets context ({len(recent_tickets_data)} tickets)...",
                        {}
                    )
                    analysis: RecentTicketsAnalysis = await primary_service.summarize_recent_tickets_context(
                        recent_tickets=recent_tickets_data,
                        ticket_title=ticket.title,
                        ticket_description=ticket.description or "",
                        ticket_category=ticket.category.value
                    )

                    if analysis.is_bug_loop:
                        error_message = (
                            f"🔄 Bug loop dismissed by AI: The last 5+ tickets are repeated attempts "
                            f"at the same bug. AI reasoning: {analysis.loop_reasoning}. "
                            f"Automatic execution has been stopped. Manual review is required."
                        )
                        await execution_logger.log_ticket_error(
                            ticket.id,
                            error_message,
                            {"reason": "ai_confirmed_bug_loop", "loop_reasoning": analysis.loop_reasoning}
                        )
                        # Marked so the hourly sweep leaves it alone: the verdict is about
                        # ticket history, which a replay cannot change, so re-registering
                        # only re-runs the dismissal (and re-mails it) every hour.
                        await self._set_ticket_failed_if_not_canceled(
                            db, ticket, error_message, failure_kind=BUG_LOOP_DISMISSED_KIND
                        )
                        await db.commit()
                        return

                    recent_tickets_context = analysis.context_summary
                    if recent_tickets_context:
                        await execution_logger.log_ticket_info(
                            ticket.id,
                            f"Recent tickets context summarized ({len(recent_tickets_context)} chars)",
                            {}
                        )

            # Collect and summarize applicable guides
            summarized_guides = ""
            guide_names = []
            primary_service = provider_services.get(providers[0])
            if repo_guided:
                # the repository's own instruction files are the rules — no factory guides, and
                # no summarizing call for them either
                await execution_logger.log_ticket_info(
                    ticket.id, "Repo-guided project: skipping factory guides (AGENTS.md/CLAUDE.md rule)", {})
            elif primary_service:
                await execution_logger.log_ticket_info(
                    ticket.id,
                    "Collecting applicable guides...",
                    {}
                )

                # Resolve API keys from ticket's api_catalogs for template injection
                template_vars = await self._resolve_api_keys_for_template(db, ticket, project.id if project else None)

                # Log API catalog usage
                await self._log_api_catalog_usage(db, ticket, project)

                # Select execution strategy based on ticket analysis
                from app.services.claude_service import load_strategy_stats
                selected_strategy = primary_service.select_strategy(
                    ticket.category.value, ticket.title, ticket.description or "",
                    stats=await load_strategy_stats(),
                )
                await execution_logger.log_ticket_info(
                    ticket.id,
                    f"Strategy selected: {selected_strategy}",
                    {"strategy": selected_strategy}
                )

                # Collect all applicable guide templates (including strategy-specific)
                # ⚠️ `is_evolution` 을 넘기지 않으면 **팩토리 자기수정 안전 규칙이
                #    자기수정 티켓에 안 들어간다**. 2026-04-02 Autopilot 도입 때 만든
                #    `evolution_guide`(불변 파일 목록 · ODD 금지 목록)가 이 인자에만
                #    걸려 있는데, 여기서 안 넘겨 **4개월간 한 번도 실리지 않았다**.
                #    `[RCA:factory_issue]` · `[Immune]` 티켓이 팩토리 코드를 자동 수정하는
                #    동안 "인증·결제 로직 수정 금지" 같은 규칙이 프롬프트에 없었다.
                #
                # ⚠️ 이 한 줄은 **가이드 구성을 바꾼다** — `_is_guide_applicable` 의
                #    `if is_evolution and not always: return False` 때문에 프로젝트 타입
                #    가이드(p76 은 api → `api_dev_guide`)가 대신 빠진다. 그게 2026-04-02
                #    설계의 의도이므로 따르되, 무엇이 빠졌는지 로그로 드러낸다(아래).
                is_evolution = self._is_evolution_project(ticket.project_id)
                full_guides, guide_names = primary_service.collect_applicable_guides(
                    project_type=project_type,
                    ticket_category=ticket.category.value,
                    template_vars=template_vars,
                    strategy=selected_strategy,
                    is_evolution=is_evolution,
                    stack=getattr(project, "stack", None) if project else None,
                    # 티켓 본문을 넘겨야 guide_config.json 의 keywords 조건이 평가된다.
                    # 안 넘기면 fail-open 으로 전량이 실린다(= 도입 전 동작).
                    ticket_text=f"{ticket.title}" + chr(10) + f"{ticket.description or ''}",
                )

                if full_guides:
                    guide_list_str = ", ".join(guide_names) if guide_names else "None"
                    await execution_logger.log_ticket_info(
                        ticket.id,
                        f"Guides collected: {len(full_guides)} chars, summarizing...",
                        {"selected_guides": guide_list_str}
                    )

                    # Summarize guides for this specific ticket
                    summarized_guides = await primary_service.analyze_and_summarize_guides(
                        full_guides=full_guides,
                        guide_names=guide_names,
                        ticket_title=ticket.title,
                        ticket_description=ticket.description or "",
                        ticket_type=ticket.type.value,
                        ticket_category=ticket.category.value
                    )

                    if not summarized_guides:
                        await execution_logger.log_ticket_warning(
                            ticket.id,
                            "Guide summarization returned empty, using original guides as fallback",
                            {"original_length": len(full_guides)}
                        )
                        summarized_guides = full_guides
                    else:
                        await execution_logger.log_ticket_info(
                            ticket.id,
                            f"Guides summarized: {len(full_guides)} -> {len(summarized_guides)} chars",
                            {}
                        )
                else:
                    await execution_logger.log_ticket_info(
                        ticket.id,
                        "No applicable guides for this ticket",
                        {}
                    )

            # Analyze documents directory for API specs, ERD, spec docs
            summarized_documents = ""
            documents_dir = workspace.repo_dir / "documents" if workspace.repo_dir else workspace.base_dir / "documents"
            if documents_dir.exists() and documents_dir.is_dir():
                await execution_logger.log_ticket_info(
                    ticket.id,
                    "Documents directory found, analyzing development documents...",
                    {"documents_path": str(documents_dir)}
                )

                # Collect all document files (markdown, text, etc.)
                doc_files = []
                for ext in ['.md', '.txt', '.rst']:
                    doc_files.extend(documents_dir.rglob(f'*{ext}'))

                if doc_files:
                    await execution_logger.log_ticket_info(
                        ticket.id,
                        f"Found {len(doc_files)} document file(s)",
                        {"files": [f.name for f in doc_files]}
                    )

                    # Read all document files
                    documents_content_parts = []
                    for doc_file in doc_files:
                        try:
                            relative_path = doc_file.relative_to(documents_dir)
                            with open(doc_file, 'r', encoding='utf-8') as f:
                                content = f.read()
                            documents_content_parts.append(f"## File: {relative_path}\n\n{content}\n")
                        except Exception as e:
                            logger.warning(f"Failed to read document {doc_file}: {e}")

                    if documents_content_parts:
                        documents_content = "\n---\n\n".join(documents_content_parts)

                        # Summarize documents using AI
                        primary_service = provider_services.get(providers[0])
                        if primary_service:
                            await execution_logger.log_ticket_info(
                                ticket.id,
                                f"Summarizing documents... ({len(documents_content)} chars)",
                                {}
                            )

                            summarized_documents = await primary_service.analyze_and_summarize_documents(
                                documents_content=documents_content,
                                ticket_title=ticket.title,
                                ticket_description=ticket.description or "",
                                ticket_type=ticket.type.value,
                                ticket_category=ticket.category.value,
                                project_id=ticket.project_id,
                                doc_file_paths=[str(f) for f in doc_files]
                            )

                            if summarized_documents:
                                await execution_logger.log_ticket_info(
                                    ticket.id,
                                    f"Document summarization complete: {len(documents_content)} -> {len(summarized_documents)} chars",
                                    {}
                                )
                            else:
                                await execution_logger.log_ticket_info(
                                    ticket.id,
                                    "No document content relevant to this ticket",
                                    {}
                                )
                else:
                    await execution_logger.log_ticket_info(
                        ticket.id,
                        "No document files found in documents directory",
                        {}
                    )
            else:
                await execution_logger.log_ticket_info(
                    ticket.id,
                    "No documents directory found (skipping document analysis)",
                    {}
                )

            processing_success = False
            last_error = None

            for provider in providers:
                # Check if ticket was canceled or deleted before trying next provider
                async with async_session_maker() as check_db:
                    result = await check_db.execute(select(Ticket).where(Ticket.id == ticket.id))
                    current_ticket = result.scalar_one_or_none()
                    # Treat deleted ticket (None) the same as CANCELED — user may have canceled then deleted
                    if not current_ticket or current_ticket.status == TicketStatus.CANCELED:
                        logger.info(f"Ticket {ticket.id} was canceled or deleted, skipping {provider} execution")
                        await execution_logger.log_ticket_warning(
                            ticket.id,
                            f"Ticket was stopped or deleted, skipping {provider.title()} execution.",
                            {"provider": provider}
                        )
                        break  # Exit the provider loop

                service = provider_services.get(provider)
                if not service:
                    continue

                await execution_logger.log_ticket_info(
                    ticket.id,
                    f"Running {provider.title()} CLI",
                    {"working_dir": working_dir, "provider": provider}
                )

                # Load project structure from git repository
                project_structure = isolated_git_service.get_project_structure(working_dir)

                # Load connected project structure (if exists)
                connected_structure = None
                connected_working_dir = None
                if workspace.connected_working_dir:
                    connected_working_dir = str(workspace.connected_working_dir)
                    connected_structure = isolated_git_service.get_project_structure(connected_working_dir)

                    if connected_structure:
                        await execution_logger.log_ticket_info(
                            ticket.id,
                            "Connected project structure cache loaded",
                            {"structure_size": len(connected_structure)}
                        )
                    else:
                        await execution_logger.log_ticket_info(
                            ticket.id,
                            "No connected project structure cache (AI can explore if needed)",
                            {}
                        )

                try:
                    # Extract app bundle ID for mobile projects
                    app_bundle_id = "com.example.app"
                    # Only for mobile projects (Flutter/React Native)
                    if project.project_type == ProjectType.mobile:
                        base_path = workspace.repo_dir if workspace.repo_dir else workspace.base_dir
                        app_bundle_id = extract_bundle_id(str(base_path))

                    # Load ticket attachments
                    attachments_result = await db.execute(
                        select(TicketAttachment)
                        .where(TicketAttachment.ticket_id == ticket.id)
                        .order_by(TicketAttachment.created_time.asc())
                    )
                    ticket_attachments = attachments_result.scalars().all()

                    # Convert attachments to dict format for AI service
                    attachments_info = []
                    for att in ticket_attachments:
                        attachments_info.append({
                            "filename": att.original_filename,
                            "path": attachment_storage.get_absolute_path(att.storage_path),
                            "width": att.width,
                            "height": att.height,
                            "content_type": att.content_type
                        })

                    if attachments_info:
                        # Mirror question-attachment pattern: copy files into the
                        # isolated workspace's `.ticket_inbox/` so the AI can
                        # access them within its working-directory restriction.
                        # The original (factory-side) paths point outside the
                        # workspace and aren't deployable — leaving them as-is
                        # caused #378's "schema-only, zero rows" regression.
                        attachments_info = copy_ticket_attachments_to_workspace(
                            attachments_info, working_dir
                        )
                        await execution_logger.log_ticket_info(
                            ticket.id,
                            f"Loaded {len(attachments_info)} attachment(s)",
                            {"attachments": [a["filename"] for a in attachments_info]}
                        )

                    # Determine model for ticket execution:
                    # 1. ticket.recommended_model (set by auto-register AI or override)
                    # 2. settings.claude_model (admin UI setting)
                    # 3. "sonnet" (default)
                    ticket_model = ticket.recommended_model or None

                    # Engine (codex_phase.choose): a person's [codex]/[claude], else the project's
                    # routing on the registration-time classification. Codex unusable: an
                    # automatic choice falls back to Claude; a person's explicit choice fails the
                    # attempt (the hourly sweep retries it) instead of silently running elsewhere.
                    engine, explicit = codex_phase.choose(ticket, project)
                    if engine == "codex":
                        codex_ok, codex_why = await codex_phase.available()
                        if not codex_ok and not explicit:
                            await execution_logger.log_ticket_warning(
                                ticket.id, f"Codex unavailable ({codex_why}) — running on Claude", {})
                            engine = "claude"
                        elif not codex_ok:
                            error_message = f"⏸ Codex 로 지정된 티켓인데 지금 Codex 를 쓸 수 없습니다: {codex_why}"
                            await execution_logger.log_ticket_error(ticket.id, error_message, {})
                            await self._set_ticket_failed_if_not_canceled(
                                db, ticket, error_message, failure_kind="codex_unavailable")
                            await db.commit()
                            return
                    if explicit and not ticket.engine:
                        ticket.engine = engine
                    await execution_logger.log_ticket_info(
                        ticket.id, f"Engine: {engine}" + (" (explicit)" if explicit else ""), {})
                    logger.debug(f"Ticket {ticket.id} execution model: {ticket_model or 'default (from settings or sonnet)'}")

                    # Wrapped in a closure so the ① forced-retry (below) can re-run the
                    # exact same execution with only the description changed.
                    async def _run_ai(_desc):
                        return await service.execute_ticket(
                            ticket_title=ticket.title,
                            ticket_description=_desc,
                            ticket_type=ticket.type.value,
                            working_directory=working_dir,
                            ticket_id=ticket.id,
                            project_id=workspace.project_id,
                            fe_directory=working_dir if project.project_type in [ProjectType.web, ProjectType.mobile] else None,
                            be_directory=working_dir if project.project_type == ProjectType.api else None,
                            recent_tickets_context=recent_tickets_context,
                            project_structure_fe=project_structure if project.project_type in [ProjectType.web, ProjectType.mobile] else None,
                            project_structure_be=project_structure if project.project_type == ProjectType.api else None,
                            ticket_category=ticket.category.value,
                            app_bundle_id=app_bundle_id,
                            guides=summarized_guides,
                            attachments=attachments_info if attachments_info else None,
                            documents_summary=summarized_documents,
                            connected_project_id=workspace.connected_project_id,
                            connected_working_directory=connected_working_dir,
                            connected_project_structure=connected_structure,
                            # a mobile app's backend may be a TypeScript SPA + API (type web):
                            # to the app it is its API (the server lives in api/)
                            connected_project_type=(
                                "api" if connected_project and project.project_type == ProjectType.mobile
                                and getattr(connected_project, "stack", None) == "ts_spa_api"
                                else connected_project.project_type.value if connected_project else None),
                            connected_project_name=connected_project.name if connected_project else None,
                            model=ticket_model,
                            repo_guided=repo_guided,
                            engine=engine,
                        )

                    if resume_plan is not None and resume_plan.mode == ticket_resume.AFTER_MODEL:
                        # the model had finished; its final tree is restored — don't pay for it again
                        execution_result = resume_plan.summary or "(resumed after the model; no summary was journaled)"
                        await execution_logger.log_ticket_info(
                            ticket.id, "Resumed after the model: restored its final work tree, skipping the model run",
                            {"from_generation": resume_plan.from_generation, "snapshot": resume_plan.snapshot_sha})
                    else:
                        await run_fence.record("model", "intent")
                        execution_result = await _run_ai(ticket.description or "")
                except asyncio.TimeoutError:
                    # AI execution timeout - reset to REGISTERED for automatic retry
                    error_message = f"⏱️ AI execution timeout: Did not complete within {settings.ai_timeout} seconds."
                    if ticket.retry_count < settings.max_retry_count:
                        error_message += f" Will retry automatically. (attempt {ticket.retry_count + 1}/{settings.max_retry_count})"
                    await execution_logger.log_ticket_warning(
                        ticket.id,
                        error_message,
                        {"timeout_seconds": settings.ai_timeout, "provider": provider, "retry_count": ticket.retry_count}
                    )
                    ticket.failure_reason = error_message
                    await self._set_ticket_registered_for_conflict(db, ticket, reason="timeout")
                    await db.commit()
                    return  # Exit processing, ticket will be retried automatically (or marked FAILED if max retries exceeded)
                except ClaudeRateLimitError as e:
                    # Rate limit - fail immediately, retrying is pointless
                    error_message = f"🚫 Claude CLI rate limit: {e}. Retrying will not help — skipping retries."
                    await execution_logger.log_ticket_error(
                        ticket.id,
                        error_message,
                        {"provider": provider, "error_type": "rate_limit"}
                    )
                    ticket.failure_reason = error_message
                    await self._set_ticket_failed_if_not_canceled(
                        db, ticket, error_message, failure_kind=RATE_LIMIT_KIND
                    )
                    await db.commit()
                    return
                except ClaudeAuthError as e:
                    # Auth failure - fail immediately, requires manual intervention
                    error_message = f"🔐 Claude CLI authentication error: {e}. Manual re-authentication required."
                    await execution_logger.log_ticket_error(
                        ticket.id,
                        error_message,
                        {"provider": provider, "error_type": "auth_error"}
                    )
                    ticket.failure_reason = error_message
                    await self._set_ticket_failed_if_not_canceled(
                        db, ticket, error_message, failure_kind=AUTH_ERROR_KIND
                    )
                    await db.commit()
                    return
                except ClaudePromptTooLongError:
                    # The prompt overflowed the context window, so the AI never ran. Say
                    # exactly that: the old path booked this as `no_code_change`, which
                    # reads as "the AI looked and decided not to fix it" and sent a human
                    # hunting for code evidence that does not exist (Ticket #2834).
                    error_message = (
                        "📏 프롬프트가 컨텍스트 한도를 초과해 AI가 실행되지 못했습니다 "
                        "(Claude CLI: Prompt is too long). 같은 티켓을 다시 돌려도 같은 프롬프트가 "
                        "만들어지므로 자동 재시도하지 않습니다. project_structure.md 축소, 주입 섹션 "
                        "축소(스키마/유사사례/문서요약), 또는 티켓 설명 분할 후 재등록하세요."
                    )
                    await execution_logger.log_ticket_error(
                        ticket.id,
                        error_message,
                        {"provider": provider, "error_type": "prompt_too_long"}
                    )
                    ticket.failure_reason = error_message
                    await self._set_ticket_failed_if_not_canceled(
                        db, ticket, error_message, failure_kind=PROMPT_TOO_LONG_KIND
                    )
                    await db.commit()
                    return
                except Exception as e:
                    last_error = str(e)
                    await execution_logger.log_ticket_error(
                        ticket.id,
                        f"Error during {provider.title()} execution: {e}"
                    )
                    continue

                # If stdout response exists, proceed with guide validation and commit
                if execution_result:
                    # The model's run is over. If we die from here on, a commit of this ticket
                    # found on the remote is the finished work, not a mid-run self-push
                    # (push_probe decides by this row, not by commit messages the model writes).
                    await self._mark_model_running(db, ticket.id, running=False, summary=execution_result)
                    await execution_logger.log_ticket_info(
                        ticket.id,
                        f"{provider.title()} execution completed",
                        {
                            "provider": provider,
                            "output_length": len(execution_result)
                        }
                    )

                    await execution_logger.log_ticket_info(
                        ticket.id,
                        "Committing and pushing changes to repository"
                    )

                    # Use first line of execution_result as commit summary
                    first_line = execution_result.split('\n')[0][:100]
                    commit_message = f"[Ticket #{ticket.id}] {ticket.title}\n\n{first_line}"

                    # Step 1: Commit locally (don't push yet)
                    commit_ok, commit_hash, commit_error = await isolated_git_service.commit_only(
                        working_dir=working_dir,
                        commit_message=commit_message,
                        ticket_id=ticket.id,
                        expected_repo_url=project.repository_url,
                        expected_branch=target_branch
                    )
                    if commit_hash:
                        await run_fence.record("commit", "done", {"sha": commit_hash})

                    # ② AI self-commit detection (runs BEFORE the forced retry).
                    # The AI may have committed (and often pushed) the work itself,
                    # violating the no-commit rule. That leaves the working tree clean,
                    # so commit_only() returns no hash — which would misfire the
                    # no_code_change guard even though the work is done (false negative
                    # seen on Ticket #2612: commit cc1441b was live on dev while the
                    # ticket was FAILED). Detect the self-made [Ticket #{id}] commit up
                    # front so we neither burn a pointless forced retry nor fail a
                    # completed ticket — adopt it and let the normal push path publish it.
                    is_ai_self_commit = False
                    if commit_ok and not commit_hash:
                        _self_commit = isolated_git_service.detect_ticket_self_commit(
                            working_dir, ticket.id,
                            # a resumed work branch's HEAD is the previous run's marked commit
                            since_clone_only=ticket_branch.enabled(project),
                        )
                        if _self_commit:
                            commit_hash = _self_commit
                            is_ai_self_commit = True
                            await execution_logger.log_ticket_warning(
                                ticket.id,
                                "AI committed the work itself (bypassing the standard "
                                "commit step) — adopting its commit; the normal push path "
                                "will publish it. NOTE: pre-push review (if any) is skipped "
                                "because the commit already exists.",
                                {"reason": "ai_self_commit", "commit_hash": _self_commit},
                            )

                    # ① Forced, evidence-gated retry: a bug/spec ticket that produced NO
                    # file change is almost always the AI stopping at static analysis
                    # ("guards look fine") instead of doing the work. Before accepting
                    # "no change", re-run ONCE in the same workspace with a directive that
                    # demands either a file/line-cited proof that no change is needed or a
                    # real fix (never a fabricated change), then re-commit. If it now
                    # produces a diff, the normal push path takes over; if still nothing,
                    # P2/A parks it as FAILED(no_code_change).
                    if commit_ok and not commit_hash and self._no_change_requires_failure(ticket.category):
                        await execution_logger.log_ticket_warning(
                            ticket.id,
                            "No file changes produced — running one forced evidence-based retry",
                            {"reason": "no_code_change_forced_retry"},
                        )
                        try:
                            # the model runs again: until it returns, a push of this ticket is
                            # mid-run again (review: otherwise a WIP self-push here reads as done)
                            await self._mark_model_running(db, ticket.id, running=True)
                            retry_result = await _run_ai((ticket.description or "") + _NO_CHANGE_ESCALATION)
                            await self._mark_model_running(db, ticket.id, running=False,
                                                           summary=retry_result or execution_result)
                            if retry_result:
                                execution_result = retry_result
                                first_line = execution_result.split('\n')[0][:100]
                                commit_message = f"[Ticket #{ticket.id}] {ticket.title}\n\n{first_line}"
                            commit_ok, commit_hash, commit_error = await isolated_git_service.commit_only(
                                working_dir=working_dir,
                                commit_message=commit_message,
                                ticket_id=ticket.id,
                                expected_repo_url=project.repository_url,
                                expected_branch=target_branch,
                            )
                            if commit_hash:
                                await execution_logger.log_ticket_info(
                                    ticket.id,
                                    "Forced retry produced code changes",
                                    {"commit_hash": commit_hash},
                                )
                        except Exception as retry_err:
                            logger.error(f"Forced no-change retry failed for ticket {ticket.id}: {retry_err}")
                            # Fall through — commit_hash stays None → P2/A parks the ticket.

                    # Is this the factory's own repository (pre-push review + PR instead of push)
                    _is_evolution = self._is_evolution_project(ticket.project_id)
                    review_result = None

                    # Handle commit failures
                    if not commit_ok:
                        error_reason = commit_error
                        success = False
                        commit_url = None
                    elif commit_hash:
                        # Step 2: Pre-push review + retry loop (evolution projects only).
                        # Skipped for an adopted AI self-commit: it may already be pushed,
                        # so a review-driven git reset would rewrite/diverge published history.
                        if _is_evolution and not is_ai_self_commit:
                            try:
                                from app.services.review_before_push_service import review_before_push_service
                                review_result = await review_before_push_service.review_and_retry(
                                    ticket=ticket,
                                    working_dir=working_dir,
                                    commit_hash=commit_hash,
                                    project=project,
                                    provider_service=service,
                                )
                                if review_result.final_commit_hash:
                                    commit_hash = review_result.final_commit_hash
                            except Exception as review_err:
                                logger.error(f"Pre-push review error for ticket {ticket.id}: {review_err}")
                                # Continue to push even if review fails

                        # Step 3: Pull and push — or, for the factory itself, a PR. 🔴 A factory
                        # ticket never lands on the running branch: a human merges it (design
                        # 2026-10-05, `factory_pr.py`). commit_url then holds the PR URL.
                        success, push_hash, commit_url, error_reason = await self._publish_commit(
                            is_factory=_is_evolution,
                            working_dir=working_dir,
                            ticket=ticket,
                            project=project,
                            review=review_result,
                            self_commit=is_ai_self_commit,
                            summary=execution_result,
                        )
                        if push_hash:
                            commit_hash = push_hash
                    else:
                        # No file changes were produced (nothing to commit). For
                        # code-change categories (bug/spec) this means the ticket did
                        # NOT do its job — marking it COMPLETED here is the root cause of
                        # "fixed" bug tickets that changed nothing and kept re-failing
                        # (bug loops). Surface it as a failure for human review instead of
                        # a silent false success. Non-code categories keep the old no-op
                        # pass-through (db_operation never reaches this path anyway).
                        commit_url = None
                        if self._no_change_requires_failure(ticket.category):
                            success = False
                            error_reason = "no_code_change"
                        else:
                            success = True
                            error_reason = None

                    # Check for any push failure (conflict or other reasons)
                    if not success:
                        if error_reason == "safety_check_failed":
                            # Safety check failed - repository or branch mismatch
                            error_message = f"🚨 Safety check failed: The ticket's project repository/branch does not match the actual workspace. Changes have been reset and the ticket is marked as failed."
                            await execution_logger.log_ticket_error(
                                ticket.id,
                                error_message,
                                {"reason": "safety_check_failed", "ticket_type": ticket.type.value}
                            )
                            await self._set_ticket_failed_if_not_canceled(db, ticket, error_message)
                        elif error_reason == "merge_conflict":
                            # Merge conflict - reset to REGISTERED for retry
                            error_message = f"🔀 Merge Conflict: A conflict occurred due to another ticket modifying the same file. AI attempted auto-resolution but failed."
                            if ticket.retry_count < settings.max_retry_count:
                                error_message += f" Will retry automatically after the other ticket completes. (attempt {ticket.retry_count + 1}/{settings.max_retry_count})"
                            await execution_logger.log_ticket_error(
                                ticket.id,
                                error_message,
                                {"reason": "merge_conflict", "ticket_type": ticket.type.value, "retry_count": ticket.retry_count}
                            )
                            ticket.failure_reason = error_message
                            await self._set_ticket_registered_for_conflict(db, ticket, reason="conflict")
                        elif error_reason == "no_code_change":
                            # 두 갈래다. 소스가 정상인데 배포된 앱에서 현상이 재현되면 그건
                            # 태만이 아니라 **배포 산출물 진단**이므로 따로 분류한다 —
                            # 같은 "커밋 없음"이라도 사람이 할 일이 전혀 다르다(재등록이
                            # 아니라 재배포/컨테이너 확인).
                            is_deploy_artifact = _claims_deploy_artifact(execution_result)
                            if is_deploy_artifact:
                                notice = (
                                    "🚧 배포 산출물 문제 의심 — 소스는 정상이나 배포된 앱에서 현상이 재현됨 "
                                    "(코드 수정 대상 아님)"
                                )
                                error_message = (
                                    "🚧 배포 산출물 문제 의심: 소스 코드에서는 원인이 확인되지 않았고, "
                                    "관측된 현상은 배포된 산출물(빌드 캐시·번들·환경변수·구버전 컨테이너) "
                                    "쪽일 수 있습니다. 코드 재등록이 아니라 **재배포 후 재검증**을 검토하세요."
                                )
                                failure_kind = DEPLOY_ARTIFACT_KIND
                            else:
                                notice = "⚠️ 코드 변경 없음 (커밋 미발생) — 미수정으로 판단하여 실패 처리"
                                error_message = (
                                    "⚠️ 코드 변경 없음: AI가 파일을 전혀 변경하지 않아 미수정으로 판단합니다 "
                                    "(수정 티켓이 커밋 없이 완료되는 것을 방지). 코드 근거를 확인 후 재등록하거나, "
                                    "정말 변경이 불필요하면 취소하세요."
                                )
                                failure_kind = NO_CODE_CHANGE_KIND

                            # Preserve the AI's explanation on the ticket so the reason
                            # is visible for review.
                            ticket.solution = (
                                f"{notice}\n\n{execution_result}" if execution_result else notice
                            )
                            await execution_logger.log_ticket_error(
                                ticket.id,
                                error_message,
                                {"reason": failure_kind, "ticket_category": ticket.category.value}
                            )
                            # 자동 재등록은 두 경우 모두 하지 않는다(소스가 그대로라 결과가
                            # 같다). 메일은 갈린다 — no_code_change 는 흔해서 스팸이 되지만,
                            # 배포 산출물 진단은 드물고 **사람이 재배포를 해야 끝난다**.
                            # 알리지 않으면 "재배포하라"는 결론이 대시보드 색깔로만 남아,
                            # 이 PR 이 없애려는 침묵을 그대로 재생산한다.
                            await self._set_ticket_failed_if_not_canceled(
                                db, ticket, error_message,
                                failure_kind=failure_kind,
                                send_email=is_deploy_artifact,
                            )
                        elif error_reason == "factory_pr_failed":
                            error_message = (
                                "❌ 팩토리 PR 생성 실패: 티켓 브랜치 푸시 또는 PR 생성에 실패했습니다(로그의 "
                                "[FactoryPR] 참조). 실행 중인 브랜치에는 아무것도 반영되지 않았습니다."
                            )
                            await execution_logger.log_ticket_error(
                                ticket.id,
                                error_message,
                                {"reason": FACTORY_PR_FAILED_KIND, "commit_hash": commit_hash}
                            )
                            await self._set_ticket_failed_if_not_canceled(
                                db, ticket, error_message, failure_kind=FACTORY_PR_FAILED_KIND)
                        elif error_reason == ticket_branch.FAILED:
                            error_message = (
                                f"❌ PR 생성 실패: 작업 브랜치 {ticket.work_branch} 는 원격에 올라갔지만 PR 을 "
                                f"열지 못했습니다(로그의 [TicketBranch] 참조). 기본 브랜치에는 아무것도 "
                                f"반영되지 않았습니다. 재등록하면 이 브랜치에서 이어 갑니다."
                            )
                            await execution_logger.log_ticket_error(
                                ticket.id, error_message,
                                {"reason": ticket_branch.FAILED, "commit_hash": commit_hash,
                                 "work_branch": ticket.work_branch})
                            await self._set_ticket_failed_if_not_canceled(
                                db, ticket, error_message, failure_kind=ticket_branch.FAILED)
                        elif commit_hash:
                            # Push failure after commit (e.g., network error, permission issue) - mark as FAILED
                            error_message = f"❌ Push failed: Failed to upload changes to the remote repository. (network error or permission issue)"
                            await execution_logger.log_ticket_error(
                                ticket.id,
                                error_message,
                                {"reason": "push_failed", "ticket_type": ticket.type.value, "commit_hash": commit_hash}
                            )
                            await self._set_ticket_failed_if_not_canceled(db, ticket, error_message)
                        else:
                            # Other failure (stage/commit failed) - mark as FAILED
                            error_message = f"❌ Commit failed: Failed to commit changes."
                            await execution_logger.log_ticket_error(
                                ticket.id,
                                error_message,
                                {"reason": "commit_failed", "ticket_type": ticket.type.value}
                            )
                            await self._set_ticket_failed_if_not_canceled(db, ticket, error_message)
                        await db.commit()
                        return

                    # Update commit hash and URL (don't overwrite with None)
                    if commit_hash:
                        ticket.commit_hash = commit_hash
                        ticket.commit_url = commit_url

                    if commit_hash:
                        await execution_logger.log_ticket_info(
                            ticket.id,
                            f"Changes pushed to repository",
                            {"commit_hash": commit_hash, "commit_url": commit_url}
                        )

                        # Save AI's work summary to ticket.solution
                        ticket.solution = execution_result
                        await execution_logger.log_ticket_info(
                            ticket.id,
                            f"Saved work summary to ticket.solution ({len(execution_result)} chars)",
                            {}
                        )
                    else:
                        # No commit was made — still save Claude's explanation so the reason
                        # for not changing code is visible on the ticket (and to the Q&A feature).
                        # Without this, ticket.solution stays empty and downstream consumers
                        # have no context, which leads to hallucinated answers.
                        no_change_notice = "⚠️ 코드 변경 없음 (커밋 미발생)"
                        ticket.solution = f"{no_change_notice}\n\n{execution_result}" if execution_result else no_change_notice
                        await execution_logger.log_ticket_info(
                            ticket.id,
                            f"No changes to commit (no file modifications). Saved Claude's explanation to ticket.solution ({len(execution_result or '')} chars)"
                        )

                    # 🔴 push 가 끝났으면 **지금** DB 에 남긴다. 원격엔 이미 커밋이 있는데
                    # commit_hash 가 메모리에만 있는 채로 아래 문서 캐시 갱신(모델 호출, 수 분)을
                    # 지나다 죽으면, 재시작 복구·임대 회수가 commit_hash NULL 을 보고 "미완료"로
                    # 되돌려 처음부터 다시 실행한다 → 같은 내용의 커밋이 한 번 더 올라간다.
                    # 작업 요약(solution)도 같이 남겨야 복구가 완료로 확정한 티켓이 빈 채로 남지 않는다.
                    # 상태는 PROCESSING 그대로다 — COMPLETED 전이는 아래에서 한다.
                    if success and commit_hash:
                        await db.commit()

                    if success:

                        # Update project structure and documents if commit was made
                        # Skip for evolution project (dev-factory) — large codebase, slow, unnecessary
                        _is_evolution = self._is_evolution_project(ticket.project_id)
                        # a branch-flow project is an existing repository with its own docs — the
                        # factory's project_structure.md / documents/ caches are not its business
                        _skip_cache = (_is_evolution or ticket_branch.enabled(project)
                                       or ticket_branch.repo_guided(project))
                        if _skip_cache:
                            await execution_logger.log_ticket_info(
                                ticket.id, "Skipping structure/document cache update (evolution or branch-flow project)", {}
                            )
                        if commit_hash and not _skip_cache:
                            await execution_logger.log_ticket_info(
                                ticket.id,
                                "Updating project structure and document cache...",
                                {}
                            )
                            try:
                                service = provider_services.get(provider)
                                files_to_commit = []
                                structure_updated = False
                                documents_updated = False

                                # 1. Bootstrap project_structure.md — ONCE, only if absent.
                                #
                                # This used to regenerate the whole document from model
                                # output on EVERY commit, right here, 109 lines ahead of
                                # the COMPLETED transition below — i.e. while this ticket
                                # still holds its (repo, branch) lock in _busy_repo_keys.
                                # It cost O(document) and hit the 600s watchdog as the
                                # document grew (91–99% timeout above 20k tokens).
                                #
                                # It is gone because it was redundant, not merely slow:
                                # when the phase stopped producing commits on project 80
                                # (after 2026-07-28 08:12 UTC — timing out, not skipped;
                                # the preflight did not merge until a week later),
                                # project_structure.md kept being updated accurately by
                                # the TICKET AI as a side effect of normal work —
                                # 82,573 -> 111,441 bytes in three days, entirely from
                                # ticket commits. See bootstrap_project_structure.
                                current_structure = isolated_git_service.get_project_structure(working_dir)
                                if service and not (current_structure or "").strip():
                                    generated_structure = await service.bootstrap_project_structure(
                                        working_dir=working_dir,
                                        commit_hash=commit_hash,
                                        current_structure=current_structure,
                                        project_id=ticket.project_id,
                                        ticket_id=ticket.id,
                                    )

                                    if generated_structure:
                                        if isolated_git_service.save_project_structure(working_dir, generated_structure):
                                            await execution_logger.log_ticket_info(
                                                ticket.id,
                                                "Project structure document created (first time for this project)",
                                                {}
                                            )
                                            files_to_commit.append("project_structure.md")
                                            structure_updated = True
                                        else:
                                            await execution_logger.log_ticket_warning(
                                                ticket.id,
                                                "Failed to save project structure document",
                                                {}
                                            )

                                # 2. Update documents
                                current_documents = isolated_git_service.get_documents(working_dir)
                                if service:
                                    updated_documents = await service.update_documents_from_changes(
                                        working_dir=working_dir,
                                        commit_hash=commit_hash,
                                        current_documents=current_documents
                                    )

                                    if updated_documents:
                                        if isolated_git_service.save_documents(working_dir, updated_documents):
                                            await execution_logger.log_ticket_info(
                                                ticket.id,
                                                f"Project documents updated ({len(updated_documents)} file(s))",
                                                {"files": list(updated_documents.keys())}
                                            )
                                            # Add all updated document files to commit
                                            for doc_filename in updated_documents.keys():
                                                files_to_commit.append(f"documents/{doc_filename}")
                                            documents_updated = True
                                        else:
                                            await execution_logger.log_ticket_warning(
                                                ticket.id,
                                                "Failed to save project documents",
                                                {}
                                            )
                                    else:
                                        await execution_logger.log_ticket_info(
                                            ticket.id,
                                            "No changes to project documents",
                                            {}
                                        )

                                # 3. Commit and push if any updates were made
                                if files_to_commit:
                                    await execution_logger.log_ticket_info(
                                        ticket.id,
                                        f"Committing cache files... ({len(files_to_commit)} file(s))",
                                        {"files": files_to_commit}
                                    )

                                    from .git_service import git_service

                                    # Build commit message
                                    update_parts = []
                                    if structure_updated:
                                        update_parts.append("project structure")
                                    if documents_updated:
                                        update_parts.append("development documents")
                                    update_summary = " and ".join(update_parts)

                                    cache_commit_msg = f"Update {update_summary} (Ticket #{ticket.id})"
                                    await self._fence_outside_effect("cache push")
                                    cache_success, cache_commit_hash, cache_commit_url = git_service.commit_and_push(
                                        working_dir=working_dir,
                                        commit_message=cache_commit_msg,
                                        files_to_add=files_to_commit
                                    )

                                    if cache_success and cache_commit_hash:
                                        await execution_logger.log_ticket_info(
                                            ticket.id,
                                            f"Cache files committed: {cache_commit_hash[:8]}",
                                            {"commit_url": cache_commit_url, "files": files_to_commit}
                                        )
                                    else:
                                        await execution_logger.log_ticket_warning(
                                            ticket.id,
                                            "Failed to commit cache files (files saved locally)",
                                            {}
                                        )

                            except Exception as cache_error:
                                logger.error(f"Failed to update caches for ticket {ticket.id}: {cache_error}")
                                await execution_logger.log_ticket_warning(
                                    ticket.id,
                                    f"Cache update failed: {str(cache_error)}",
                                    {"error": str(cache_error)}
                                )

                        # the canary, the lesson and source-schema tickets below go out through
                        # other sessions — a superseded run must not send them (run_fence)
                        await self._fence_outside_effect("completion")
                        ticket.status = TicketStatus.COMPLETED
                        await run_fence.record("complete", "done")
                        # Record ticket outcome for canary monitoring
                        try:
                            from app.services.evolution_guardian import evolution_guardian
                            evolution_guardian.record_ticket_outcome(
                                ticket_id=ticket.id,
                                project_id=project.id if project else 0,
                                success=True,
                                timestamp=datetime.now().isoformat()
                            )
                        except Exception:
                            pass
                        # 과거 지식베이스 기록 (성공 해결책 학습용, db_operation 제외)
                        self._record_ticket_knowledge(ticket, success=True)

                        # Stage 2 (어드민 데이터 소유권): 어드민 티켓이 부모-소유 테이블을
                        # 요청(```needs-source-table``` 블록)했으면, 부모(소스) 프로젝트에
                        # '[Source Schema]' 티켓을 자동 생성한다. 비차단(어드민 아님/블록 없음이면 no-op).
                        try:
                            from app.services.source_table_request_service import create_source_table_tickets
                            _src_created = await create_source_table_tickets(ticket, project, execution_result)
                            if _src_created:
                                await execution_logger.log_ticket_info(
                                    ticket.id,
                                    f"부모 스키마 티켓 자동 생성: {_src_created}",
                                    {"source_tickets": _src_created},
                                )
                        except Exception as _src_e:
                            logger.warning(f"[Source Schema] 자동 생성 실패(무시) ticket={ticket.id}: {_src_e}")

                        # Reset auto test state for newly completed ticket
                        self._last_ticket_found_time = datetime.now()
                        self._auto_test_executed_since_last_ticket = False
                        processing_success = True
                        break
                    else:
                        error_message = "Failed to push changes to repository"
                        await execution_logger.log_ticket_error(
                            ticket.id,
                            error_message
                        )
                        last_error = error_message
                        await self._set_ticket_failed_if_not_canceled(db, ticket, error_message)
                else:
                    # execution_result is None (AI execution failed) - treat as timeout (retry)
                    error_message = f"⚠️ AI empty response: {provider.title()} did not respond or returned an empty result."
                    if ticket.retry_count < settings.max_retry_count:
                        error_message += f" Will retry automatically. (attempt {ticket.retry_count + 1}/{settings.max_retry_count})"
                    await execution_logger.log_ticket_warning(
                        ticket.id,
                        error_message,
                        {"provider": provider, "retry_count": ticket.retry_count}
                    )
                    ticket.failure_reason = error_message
                    await self._set_ticket_registered_for_conflict(db, ticket, reason="empty_response")
                    await db.commit()
                    return  # Exit processing, ticket will be retried automatically (or marked FAILED if max retries exceeded)

            if not processing_success:
                if last_error:
                    failure_reason = last_error
                    await execution_logger.log_ticket_error(
                        ticket.id,
                        f"All AI providers failed: {last_error}"
                    )
                else:
                    failure_reason = "❌ Unknown error: Processing failed. AI provider did not respond."
                    await execution_logger.log_ticket_error(
                        ticket.id,
                        failure_reason
                    )
                await self._set_ticket_failed_if_not_canceled(db, ticket, failure_reason)

            await db.commit()
            logger.info(f"Ticket {ticket.id} processed (success={processing_success})")

            # Keep the project's spec (사양서) current: if it already has one, patch
            # the new ticket in incrementally (in place, ~20s). Fire-and-forget and
            # fully guarded — never affects ticket processing. First spec / large
            # changes stay on the manual button.
            if processing_success and project:
                try:
                    from app.services.project_spec_service import autoupdate_spec_for_project
                    asyncio.create_task(autoupdate_spec_for_project(project.id))
                except Exception as _spec_err:  # noqa: BLE001
                    logger.warning(f"Spec auto-update dispatch failed for ticket {ticket.id}: {_spec_err}")

            # 이관 티켓이 끝나면 저장소는 Next.js가 됐는데 등록 인테이크가 남긴
            # detected_stack/intake_status는 옛 스택 그대로다 → 대시보드가 사실과 다른
            # 배지를 띄운다. `needs_migration`으로 남아 있는 프로젝트에만 스택을 다시
            # 감지한다(그 외 프로젝트는 조건에서 걸러져 비용 0).
            # ⚠️ 여기서 전체 인테이크를 돌리면 방금 파이프라인이 배포한 커밋을 한 번 더
            # 배포하게 되므로, clone + 감지까지만 하는 전용 함수를 쓴다.
            if processing_success and project:
                try:
                    from app.services.project_intake_service import (
                        should_refresh_stack, spawn_stack_refresh,
                    )
                    if should_refresh_stack(project.intake_status, project.repository_branch):
                        spawn_stack_refresh(
                            project.id, project.repository_url, project.repository_branch,
                        )
                except Exception as _stack_err:  # noqa: BLE001
                    logger.warning(f"Stack refresh dispatch failed for ticket {ticket.id}: {_stack_err}")

        except ClaudeRateLimitError as e:
            error_message = f"🚫 Claude CLI rate limit: {e}. Retrying will not help — skipping retries."
            logger.warning(f"Ticket {ticket.id} hit rate limit during pre-processing: {e}")
            await execution_logger.log_ticket_error(
                ticket.id,
                error_message,
                {"error_type": "rate_limit"}
            )
            ticket.failure_reason = error_message
            await self._set_ticket_failed_if_not_canceled(
                db, ticket, error_message, failure_kind=RATE_LIMIT_KIND
            )
            await db.commit()
        except ClaudeAuthError as e:
            error_message = f"🔐 Claude CLI authentication error: {e}. Manual re-authentication required."
            logger.warning(f"Ticket {ticket.id} hit auth error during pre-processing: {e}")
            await execution_logger.log_ticket_error(
                ticket.id,
                error_message,
                {"error_type": "auth_error"}
            )
            ticket.failure_reason = error_message
            await self._set_ticket_failed_if_not_canceled(
                db, ticket, error_message, failure_kind=AUTH_ERROR_KIND
            )
            await db.commit()
        except Exception as e:
            logger.error(f"Error processing ticket {ticket.id}: {e}")
            error_message = f"⚠️ System error: An unexpected error occurred while processing the ticket. Error: {str(e)}"
            await execution_logger.log_ticket_error(
                ticket.id,
                error_message,
                {"error": str(e)}
            )
            await self._set_ticket_failed_if_not_canceled(db, ticket, error_message)
            await db.commit()

        finally:
            # 프롬프트의 어느 절이 실제로 **열렸는지** 관측한다. 자르지 않고 재기만 하므로
            # 프롬프트에는 아무 영향이 없다. 자세한 근거는 prompt_usage_probe 참조.
            #
            # 원천은 `ai_outputs/pty_sessions/.../prompt.txt`(실제로 보낸 바이트)라 **워크
            # 스페이스 밖**이다 — 그래서 정리 순서에 제약이 없다. 그럼에도 `finally` 에 두는
            # 이유는 **실패한 티켓의 사용 패턴도 데이터**이기 때문이다(성공만 재면 "죽은
            # 티켓은 무엇을 못 찾았나" 를 영영 못 본다).
            #
            # ⚠️ `except Exception` 이 넓은 것은 의도다. 이 블록은 티켓의 `finally` 안이라
            #   여기서 무엇이든 새면 **워크스페이스 정리가 통째로 건너뛰어진다**(디스크가
            #   찬다). `working_dir`·`guide_names` 는 함수 상단에서 초기화해 두었으므로
            #   NameError 로 이 창이 넓어지지는 않는다.
            try:
                if working_dir:
                    _usage_line = prompt_usage_probe.build_usage_line(
                        ticket.id, ticket.project_id, working_dir, guide_names,
                    )
                    if _usage_line:
                        logger.info("%s", _usage_line)
            except Exception as _probe_err:  # noqa: BLE001 — 관측이 티켓을 막지 않는다
                logger.debug("[PROMPT-USAGE] probe failed: %s", _probe_err)

            # Always cleanup the isolated workspace
            if workspace:
                await execution_logger.log_ticket_info(
                    ticket.id,
                    "Cleaning up isolated workspace..."
                )
                isolated_git_service.cleanup_workspace(workspace)
                await execution_logger.log_ticket_info(
                    ticket.id,
                    "Isolated workspace cleanup completed"
                )

    async def _analyze_recent_tickets(self, db: AsyncSession, ticket: Ticket) -> List[Dict[str, Any]]:
        """
        Fetch the 5 most recent tickets from the same project for AI context analysis.

        Returns:
            List of recent ticket data dicts for AI summarization.
        """
        if not ticket.project_id:
            return []

        # Fetch the 5 most recent tickets of ALL types in the same project, EXCLUDING the
        # ones where the AI never ran (prompt overflow / a previous loop dismissal). Those
        # carry an infra error string as their "solution", and the loop detector reads them
        # as further failed fix attempts — which is how one prompt-overflow failure
        # (#2834) got a genuine first attempt (#2835) dismissed before it started.
        # Filtering in SQL (not after the fetch) keeps the window at 5 REAL tickets.
        result = await db.execute(
            select(Ticket).where(
                Ticket.id < ticket.id,
                Ticket.project_id == ticket.project_id,
                or_(Ticket.failure_kind.is_(None),
                    Ticket.failure_kind.notin_(_NON_ATTEMPT_FAILURE_KINDS)),
            ).order_by(Ticket.created_time.desc()).limit(5)
        )
        past_tickets = result.scalars().all()

        if not past_tickets:
            return []

        # Build raw ticket data list for AI summarization
        recent_tickets = []
        for t in past_tickets:
            recent_tickets.append({
                "ticket_id": t.id,
                "title": t.title or "",
                "category": t.category.value if hasattr(t.category, 'value') else str(t.category),
                "status": t.status.value if hasattr(t.status, 'value') else str(t.status),
                "description": (t.description or "")[:500],
                "solution": (t.solution or "")[:500],
            })

        logger.info(f"Fetched {len(recent_tickets)} recent tickets for project {ticket.project_id}")
        return recent_tickets

    async def _check_and_trigger_auto_test_execution(self):
        """
        Check if we should trigger automatic test execution based on idle time.
        Auto test execution is triggered if:
        1. No tickets have been found for AUTO_TEST_IDLE_THRESHOLD seconds
        2. Auto test has not been executed since the last ticket
        3. Auto test is not currently running
        4. At least one ticket has been completed since server start
        5. No tickets are currently being processed
        """
        # Skip if no ticket has been completed yet since server start
        if self._last_ticket_found_time is None:
            logger.debug("No tickets completed yet since server start, skipping auto test execution")
            return

        # Skip if there are tickets currently being processed
        if self._processing_ticket_ids:
            logger.debug(f"Tickets currently processing: {self._processing_ticket_ids}, skipping auto test execution")
            return

        # Check if test executor is locked (file-based)
        if file_storage_service.is_locked("test_executor"):
            logger.debug("Test Executor is locked, skipping auto test execution")
            return

        # Check if auto test is already running
        if self._auto_test_running:
            logger.debug("Auto test execution is already running")
            return

        # Check if auto test was already executed since last ticket
        if self._auto_test_executed_since_last_ticket:
            logger.debug("Auto test already executed since last ticket")
            return

        # Check if idle time exceeds threshold
        idle_time = (datetime.now() - self._last_ticket_found_time).total_seconds()
        if idle_time < AUTO_TEST_IDLE_THRESHOLD:
            logger.debug(f"Idle time {idle_time:.1f}s < threshold {AUTO_TEST_IDLE_THRESHOLD}s")
            return

        # All conditions met - trigger auto test execution
        logger.info(f"No tickets found for {idle_time:.1f} seconds, triggering automatic test execution")
        await execution_logger.log_system_info(
            f"Automatic test execution started (no tickets for {idle_time:.0f} seconds)"
        )

        # Mark that auto test is running and has been executed
        self._auto_test_running = True
        self._auto_test_executed_since_last_ticket = True

        # Spawn background task for test execution
        asyncio.create_task(self._run_auto_test_execution())

    async def _run_auto_test_execution(self):
        """Run automatic test execution for all configured app types"""
        try:
            from .test_executor_service import test_executor_service

            # Determine which app types to test based on active projects
            async with async_session_maker() as db:
                fe_projects_result = await db.execute(
                    select(Project).where(Project.project_type == "fe", Project.is_active == True)
                )
                be_projects_result = await db.execute(
                    select(Project).where(Project.project_type == "be", Project.is_active == True)
                )
                has_fe_projects = len(fe_projects_result.scalars().all()) > 0
                has_be_projects = len(be_projects_result.scalars().all()) > 0

            app_types_to_test = []
            if has_fe_projects:
                app_types_to_test.append("fe")
            if has_be_projects:
                app_types_to_test.append("be")

            if not app_types_to_test:
                logger.warning("No repositories configured, skipping auto test execution")
                await execution_logger.log_system_warning(
                    "Automatic test execution skipped: No repositories configured"
                )
                return

            # Execute tests for each app type
            execution_ids = []
            for app_type in app_types_to_test:
                logger.info(f"Starting automatic test execution for {app_type.upper()}")
                success, execution_id = await test_executor_service.execute_tests_async(app_type)
                if success:
                    execution_ids.append((app_type, execution_id))
                    # Start log is already recorded in test_executor_service
                else:
                    logger.error(f"Failed to start test execution for {app_type.upper()}: {execution_id}")
                    await execution_logger.log_system_error(
                        f"{app_type.upper()} automatic test execution failed: {execution_id}"
                    )

            # Log completion
            logger.info(f"Automatic test execution initiated for {len(execution_ids)} app types")

        except Exception as e:
            logger.error(f"Error in automatic test execution: {str(e)}", exc_info=True)
            await execution_logger.log_system_error(
                f"Automatic test execution error: {str(e)}"
            )
        finally:
            # Reset running flag
            self._auto_test_running = False

    def reset_auto_test_state(self):
        """
        Reset auto test executed flag when a new ticket is registered.
        This should be called from the ticket creation endpoint.
        Note: Does not update _last_ticket_found_time to prevent auto test
        from running before first ticket completion after server start.
        """
        self._auto_test_executed_since_last_ticket = False
        logger.info("Auto test executed flag reset (new ticket registered)")



ticket_executor = TicketExecutor()
