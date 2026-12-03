#!/bin/bash
# Evolution Watchdog: External monitor that runs independently of Factory.
#
# Monitors /health endpoint and auto-recovers to safe_commit if Factory dies.
# This script should be run via cron or systemd OUTSIDE of the Factory process.
#
# Usage:
#   # Cron (every 30 seconds via two entries):
#   * * * * * /path/to/evolution_watchdog.sh /path/to/dev-factory
#   * * * * * sleep 30 && /path/to/evolution_watchdog.sh /path/to/dev-factory
#
#   # Or via systemd timer (see evolution_watchdog.service / .timer)

FACTORY_DIR="$1"
HEALTH_URL="http://localhost:${FACTORY_PORT:-8888}/health"
MAX_FAILURES=3
CHECK_INTERVAL=10
WATCHDOG_STATE_FILE="${FACTORY_DIR}/data/watchdog_state.json"
SAFE_COMMIT_FILE="${FACTORY_DIR}/data/safe_commit.txt"
WATCHDOG_LOG="${FACTORY_DIR}/logs/watchdog.log"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] [WATCHDOG] $1" >> "$WATCHDOG_LOG"
}

if [ -z "$FACTORY_DIR" ]; then
    echo "Usage: $0 <factory_dir>"
    exit 1
fi

if [ ! -d "$FACTORY_DIR" ]; then
    echo "Factory directory not found: $FACTORY_DIR"
    exit 1
fi

# Ensure log directory exists
mkdir -p "${FACTORY_DIR}/logs"

# Read current failure count from state file
failure_count=0
if [ -f "$WATCHDOG_STATE_FILE" ]; then
    failure_count=$(python3 -c "
import json, sys
try:
    with open('$WATCHDOG_STATE_FILE') as f:
        print(json.load(f).get('consecutive_failures', 0))
except:
    print(0)
" 2>/dev/null || echo 0)
fi

# Health check
response=$(curl -s -o /dev/null -w "%{http_code}" --connect-timeout 5 --max-time 10 "$HEALTH_URL" 2>/dev/null || echo "000")

if [ "$response" = "200" ]; then
    # Healthy - reset failure count
    if [ "$failure_count" -gt 0 ]; then
        log "Recovered after $failure_count consecutive failures"
    fi
    python3 -c "
import json
with open('$WATCHDOG_STATE_FILE', 'w') as f:
    json.dump({'consecutive_failures': 0, 'last_status': 'healthy'}, f)
" 2>/dev/null
    exit 0
fi

# Unhealthy - increment failure count
failure_count=$((failure_count + 1))
log "Health check failed (status=$response, failures=$failure_count/$MAX_FAILURES)"

python3 -c "
import json
from datetime import datetime
with open('$WATCHDOG_STATE_FILE', 'w') as f:
    json.dump({
        'consecutive_failures': $failure_count,
        'last_status': 'unhealthy',
        'last_failure_time': datetime.now().isoformat()
    }, f)
" 2>/dev/null

# Check if we've hit the threshold
if [ "$failure_count" -ge "$MAX_FAILURES" ]; then
    log "CRITICAL: $MAX_FAILURES consecutive failures detected. Starting recovery..."

    cd "$FACTORY_DIR" || exit 1

    # Check if safe_commit exists
    if [ -f "$SAFE_COMMIT_FILE" ]; then
        SAFE_COMMIT=$(cat "$SAFE_COMMIT_FILE" | tr -d '[:space:]')

        if [ -n "$SAFE_COMMIT" ]; then
            CURRENT_COMMIT=$(git rev-parse HEAD 2>/dev/null)

            if [ "$CURRENT_COMMIT" != "$SAFE_COMMIT" ]; then
                log "Rolling back from $CURRENT_COMMIT to safe commit $SAFE_COMMIT"
                git reset --hard "$SAFE_COMMIT"

                if [ $? -ne 0 ]; then
                    log "ERROR: git reset failed"
                    exit 1
                fi
                log "Rollback successful"
            else
                log "Already at safe commit, skipping rollback"
            fi
        else
            log "WARNING: safe_commit.txt is empty, skipping rollback"
        fi
    else
        log "WARNING: No safe_commit.txt found, skipping rollback"
    fi

    # Restart server
    log "Restarting server..."
    if [ -f "${FACTORY_DIR}/restart.sh" ]; then
        bash "${FACTORY_DIR}/restart.sh" >> "$WATCHDOG_LOG" 2>&1
    elif [ -f "${FACTORY_DIR}/stop.sh" ] && [ -f "${FACTORY_DIR}/start.sh" ]; then
        bash "${FACTORY_DIR}/stop.sh" >> "$WATCHDOG_LOG" 2>&1
        sleep 2
        bash "${FACTORY_DIR}/start.sh" >> "$WATCHDOG_LOG" 2>&1
    else
        log "ERROR: No restart/start scripts found"
        exit 1
    fi

    # Reset failure count after recovery attempt
    python3 -c "
import json
from datetime import datetime
with open('$WATCHDOG_STATE_FILE', 'w') as f:
    json.dump({
        'consecutive_failures': 0,
        'last_status': 'recovering',
        'last_recovery_time': datetime.now().isoformat()
    }, f)
" 2>/dev/null

    log "Recovery attempt completed. Waiting for next health check cycle."
fi
