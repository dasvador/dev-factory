"""Regression tests for app module imports in test environment.

Verifies that app modules can be imported when MYSQL_PASSWORD and other
env vars are set via conftest.py, even without db_config.json present.
"""


class TestAppModuleImports:
    """Verify core app modules are importable without db_config.json."""

    def test_settings_instance_created(self):
        """Settings() should succeed when MySQL env vars are set."""
        from app.core.config import settings
        assert settings is not None
        assert settings.database_url is not None
        assert "mysql+aiomysql://" in settings.database_url

    def test_schemas_importable(self):
        """Pydantic schemas should import without errors."""
        from app.api.schemas import ServerUptimeResponse
        assert ServerUptimeResponse is not None

    def test_main_module_importable(self):
        """app.main should import without raising due to DB config."""
        from app.main import get_server_start_time
        assert callable(get_server_start_time)

    def test_database_url_uses_env_vars(self):
        """Settings should use MYSQL_* env vars when db_config.json is absent."""
        from unittest.mock import patch
        from app.core.config import Settings
        import os

        original_env = {
            k: os.environ.get(k)
            for k in ("MYSQL_HOST", "MYSQL_PORT", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DATABASE")
        }
        os.environ["MYSQL_HOST"] = "localhost"
        os.environ["MYSQL_PORT"] = "3306"
        os.environ["MYSQL_USER"] = "root"
        os.environ["MYSQL_PASSWORD"] = "test-password"
        os.environ["MYSQL_DATABASE"] = "dev_factory"
        try:
            # Mock _load_db_config to return empty dict (simulate absent db_config.json)
            with patch.object(Settings, "_load_db_config", return_value={}):
                s = Settings()
            assert "test-password" in s.database_url
            assert "localhost" in s.database_url
        finally:
            for k, v in original_env.items():
                if v is not None:
                    os.environ[k] = v
                else:
                    os.environ.pop(k, None)
