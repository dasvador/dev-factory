"""Where the factory's own GitHub repositories live.

The WooDangTT organization is gone (2026-10-03): its repositories return 404 to the account the
factory runs as. The template every new web project branches from, and the factory's own repo
(docs), moved to the personal account. One place for those names — they were hardcoded in six.

`FACTORY_TEMPLATE_REPO_URL` overrides the template (scripts/push_boilerplate_to_template.py reads
the same variable with the same default — tests/test_repo_defaults.py pins them together).
"""
import os
from typing import Mapping, Optional

GITHUB_OWNER = "dasvador"
DEFAULT_TEMPLATE_REPO_URL = f"https://github.com/{GITHUB_OWNER}/project-default"
# TypeScript SPA + API template (api/ Fastify + web/ Vite React) — stacks ts_spa_api / ts_api
DEFAULT_TS_TEMPLATE_REPO_URL = f"https://github.com/{GITHUB_OWNER}/project-default-ts"
# Python API template (FastAPI) — stack py_api
DEFAULT_PY_TEMPLATE_REPO_URL = f"https://github.com/{GITHUB_OWNER}/project-default-py"
FACTORY_REPO = f"{GITHUB_OWNER}/dev-factory"


def template_repo_url(environ: Optional[Mapping[str, str]] = None) -> str:
    e = os.environ if environ is None else environ
    return (e.get("FACTORY_TEMPLATE_REPO_URL") or DEFAULT_TEMPLATE_REPO_URL).strip().rstrip("/")


def ts_template_repo_url(environ: Optional[Mapping[str, str]] = None) -> str:
    e = os.environ if environ is None else environ
    return (e.get("FACTORY_TS_TEMPLATE_REPO_URL") or DEFAULT_TS_TEMPLATE_REPO_URL).strip().rstrip("/")


def py_template_repo_url(environ: Optional[Mapping[str, str]] = None) -> str:
    e = os.environ if environ is None else environ
    return (e.get("FACTORY_PY_TEMPLATE_REPO_URL") or DEFAULT_PY_TEMPLATE_REPO_URL).strip().rstrip("/")


def template_for_stack(stack: Optional[str], environ: Optional[Mapping[str, str]] = None) -> str:
    """The template a new project of `stack` branches from (app/core/stacks.py)."""
    from app.core import stacks
    if stack == stacks.PY_API:
        return py_template_repo_url(environ)
    return ts_template_repo_url(environ) if stack in stacks.TS_STACKS else template_repo_url(environ)
