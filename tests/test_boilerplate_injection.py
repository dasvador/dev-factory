"""Tests for boilerplate_injection_service — runtime injection of verified
self-contained auth utils into a cloned web workspace.

See app/services/boilerplate_injection_service.py for the contract:
web-only, src/-layout required (Guard 1), auth-intent required (Guard 2),
copy-only-if-absent, best-effort (never raises).
"""

from pathlib import Path

from app.services.boilerplate_injection_service import (
    inject_boilerplate,
    INJECT_MANIFEST,
    _BOILERPLATE_DIR,
)


def _make_auth_web(tmp_path: Path) -> Path:
    """A web clone with a src/ layout AND an auth marker (next-auth dep)."""
    (tmp_path / "src").mkdir()
    (tmp_path / "package.json").write_text(
        '{"dependencies": {"next-auth": "^4.24.0"}}', encoding="utf-8"
    )
    return tmp_path


def test_manifest_sources_exist():
    """Every manifest source must actually exist under scripts/boilerplate/ —
    otherwise injection silently no-ops in production."""
    for src_rel in INJECT_MANIFEST.values():
        assert (_BOILERPLATE_DIR / src_rel).is_file(), f"missing boilerplate source: {src_rel}"


def test_non_web_is_noop(tmp_path):
    _make_auth_web(tmp_path)  # even with markers, non-web must skip
    assert inject_boilerplate(str(tmp_path), "api") == []
    assert inject_boilerplate(str(tmp_path), "mobile") == []
    assert not any((tmp_path / "src" / "lib").glob("*.ts")) if (tmp_path / "src" / "lib").exists() else True


def test_guard1_no_src_layout_skips(tmp_path):
    """No src/ directory → skip (would otherwise create orphan files)."""
    (tmp_path / "package.json").write_text('{"dependencies": {"next-auth": "^4"}}', encoding="utf-8")
    assert inject_boilerplate(str(tmp_path), "web") == []


def test_guard2_no_auth_intent_skips(tmp_path):
    """src/ exists but no auth marker → skip (don't pollute non-auth projects)."""
    (tmp_path / "src").mkdir()
    (tmp_path / "package.json").write_text('{"dependencies": {"next": "^14"}}', encoding="utf-8")
    assert inject_boilerplate(str(tmp_path), "web") == []


def test_auth_intent_via_next_auth_dep_injects_all(tmp_path):
    _make_auth_web(tmp_path)
    injected = inject_boilerplate(str(tmp_path), "web")
    assert set(injected) == set(INJECT_MANIFEST.keys())
    for rel in injected:
        assert (tmp_path / rel).is_file()


def test_auth_intent_via_existing_auth_dir(tmp_path):
    """An existing src/app/api/auth surface counts as auth intent (no package.json needed)."""
    (tmp_path / "src" / "app" / "api" / "auth").mkdir(parents=True)
    injected = inject_boilerplate(str(tmp_path), "web")
    assert set(injected) == set(INJECT_MANIFEST.keys())


def test_only_if_absent_preserves_existing(tmp_path):
    _make_auth_web(tmp_path)
    existing = tmp_path / "src" / "lib" / "password.ts"
    existing.parent.mkdir(parents=True)
    existing.write_text("CUSTOM PROJECT VERSION")

    injected = inject_boilerplate(str(tmp_path), "web")

    assert "src/lib/password.ts" not in injected  # not clobbered
    assert existing.read_text() == "CUSTOM PROJECT VERSION"
    assert "src/lib/auth/csrf.ts" in injected  # the others still come in


def test_idempotent_second_run(tmp_path):
    _make_auth_web(tmp_path)
    inject_boilerplate(str(tmp_path), "web")
    assert inject_boilerplate(str(tmp_path), "web") == []


def test_missing_working_dir_is_safe(tmp_path):
    """A non-existent working_dir must not raise — best-effort contract."""
    ghost = tmp_path / "does-not-exist"
    assert inject_boilerplate(str(ghost), "web") == []


def test_enum_like_project_type(tmp_path):
    """project_type may arrive as an enum with a .value — handle both."""
    _make_auth_web(tmp_path)

    class _PT:
        value = "web"

    injected = inject_boilerplate(str(tmp_path), _PT())
    assert set(injected) == set(INJECT_MANIFEST.keys())
