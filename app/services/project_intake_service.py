"""프로젝트 등록 인테이크 — 등록된 저장소를 검사해 배포 경로로 라우팅한다.

기존 `projects._project_build_check`를 대체한다. 그 함수의 문제는 두 가지였다:

1. **조용한 실패**: clone 실패 / package.json 없음 / npm ci 타임아웃(120s) 모두
   로그 한 줄 남기고 return. 프로젝트에 상태가 남지 않아 UI에서는 "아무 일도
   일어나지 않은 것"과 구분되지 않았고, 재시도 수단도 없었다.
2. **분기가 하드코딩**: "빌드되면 배포, 아니면 버그티켓" 둘뿐이라, Next.js가 아닌
   저장소(FastAPI/Spring/Laravel/Rails …)를 어떻게 다룰지 표현할 자리가 없었다.

여기서는 **감지 → 라우팅 → 결과 기록**을 한 파이프라인으로 만든다:

    clone → detect_stack
      ├─ nextjs → 배포 키 확보 → 의존성 설치 → 빌드
      │            ├─ 통과 → dev 자동 배포          (intake_status=deployed)
      │            └─ 실패 → [Build Check] 티켓      (intake_status=build_failed)
      └─ 그 외  → [Migration] 이관 티켓 자동 생성    (intake_status=needs_migration)
                   → 기존 티켓 파이프라인이 그대로 이어받아 배포까지 간다

결과는 항상 `Project.intake_status / intake_message / detected_stack / intake_time`에
남는다. 대시보드는 이 값으로 배포 버튼 노출 여부와 실패 사유를 렌더한다.
"""

import asyncio
import logging
import os
import shutil
import tempfile
from datetime import datetime
from typing import Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select

from app.models import async_session_maker, Project
from app.models.ticket import Ticket, TicketCategory, TicketStatus
from app.services import stack_detector
from app.services.stack_detector import env_flag

logger = logging.getLogger(__name__)

# intake_status 값 — Project.intake_status에 저장된다.
INTAKE_RUNNING = "running"
INTAKE_DEPLOYED = "deployed"                  # Next.js + 빌드 통과 + dev 배포 트리거됨
INTAKE_BUILT = "built"                        # Next.js + 빌드 통과, 배포 트리거는 로컬 모드라 없음(CD_MODE=local)
INTAKE_BUILD_FAILED = "build_failed"          # 빌드 실패 → [Build Check] 티켓 생성
INTAKE_NEEDS_MIGRATION = "needs_migration"    # Next.js가 아님 → 이관 필요(보류)
INTAKE_ERROR = "error"                        # clone/설치/인프라 실패
INTAKE_SKIPPED = "skipped"                    # 검사 대상 아님 (web 아님 / 브랜치 없음)
INTAKE_MIGRATED = "migrated"                  # 이관 완료 — 이제 Next.js (배포는 티켓 파이프라인 담당)

# 0티켓 상태에서 배포 버튼을 열어줄 수 있는 유일한 상태.
# 사용자가 정한 기준: "next 확인 + 로컬 빌드 통과 필수".
DEPLOYABLE_STATUSES = {INTAKE_DEPLOYED, INTAKE_BUILT}

# 타임아웃 (초). 기존 120s npm ci는 실제 Next.js 프로젝트에 부족해 조용히 죽는
# 주된 원인이었다. env로 오버라이드 가능.
CLONE_TIMEOUT = env_flag("INTAKE_CLONE_TIMEOUT", 120)
INSTALL_TIMEOUT = env_flag("INTAKE_INSTALL_TIMEOUT", 900)
BUILD_TIMEOUT = env_flag("INTAKE_BUILD_TIMEOUT", 900)


def deploy_gates(
    *,
    status: str,
    project_type: str,
    ticket_count: int,
    intake_status: Optional[str],
    is_verified: bool,
    is_admin: bool,
) -> dict:
    """환경별 배포 허용 여부. 대시보드 API가 이 결과를 그대로 내려준다.

    기본 규칙은 종전과 같다 — 티켓이 있어 개발완료/개발실패 상태여야 배포.
    **예외**: 티켓 0개라도 등록 인테이크가 Next.js를 확인하고 로컬 빌드까지
    통과시킨 web 프로젝트(intake_status=deployed)는 dev/rc 배포를 허용한다.
    prod는 dev 검수(is_verified)를 계속 요구하므로 0티켓 프로젝트가 곧바로
    prod로 가지는 못한다(어드민 프로젝트는 prod 자체가 금지).
    """
    ticket_gate = status in ("개발완료", "개발실패")
    intake_gate = (
        project_type == "web"
        and ticket_count == 0
        and (intake_status or "") in DEPLOYABLE_STATUSES
    )
    can_deploy = ticket_gate or intake_gate
    return {
        "can_deploy_dev": can_deploy,
        "can_deploy_rc": can_deploy and project_type == "web",
        "can_deploy_prod": can_deploy and bool(is_verified) and not is_admin,
    }


# 같은 프로젝트에 인테이크가 겹쳐 돌지 않게 (등록 직후 + 수동 재검사 동시 클릭 등)
_running: set = set()

# create_task의 반환값을 아무도 붙들지 않으면 GC가 실행 중인 태스크를 거둬갈 수 있다
# (이 저장소에서 티켓이 '처리중'으로 영구히 멈추던 원인과 같은 문제 — 커밋 5ca9ef34).
_tasks: set = set()


def _kst_now() -> datetime:
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


def _build_env() -> dict:
    from app.services.llm_trace import strip_trace_env

    # the registered repo's install/build scripts run here — not with the Langfuse key
    env = strip_trace_env(dict(os.environ))
    env.setdefault("CI", "1")
    env.setdefault("NEXT_TELEMETRY_DISABLED", "1")
    return env


async def _run(argv: list, cwd: Optional[str], timeout: int) -> Tuple[int, str]:
    """서브프로세스 실행 → (returncode, 출력 꼬리). 타임아웃은 rc=-1."""
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env=_build_env(),
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, f"timeout after {timeout}s"
    return proc.returncode, (stdout or b"").decode(errors="replace")[-4000:]


async def _record(project_id: int, status: str, message: str, stack: Optional[str] = None) -> None:
    """인테이크 결과를 프로젝트에 남긴다 (실패해도 파이프라인을 막지 않음)."""
    try:
        async with async_session_maker() as db:
            row = await db.execute(select(Project).where(Project.id == project_id))
            project = row.scalar_one_or_none()
            if not project:
                return
            project.intake_status = status
            project.intake_message = (message or "")[:2000]
            project.intake_time = _kst_now()
            if stack is not None:
                project.detected_stack = stack
            await db.commit()
        logger.info("[Project#%d] intake %s: %s", project_id, status, message)
    except Exception as e:  # noqa: BLE001
        logger.warning("[Project#%d] intake 상태 기록 실패: %s", project_id, e)


async def _has_open_build_ticket(project_id: int) -> bool:
    async with async_session_maker() as db:
        dup = await db.execute(
            select(func.count(Ticket.id)).where(
                Ticket.project_id == project_id,
                or_(Ticket.title.contains("[Build Fix]"), Ticket.title.contains("[Build Check]")),
                Ticket.status.in_([TicketStatus.REGISTERED, TicketStatus.PROCESSING]),
            )
        )
        return (dup.scalar() or 0) > 0


async def _create_build_ticket(project_id: int, error_output: str) -> Optional[int]:
    if await _has_open_build_ticket(project_id):
        logger.info("[Project#%d] 빌드 티켓 이미 열려 있음 — 생성 생략", project_id)
        return None
    async with async_session_maker() as db:
        ticket = Ticket(
            title="[Build Check] 빌드 에러 수정",
            description=(
                "프로젝트 코드 빌드 시 에러가 발견되었습니다. 아래 에러를 수정해주세요.\n\n"
                f"```\n{error_output[-1500:]}\n```"
            ),
            project_id=project_id,
            category=TicketCategory.BUG,
            status=TicketStatus.REGISTERED,
            recommended_model="sonnet",
        )
        db.add(ticket)
        await db.commit()
        logger.info("[Project#%d] Build check bug ticket #%d created", project_id, ticket.id)
        return ticket.id


async def _trigger_dev_deploy(project_id: int) -> Tuple[bool, str]:
    """dev 배포 트리거.

    HTTP로 localhost:8888을 때리던 기존 방식 대신 트리거 핸들러를 직접 호출한다
    (서버 바인딩/포트에 의존하지 않게). 핸들러를 재사용하는 이유는 env 주입·
    배포 캐시 무효화·warm-up이 모두 거기 묶여 있기 때문이다.
    """
    try:
        from app.api.deploy import DeployRequest, trigger_deploy  # lazy: 순환 import 회피

        resp = await trigger_deploy(DeployRequest(project_id=project_id, environment="dev"))
        if resp.success:
            return True, "dev 배포를 시작했습니다"
        return False, f"dev 배포 트리거 실패: {resp.message}"
    except Exception as e:  # noqa: BLE001
        return False, f"dev 배포 트리거 실패: {e}"


async def run_intake(project_id: int, repo_url: str, branch: str, project_type: str = "web") -> str:
    """등록/재검사 시 호출되는 인테이크 파이프라인. 반환값은 최종 intake_status."""
    if project_id in _running:
        logger.info("[Project#%d] intake 이미 실행 중 — 중복 실행 생략", project_id)
        return INTAKE_RUNNING
    _running.add(project_id)

    temp_dir = tempfile.mkdtemp(prefix=f"intake_p{project_id}_")
    try:
        if project_type != "web" or not branch:
            reason = "web 프로젝트가 아닙니다" if project_type != "web" else "브랜치가 지정되지 않았습니다"
            await _record(project_id, INTAKE_SKIPPED, reason)
            return INTAKE_SKIPPED

        await _record(project_id, INTAKE_RUNNING, "저장소를 검사하는 중…")

        rc, out = await _run(
            ["git", "clone", "--depth", "1", "-b", branch, repo_url, temp_dir],
            cwd=None, timeout=CLONE_TIMEOUT,
        )
        if rc != 0:
            await _record(project_id, INTAKE_ERROR, f"저장소 clone 실패: {out.strip()[-500:]}")
            return INTAKE_ERROR

        stack = stack_detector.detect_stack(temp_dir)

        if stack != stack_detector.STACK_NEXTJS:
            # Next.js가 아니면 배포로 가지 않고 **이관 티켓**을 만든다. 티켓이 생기면
            # 그 다음은 기존 파이프라인(실행 → 커밋 → 빌드/테스트 → 배포)이 그대로
            # 이어받고, 배포 게이트도 티켓이 생겼으므로 기존 규칙으로 자연 전환된다.
            described = stack_detector.describe_stack(temp_dir, stack)
            _, why = await _create_migration_ticket(project_id, temp_dir, stack)
            # 스택 자체를 못 짚은 경우 "판별 불가 프로젝트입니다"는 읽는 사람에게 아무것도
            # 알려주지 않는다. 무엇을 못 했는지와 다음 수단을 적는다.
            head = (
                "저장소의 스택을 판별하지 못했습니다"
                if stack == stack_detector.STACK_UNKNOWN
                else f"{described} 프로젝트입니다"
            )
            await _record(
                project_id, INTAKE_NEEDS_MIGRATION,
                f"{head}. 자동 배포는 Next.js만 지원합니다 — {why}",
                stack=stack,
            )
            return INTAKE_NEEDS_MIGRATION

        # ---- 여기부터 Next.js 경로 ----
        key_uuid, key_msg = await _ensure_deploy_key(repo_url)
        key_note = "" if key_uuid else f" (⚠️ {key_msg})"

        if not stack_detector.has_build_script(temp_dir):
            await _record(
                project_id, INTAKE_ERROR,
                f"package.json에 build 스크립트가 없습니다{key_note}", stack=stack,
            )
            return INTAKE_ERROR

        install_name, install_argv = stack_detector.package_manager(temp_dir)
        await _record(project_id, INTAKE_RUNNING, f"의존성 설치 중 ({install_name})…", stack=stack)

        rc, out = await _run(install_argv, cwd=temp_dir, timeout=INSTALL_TIMEOUT)
        if rc != 0:
            detail = "타임아웃" if rc == -1 else out.strip()[-800:]
            await _record(
                project_id, INTAKE_ERROR,
                f"의존성 설치 실패 ({install_name}): {detail}{key_note}", stack=stack,
            )
            return INTAKE_ERROR

        await _record(project_id, INTAKE_RUNNING, "빌드 검사 중…", stack=stack)
        rc, out = await _run(["npm", "run", "build"], cwd=temp_dir, timeout=BUILD_TIMEOUT)
        if rc != 0:
            detail = f"빌드 타임아웃({BUILD_TIMEOUT}s)" if rc == -1 else out.strip()
            ticket_id = await _create_build_ticket(project_id, detail)
            suffix = f" (#{ticket_id} 티켓 생성)" if ticket_id else " (기존 빌드 티켓 존재)"
            await _record(
                project_id, INTAKE_BUILD_FAILED,
                f"빌드 실패{suffix}{key_note}", stack=stack,
            )
            return INTAKE_BUILD_FAILED

        from app.services.deploy_mode import coolify_enabled, disabled_reason
        if not coolify_enabled():
            # CD_MODE=local: there is no Coolify to trigger, and the ticket pipeline
            # deploys locally on its own. "Build passed" is the end state here — it
            # used to fall through to the trigger and end as INTAKE_ERROR
            # ("dev 배포 트리거 실패: Coolify disabled", measured 2026-09-25).
            await _record(
                project_id, INTAKE_BUILT,
                f"Next.js 확인 + 빌드 통과 — 배포 트리거 없음 ({disabled_reason()}){key_note}", stack=stack,
            )
            return INTAKE_BUILT

        ok, deploy_msg = await _trigger_dev_deploy(project_id)
        if not ok:
            await _record(project_id, INTAKE_ERROR, f"{deploy_msg}{key_note}", stack=stack)
            return INTAKE_ERROR

        await _record(
            project_id, INTAKE_DEPLOYED,
            f"Next.js 확인 + 빌드 통과 — {deploy_msg}{key_note}", stack=stack,
        )
        return INTAKE_DEPLOYED

    except Exception as e:  # noqa: BLE001 — 인테이크 실패가 프로젝트 등록을 되돌리지 않는다
        logger.warning("[Project#%d] intake error: %s", project_id, e)
        await _record(project_id, INTAKE_ERROR, f"인테이크 중 오류: {e}")
        return INTAKE_ERROR
    finally:
        _running.discard(project_id)
        shutil.rmtree(temp_dir, ignore_errors=True)


async def _create_migration_ticket(project_id: int, repo_dir: str, stack: str) -> Tuple[Optional[int], str]:
    """Next.js가 아닌 저장소에 이관 티켓을 만든다(자동 대상 스택만). 실패해도 인테이크를 막지 않는다."""
    try:
        from app.services.migration_ticket_service import create_migration_ticket
        return await create_migration_ticket(project_id, repo_dir, stack)
    except Exception as e:  # noqa: BLE001
        return None, f"이관 티켓 생성 실패: {e}"


async def _ensure_deploy_key(repo_url: str) -> Tuple[Optional[str], str]:
    """배포 키를 미리 확보해 두면 실제 배포에서 clone 실패로 죽지 않는다."""
    try:
        from app.services.deploy_key_service import deploy_key_service
        return await deploy_key_service.ensure_deploy_key(repo_url)
    except Exception as e:  # noqa: BLE001
        return None, f"배포 키 확인 실패: {e}"


def should_refresh_stack(intake_status: Optional[str], repository_branch: Optional[str]) -> bool:
    """티켓 완료 후 스택 재감지를 돌릴지 판정 (순수 함수 → 테스트 가능).

    **이관을 기다리던 프로젝트에만** 걸린다. 그 외(Next.js로 이미 배포 중인 프로젝트,
    인테이크를 돌지 않은 기존 프로젝트 = intake_status NULL)는 전부 False라 티켓 처리에
    추가 비용이 0이다. 실행기의 인라인 조건을 여기로 뽑아 회귀를 테스트로 막는다.
    """
    return (intake_status or "") == INTAKE_NEEDS_MIGRATION and bool(repository_branch)


async def refresh_stack_after_migration(project_id: int, repo_url: str, branch: str) -> Optional[str]:
    """이관 티켓이 끝난 뒤 감지된 스택을 갱신한다.

    이관이 끝나면 저장소는 Next.js가 됐는데 `detected_stack`/`intake_status`는
    `python`/`needs_migration`으로 남아 대시보드가 사실과 다른 배지를 띄운다.
    (배포 게이트 자체는 티켓이 생겼으므로 기존 규칙으로 이미 정상 동작한다.)

    ⚠️ **일부러 clone + 감지까지만 한다** — 설치·빌드·배포를 하지 않는다.
    티켓 완료 시점엔 post_commit_pipeline이 이미 빌드·배포를 수행했으므로,
    여기서 `run_intake`를 부르면 **같은 커밋을 두 번 배포**하게 된다.

    호출부가 `intake_status == needs_migration`인 경우에만 부르므로(그 외엔 비용 0),
    일반 프로젝트의 티켓 처리에는 아무 영향이 없다.
    """
    temp_dir = tempfile.mkdtemp(prefix=f"stackrefresh_p{project_id}_")
    try:
        rc, out = await _run(
            ["git", "clone", "--depth", "1", "-b", branch, repo_url, temp_dir],
            cwd=None, timeout=CLONE_TIMEOUT,
        )
        if rc != 0:
            logger.warning("[Project#%d] 스택 재감지용 clone 실패: %s", project_id, out.strip()[-200:])
            return None

        stack = stack_detector.detect_stack(temp_dir)
        if stack != stack_detector.STACK_NEXTJS:
            # 아직 이관이 안 끝났다(중간 티켓이거나 실패). 상태를 건드리지 않는다.
            logger.info("[Project#%d] 이관 미완료 — 스택 여전히 %s", project_id, stack)
            return None

        await _record(
            project_id, INTAKE_MIGRATED,
            "Next.js로 이관 완료 — 이후 배포는 티켓 파이프라인이 담당합니다",
            stack=stack,
        )
        return INTAKE_MIGRATED
    except Exception as e:  # noqa: BLE001 — 배지 갱신 실패가 티켓 처리를 건드리지 않게
        logger.warning("[Project#%d] 스택 재감지 실패: %s", project_id, e)
        return None
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def spawn_intake(project_id: int, repo_url: str, branch: str, project_type: str = "web") -> None:
    """백그라운드 실행 (등록 API가 응답을 지연시키지 않게).

    태스크 참조를 모듈에 붙들어 둔다 — 참조를 놓으면 GC가 실행 중인 태스크를
    거둬가 인테이크가 조용히 사라진다.
    """
    task = asyncio.create_task(run_intake(project_id, repo_url, branch, project_type))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def spawn_stack_refresh(project_id: int, repo_url: str, branch: str) -> None:
    """이관 완료 후 스택 재감지를 백그라운드로 (티켓 처리를 지연시키지 않게).

    spawn_intake과 같은 이유로 태스크 참조를 붙들어 둔다 — 놓으면 GC가 거둬간다.
    """
    task = asyncio.create_task(refresh_stack_after_migration(project_id, repo_url, branch))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
