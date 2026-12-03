#!/bin/bash

# Dev Factory Status Script
# Usage: ./status.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

PID_FILE="$SCRIPT_DIR/.dev_factory.pid"
LOG_FILE="$SCRIPT_DIR/logs/dev_factory.log"
PORT=8888

echo "=== Dev Factory Status ==="
echo

# Check PID file
if [ -f "$PID_FILE" ]; then
    PID=$(cat "$PID_FILE")
    if ps -p "$PID" > /dev/null 2>&1; then
        echo "Status: RUNNING"
        echo "PID: $PID"
    else
        echo "Status: STOPPED (stale PID file)"
        rm -f "$PID_FILE"
    fi
else
    # Check by port
    # Try lsof first
    PIDS=$(lsof -ti:$PORT 2>/dev/null)

    # Try ss if lsof not available
    if [ -z "$PIDS" ] && command -v ss &> /dev/null; then
        PIDS=$(ss -tlnp 2>/dev/null | grep ":$PORT " | awk '{print $NF}' | grep -oP 'pid=\K[0-9]+')
    fi

    # Try netstat if ss not available
    if [ -z "$PIDS" ] && command -v netstat &> /dev/null; then
        PIDS=$(netstat -tlnp 2>/dev/null | grep ":$PORT " | awk '{print $NF}' | grep -oP '[0-9]+(?=/)')
    fi

    if [ -n "$PIDS" ]; then
        echo "Status: RUNNING (no PID file)"
        echo "PID: $PIDS"
    else
        echo "Status: STOPPED"
    fi
fi

echo "Port: $PORT"
echo "Log file: $LOG_FILE"
echo

# Show recent logs if available
if [ -f "$LOG_FILE" ]; then
    echo "=== Recent Logs (last 10 lines) ==="
    tail -10 "$LOG_FILE"
fi
