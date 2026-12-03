"""Settings builds the MySQL URL with URL-quoted credentials on BOTH paths.

The db_config.json path always quoted; the MYSQL_* env fallback did not, so a
password such as `Root@1234` produced `mysql+aiomysql://root:Root@1234@localhost/…`
and the driver tried to connect to a host named `1234@localhost`.
"""
import base64

from app.core.config import Settings


def _settings_with(monkeypatch, *, db_config: dict, env: dict) -> Settings:
    for key in ("MYSQL_HOST", "MYSQL_PORT", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DATABASE"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(Settings, "_load_db_config", lambda self: db_config)
    return Settings()


def test_env_fallback_quotes_the_password(monkeypatch):
    s = _settings_with(monkeypatch, db_config={}, env={
        "MYSQL_HOST": "localhost", "MYSQL_USER": "root", "MYSQL_PASSWORD": "Root@1234", "MYSQL_DATABASE": "dev_factory",
    })
    assert s.database_url == "mysql+aiomysql://root:Root%401234@localhost:3306/dev_factory"


def test_db_config_path_quotes_the_password_the_same_way(monkeypatch):
    s = _settings_with(monkeypatch, db_config={
        "host": "localhost", "port": 3306, "username": "root",
        "password": base64.b64encode(b"Root@1234").decode(), "database": "dev_factory",
    }, env={})
    assert s.database_url == "mysql+aiomysql://root:Root%401234@localhost:3306/dev_factory"


def test_env_fallback_still_requires_a_password(monkeypatch):
    import pytest
    with pytest.raises(ValueError):
        _settings_with(monkeypatch, db_config={}, env={"MYSQL_HOST": "localhost"})
