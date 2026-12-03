#!/bin/bash
# Evolution Restart Script
# Called by the evolution pipeline after merging a self-evolution PR.
#
# Usage: ./evolution_restart.sh <factory_dir> <rollback_commit>
#
# Steps:
# 1. Pull latest from main
# 2. Reset ticket_executor lock (before restart to avoid timing race)
# 3. Restart the server
# 4. Health check (5 retries)
# 5. Rollback if health check fails

# Don't use set -e: individual steps handle their own errors.
# The restart step kills the parent server, which could cause spurious failures.

FACTORY_DIR="$1"
ROLLBACK_COMMIT="$2"
HEALTH_URL="http://localhost:${FACTORY_PORT:-8888}/health"
MAX_RETRIES=5
RETRY_DELAY=10

if [ -z "$FACTORY_DIR" ]; then
    echo "Error: factory directory not specified"
    exit 1
fi

cd "$FACTORY_DIR"
echo "[Evolution] Starting evolution restart in $FACTORY_DIR"

# Step 1: Stash local changes and pull latest
CURRENT_BRANCH=$(git rev-parse --abbrev-ref HEAD)

# Backup deployment_mode from constitution before git pull overwrites it
CONSTITUTION_FILE="$FACTORY_DIR/data/evolution_constitution.json"
SAVED_DEPLOYMENT_MODE=""
if [ -f "$CONSTITUTION_FILE" ]; then
    SAVED_DEPLOYMENT_MODE=$(CONSTITUTION_FILE="$CONSTITUTION_FILE" python3 -c "
import os, json
try:
    with open(os.environ['CONSTITUTION_FILE'], 'r') as f:
        d = json.load(f)
    print(d.get('deployment_mode', {}).get('mode', ''))
except Exception:
    print('')
" 2>/dev/null || echo "")
    echo "[Evolution] Backed up deployment_mode: ${SAVED_DEPLOYMENT_MODE:-'(empty)'}"
fi

echo "[Evolution] Stashing any local changes..."
git stash 2>/dev/null || true
echo "[Evolution] Pulling latest from ${CURRENT_BRANCH}..."
git pull origin "$CURRENT_BRANCH"
if [ $? -ne 0 ]; then
    echo "[Evolution] Git pull failed"
    exit 1
fi
echo "[Evolution] Pull complete"

# Restore deployment_mode after git pull (whitelist validation to prevent code injection)
ALLOWED_MODES="auto dry_run"
if [ -n "$SAVED_DEPLOYMENT_MODE" ] && [ -f "$CONSTITUTION_FILE" ]; then
    if [[ "$SAVED_DEPLOYMENT_MODE" =~ [[:space:]] ]] || ! echo "$ALLOWED_MODES" | grep -qw "$SAVED_DEPLOYMENT_MODE"; then
        echo "[Evolution] ERROR: Invalid deployment_mode value: '$SAVED_DEPLOYMENT_MODE' (allowed: $ALLOWED_MODES)" >&2
    else
        DEPLOYMENT_MODE="$SAVED_DEPLOYMENT_MODE" CONSTITUTION_FILE="$CONSTITUTION_FILE" python3 -c "
import os, json
mode = os.environ['DEPLOYMENT_MODE']
allowed = {'auto', 'dry_run'}
if mode not in allowed:
    raise ValueError(f'Invalid deployment mode: {mode}')
constitution_file = os.environ['CONSTITUTION_FILE']
with open(constitution_file, 'r') as f:
    data = json.load(f)
data['deployment_mode']['mode'] = mode
with open(constitution_file, 'w') as f:
    json.dump(data, f, indent=2, ensure_ascii=False)
print(f'[Evolution] Restored deployment_mode to: {mode}')
"
    fi
fi

# Step 2: Reset ticket_executor lock BEFORE restart
# (Server reads admin_locks.json on startup; if lock is still true, executor starts paused)
LOCK_FILE="$FACTORY_DIR/data/admin_locks.json"
if [ -f "$LOCK_FILE" ]; then
    LOCK_FILE="$LOCK_FILE" python3 -c "
import os, json
lock_file = os.environ['LOCK_FILE']
with open(lock_file, 'r') as f:
    data = json.load(f)
data['ticket_executor']['is_locked'] = False
data['ticket_executor']['locked_reason'] = None
with open(lock_file, 'w') as f:
    json.dump(data, f, indent=2)
print('[Evolution] ticket_executor lock reset to false (before restart)')
"
fi

# Step 3: Restart server
echo "[Evolution] Restarting server..."
if [ -f "./restart.sh" ]; then
    bash ./restart.sh
else
    echo "[Evolution] restart.sh not found, trying manual restart"
    if [ -f "./stop.sh" ]; then
        bash ./stop.sh
    fi
    if [ -f "./start.sh" ]; then
        bash ./start.sh
    else
        echo "[Evolution] No start.sh found, cannot restart"
        exit 1
    fi
fi
echo "[Evolution] Server restart initiated"

# Step 4: Wait for startup
echo "[Evolution] Waiting for server startup..."
sleep 5

# Step 5: Health check
echo "[Evolution] Running health checks..."
for i in $(seq 1 $MAX_RETRIES); do
    response=$(curl -s -o /dev/null -w "%{http_code}" "$HEALTH_URL" 2>/dev/null || echo "000")
    if [ "$response" = "200" ]; then
        echo "[Evolution] Health check passed (attempt $i/$MAX_RETRIES)"
        echo "[Evolution] Evolution restart completed successfully"
        exit 0
    fi
    echo "[Evolution] Health check failed (attempt $i/$MAX_RETRIES, status=$response)"
    sleep $RETRY_DELAY
done

# Step 6: Health check failed - rollback
echo "[Evolution] Health check failed after $MAX_RETRIES attempts"
if [ -n "$ROLLBACK_COMMIT" ]; then
    echo "[Evolution] Rolling back to commit $ROLLBACK_COMMIT"
    git reset --hard "$ROLLBACK_COMMIT"

    # Restart after rollback
    if [ -f "./restart.sh" ]; then
        bash ./restart.sh
    fi

    echo "[Evolution] Rollback complete"
fi

exit 1
