# Python API Guide (FastAPI)

Rules for **API-only Python** projects built from `dasvador/project-default-py`: FastAPI, MySQL
through `aiomysql`, tests with pytest. There are no web screens in this repository.

## 1. Layout and pre-built files (import them — do not recreate)

```
app/main.py               create_app() — every router is included with prefix="/api"
app/db.py                 init_db() / ensure_schema() / get_pool() — tables go in _do_init()
app/routes/health.py      GET /api/health — PRE-BUILT, do not modify or delete
app/security/password.py  hash_password / verify_password (scrypt)
app/logger.py             logger
tests/                    pytest — TestClient(create_app())
start.sh                  how the deploy starts the app (PORT, DB_* injected; PYTHON = project venv)
requirements.txt          runtime packages; requirements-dev.txt — test packages
```

- **Every API lives under `/api`.** Add `app/routes/<resource>.py` with an `APIRouter()` and
  include it in `create_app()` with `prefix="/api"` (the comment marks the spot).
- The deploy creates a virtualenv in the repo (`.venv`), installs `requirements.txt` and runs
  `start.sh` — one process, one port. Do not change `start.sh`'s contract, add a second server or
  a process manager. A new package goes in `requirements.txt` with a version range.

## 2. Request validation — Pydantic models on every input (MANDATORY)

```python
from pydantic import BaseModel, Field

class TodoIn(BaseModel):
    model_config = {"extra": "forbid"}
    title: str = Field(min_length=1, max_length=200)
    due_date: date | None = None

@router.post("/todos", status_code=201)
async def create_todo(body: TodoIn): ...
```

- Path ids are typed (`todo_id: int = Path(ge=1)`). List endpoints take `limit` (default 20,
  **maximum 100**) and `offset`; never return an unbounded table.

## 3. Database

- `pool = await db.get_pool()`; `async with pool.acquire() as conn, conn.cursor() as cur:`.
  Create tables in `_do_init()` with `CREATE TABLE IF NOT EXISTS …`; there is no migration tool.
- **Never hardcode or default the schema name** — DB_NAME only (see the comment in `db.py`).
- Parameterized queries only (`%s` placeholders with an args tuple). Never format request values
  into SQL; for a dynamic `ORDER BY`, map the value through a fixed allowlist.
- The pool is autocommit. For a multi-statement write: `await conn.begin()`, then
  `await conn.commit()` / `await conn.rollback()` in `except`.
- `utf8mb4` everywhere.

## 4. Responses and errors

- JSON bodies with snake_case fields, ISO-8601 timestamps.
- Raise `HTTPException(status_code=…, detail="<message for the client>")` for 400/401/403/404/409;
  validation errors are FastAPI's 422. Unexpected errors are turned into a generic 500 by the
  handler in `create_app()` — never return a traceback or SQL error text.

## 5. Authentication (only when the ticket asks for it)

- Passwords: `hash_password` / `verify_password` from `app/security/password.py`.
- Mobile clients (a Flutter app connected to this API): a bearer token in the `Authorization`
  header, stored hashed server-side with an expiry, checked in a FastAPI dependency
  (`Depends(current_user)`) shared by the protected routes — not copied into each handler.
- Never put secrets in code or responses; configuration comes from environment variables
  (`PORT`, `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME` are injected by the deploy).

## 6. Cache policy

Do NOT add any caching layer unless the ticket explicitly asks for it.

## 7. CORS

A native Flutter app does not need CORS — do not enable it. If a ticket needs a web origin, allow
exactly that origin with `CORSMiddleware`.

## 8. Tests

- Write pytest tests with `TestClient(create_app())`; monkeypatch `app.db.init_db` / `get_pool`
  for unit tests. Do not add Jest or any Node tooling.
- **Do not create a virtualenv, run pip, or run the tests in this environment** (the unit test
  guide's rule). After your commit the factory's CI makes the project's `.venv`, installs
  `requirements.txt` + `requirements-dev.txt`, runs `pytest` and `compileall` — a failure there
  comes back as a bug ticket. Keep every import resolvable from those two files.
