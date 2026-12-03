"""What a project is built with — the `projects.stack` column.

`project_type` (web / api / mobile) says what kind of thing a project is; `stack` says which
template, guides, build and start commands it uses. Until 2026-10-08 every `web` project was
Next.js and the code branched on `project_type == "web"` for Next.js-only behaviour; a web
project can now also be a TypeScript SPA + API, so Next.js-only behaviour goes by the stack.

| stack        | project_type | template                     | layout                          |
|--------------|--------------|------------------------------|---------------------------------|
| `nextjs`     | web          | dasvador/project-default     | Next.js App Router, one app     |
| `ts_spa_api` | web          | dasvador/project-default-ts  | `api/` Fastify + `web/` Vite SPA |
| `ts_api`     | api          | project-default-ts, `web/` removed at creation | `api/` only   |
| `py_api`     | api          | dasvador/project-default-py  | FastAPI `app/`, project venv    |

A NULL stack is a project registered before the column (or an existing repo registered
as is): `effective_stack` reads it as the type's legacy meaning — web = Next.js, mobile =
Flutter, api = "unspecified" (any language; the factory itself is a Python api project).
"""
from typing import Optional

NEXTJS = "nextjs"
TS_SPA_API = "ts_spa_api"
TS_API = "ts_api"
PY_API = "py_api"
FLUTTER = "flutter"
API_UNSPECIFIED = "api"

# stacks a project can be CREATED with (template-backed), and the type each one implies
CREATABLE = {NEXTJS: "web", TS_SPA_API: "web", TS_API: "api", PY_API: "api"}
TS_STACKS = (TS_SPA_API, TS_API)
# API-only stacks: what "API 만" offers, by language
API_ONLY = (TS_API, PY_API)

_LEGACY = {"web": NEXTJS, "mobile": FLUTTER, "api": API_UNSPECIFIED}


def _type_value(project_type) -> str:
    return str(getattr(project_type, "value", project_type) or "")


def effective_stack(project_type, stack: Optional[str]) -> str:
    """The stack to act on: the stored one, else the type's legacy meaning."""
    s = (stack or "").strip()
    return s or _LEGACY.get(_type_value(project_type), API_UNSPECIFIED)


def of(project) -> str:
    return effective_stack(getattr(project, "project_type", None), getattr(project, "stack", None))


def is_nextjs(project) -> bool:
    return of(project) == NEXTJS


def resolve_creation(project_type, stack: Optional[str], web_screens: bool = True) -> tuple:
    """(project_type, stack) for a NEW project from the create form.

    The form offers 웹앱(nextjs) / SPA + API(ts_spa_api) with a "웹 화면 제외" option, which
    makes it API-only (ts_api, type api). A mobile project keeps the old behaviour (no stack).
    Raises ValueError for a combination that cannot be created.
    """
    t = _type_value(project_type)
    s = (stack or "").strip() or None
    if t not in ("web", "api", "mobile"):
        raise ValueError(f"알 수 없는 프로젝트 타입: {t!r}")
    if t == "mobile":
        if s:
            raise ValueError("mobile 프로젝트는 스택을 고르지 않습니다")
        return "mobile", None
    if s is None:
        s = NEXTJS if t == "web" else None
    if s is None:
        raise ValueError("새 api 프로젝트는 스택을 골라야 합니다(SPA + API 에서 '웹 화면 제외')")
    if s not in CREATABLE:
        raise ValueError(f"알 수 없는 스택: {s}")
    if not web_screens:
        if s not in TS_STACKS and s != PY_API:
            raise ValueError("'웹 화면 제외' 는 SPA + API 에서만 고를 수 있습니다")
        if s in TS_STACKS:
            s = TS_API
    if CREATABLE[s] != t and not (s in API_ONLY and t == "web" and (s == TS_API or not web_screens)):
        # the only type change allowed is the one the user asked for: web without its screens
        raise ValueError(f"{t} 타입으로는 {s} 스택을 만들 수 없습니다")
    return CREATABLE[s], s


def base_python() -> str:
    """The interpreter a project's own `.venv` is made from: the BASE python behind the factory's
    venv, not the venv's python — a project venv made from the factory venv's python points at it
    and dies when the factory venv is rebuilt (review). Falls back to the running interpreter."""
    import os
    import sys
    candidate = os.path.join(sys.base_prefix, "bin", "python%d.%d" % sys.version_info[:2])
    return candidate if os.path.exists(candidate) else sys.executable
