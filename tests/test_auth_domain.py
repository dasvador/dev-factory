"""Tests for the Google-login email domain gate (app.api.auth.is_email_allowed)
plus the defensive Authlib import that keeps the whole `app.api` package importable
when the optional `authlib` dependency is absent.
"""

import builtins
import importlib
import sys

import pytest
from fastapi import HTTPException

import app.api.auth as auth_module
from app.api.auth import is_email_allowed

DOMAIN = "example.com"


@pytest.mark.parametrize(
    "email, verified, expected",
    [
        # Allowed: verified email under the domain (case-insensitive, trimmed)
        ("alice@example.com", True, True),
        ("Alice@FACTORY3.XYZ", True, True),
        ("  bob@example.com  ", True, True),
        ("carol@example.com", "true", True),
        # Rejected: wrong domain
        ("eve@gmail.com", True, False),
        ("mallory@example.com.evil.com", True, False),
        ("notexample.com@gmail.com", True, False),
        # Rejected: unverified email
        ("alice@example.com", False, False),
        ("alice@example.com", "false", False),
        ("alice@example.com", None, False),
        # Rejected: empty / missing
        ("", True, False),
        (None, True, False),
    ],
)
def test_is_email_allowed(email, verified, expected):
    assert is_email_allowed(email, verified, DOMAIN) is expected


def test_an_empty_domain_admits_any_verified_google_account():
    assert is_email_allowed("alice@gmail.com", True, "") is True
    assert is_email_allowed("bob@example.com", "true", "") is True
    assert is_email_allowed("alice@gmail.com", False, "") is False       # still verified only
    assert is_email_allowed("alice@gmail.com", None, "") is False
    for bad in ("", "no-at-sign", "@gmail.com", "alice@"):
        assert is_email_allowed(bad, True, "") is False


def test_a_domain_is_matched_exactly_not_as_a_suffix():
    assert is_email_allowed("a@sub.example.com", True, DOMAIN) is False
    assert is_email_allowed("a@FACTORY3.XYZ", True, DOMAIN) is True


def _default_domain(env_value):
    """The configured domain in a fresh interpreter (no reload of the shared settings object)."""
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "ALLOWED_EMAIL_DOMAIN"}
    env.setdefault("MYSQL_PASSWORD", "dummy")
    if env_value is not None:
        env["ALLOWED_EMAIL_DOMAIN"] = env_value
    out = subprocess.run([sys.executable, "-c", "from app.core.config import settings; "
                          "print(repr(settings.allowed_email_domain))"],
                         capture_output=True, text=True, env=env, timeout=60)
    return out.stdout.strip()


def test_the_default_is_open():
    assert _default_domain(None) == "''"
    assert _default_domain("example.com") == "'example.com'"


@pytest.mark.parametrize("domain,expect_hd", [("", None), ("example.com", "example.com")])
def test_the_hd_hint_is_sent_only_with_a_domain(monkeypatch, domain, expect_hd):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from app.api import auth

    if auth.oauth is None:
        pytest.skip("authlib not installed")
    redirect = AsyncMock(return_value="ok")
    monkeypatch.setattr(auth, "oauth", MagicMock(google=MagicMock(authorize_redirect=redirect)))
    monkeypatch.setattr(auth.settings, "allowed_email_domain", domain)
    request = MagicMock(session={}, query_params={})
    asyncio.run(auth.auth_google(request))
    assert redirect.await_args.kwargs.get("hd") == expect_hd
    assert redirect.await_args.kwargs["prompt"] == "select_account"


# ── Authlib is optional at import time ────────────────────────────────────────
# Ticket #3156: `app/api/__init__.py` imports this router eagerly, so a hard
# `from authlib... import OAuth` made the ENTIRE `app.api` package unimportable on an
# interpreter without the package — 7 unrelated test modules died at COLLECTION with
# `ModuleNotFoundError: No module named 'authlib'`. The module must degrade to
# "OAuth routes 503" instead of taking the application down with it.


def _reload_auth_without_authlib():
    """Re-import app.api.auth with every `authlib` import failing.

    Returns the freshly executed module; the caller must restore the original.
    """
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "authlib" or name.startswith("authlib."):
            raise ImportError("No module named 'authlib'")
        return real_import(name, *args, **kwargs)

    cached_authlib = {k: v for k, v in sys.modules.items() if k.split(".")[0] == "authlib"}
    for key in cached_authlib:
        del sys.modules[key]
    sys.modules.pop("app.api.auth", None)
    builtins.__import__ = fake_import
    try:
        return importlib.import_module("app.api.auth")
    finally:
        builtins.__import__ = real_import
        sys.modules.update(cached_authlib)


@pytest.fixture
def auth_without_authlib():
    """app.api.auth as it behaves on an interpreter that has no authlib."""
    original = sys.modules.get("app.api.auth")
    try:
        yield _reload_auth_without_authlib()
    finally:
        # Put the real module back for every other test in the session.
        if original is not None:
            sys.modules["app.api.auth"] = original
            api_pkg = sys.modules.get("app.api")
            if api_pkg is not None:
                api_pkg.auth = original
        else:  # pragma: no cover - app.api.auth is imported at module scope above
            sys.modules.pop("app.api.auth", None)


def test_module_imports_when_authlib_is_missing(auth_without_authlib):
    """The import itself must not raise — that is the whole point."""
    assert auth_without_authlib.oauth is None
    assert auth_without_authlib.oauth_available() is False
    assert auth_without_authlib.router is not None


def test_domain_gate_still_works_without_authlib(auth_without_authlib):
    """The pure-logic surface other tests import stays usable."""
    assert auth_without_authlib.is_email_allowed("alice@example.com", True, DOMAIN) is True
    assert auth_without_authlib.is_email_allowed("eve@gmail.com", True, DOMAIN) is False


def test_require_oauth_raises_503_without_authlib(auth_without_authlib):
    """Failure happens at the point of USE, with an actionable status."""
    with pytest.raises(HTTPException) as exc:
        auth_without_authlib._require_oauth()
    assert exc.value.status_code == 503
    assert "authlib" in str(exc.value.detail).lower()


def test_oauth_available_matches_module_state():
    """Whatever this environment has installed, the flag reports it honestly."""
    assert auth_module.oauth_available() is (auth_module.oauth is not None)



# ── Local login: a browser on this machine skips Google in local mode ─────────

def _req(host="127.0.0.1", headers=None, query=None):
    from types import SimpleNamespace

    return SimpleNamespace(client=SimpleNamespace(host=host) if host else None, headers=headers or {},
                           session={}, query_params=query or {})


LOCAL = {"CD_MODE": "local"}


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_a_loopback_browser_in_local_mode_skips_google(host):
    from app.api.auth import local_login_allowed

    assert local_login_allowed(_req(host), LOCAL) is True


@pytest.mark.parametrize("req,env", [
    (_req("192.168.0.7"), LOCAL),                                         # another machine
    (_req("127.0.0.1", {"x-forwarded-for": "127.0.0.1"}), LOCAL),         # spoofable via run.py's proxy trust
    (_req("127.0.0.1", {"forwarded": "for=127.0.0.1"}), LOCAL),
    (_req("127.0.0.1", {"x-real-ip": "127.0.0.1"}), LOCAL),
    (_req(None), LOCAL),
    (_req("127.0.0.1"), {"CD_MODE": "local", "FACTORY_LOCAL_LOGIN": "off"}),
    (_req("127.0.0.1"), {}),                                              # Coolify mode: auto = off
])
def test_everything_else_still_needs_google(req, env):
    from app.api.auth import local_login_allowed

    assert local_login_allowed(req, env) is False


def test_on_forces_it_even_outside_local_mode():
    from app.api.auth import local_login_allowed

    assert local_login_allowed(_req("127.0.0.1"), {"FACTORY_LOCAL_LOGIN": "on"}) is True
    assert local_login_allowed(_req("10.0.0.2"), {"FACTORY_LOCAL_LOGIN": "on"}) is False


def test_the_login_route_signs_in_the_local_user_without_oauth(monkeypatch):
    import asyncio

    from app.api import auth

    monkeypatch.setenv("CD_MODE", "local")
    monkeypatch.delenv("FACTORY_LOCAL_LOGIN", raising=False)
    monkeypatch.setattr(auth, "_require_oauth", lambda: pytest.fail("Google was contacted"))
    req = _req(query={"next": "/chat"})
    resp = asyncio.run(auth.auth_google(req))
    assert resp.status_code == 302 and resp.headers["location"] == "/chat"
    assert req.session["user"]["google_sub"] == "local-dev"


@pytest.mark.parametrize("nxt", ["https://evil.example/", "//evil.example/x", "javascript:alert(1)"])
def test_the_local_login_never_redirects_off_site(monkeypatch, nxt):
    import asyncio

    from app.api import auth

    monkeypatch.setenv("CD_MODE", "local")
    resp = asyncio.run(auth.auth_google(_req(query={"next": nxt})))
    assert resp.headers["location"] == "/chat"
