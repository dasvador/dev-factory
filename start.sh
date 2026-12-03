#!/bin/bash

# Dev Factory Start Script
# Usage: ./start.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

LOG_DIR="$SCRIPT_DIR/logs"
LOG_FILE="$LOG_DIR/dev_factory.log"
PID_FILE="$SCRIPT_DIR/.dev_factory.pid"

# Create logs directory if not exists
mkdir -p "$LOG_DIR"

# Check if already running
if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE")
    if ps -p "$OLD_PID" > /dev/null 2>&1; then
        echo "Dev Factory is already running (PID: $OLD_PID)"
        exit 1
    else
        rm -f "$PID_FILE"
    fi
fi

# Check if port is already in use
PORT=8888
PORT_IN_USE=""

# Try lsof first — only count LISTEN sockets (not outgoing CONNECTs from other apps)
if command -v lsof &> /dev/null; then
    PORT_IN_USE=$(lsof -nP -iTCP:$PORT -sTCP:LISTEN -t 2>/dev/null)
fi

# Try ss if lsof not available
if [ -z "$PORT_IN_USE" ] && command -v ss &> /dev/null; then
    PORT_IN_USE=$(ss -tlnp 2>/dev/null | grep ":$PORT " | awk '{print $NF}' | grep -oP 'pid=\K[0-9]+')
fi

# Try netstat if ss not available
if [ -z "$PORT_IN_USE" ] && command -v netstat &> /dev/null; then
    PORT_IN_USE=$(netstat -tlnp 2>/dev/null | grep ":$PORT " | awk '{print $NF}' | grep -oP '[0-9]+(?=/)')
fi

if [ -n "$PORT_IN_USE" ]; then
    echo "Error: Port $PORT is already in use (PID: $PORT_IN_USE)"
    echo "Please stop the existing process first:"
    echo "  ./stop.sh"
    exit 1
fi

echo "Starting Dev Factory..."

# Ensure Claude CLI is in PATH (installed at ~/.local/bin)
export PATH="$HOME/.local/bin:$PATH"

# Load nvm so the post-commit pipeline picks up the project-required Node version
# (Next.js 16 requires Node >=20.9; system Node may be older). Without this,
# shutil.which("npm") resolves to /usr/bin/npm whose Node version drifts with
# /etc/alternatives and breaks `next build` after restarts.
export NVM_DIR="$HOME/.nvm"
[ -s "$NVM_DIR/nvm.sh" ] && . "$NVM_DIR/nvm.sh"

# Load local secrets (Google OAuth client id/secret, SESSION_SECRET, etc.)
# .env.local is gitignored — never commit it. See .env.local.example.
if [ -f "$SCRIPT_DIR/.env.local" ]; then
    set -a
    . "$SCRIPT_DIR/.env.local"
    set +a
fi
# Langfuse keys (LLM traces) live OUTSIDE the repo — model CLIs run inside it with permission
# checks off and could read them from .env.local.
LANGFUSE_ENV_FILE="${FACTORY_LANGFUSE_ENV_FILE:-$HOME/.factory/langfuse.env}"
if [ -f "$LANGFUSE_ENV_FILE" ]; then
    set -a
    . "$LANGFUSE_ENV_FILE"
    set +a
fi

# Activate virtual environment and install dependencies
source venv312/bin/activate
pip install -q -r requirements.txt 2>/dev/null
export TZ=Asia/Seoul
export AWS_PROFILE=${AWS_PROFILE:-factory}
# Redirect stdout/stderr to /dev/null to avoid duplicate logs
# (file_handler already writes to LOG_FILE, console_handler to stdout)
nohup python run.py > /dev/null 2>&1 &
PID=$!

# Save PID
echo $PID > "$PID_FILE"

echo "Dev Factory started (PID: $PID)"
echo "Log file: $LOG_FILE"
echo "To view logs: tail -f $LOG_FILE"
