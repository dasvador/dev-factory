# API Development Guide

This guide provides essential rules and best practices for API development in this project.

## Cache Usage Policy

**CRITICAL RULE: Do NOT use cache unless explicitly requested by the user.**

- ❌ **Default**: Do NOT add any caching layer without explicit user request — this includes Redis/Memcached/in-memory caches, response caching, query-result caching, and cache decorators or middleware
- ✅ **Exception**: ONLY when the user explicitly requests caching functionality — get confirmation FIRST before implementing any caching mechanism; otherwise prefer direct data access

### Why This Rule Exists
- Caching adds complexity and potential bugs (stale data; cache invalidation is one of the hardest problems in computer science)
- Direct data access is simpler, more maintainable, and easier to debug
- Performance optimization should be done only when needed, not preemptively

### Example: Wrong Approach ❌
```python
# DO NOT do this without user request
@cache.memoize(timeout=300)
def get_user_data(user_id):
    return db.query(User).filter_by(id=user_id).first()
```

### Example: Correct Approach ✅
```python
# Simple, direct data access
def get_user_data(user_id):
    return db.query(User).filter_by(id=user_id).first()
```

---

## Project Scripts (MANDATORY)

### Required Scripts in `scripts/` Directory

All API projects must include the following scripts in the `scripts/` directory:
- `start.sh`: Start the API server
- `stop.sh`: Stop the API server
- `restart.sh`: Restart the API server

### Script Requirements

1. **Port Configuration**:
   - start.sh and restart.sh **require** port as parameter (no defaults)
   - stop.sh does **not** take port parameter (uses PID file)
2. **🚨 Background Execution (CRITICAL)**:
   - **ALL processes (FE/BE/API) MUST run in background mode** using `&` at end of command
   - **Applies to all servers**: Web servers, API servers, frontend, backend - everything
   - Without `&`, terminal will block and Ctrl+C will kill the process
   - PID saved to `.server.pid` for stop.sh to use
   - Log output redirected to file (`>> logs/server.log 2>&1 &`)
3. **Dependencies**: Scripts must check if dependencies are installed and auto-install if not present
4. **.gitignore**: Add `.server.pid` and `logs/` to `.gitignore`

---

### Example Scripts for Python API (FastAPI/Flask)

#### scripts/start.sh

```bash
#!/bin/bash

# Port must be provided as a parameter
if [ -z "$1" ]; then
  echo "Error: PORT is required"
  echo "Usage: $0 <PORT>"
  echo "Example: $0 8000"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
LOG_DIR="$PROJECT_DIR/logs"
PID_FILE="$PROJECT_DIR/.server.pid"

PORT=$1

# Check if already running
if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE")
    if ps -p "$OLD_PID" > /dev/null 2>&1; then
        echo "Error: Server is already running (PID: $OLD_PID)"
        exit 1
    fi
    rm -f "$PID_FILE"
fi

echo "Starting API server on port $PORT..."

# Check if virtual environment exists
if [ ! -d "$PROJECT_DIR/venv" ]; then
  echo "Virtual environment not found. Creating..."
  cd "$PROJECT_DIR" && python3 -m venv venv
fi

# Activate virtual environment
source "$PROJECT_DIR/venv/bin/activate"

# Check if dependencies are installed
if [ ! -f "$PROJECT_DIR/venv/installed.flag" ]; then
  echo "Installing dependencies..."
  pip install -r "$PROJECT_DIR/requirements.txt"
  touch "$PROJECT_DIR/venv/installed.flag"
fi

# Create log directory
mkdir -p "$LOG_DIR"

cd "$PROJECT_DIR"

# 🚨 CRITICAL: Run in BACKGROUND mode (& at end) — see rule above
uvicorn app.main:app --host 0.0.0.0 --port $PORT >> "$LOG_DIR/server.log" 2>&1 &
SERVER_PID=$!

# Save PID for stop.sh to use
echo "$SERVER_PID" > "$PID_FILE"

echo "API server started (PID: $SERVER_PID, Port: $PORT)"
echo "Log file: $LOG_DIR/server.log"
```

#### scripts/stop.sh

```bash
#!/bin/bash

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
PID_FILE="$PROJECT_DIR/.server.pid"

echo "Stopping API server..."

if [ -f "$PID_FILE" ]; then
    PID=$(cat "$PID_FILE")

    if ps -p "$PID" > /dev/null 2>&1; then
        kill -TERM "$PID" 2>/dev/null
        echo "API server stopped (PID: $PID)"
    fi

    rm -f "$PID_FILE"
else
    echo "No server running"
fi
```

#### scripts/restart.sh

```bash
#!/bin/bash

# Port validation is handled by start.sh below — no need to duplicate the check here

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "Restarting API server on port $1..."

# Stop the server
"$SCRIPT_DIR/stop.sh"

# Wait a moment
sleep 2

# Start the server
"$SCRIPT_DIR/start.sh" "$@"
```

### Usage

```bash
# Start with a port (e.g. 8000)
./scripts/start.sh 8000

# Stop server (no parameters needed)
./scripts/stop.sh

# Restart with a port (e.g. 8000)
./scripts/restart.sh 8000
```

### Set Execute Permissions

```bash
chmod +x scripts/start.sh
chmod +x scripts/stop.sh
chmod +x scripts/restart.sh
```

---

### Example Scripts for Node.js API (Express)

Use the Python `start.sh` template above, replacing only the **dependency check** and **launch command** sections:

```bash
# Replace the venv block with node_modules check:
if [ ! -d "$PROJECT_DIR/node_modules" ]; then
  echo "Dependencies not found. Installing..."
  cd "$PROJECT_DIR" && npm install
fi

# Replace the uvicorn launch line with:
# 🚨 CRITICAL: Run in BACKGROUND mode (& at end) — see rule above
PORT=$PORT node server.js >> "$LOG_DIR/server.log" 2>&1 &
SERVER_PID=$!
echo "$SERVER_PID" > "$PID_FILE"
```

All other parts (port validation, PID check, log dir, save PID, echo) are identical. `stop.sh` and `restart.sh` are also identical to the Python examples — reuse them as-is.

---

## Additional API Development Rules

### 🔴 CRITICAL - Use AsyncOpenAI in async Python endpoints (MANDATORY)

> 🔴 **Recurring Bug (Ticket #988):** Using the synchronous `OpenAI` client inside `async def` endpoints blocks the FastAPI event loop for 10-30 seconds per AI request, freezing ALL concurrent API requests. This causes request timeouts and cascading server errors.

```python
# ❌ WRONG: Synchronous OpenAI client in async endpoint — blocks event loop
from openai import OpenAI

async def analyze_image(image_data: bytes):
    client = OpenAI(api_key=OPENAI_API_KEY)
    response = client.chat.completions.create(...)  # Blocks for 10-30s!
    return response

# ✅ CORRECT: Use AsyncOpenAI with await
from openai import AsyncOpenAI

async def analyze_image(image_data: bytes):
    client = AsyncOpenAI(api_key=OPENAI_API_KEY)
    response = await client.chat.completions.create(...)  # Non-blocking
    return response
```

**Rules:**
1. When updating tests, mock `openai.AsyncOpenAI` (not `openai.OpenAI`) and use `AsyncMock`

---

### 🔴 CRITICAL - Python 3.9 Compatibility: Use Optional[str] Instead of str | None (MANDATORY)

> 🔴 **Recurring Bug (Tickets #957, #964, #965 — 3 cascading failures):** Using `str | None` syntax (Python 3.10+) in Pydantic v2 models on Python 3.9 causes `TypeError: unsupported operand type(s) for |: 'type' and 'NoneType'`. Even `from __future__ import annotations` does NOT fix this because Pydantic v2 evaluates type annotations at runtime with its own mechanism.

```python
# ❌ WRONG: str | None syntax — fails on Python 3.9 with Pydantic v2
class UserResponse(BaseModel):
    name: str
    email: str | None = None  # TypeError on Python 3.9!

# ❌ WRONG: __future__ annotations does NOT fix Pydantic v2
from __future__ import annotations
class UserResponse(BaseModel):
    email: str | None = None  # Still fails! Pydantic evaluates at runtime

# ✅ CORRECT: Use typing.Optional
from typing import Optional
class UserResponse(BaseModel):
    name: str
    email: Optional[str] = None  # Works on Python 3.9+
```

**Rules:**
1. Apply to ALL schema files (not just the one that failed)

---

### 🔴 CRITICAL - Environment Variables: Secrets & Config Handling (MANDATORY)

> 🔴 **Recurring Bug (Tickets #972, #976, #960, #974 — hardcoded secrets + 30+ test errors):** Two related failure modes keep recurring around environment-variable secrets: (1) production code hardcodes API keys, or crashes the whole server via `raise ValueError` when a key is missing at import time; (2) test setup uses `os.environ.setdefault(...)` in `conftest.py`, which does NOT override existing empty/wrong values — if the CI environment has `JWT_SECRET_KEY=""`, `setdefault` keeps the empty string, causing `JWKError` in all auth-dependent tests.

> **Note**: The OpenAI API key is an exception — it follows `ai_api_guide.md` rules (hardcoded per guide). The rules below apply to all OTHER keys: `JWT_SECRET_KEY`, third-party API keys, etc.

#### Application Code: Never Hardcode, Never Crash on Missing Key

```python
# ❌ WRONG: Hardcoded secret
JWT_SECRET_KEY = "super-secret-key"

# ❌ WRONG: Raise at module import time — crashes server
JWT_SECRET_KEY = os.environ.get("JWT_SECRET_KEY")
if not JWT_SECRET_KEY:
    raise ValueError("JWT_SECRET_KEY not set")  # Server crashes!

# ✅ CORRECT: Warn at module level, check before use
JWT_SECRET_KEY = os.environ.get("JWT_SECRET_KEY")
if not JWT_SECRET_KEY:
    logger.warning("JWT_SECRET_KEY not set; auth features will be unavailable")

# In the handler function:
async def login():
    if not JWT_SECRET_KEY:
        logger.warning("Skipping auth — JWT_SECRET_KEY not configured")
        raise HTTPException(status_code=503, detail="Auth not configured")
    # ...
```

#### Test Setup (`conftest.py`): Force-Assign, Don't `setdefault`

```python
# ❌ WRONG: setdefault does not override existing values
# conftest.py
os.environ.setdefault("JWT_SECRET_KEY", "test-jwt-secret")  # Fails if JWT_SECRET_KEY=""

# ✅ CORRECT: Force assignment always works
# conftest.py
os.environ["JWT_SECRET_KEY"] = "test-jwt-secret-key-for-testing"
os.environ["OPENAI_API_KEY"] = "test-openai-api-key-for-testing"
```

**Rules:**
1. In application code: warn at module level and check before use — never `raise` at import time (crashes the server), never hardcode secrets in source
2. In test setup: set ALL required environment variables via force assignment (`os.environ["KEY"] = ...`) before importing application modules — `setdefault` is not safe when CI may pre-set an empty value
3. When tests use `importlib.reload()` to test env var behavior, always restore module state in cleanup

---

### 🔴 CRITICAL - CORS: Never Use allow_credentials=True with allow_origins=["*"] (MANDATORY)

> 🔴 **Recurring Bug (Ticket #960):** Setting `allow_origins=["*"]` with `allow_credentials=True` in FastAPI CORS middleware causes `ValueError` at startup — the server doesn't even start.

```python
# ❌ WRONG: Server fails to start
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True)

# ✅ CORRECT: Option A — wildcard without credentials
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=False)

# ✅ CORRECT: Option B — specific origins with credentials
app.add_middleware(CORSMiddleware, allow_origins=["https://myapp.com"], allow_credentials=True)
```

---

### 🔴 CRITICAL - Wrap ALL db.commit() Calls in try/except + rollback (MANDATORY)

> 🔴 **Recurring Bug (Tickets #1031, #1032, #1033, #1034 — 6 cascading failures across 4 endpoints):** Multiple FastAPI endpoints (`create_elderly`, `update_elderly`, `delete_elderly`, `create_wellbeing_record`, `update_wellbeing_record`, `signup`) had `await db.commit()` without try/except. When commit failed, the exception propagated unhandled to Starlette's ASGI layer, producing `ERROR: Exception in ASGI application` in production logs. Some endpoints had the pattern while others didn't — the inconsistency was the root cause.

```python
# ❌ WRONG: No error handling on db.commit()
db.add(record)
await db.commit()  # If this fails, no rollback, no clean error response
await db.refresh(record)

# ✅ CORRECT: try/except + rollback + HTTPException
db.add(record)
try:
    await db.commit()
    await db.refresh(record)
except Exception:
    await db.rollback()
    raise HTTPException(status_code=500, detail="Database error")
```

**Rules:**
1. **Do NOT use bare `raise`** in except blocks — use `raise HTTPException(500)` instead (bare raise causes ASGI transport issues in tests)
2. Apply this pattern to ALL CRUD endpoints consistently (create, update, delete) — when writing new endpoints, check existing endpoints in the same router and match the pattern
3. **Orphan file cleanup (Tickets #995, #984):** When saving files alongside DB records, also delete the file in the same `except` block before raising:

```python
except Exception:
    await db.rollback()
    if os.path.exists(file_path):
        os.remove(file_path)  # Clean up orphan
    raise HTTPException(status_code=500, detail="Database error")
```

---

### 🔴 CRITICAL - Log Level Classification Guide (MANDATORY)

> 🔴 **Recurring Bug (Tickets #1020, #1024, #1027, #1044 — 4 log level misclassification incidents):** Configuration/environment errors (`os.makedirs` permission failure, missing API keys, upload directory creation failure) were logged as `logger.error`, causing unnecessary noise in production error monitoring. These are expected operational conditions, not programming bugs.

**Log Level Guidelines for Python API projects:**

| Scenario | Correct Level | Reason |
|----------|--------------|--------|
| Missing environment variable (API key not set) | `logger.info` or `logger.warning` | Config issue, not a runtime bug; app still functions with defaults |
| `os.makedirs` / directory creation failure | `logger.warning` | Environment/permission issue, not a code bug |
| DB commit failure | `logger.warning` | Infrastructure issue (DB unavailable), not a programming error |
| File write failure (disk full, permissions) | `logger.warning` | Infrastructure issue |
| Client-side fetch failure (non-critical) | `logger.warn` | Expected network variability |
| Unexpected `AttributeError`/`KeyError`/`TypeError` | `logger.error` | Actual programming bug — needs investigation |
| Unhandled exception in request handler | `logger.error` | Unexpected runtime failure |

```python
# ❌ WRONG: Using error for config/infra issues
except OSError as e:
    logger.error(f"Failed to create directory: {e}")  # Not a programming bug!

# ✅ CORRECT: Use warning for config/infra issues
except OSError as e:
    logger.warning(f"Failed to create directory: {e}")
```

**Rules:**
1. **`logger.error`** = programming bugs and truly unexpected failures that need developer attention
2. **`logger.warning`** = expected operational issues (missing config, infra problems, external service failures)
3. **`logger.info`** = normal operational state changes (feature disabled due to missing key)
4. When fixing log levels in source code, **always update corresponding test assertions** in the same change

---

### 🔴 CRITICAL - File Upload Type Validation (MANDATORY)

> 🔴 **Recurring Bug (Ticket #1017 — code review failure):** File upload endpoints accepted ANY file extension without validation. Users could upload `.py`, `.sh`, or other executable files. Even if not served dynamically, this is a security risk.

```python
# ✅ CORRECT: Validate both extension and magic bytes
ALLOWED_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}
MAGIC_BYTES = {
    b'\xff\xd8\xff': 'jpeg',
    b'\x89PNG': 'png',
    b'GIF8': 'gif',
    b'RIFF': 'webp',  # Check RIFF header + WEBP at offset 8
}

def validate_image_upload(filename: str, content: bytes) -> bool:
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        return False
    # Verify magic bytes match claimed extension
    for magic, fmt in MAGIC_BYTES.items():
        if content[:len(magic)] == magic:
            return True
    return False
```

**Rules:**
1. Both extension allowlist AND magic-byte verification are required (extension alone allows spoofing)
2. Return 400 for invalid files — do not save them to disk
