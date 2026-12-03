"""/health "required files" — only files the factory actually creates."""
from app.api import health


def test_the_never_created_constitution_does_not_degrade_health(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "DATA_DIR", tmp_path)
    (tmp_path / "app_settings.json").write_text("{}")
    (tmp_path / "admin_locks.json").write_text("{}")
    assert health._check_required_files() == {"status": "healthy"}


def test_a_missing_settings_file_still_degrades(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "DATA_DIR", tmp_path)
    (tmp_path / "app_settings.json").write_text("{}")
    assert health._check_required_files() == {"status": "unhealthy", "missing": ["admin_locks.json"]}
