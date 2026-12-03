"""One answer to "are we deploying through Coolify/AWS, or locally?" (`CD_MODE`).

`CD_MODE=local` already made `post_commit_pipeline` deploy tickets with
`local_deploy_service` instead of Coolify. But that was the only reader of the
switch: the browser-test scheduler, the prod health monitor, deploy warm-up, deploy
keys and project deletion kept calling Coolify (and the shared dev box) regardless
of mode. On a machine without the AWS side (2026-09-24: alpha is gone), every one of
those calls is a TCP connect to a host that never answers — a 30s timeout per call,
which is what made the test suite look hung under VPN.

So the switch is read from here, in one place, and every Coolify-touching entry
point asks `coolify_enabled()` before doing anything:

- `CoolifyService._request` refuses immediately (`CoolifyDisabledError`), so no
  code path can reach the network by accident.
- The scheduler does not register the Coolify-only job (prod health).
- The browser test does not ask Coolify in local mode — it tests the local deployments
  instead (`browser_test_target()`).
- `deploy_warmup_service.spawn_warmup`,
  `deploy_key_service.ensure_deploy_key` and the project-delete cleanup skip with
  a log line instead of failing.

`FACTORY_COOLIFY_ENABLED=true|false` overrides the derived value (e.g. local deploy
of tickets but still talking to a reachable Coolify), and is otherwise unset.
"""
from __future__ import annotations

import logging
import os
from typing import Mapping, Optional

logger = logging.getLogger(__name__)

MODES = ("local", "remote")
DEFAULT_MODE = "remote"


class CoolifyDisabledError(RuntimeError):
    """Raised by CoolifyService when Coolify is switched off for this process."""


def deploy_mode(environ: Optional[Mapping[str, str]] = None) -> str:
    e = os.environ if environ is None else environ
    mode = (e.get("CD_MODE") or DEFAULT_MODE).strip().lower()
    if mode not in MODES:
        logger.warning("[DeployMode] unknown CD_MODE=%r — using %s", mode, DEFAULT_MODE)
        return DEFAULT_MODE
    return mode


def coolify_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    e = os.environ if environ is None else environ
    override = (e.get("FACTORY_COOLIFY_ENABLED") or "").strip().lower()
    if override in ("1", "true", "yes", "on"):
        return True
    if override in ("0", "false", "no", "off"):
        return False
    return deploy_mode(e) != "local"


def browser_test_target(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Where the dev apps the browser test checks live.

    Follows where tickets are DEPLOYED, not whether Coolify is reachable: in local mode the
    pipeline deploys with `local_deploy_service`, so those apps are the targets (`"local"`) —
    even with `FACTORY_COOLIFY_ENABLED=true`, a Coolify dev app is not what the ticket just built.
    `"coolify"` in remote mode, None when remote mode has Coolify switched off.
    """
    if deploy_mode(environ) == "local":
        return "local"
    return "coolify" if coolify_enabled(environ) else None


def disabled_reason() -> str:
    return "Coolify disabled (CD_MODE=local / FACTORY_COOLIFY_ENABLED=false)"
