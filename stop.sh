#!/bin/bash

# Dev Factory Stop Script
# Usage: ./stop.sh
#
# Blocks until the server process is fully gone AND port 8888 is released,
# so a following start (restart.sh, manual stop+start, or the health watchdog)
# never races a still-shutting-down old process for the port.
# The FastAPI lifespan shutdown is asynchronous (stops scheduler, tears down
# claude/browser-test subprocesses, cleans workspaces) and can hold the port
# for several seconds under load — a fixed `sleep` is not enough.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

PID_FILE="$SCRIPT_DIR/.dev_factory.pid"
PORT=8888

# PIDs holding a LISTEN socket on $PORT (LISTEN only — never client sockets).
port_listener_pids() {
    local pids
    pids=$(lsof -tiTCP:$PORT -sTCP:LISTEN 2>/dev/null)
    if [ -z "$pids" ] && command -v ss &> /dev/null; then
        pids=$(ss -tlnp 2>/dev/null | grep ":$PORT " | grep -oP 'pid=\K[0-9]+')
    fi
    echo "$pids"
}

# SIGTERM a PID, wait up to ~25s for graceful exit, then SIGKILL and confirm.
term_and_wait() {
    local pid="$1"
    [ -z "$pid" ] && return 0
    ps -p "$pid" > /dev/null 2>&1 || return 0
    echo "Stopping Dev Factory (PID: $pid)..."
    kill "$pid" 2>/dev/null
    for _ in $(seq 1 50); do          # 50 * 0.5s = 25s graceful window
        ps -p "$pid" > /dev/null 2>&1 || return 0
        sleep 0.5
    done
    echo "Graceful stop timed out; force killing $pid..."
    kill -9 "$pid" 2>/dev/null
    for _ in $(seq 1 10); do
        ps -p "$pid" > /dev/null 2>&1 || return 0
        sleep 0.5
    done
}

stopped_any=0

# 1) Stop the process recorded in the PID file.
if [ -f "$PID_FILE" ]; then
    PID=$(cat "$PID_FILE")
    if ps -p "$PID" > /dev/null 2>&1; then
        term_and_wait "$PID"
        stopped_any=1
    fi
    rm -f "$PID_FILE"
fi

# 2) Stop anything still LISTENing on the port (leftover / failed-start / orphan).
for pid in $(port_listener_pids); do
    term_and_wait "$pid"
    stopped_any=1
done

# 3) Block until the port is actually released (process exit + socket teardown).
for _ in $(seq 1 40); do              # up to 20s
    [ -z "$(port_listener_pids)" ] && break
    sleep 0.5
done

if [ -n "$(port_listener_pids)" ]; then
    echo "WARNING: port $PORT still has a LISTEN socket after stop — check manually"
    exit 1
elif [ "$stopped_any" -eq 1 ]; then
    echo "Dev Factory stopped (port $PORT released)"
else
    echo "Dev Factory is not running"
fi
