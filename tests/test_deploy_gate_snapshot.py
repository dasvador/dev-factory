"""배포 게이트가 **지금**의 대기 티켓을 읽는지 잠근다.

배경(2026-08-26, project 71): 긴급 수정 #3647 이 14:14:50 에 COMPLETED 되고 파이프라인이
14:14:53 에 시작했다. 그 시점 스냅샷에 #3648 이 PROCESSING 으로 잡혀 있었고, #3648 을
14:16:20 에 취소했는데도 14:16:45 의 배포 게이트는 여전히 `1 ticket(s) remaining` 으로
읽어 배포를 건너뛰었다. 커밋은 main 에 있는데 dev 에는 안 올라간 상태가 됐다.

원인은 게이트가 **호출부의 세션**으로 읽은 것이다. 그 세션의 트랜잭션은 `run()` 이
시작되기도 전에 열린다(`ci_worker_service` 가 세션을 열고 ticket/project 를 재조회한 뒤
`run()` 을 부른다). MySQL 기본 REPEATABLE READ 에서 그 스냅샷은 커밋/롤백 전까지 유지되고
`run()` 안에는 커밋이 없다. 실측(보유 로그, 유예 21건): 시작 → 판정까지 중앙 235초 ·
p90 279초 · 최대 384초 — 스냅샷은 그보다 더 앞에서 뜨므로 이 값은 하한이다.

⚠️ **이 파일의 핵심은 `TestRunUsesFreshCount` 다.** 헬퍼의 시그니처·반환값만 잠그면
`run()` 이 그 헬퍼를 쓰는지는 아무것도 잠기지 않아서, 게이트를 옛 코드(호출부 `db` 로 직접
COUNT)로 되돌려도 스위트가 초록이다. 그 되돌림이 곧 이 PR 이 고친 버그다.
"""

import inspect

import pytest
from unittest.mock import AsyncMock, MagicMock, patch


@pytest.fixture
def pipeline():
    from app.services.post_commit_pipeline import PostCommitPipeline
    return PostCommitPipeline()


class _FakeResult:
    """`.scalars().all()` 과 `.scalar()` 를 둘 다 받아주는 최소 결과 객체."""

    def __init__(self, ids=(), scalar=0):
        self._ids = list(ids)
        self._scalar = scalar

    def scalars(self):
        return self

    def all(self):
        return list(self._ids)

    def scalar(self):
        return self._scalar


class _FakeSession:
    """`async with async_session_maker() as s` 를 흉내내는 최소 목."""

    def __init__(self, ids, seen=None):
        self._ids = ids
        self._seen = seen if seen is not None else []

    async def __aenter__(self):
        self._seen.append("opened")
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, stmt):
        self._seen.append("executed")
        return _FakeResult(ids=self._ids)


class TestGateReadsFreshSnapshot:
    """헬퍼 자체의 계약."""

    def test_pending_ticket_ids_takes_no_session(self, pipeline):
        """세션을 인자로 받으면 낡은 스냅샷을 넘겨받을 길이 열린다."""
        params = list(inspect.signature(pipeline._pending_ticket_ids).parameters)
        assert params == ["project_id", "exclude_ticket_id"], (
            f"세션을 받는 인자가 생겼다: {params} — 낡은 스냅샷이 다시 들어올 수 있다"
        )

    @pytest.mark.asyncio
    async def test_reads_through_a_new_session(self, pipeline, monkeypatch):
        seen = []
        import app.models.database as database_module
        monkeypatch.setattr(
            database_module, "async_session_maker", lambda: _FakeSession([3648, 3650], seen)
        )

        ids = await pipeline._pending_ticket_ids(project_id=71, exclude_ticket_id=3647)

        assert ids == [3648, 3650]
        assert seen == ["opened", "executed"], "새 세션을 열어 읽지 않았다"

    @pytest.mark.asyncio
    async def test_empty_when_nothing_pending(self, pipeline, monkeypatch):
        import app.models.database as database_module
        monkeypatch.setattr(database_module, "async_session_maker", lambda: _FakeSession([]))

        assert await pipeline._pending_ticket_ids(project_id=71, exclude_ticket_id=3647) == []


class TestRunUsesFreshCount:
    """🔴 `run()` 을 실제로 태워 **어느 쪽 답을 따르는지** 본다.

    호출부 `db` = 「대기 1건」(낡은 스냅샷), 새 세션 = 「대기 0건」(현재)로 세워둔다.
    8-26 사고의 재현이다 — 취소된 #3648 이 호출부 스냅샷에만 살아 있는 상태.
    """

    @staticmethod
    def _stub_steps(pipeline):
        """배포 판정 앞의 모든 단계를 통과로 세운다(이 테스트의 관심사가 아니다)."""
        from app.services.post_commit_pipeline import StepResult
        ok = StepResult(success=True, skipped=True, output="stub")

        pipeline._run_step = AsyncMock(return_value=StepResult(success=True, output="stub"))
        pipeline._install_dependencies = AsyncMock(return_value=None)
        pipeline._run_unit_tests = AsyncMock(return_value=ok)
        pipeline._run_code_review = AsyncMock(return_value=ok)
        pipeline._check_ensure_schema = AsyncMock(return_value=StepResult(success=True, output="stub"))
        pipeline._run_batch_e2e = AsyncMock(return_value=ok)
        pipeline._check_code_hygiene = AsyncMock(return_value=ok)
        pipeline._create_bug_ticket = AsyncMock(return_value=None)
        pipeline._create_deploy_request = AsyncMock(
            return_value=StepResult(success=True, output="deployed")
        )
        return pipeline

    @staticmethod
    def _ticket_and_project():
        ticket = MagicMock()
        ticket.id = 3647
        ticket.project_id = 71
        project = MagicMock()
        project.id = 71
        project.project_type = "web"
        project.is_verified = False
        return ticket, project

    @pytest.mark.asyncio
    async def test_deploys_when_the_stale_session_still_shows_a_pending_ticket(
        self, pipeline, monkeypatch, tmp_path
    ):
        """낡은 세션이 「1건 남음」이라고 해도, 새 세션이 0건이면 **배포한다**.

        게이트를 호출부 `db` 로 되돌리면 이 테스트가 빨개진다 — 그것이 이 PR 이 고친 버그다.
        """
        import app.models.database as database_module
        from app.services.post_commit_pipeline import StepResult

        self._stub_steps(pipeline)
        ticket, project = self._ticket_and_project()

        # 호출부 세션: 무엇을 물어도 「1건」 — 파이프라인 시작 시점의 낡은 스냅샷
        stale_db = MagicMock()
        stale_db.execute = AsyncMock(return_value=_FakeResult(ids=[3648], scalar=1))
        stale_db.commit = AsyncMock()

        # 새 세션: 대기 0건 — #3648 은 이미 취소됐다
        monkeypatch.setattr(database_module, "async_session_maker", lambda: _FakeSession([]))

        with patch("app.services.post_commit_pipeline.execution_logger") as logger:
            logger.log_ticket_info = AsyncMock()
            logger.log_ticket_warning = AsyncMock()
            logger.log_ticket_error = AsyncMock()

            result = await pipeline.run(
                ticket=ticket, project=project, working_dir=str(tmp_path),
                commit_hash="c19e7228", commit_url=None, db=stale_db,
            )

        assert pipeline._create_deploy_request.called, (
            "낡은 세션의 「1건 남음」을 따라 배포를 건너뛰었다 — 8-26 사고 그대로다"
        )
        assert not (result.deploy_result and result.deploy_result.skipped)

    @pytest.mark.asyncio
    async def test_defers_when_a_ticket_is_really_pending(
        self, pipeline, monkeypatch, tmp_path
    ):
        """반대 방향 — 새 세션이 「1건 남음」이면 배포를 미루고, 그 id 를 로그에 남긴다.

        (배치 배포는 정상 동작이다. 이 PR 은 그것을 없애지 않는다.)
        """
        import app.models.database as database_module

        self._stub_steps(pipeline)
        ticket, project = self._ticket_and_project()

        fresh_db = MagicMock()
        fresh_db.execute = AsyncMock(return_value=_FakeResult(ids=[], scalar=1))
        fresh_db.commit = AsyncMock()

        monkeypatch.setattr(database_module, "async_session_maker", lambda: _FakeSession([3650]))

        with patch("app.services.post_commit_pipeline.execution_logger") as logger:
            logger.log_ticket_info = AsyncMock()
            logger.log_ticket_warning = AsyncMock()
            logger.log_ticket_error = AsyncMock()

            result = await pipeline.run(
                ticket=ticket, project=project, working_dir=str(tmp_path),
                commit_hash="c19e7228", commit_url=None, db=fresh_db,
            )

        assert not pipeline._create_deploy_request.called, "진짜 대기 중인데 배포했다"
        assert result.deploy_result and result.deploy_result.skipped

        messages = [c.args[1] for c in logger.log_ticket_info.await_args_list if len(c.args) > 1]
        deferrals = [m for m in messages if "Deploy deferred" in m]
        assert deferrals, "유예 로그가 없다"
        assert "#3650" in deferrals[0], (
            f"유예 로그가 티켓 id 를 안 남긴다: {deferrals[0]!r} — 사후 규명이 불가능해진다"
        )


class TestDeferralMessageIsTheOnlySource:
    """유예 문구는 한 곳에서만 만든다 — `run()` 이 인라인으로 다시 만들면 안 된다."""

    def test_message_names_every_pending_id(self):
        from app.services.post_commit_pipeline import deferral_message

        msg = deferral_message([3648])
        assert "#3648" in msg
        assert "1 ticket(s) remaining" in msg

    def test_message_names_all_of_them(self):
        from app.services.post_commit_pipeline import deferral_message

        msg = deferral_message([3648, 3650, 3651])
        for tid in (3648, 3650, 3651):
            assert f"#{tid}" in msg, f"#{tid} 가 문구에서 빠졌다"
        assert "3 ticket(s) remaining" in msg

    def test_run_calls_the_helper_rather_than_rebuilding_the_string(self):
        """죽은 헬퍼 방지 — `run()` 이 실제로 이 함수를 부르는지.

        직전에 정확히 이 실수를 했다: 헬퍼를 만들고 `run()` 은 같은 문구를 인라인으로
        다시 조립해서, 헬퍼에 붙은 테스트가 **아무도 실행하지 않는 코드**를 검사했다.
        """
        import inspect as _inspect
        from app.services import post_commit_pipeline as mod

        src = _inspect.getsource(mod.PostCommitPipeline._run)
        assert "deferral_message(" in src, "run() 이 deferral_message 를 부르지 않는다(죽은 헬퍼)"
        assert "ticket(s) remaining (" not in src, (
            "run() 이 유예 문구를 인라인으로 다시 만들고 있다 — 문구가 두 곳에서 갈린다"
        )
