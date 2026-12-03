"""A mobile ticket whose connected backend is a TypeScript SPA + API / API-only repo is told the
server lives in api/ (the repo root also holds web/ screens)."""
import sys

from app.services.claude_service import ClaudeService  # noqa: F401

cs = sys.modules["app.services.claude_service"]


def test_ts_backend_gets_the_note(tmp_path):
    (tmp_path / "api" / "src" / "routes").mkdir(parents=True)
    note = cs._ts_backend_note(str(tmp_path))
    assert "api/src/routes/" in note and "`web/`" in note


def test_other_backends_get_nothing(tmp_path):
    (tmp_path / "app").mkdir()
    assert cs._ts_backend_note(str(tmp_path)) == ""
    assert cs._ts_backend_note(None) == ""
    assert cs._ts_backend_note(str(tmp_path / "missing")) == ""


def test_the_note_follows_the_api_reference_line():
    import ast
    from pathlib import Path
    src = Path(cs.__file__).read_text()
    i = src.index('dir_info += f"\\n- Reference directory (API, READ-ONLY)')
    assert "_ts_backend_note(connected_working_directory)" in src[i:i + 300]
