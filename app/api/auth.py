"""Google OAuth login (Authlib) — Step 1: gate only the /chat page.

Flow:
  /auth/google          -> redirect to Google's consent screen
  /auth/google/callback -> exchange code, verify the email domain, set session
  /auth/logout          -> clear session

Any verified Google email is accepted — unless `ALLOWED_EMAIL_DOMAIN` is set, then only
`@{that domain}` (it used to default to example.com; the org is gone, the default is now open).
The check is isolated in `is_email_allowed()` so it can be unit-tested without a live OAuth
round-trip.

⚠️ **Authlib is imported defensively.** `app/api/__init__.py` imports this router
eagerly, so a hard `import authlib` at module scope makes the ENTIRE `app.api`
package unimportable when the running interpreter lacks the package — which is
exactly how one missing optional dependency turned into 7 pytest collection
errors (`ModuleNotFoundError: No module named 'authlib'`) across modules that
have nothing to do with login. `api_dev_guide.md` says the same thing for
config/secrets: never raise at import time, warn at module level and check at
the point of use. So a missing Authlib degrades to "OAuth routes return 503"
instead of "the whole application fails to import".
"""

import logging

try:  # optional at import time — see the module docstring
    from authlib.integrations.starlette_client import OAuth
except ImportError as _authlib_err:
    OAuth = None
    _AUTHLIB_IMPORT_ERROR: object = _authlib_err
else:
    _AUTHLIB_IMPORT_ERROR = None

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from app.core.config import settings
from app.models import async_session_maker, AdminUser


def current_user(request: Request) -> dict:
    """Return the logged-in user dict ({email,name,picture,google_sub}) or 401."""
    user = request.session.get("user")
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def current_user_sub(request: Request) -> str:
    """Return the logged-in user's stable Google sub, or 401 if not logged in."""
    sub = (request.session.get("user") or {}).get("google_sub")
    if not sub:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return sub

logger = logging.getLogger(__name__)
router = APIRouter(tags=["auth"])

GOOGLE_METADATA_URL = "https://accounts.google.com/.well-known/openid-configuration"

if OAuth is not None:
    oauth = OAuth()
    oauth.register(
        name="google",
        server_metadata_url=GOOGLE_METADATA_URL,
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret,
        client_kwargs={"scope": "openid email profile"},
    )
else:
    oauth = None
    logger.warning(
        "Authlib is not installed (%s) — Google OAuth routes are disabled and will "
        "return 503. Install it with `pip install -r requirements.txt`.",
        _AUTHLIB_IMPORT_ERROR,
    )


def oauth_available() -> bool:
    """True when Authlib was importable and the Google client is registered."""
    return oauth is not None


def _require_oauth() -> None:
    """Fail at the point of USE, not at import time (see the module docstring)."""
    if oauth is None:
        raise HTTPException(
            status_code=503,
            detail="Google OAuth is unavailable: the 'authlib' package is not installed.",
        )


def is_email_allowed(email: str, email_verified, allowed_domain: str) -> bool:
    """True for a verified email — under `allowed_domain` when one is set, any domain when it
    is empty.

    `email_verified` may arrive as a bool or the string "true"/"false"
    depending on the IdP, so coerce defensively.
    """
    if not email:
        return False
    if isinstance(email_verified, str):
        verified = email_verified.strip().lower() == "true"
    else:
        verified = bool(email_verified)
    if not verified:
        return False
    email = email.strip().lower()
    local, at, host = email.rpartition("@")
    if not at or not local or not host:
        return False
    domain = (allowed_domain or "").strip().lower()
    if not domain:
        return True                     # open: any verified Google account
    return host == domain


LOCAL_USER = {"email": "local@localhost", "name": "로컬 사용자", "picture": "", "google_sub": "local-dev"}
_LOOPBACK = frozenset({"127.0.0.1", "::1"})
_FORWARD_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded")


def local_login_allowed(request: Request, environ=None) -> bool:
    """Local mode: a browser on THIS machine skips Google (the old Workspace org — and with it
    the OAuth client's "internal only" consent screen — is gone).

    `FACTORY_LOCAL_LOGIN`: `auto` (default) = on when Coolify is off (CD_MODE=local), `on`, `off`.
    Only a loopback peer, and only when the request carries NO forwarding header: run.py trusts
    X-Forwarded-For from anyone (`forwarded_allow_ips="*"`), so a LAN client could otherwise
    claim 127.0.0.1 and walk in."""
    import os

    from app.services.deploy_mode import coolify_enabled

    e = os.environ if environ is None else environ
    mode = (e.get("FACTORY_LOCAL_LOGIN") or "auto").strip().lower()
    if mode == "off" or (mode == "auto" and coolify_enabled(e)):
        return False
    return is_local_request(request)


def is_local_request(request: Request) -> bool:
    """A browser on THIS machine: a loopback peer with no forwarding header (run.py trusts
    X-Forwarded-For from anyone, so a header-carrying request is never taken as local)."""
    if any(request.headers.get(h) for h in _FORWARD_HEADERS):
        return False
    host = getattr(request.client, "host", None) if request.client else None
    return host in _LOOPBACK


@router.get("/auth/google")
async def auth_google(request: Request):
    """Kick off the OAuth flow, remembering where to return afterwards — or, for a local
    browser in local mode, sign in as the local user right away (`local_login_allowed`)."""
    next_url = request.query_params.get("next", "/chat")
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = "/chat"                     # never an off-site redirect
    if local_login_allowed(request):
        request.session["user"] = dict(LOCAL_USER)
        logger.info("Login OK (local, no Google): %s", LOCAL_USER["email"])
        return RedirectResponse(next_url, status_code=302)
    _require_oauth()
    request.session["auth_next"] = next_url
    # `hd` hints Google to pre-select the workspace domain (still re-checked server-side) —
    # only when a domain is configured. `prompt=select_account` always shows the account
    # chooser, so a user can pick a different account instead of being silently signed in.
    extra = {"hd": settings.allowed_email_domain} if settings.allowed_email_domain else {}
    return await oauth.google.authorize_redirect(
        request,
        settings.google_redirect_uri,
        prompt="select_account",
        **extra,
    )


async def _record_admin_user(sub: str, email: str) -> None:
    """Upsert the logged-in Google account into admin_users (best-effort).

    Keyed on the stable Google `sub`. Recording must never block login, so any
    DB error is logged and swallowed.
    """
    if not sub:
        return
    try:
        async with async_session_maker() as db:
            existing = (
                await db.execute(select(AdminUser).where(AdminUser.google_sub == sub))
            ).scalars().first()
            if existing is None:
                db.add(AdminUser(google_sub=sub, email=email))
            elif existing.email != email:
                existing.email = email  # keep email current if it changed
            await db.commit()
    except Exception as e:
        logger.warning(f"admin_users upsert failed for sub={sub!r}: {e}")


@router.get("/auth/google/callback")
async def auth_google_callback(request: Request):
    """Exchange the code, enforce the domain, and establish the session."""
    if oauth is None:
        logger.warning("OAuth callback hit but Authlib is not installed")
        request.session.clear()
        return RedirectResponse("/chat?error=oauth", status_code=302)
    try:
        token = await oauth.google.authorize_access_token(request)
    except Exception as e:
        logger.warning(f"OAuth callback failed: {e}")
        request.session.clear()  # drop stale _state_google_* so the next attempt is clean
        return RedirectResponse("/chat?error=oauth", status_code=302)

    userinfo = token.get("userinfo") or {}
    email = userinfo.get("email", "")

    if not is_email_allowed(email, userinfo.get("email_verified"), settings.allowed_email_domain):
        logger.info(f"Login rejected (domain/verify): {email!r}")
        request.session.clear()  # drop stale _state_google_* so the next attempt is clean
        return RedirectResponse("/chat?error=domain", status_code=302)

    await _record_admin_user(userinfo.get("sub", ""), email)

    request.session["user"] = {
        "email": email,
        "name": userinfo.get("name", email),
        "picture": userinfo.get("picture", ""),
        # Stable Google account id — used to scope conversations to the owner.
        "google_sub": userinfo.get("sub", ""),
    }
    next_url = request.session.pop("auth_next", "/chat")
    logger.info(f"Login OK: {email}")
    return RedirectResponse(next_url, status_code=302)


@router.get("/auth/logout")
async def auth_logout(request: Request):
    request.session.pop("user", None)
    request.session.pop("auth_next", None)
    # Send to the main page, NOT /chat — the latter would immediately
    # bounce a logged-out user back into the Google login flow.
    return RedirectResponse("/", status_code=302)
