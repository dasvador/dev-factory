"""Tests for warning logs in admin.py silent exception blocks."""
import logging
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _fake_project(project_id, name, project_type):
    """A project with concrete attribute types so ProjectDashboardItem (pydantic)
    validates successfully — a bare MagicMock would inject Mock objects into the
    Optional[str]/bool fields and raise ValidationError at the end of the loop.
    """
    return SimpleNamespace(
        id=project_id,
        name=name,
        project_type=SimpleNamespace(value=project_type),
        is_active=True,
        dev_coolify_app_uuid=None,
        rc_coolify_app_uuid=None,
        prod_coolify_app_uuid=None,
        dev_domain=None,
        rc_domain=None,
        is_verified=False,
        db_source_project_id=None,
        detected_stack=None,
        intake_status=None,
        intake_message=None,
    )


def test_fake_project_covers_every_field_the_dashboard_reads():
    """이 픽스처가 낡으면 이 파일의 대시보드 테스트가 **전부** AttributeError 로 죽는다 —
    그러면 '원래 실패하던 3건'으로 취급되어 아무도 고치지 않고, 정작 검사하려던 침묵 예외
    로깅은 검증되지 않은 채로 남는다(어드민 DB참조 기능이 `db_source_project_id` 를 추가한
    뒤 실제로 그 상태였다). 대시보드가 읽는 속성을 소스에서 뽑아 픽스처와 대조한다."""
    import inspect
    import re as _re
    from app.api import admin

    src = inspect.getsource(admin.get_project_dashboard)
    needed = set(_re.findall(r"\bproject\.([a-z_][a-z0-9_]*)", src))
    have = set(vars(_fake_project(1, "T", "web")))
    missing = sorted(needed - have)
    assert not missing, f"_fake_project 에 빠진 속성: {missing}"


def _benign_result():
    """A db.execute result that satisfies every accessor the dashboard uses."""
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    result.scalar.return_value = 0
    result.scalar_one_or_none.return_value = None
    result.first.return_value = None
    return result


def _dashboard_db(project, *, fail_when):
    """Build an AsyncSession mock whose execute() returns benign results, except
    it raises for the first query whose rendered SQL contains ``fail_when``.

    Detecting the target query by its SQL text (not call ordering) keeps the test
    robust against new queries being added to get_project_dashboard.
    """
    projects_result = MagicMock()
    projects_result.scalars.return_value.all.return_value = [project]

    state = {"first_call": True, "fired": False}

    async def mock_execute(query, *args, **kwargs):
        if state["first_call"]:
            state["first_call"] = False
            return projects_result  # the initial select(Project) query
        query_str = query if isinstance(query, str) else str(query)
        if fail_when in query_str and not state["fired"]:
            state["fired"] = True
            raise Exception(f"{fail_when} table not found")
        return _benign_result()

    mock_db = AsyncMock()
    mock_db.execute = mock_execute
    return mock_db


class TestProjectDashboardWarningLogs:
    """Verify that previously-silent except blocks now emit logger.warning."""

    @pytest.mark.asyncio
    async def test_ci_test_request_query_failure_logs_warning(self, caplog):
        """When ci_test_requests query fails, a warning should be logged."""
        from app.api.admin import get_project_dashboard

        project = _fake_project(1, "Test", "web")
        # The ORM table is `ci_test_request` (singular) — match the rendered SQL.
        mock_db = _dashboard_db(project, fail_when="ci_test_request")

        with caplog.at_level(logging.WARNING, logger="app.api.admin"):
            await get_project_dashboard(db=mock_db)

        assert any("ci_test_requests" in r.message for r in caplog.records), \
            "Expected warning log about ci_test_requests query failure"

    @pytest.mark.asyncio
    async def test_proxy_subdomain_query_failure_logs_warning(self, caplog):
        """When proxy_subdomain_mapping query fails, a warning should be logged."""
        from app.api.admin import get_project_dashboard

        project = _fake_project(3, "Test API", "api")
        mock_db = _dashboard_db(project, fail_when="proxy_subdomain_mapping")

        with caplog.at_level(logging.WARNING, logger="app.api.admin"):
            await get_project_dashboard(db=mock_db)

        assert any("proxy_subdomain_mapping" in r.message for r in caplog.records), \
            "Expected warning log about proxy_subdomain_mapping query failure"

    @pytest.mark.asyncio
    async def test_proxy_request_stats_query_failure_logs_warning(self, caplog):
        """When proxy_request_stats query fails, a warning should be logged."""
        from app.api.admin import get_project_dashboard

        project = _fake_project(4, "Test Mobile", "mobile")
        mock_db = _dashboard_db(project, fail_when="proxy_request_stats")

        with caplog.at_level(logging.WARNING, logger="app.api.admin"):
            await get_project_dashboard(db=mock_db)

        assert any("proxy_request_stats" in r.message for r in caplog.records), \
            "Expected warning log about proxy_request_stats query failure"


class TestL5SettingsWarningLogs:
    """Verify warning logs in L5 settings endpoints."""

    @pytest.mark.asyncio
    async def test_constitution_load_failure_logs_warning(self, caplog):
        """When evolution_guardian constitution fails to load, a warning should be logged."""
        from app.api.admin import get_l5_settings

        with caplog.at_level(logging.WARNING, logger="app.api.admin"):
            with patch("app.api.admin.file_storage_service") as mock_fs:
                mock_fs.load_settings.return_value = {
                    "l5_immune_enabled": "false",
                    "l5_immune_interval_minutes": "30",
                    "evolution_project_id": None,
                }
                with patch(
                    "app.services.evolution_guardian.evolution_guardian"
                ) as mock_guardian:
                    mock_guardian.load_constitution.side_effect = Exception(
                        "constitution file not found"
                    )
                    result = await get_l5_settings()

        assert result["deployment_mode"] == "dry_run"  # fallback value
        assert any("constitution" in r.message.lower() for r in caplog.records), \
            "Expected warning log about constitution load failure"

    @pytest.mark.asyncio
    async def test_scheduler_reschedule_failure_logs_warning(self, caplog):
        """When scheduler job reschedule fails, a warning should be logged."""
        from app.api.admin import update_l5_settings, L5SettingsUpdate

        with caplog.at_level(logging.WARNING, logger="app.api.admin"):
            with patch("app.api.admin.file_storage_service") as mock_fs:
                mock_fs.load_settings.return_value = {
                    "l5_immune_enabled": "true",
                    "l5_immune_interval_minutes": "10",
                    "evolution_project_id": None,
                }
                import app.services.scheduler  # ensure module is loaded
                sched_module = sys.modules['app.services.scheduler']
                with patch.object(sched_module, 'scheduler') as mock_scheduler:
                    mock_job = MagicMock()
                    mock_job.reschedule.side_effect = Exception("scheduler not running")
                    mock_scheduler.get_job.return_value = mock_job

                    data = L5SettingsUpdate(l5_immune_interval_minutes=10)
                    await update_l5_settings(data)

        assert any("immune_system" in r.message for r in caplog.records), \
            "Expected warning log about scheduler reschedule failure"

    @pytest.mark.asyncio
    async def test_scheduler_patch_resolves_without_attribute_error(self):
        """Regression test: patch.object on scheduler module must not raise AttributeError.

        Because app/services/__init__.py re-exports 'scheduler' via
        'from .scheduler import scheduler', using 'import app.services.scheduler as X'
        resolves to the AsyncIOScheduler instance (not the module) due to Python's
        attribute lookup in the parent package. The correct approach is to use
        sys.modules to get the actual module object.
        """
        import app.services.scheduler  # ensure module is loaded
        sched_module = sys.modules['app.services.scheduler']

        # Verify the module is indeed a module, not an AsyncIOScheduler instance
        import types
        assert isinstance(sched_module, types.ModuleType), \
            "sys.modules lookup should return the module, not the scheduler instance"

        # Verify patch.object works without AttributeError
        with patch.object(sched_module, 'scheduler') as mock_scheduler:
            mock_scheduler.get_job.return_value = None
            # The patch should succeed and the mock should be usable
            assert mock_scheduler.get_job("immune_system") is None
