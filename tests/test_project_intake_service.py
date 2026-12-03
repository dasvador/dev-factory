"""Tests for the project registration intake pipeline.

핵심 계약:
- Next.js가 아니면 배포로 가지 않고 `needs_migration`으로 라우팅된다.
- 빌드 실패만 [Build Check] 티켓을 만든다 — 팩토리 쪽 실패(clone/설치)는
  AI에게 넘길 일이 아니므로 티켓을 만들지 않고 사유만 남긴다.
- 모든 경로가 프로젝트에 상태를 남긴다 (조용한 실패 금지).
"""

from unittest.mock import AsyncMock

import pytest

from app.services import project_intake_service as pis


@pytest.fixture
def recorder(monkeypatch):
    """_record 호출 기록기. (status, message, stack) 튜플 리스트."""
    calls = []

    async def _fake_record(project_id, status, message, stack=None):
        calls.append((status, message, stack))

    monkeypatch.setattr(pis, "_record", _fake_record)
    return calls


@pytest.fixture
def no_deploy_key(monkeypatch):
    monkeypatch.setattr(pis, "_ensure_deploy_key", AsyncMock(return_value=("key-uuid", "기존 배포 키 사용")))


def _runner(monkeypatch, results):
    """_run을 순서대로 결과를 돌려주는 mock으로 교체."""
    seq = list(results)

    async def _fake_run(argv, cwd, timeout):
        return seq.pop(0) if seq else (0, "")

    monkeypatch.setattr(pis, "_run", _fake_run)


@pytest.mark.asyncio
async def test_non_web_project_is_skipped(recorder):
    status = await pis.run_intake(1, "https://github.com/x/y", "main", project_type="mobile")
    assert status == pis.INTAKE_SKIPPED
    assert recorder[-1][0] == pis.INTAKE_SKIPPED


@pytest.mark.asyncio
async def test_missing_branch_is_skipped(recorder):
    status = await pis.run_intake(1, "https://github.com/x/y", "", project_type="web")
    assert status == pis.INTAKE_SKIPPED


@pytest.mark.asyncio
async def test_clone_failure_records_error(monkeypatch, recorder):
    _runner(monkeypatch, [(128, "fatal: repository not found")])
    status = await pis.run_intake(2, "https://github.com/x/y", "main")
    assert status == pis.INTAKE_ERROR
    assert "clone 실패" in recorder[-1][1]


@pytest.mark.asyncio
async def test_non_nextjs_routes_to_needs_migration(monkeypatch, recorder):
    _runner(monkeypatch, [(0, "")])
    monkeypatch.setattr(pis.stack_detector, "detect_stack", lambda d: pis.stack_detector.STACK_PHP)
    deploy = AsyncMock()
    monkeypatch.setattr(pis, "_trigger_dev_deploy", deploy)
    ticket = AsyncMock()
    monkeypatch.setattr(pis, "_create_build_ticket", ticket)
    monkeypatch.setattr(pis, "_create_migration_ticket", AsyncMock(return_value=(None, "자동 이관 대상이 아닙니다")))

    status = await pis.run_intake(3, "https://github.com/x/laravel-app", "main")

    assert status == pis.INTAKE_NEEDS_MIGRATION
    assert recorder[-1][2] == pis.stack_detector.STACK_PHP
    deploy.assert_not_awaited()
    ticket.assert_not_awaited()  # 빌드 티켓은 만들지 않는다 (빌드 검사 자체를 안 하므로)


@pytest.mark.asyncio
async def test_non_nextjs_creates_migration_ticket_and_records_it(monkeypatch, recorder):
    """Next.js가 아니면 이관 티켓을 만들고, 그 결과를 사유에 실어 남긴다."""
    _runner(monkeypatch, [(0, "")])
    monkeypatch.setattr(pis.stack_detector, "detect_stack", lambda d: pis.stack_detector.STACK_PYTHON)
    monkeypatch.setattr(pis.stack_detector, "describe_stack", lambda d, s: "Python(Flask)")
    create = AsyncMock(return_value=(77, "이관 티켓 #77 생성됨"))
    monkeypatch.setattr(pis, "_create_migration_ticket", create)
    deploy = AsyncMock()
    monkeypatch.setattr(pis, "_trigger_dev_deploy", deploy)

    status = await pis.run_intake(9, "https://github.com/x/flask-app", "dev")

    assert status == pis.INTAKE_NEEDS_MIGRATION
    create.assert_awaited_once()
    msg = recorder[-1][1]
    assert "Python(Flask)" in msg and "#77" in msg
    deploy.assert_not_awaited()  # 배포는 절대 트리거되지 않는다


@pytest.mark.asyncio
async def test_migration_ticket_failure_is_swallowed_by_helper(monkeypatch):
    """티켓 생성이 터져도 인테이크로 예외가 새지 않는다 (_ensure_deploy_key와 같은 계약).

    run_intake에 목을 꽂아 검증하면 '목이 안 던진다'는 것만 확인하게 되므로,
    헬퍼가 실제 서비스 예외를 삼키는지를 직접 본다.
    """
    import app.services.migration_ticket_service as real

    monkeypatch.setattr(real, "create_migration_ticket", AsyncMock(side_effect=Exception("boom")))
    ticket_id, why = await pis._create_migration_ticket(1, "/tmp/nonexistent", "python")
    assert ticket_id is None
    assert "실패" in why


@pytest.mark.asyncio
async def test_install_failure_does_not_create_ticket(monkeypatch, recorder, no_deploy_key):
    # clone ok → install 실패. 팩토리 환경 문제일 수 있으므로 AI 티켓을 만들지 않는다.
    _runner(monkeypatch, [(0, ""), (1, "npm ERR! network")])
    monkeypatch.setattr(pis.stack_detector, "detect_stack", lambda d: pis.stack_detector.STACK_NEXTJS)
    monkeypatch.setattr(pis.stack_detector, "has_build_script", lambda d: True)
    monkeypatch.setattr(pis.stack_detector, "package_manager", lambda d: ("npm ci", ["npm", "ci"]))
    ticket = AsyncMock()
    monkeypatch.setattr(pis, "_create_build_ticket", ticket)
    deploy = AsyncMock()
    monkeypatch.setattr(pis, "_trigger_dev_deploy", deploy)

    status = await pis.run_intake(4, "https://github.com/x/next-app", "main")

    assert status == pis.INTAKE_ERROR
    assert "의존성 설치 실패" in recorder[-1][1]
    ticket.assert_not_awaited()
    deploy.assert_not_awaited()


@pytest.mark.asyncio
async def test_build_failure_creates_ticket(monkeypatch, recorder, no_deploy_key):
    _runner(monkeypatch, [(0, ""), (0, ""), (1, "Type error: x is not assignable")])
    monkeypatch.setattr(pis.stack_detector, "detect_stack", lambda d: pis.stack_detector.STACK_NEXTJS)
    monkeypatch.setattr(pis.stack_detector, "has_build_script", lambda d: True)
    monkeypatch.setattr(pis.stack_detector, "package_manager", lambda d: ("npm ci", ["npm", "ci"]))
    ticket = AsyncMock(return_value=99)
    monkeypatch.setattr(pis, "_create_build_ticket", ticket)
    deploy = AsyncMock()
    monkeypatch.setattr(pis, "_trigger_dev_deploy", deploy)

    status = await pis.run_intake(5, "https://github.com/x/next-app", "main")

    assert status == pis.INTAKE_BUILD_FAILED
    ticket.assert_awaited_once()
    assert "Type error" in ticket.await_args.args[1]
    deploy.assert_not_awaited()
    assert "#99" in recorder[-1][1]


@pytest.mark.asyncio
async def test_success_triggers_dev_deploy(monkeypatch, recorder, no_deploy_key):
    _runner(monkeypatch, [(0, ""), (0, ""), (0, "compiled successfully")])
    monkeypatch.setattr(pis.stack_detector, "detect_stack", lambda d: pis.stack_detector.STACK_NEXTJS)
    monkeypatch.setattr(pis.stack_detector, "has_build_script", lambda d: True)
    monkeypatch.setattr(pis.stack_detector, "package_manager", lambda d: ("npm ci", ["npm", "ci"]))
    deploy = AsyncMock(return_value=(True, "dev 배포를 시작했습니다"))
    monkeypatch.setattr(pis, "_trigger_dev_deploy", deploy)

    status = await pis.run_intake(6, "https://github.com/x/next-app", "main")

    assert status == pis.INTAKE_DEPLOYED
    assert status in pis.DEPLOYABLE_STATUSES
    deploy.assert_awaited_once_with(6)
    assert recorder[-1][2] == pis.stack_detector.STACK_NEXTJS


@pytest.mark.asyncio
async def test_deploy_trigger_failure_is_not_deployable(monkeypatch, recorder, no_deploy_key):
    _runner(monkeypatch, [(0, ""), (0, ""), (0, "")])
    monkeypatch.setattr(pis.stack_detector, "detect_stack", lambda d: pis.stack_detector.STACK_NEXTJS)
    monkeypatch.setattr(pis.stack_detector, "has_build_script", lambda d: True)
    monkeypatch.setattr(pis.stack_detector, "package_manager", lambda d: ("npm ci", ["npm", "ci"]))
    monkeypatch.setattr(pis, "_trigger_dev_deploy", AsyncMock(return_value=(False, "dev 배포 트리거 실패: boom")))

    status = await pis.run_intake(7, "https://github.com/x/next-app", "main")

    assert status == pis.INTAKE_ERROR
    assert status not in pis.DEPLOYABLE_STATUSES


@pytest.mark.asyncio
async def test_missing_build_script_is_error(monkeypatch, recorder, no_deploy_key):
    _runner(monkeypatch, [(0, "")])
    monkeypatch.setattr(pis.stack_detector, "detect_stack", lambda d: pis.stack_detector.STACK_NEXTJS)
    monkeypatch.setattr(pis.stack_detector, "has_build_script", lambda d: False)

    status = await pis.run_intake(8, "https://github.com/x/next-app", "main")

    assert status == pis.INTAKE_ERROR
    assert "build 스크립트" in recorder[-1][1]


@pytest.mark.asyncio
async def test_deploy_key_failure_is_surfaced_but_not_fatal(monkeypatch, recorder):
    _runner(monkeypatch, [(0, ""), (0, ""), (0, "")])
    monkeypatch.setattr(pis.stack_detector, "detect_stack", lambda d: pis.stack_detector.STACK_NEXTJS)
    monkeypatch.setattr(pis.stack_detector, "has_build_script", lambda d: True)
    monkeypatch.setattr(pis.stack_detector, "package_manager", lambda d: ("npm ci", ["npm", "ci"]))
    monkeypatch.setattr(pis, "_ensure_deploy_key", AsyncMock(return_value=(None, "GITHUB_TOKEN 미설정")))
    monkeypatch.setattr(pis, "_trigger_dev_deploy", AsyncMock(return_value=(True, "dev 배포를 시작했습니다")))

    status = await pis.run_intake(9, "https://github.com/x/next-app", "main")

    # 키 자동등록 실패는 경고로 남기고 배포는 계속 시도한다(기본 키 fallback이 있으므로).
    assert status == pis.INTAKE_DEPLOYED
    assert "GITHUB_TOKEN 미설정" in recorder[-1][1]


@pytest.mark.asyncio
async def test_concurrent_intake_is_skipped(monkeypatch, recorder):
    pis._running.add(42)
    try:
        status = await pis.run_intake(42, "https://github.com/x/y", "main")
    finally:
        pis._running.discard(42)
    assert status == pis.INTAKE_RUNNING
    assert recorder == []


class TestDeployGates:
    """대시보드가 쓰는 배포 게이트 — 0티켓 Next.js 예외가 핵심."""

    def _gates(self, **kw):
        base = dict(
            status="준비 중", project_type="web", ticket_count=0,
            intake_status=None, is_verified=False, is_admin=False,
        )
        base.update(kw)
        return pis.deploy_gates(**base)

    def test_zero_ticket_without_intake_is_blocked(self):
        # 종전 동작: 티켓 0개 = 준비 중 = 배포 버튼 없음.
        g = self._gates()
        assert g["can_deploy_dev"] is False

    def test_zero_ticket_nextjs_verified_build_opens_dev_and_rc(self):
        g = self._gates(intake_status=pis.INTAKE_DEPLOYED)
        assert g["can_deploy_dev"] is True
        assert g["can_deploy_rc"] is True

    def test_zero_ticket_build_failed_stays_blocked(self):
        # 사용자가 정한 기준: 로컬 빌드 통과 필수.
        g = self._gates(intake_status=pis.INTAKE_BUILD_FAILED)
        assert g["can_deploy_dev"] is False

    def test_zero_ticket_needs_migration_stays_blocked(self):
        g = self._gates(intake_status=pis.INTAKE_NEEDS_MIGRATION)
        assert g["can_deploy_dev"] is False

    def test_zero_ticket_nextjs_still_needs_verification_for_prod(self):
        g = self._gates(intake_status=pis.INTAKE_DEPLOYED)
        assert g["can_deploy_prod"] is False
        g2 = self._gates(intake_status=pis.INTAKE_DEPLOYED, is_verified=True)
        assert g2["can_deploy_prod"] is True

    def test_intake_exception_only_applies_to_zero_ticket_projects(self):
        # 티켓이 생기면 예외는 꺼지고 기존 티켓 게이트가 지배한다.
        g = self._gates(status="개발 중", ticket_count=3, intake_status=pis.INTAKE_DEPLOYED)
        assert g["can_deploy_dev"] is False

    def test_intake_exception_is_web_only(self):
        g = self._gates(project_type="mobile", intake_status=pis.INTAKE_DEPLOYED)
        assert g["can_deploy_dev"] is False

    def test_existing_ticket_gate_unchanged(self):
        assert self._gates(status="개발완료", ticket_count=5)["can_deploy_dev"] is True
        assert self._gates(status="개발실패", ticket_count=5)["can_deploy_dev"] is True
        assert self._gates(status="개발 중", ticket_count=5)["can_deploy_dev"] is False
        assert self._gates(status="테스트 중", ticket_count=5)["can_deploy_dev"] is False

    def test_rc_is_web_only(self):
        g = self._gates(status="개발완료", project_type="mobile", ticket_count=2)
        assert g["can_deploy_dev"] is True
        assert g["can_deploy_rc"] is False

    def test_admin_project_never_gets_prod(self):
        g = self._gates(status="개발완료", ticket_count=2, is_verified=True, is_admin=True)
        assert g["can_deploy_prod"] is False


class TestStackRefreshAfterMigration:
    """이관 완료 후 스택 재감지 — 배지를 사실과 맞추되 재배포는 하지 않는다."""

    @pytest.mark.asyncio
    async def test_marks_migrated_when_repo_is_now_nextjs(self, monkeypatch, recorder):
        _runner(monkeypatch, [(0, "")])
        monkeypatch.setattr(pis.stack_detector, "detect_stack", lambda d: pis.stack_detector.STACK_NEXTJS)
        deploy = AsyncMock()
        monkeypatch.setattr(pis, "_trigger_dev_deploy", deploy)

        out = await pis.refresh_stack_after_migration(5, "https://github.com/x/y", "dev")

        assert out == pis.INTAKE_MIGRATED
        assert recorder[-1][0] == pis.INTAKE_MIGRATED
        assert recorder[-1][2] == pis.stack_detector.STACK_NEXTJS
        # 핵심: 파이프라인이 이미 배포했으므로 여기서 또 배포하면 같은 커밋 이중 배포다
        deploy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_leaves_status_untouched_when_still_not_nextjs(self, monkeypatch, recorder):
        """이관이 아직 안 끝났으면(중간 티켓/실패) 상태를 건드리지 않는다."""
        _runner(monkeypatch, [(0, "")])
        monkeypatch.setattr(pis.stack_detector, "detect_stack", lambda d: pis.stack_detector.STACK_PYTHON)

        out = await pis.refresh_stack_after_migration(5, "https://github.com/x/y", "dev")

        assert out is None
        assert recorder == []

    @pytest.mark.asyncio
    async def test_clone_failure_is_silent(self, monkeypatch, recorder):
        _runner(monkeypatch, [(128, "fatal: not found")])
        out = await pis.refresh_stack_after_migration(5, "https://github.com/x/y", "dev")
        assert out is None
        assert recorder == []

    @pytest.mark.asyncio
    async def test_never_raises(self, monkeypatch):
        async def _boom(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(pis, "_run", _boom)
        assert await pis.refresh_stack_after_migration(5, "https://github.com/x/y", "dev") is None

    def test_migrated_is_not_a_zero_ticket_deploy_gate(self):
        """migrated는 '티켓이 이미 있는' 상태라 0티켓 예외 대상이 아니다."""
        assert pis.INTAKE_MIGRATED not in pis.DEPLOYABLE_STATUSES
        g = pis.deploy_gates(status="준비 중", project_type="web", ticket_count=0,
                             intake_status=pis.INTAKE_MIGRATED, is_verified=False, is_admin=False)
        assert g["can_deploy_dev"] is False


class TestRefreshGuard:
    """재감지 훅이 **이관 대기 프로젝트에만** 걸리는지 — 비대상 프로젝트 무영향 보장."""

    @pytest.mark.parametrize("intake_status", [
        None,                       # 인테이크 전 기존 프로젝트 (운영 중 대다수)
        "",                         # 빈 값
        pis.INTAKE_DEPLOYED,        # Next.js로 이미 배포 중
        pis.INTAKE_BUILD_FAILED,
        pis.INTAKE_ERROR,
        pis.INTAKE_SKIPPED,
        pis.INTAKE_MIGRATED,        # 이미 갱신 완료 — 다시 돌 이유 없음
        pis.INTAKE_RUNNING,
    ])
    def test_non_migration_projects_never_refresh(self, intake_status):
        assert pis.should_refresh_stack(intake_status, "main") is False

    def test_only_needs_migration_refreshes(self):
        assert pis.should_refresh_stack(pis.INTAKE_NEEDS_MIGRATION, "dev") is True

    def test_branchless_project_is_skipped(self):
        assert pis.should_refresh_stack(pis.INTAKE_NEEDS_MIGRATION, None) is False
        assert pis.should_refresh_stack(pis.INTAKE_NEEDS_MIGRATION, "") is False


@pytest.mark.asyncio
async def test_local_mode_ends_at_built_without_a_deploy_trigger(monkeypatch, recorder, no_deploy_key):
    """CD_MODE=local: build passed is the end state. It used to fall through to the
    Coolify trigger and end as INTAKE_ERROR ('dev 배포 트리거 실패: Coolify disabled')."""
    monkeypatch.setenv("CD_MODE", "local")
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)
    _runner(monkeypatch, [(0, ""), (0, ""), (0, "compiled successfully")])
    monkeypatch.setattr(pis.stack_detector, "detect_stack", lambda d: pis.stack_detector.STACK_NEXTJS)
    monkeypatch.setattr(pis.stack_detector, "has_build_script", lambda d: True)
    monkeypatch.setattr(pis.stack_detector, "package_manager", lambda d: ("npm ci", ["npm", "ci"]))
    deploy = AsyncMock(return_value=(True, "dev 배포를 시작했습니다"))
    monkeypatch.setattr(pis, "_trigger_dev_deploy", deploy)

    status = await pis.run_intake(7, "/Users/x/repo.git", "main")

    assert status == pis.INTAKE_BUILT
    assert status in pis.DEPLOYABLE_STATUSES          # the ticket pipeline may deploy locally
    deploy.assert_not_awaited()
    assert recorder[-1][0] == pis.INTAKE_BUILT and "CD_MODE=local" in recorder[-1][1]

