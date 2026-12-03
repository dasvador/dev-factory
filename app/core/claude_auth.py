"""How the model CLIs authenticate — one switch, so moving from the subscription to an API key is a
setting, not a code change.

`FACTORY_CLAUDE_AUTH`:
- `auto` (default) — today's behaviour, unchanged: the host CLI uses what it is logged in with
  (the subscription, in the keychain); containers and the isolated PR reviewer read the
  `claude setup-token` file (`~/.factory/claude_oauth_token`) when their env carries no credential,
  and the reviewer prefers that file over an inherited `ANTHROPIC_API_KEY` (a stray key must not
  move the bill).
- `subscription` — the same, said explicitly.
- `api_key` — `ANTHROPIC_API_KEY` only: the token file is never read, the subscription's
  `CLAUDE_CODE_OAUTH_TOKEN*` are blanked for every model call (host CLIs, SDK, containers), and a rate-limit
  cooldown with no stated reset is short — a plan limit names the hour it lifts ("resets 9pm"),
  an API 429 does not and clears in seconds to minutes.

⚠️ What a switch alone does not do: the HOST CLI may still hold the subscription in the KEYCHAIN —
no env reaches that; with the key missing a host call can quietly fall back to it.
With `ANTHROPIC_API_KEY` set, a non-interactive run is expected to use the key — check it once
(one call, then the call's cost in /llm and the usage in the Anthropic console), or `claude
logout` on the host. And an API key has no plan ceiling: set a spend limit in the console.
"""
from __future__ import annotations

import os
from typing import List, Mapping, Optional

MODES = ("auto", "subscription", "api_key")
OAUTH_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN")
API_KEY_COOLDOWN_SECONDS = 60


def auth_mode(environ: Optional[Mapping[str, str]] = None) -> str:
    e = os.environ if environ is None else environ
    mode = (e.get("FACTORY_CLAUDE_AUTH") or "auto").strip().lower()
    return mode if mode in MODES else "auto"


def api_key_mode(environ: Optional[Mapping[str, str]] = None) -> bool:
    return auth_mode(environ) == "api_key"


def token_file_allowed(environ: Optional[Mapping[str, str]] = None) -> bool:
    """May a subscription token file stand in for a missing credential?"""
    return not api_key_mode(environ)


def subscription_blanks(environ: Optional[Mapping[str, str]] = None) -> dict:
    """In api_key mode, env entries that blank an inherited subscription token ({} otherwise).
    Merged last by every model call (`LlmCallHandle.cli_env`): the ticket PTY phases, the SDK
    executor and the rule reviewer inherit the factory's whole env, so dropping the token from an
    allowlist is not enough there — an empty value overrides what the child would inherit."""
    return {k: "" for k in OAUTH_ENV} if api_key_mode(environ) else {}


def problems(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    """What is wrong with the setting, for a startup warning (never raises)."""
    e = os.environ if environ is None else environ
    out = []
    raw = (e.get("FACTORY_CLAUDE_AUTH") or "").strip().lower()
    if raw and raw not in MODES:
        out.append(f"FACTORY_CLAUDE_AUTH={raw!r} is not one of {MODES} — using auto")
    if api_key_mode(e) and not (e.get("ANTHROPIC_API_KEY") or "").strip():
        out.append("FACTORY_CLAUDE_AUTH=api_key but ANTHROPIC_API_KEY is not set — model calls will fail "
                   "(or fall back to the host CLI's keychain login)")
    return out
