#!/usr/bin/env bash
#
# Apply merged factory PRs to the running factory, or put the previous code back.
# Launched by app/services/factory_apply.py in its own session, after the fleet has drained —
# it stops the very server that launched it, so it must not be that server's child.
#
#   factory_apply.sh <factory_root> <prev_sha> <target_sha> <result_file>
#
# 1. stop the server
# 2. fast-forward the checkout from <prev_sha> to <target_sha> (never anything else)
# 3. start, then health + smoke checks, then the same again after a settle period
# 4. unhealthy → stop, move the branch back to <prev_sha> (`reset --keep`: refuses rather than
#    discarding local edits), start, check again
#
# The outcome goes to <result_file> as JSON; the server that comes up reads it and reports
# (PR comments, Telegram, revert PR). Environment:
#   FACTORY_START_CMD / FACTORY_STOP_CMD   default ./start-local.sh|./start.sh
#   FACTORY_APPLY_BASE_URL                       default http://127.0.0.1:8888
#   FACTORY_APPLY_BOOT_SECONDS                   default 180 (until /health answers)
#   FACTORY_APPLY_SETTLE_SECONDS                 default 30  (then everything again)
#   FACTORY_APPLY_STOP_SECONDS                   default 30  (until the old server is gone)

set -u

ROOT="$1"; PREV="$2"; TARGET="$3"; RESULT="$4"
cd "$ROOT" || exit 1

if [ -x ./start-local.sh ]; then DEF_START=./start-local.sh; DEF_STOP=./stop-local.sh
else DEF_START=./start.sh; DEF_STOP=./stop.sh; fi
START_CMD="${FACTORY_START_CMD:-$DEF_START}"
STOP_CMD="${FACTORY_STOP_CMD:-$DEF_STOP}"
BASE_URL="${FACTORY_APPLY_BASE_URL:-http://127.0.0.1:8888}"
BOOT_SECONDS="${FACTORY_APPLY_BOOT_SECONDS:-180}"
SETTLE_SECONDS="${FACTORY_APPLY_SETTLE_SECONDS:-30}"
STOP_SECONDS="${FACTORY_APPLY_STOP_SECONDS:-30}"
SMOKE_PATHS="/ /tickets /admin /api/projects/ /api/tickets/"

log() { echo "$(date '+%F %T') [factory-apply] $*"; }

result() {   # outcome detail
    python3 - "$RESULT" "$PREV" "$TARGET" "$1" "$2" <<'PY'
import json, os, sys, time
path, prev, target, outcome, detail = sys.argv[1:6]
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump({"prev": prev, "target": target, "outcome": outcome, "detail": detail[-2000:],
               "finished_at": time.time()}, f)
os.replace(tmp, path)
PY
    log "result: $1 — $2"
}

# The old server must really be gone: a stop that left it answering would make the checks
# below judge the OLD code and report it as applied (review).
server_stop() {
    log "stop: $STOP_CMD"; bash -c "$STOP_CMD" >/dev/null 2>&1
    local deadline=$(( $(date +%s) + STOP_SECONDS ))
    while curl -s -o /dev/null --max-time 2 "$BASE_URL/health"; do
        [ "$(date +%s)" -ge "$deadline" ] && return 1
        sleep 1
    done
    return 0
}
server_start() { log "start: $START_CMD"; bash -c "$START_CMD" >/dev/null 2>&1; }

# /health within BOOT_SECONDS, every smoke path below 500, and both again after SETTLE_SECONDS
# (a server that answers once and then dies on its first scheduler tick is not healthy).
FAIL=""
checks() {
    local p code
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$BASE_URL/health")
    [ "$code" = "200" ] || { FAIL="/health → $code"; return 1; }
    for p in $SMOKE_PATHS; do
        code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$BASE_URL$p")
        if [ "$code" = "000" ] || [ "$code" -ge 500 ]; then FAIL="$p → $code"; return 1; fi
    done
    return 0
}
healthy() {
    local deadline=$(( $(date +%s) + BOOT_SECONDS ))
    FAIL="/health never answered within ${BOOT_SECONDS}s"
    until curl -sf -o /dev/null --max-time 5 "$BASE_URL/health"; do
        [ "$(date +%s)" -ge "$deadline" ] && return 1
        sleep 2
    done
    checks || return 1
    sleep "$SETTLE_SECONDS"
    checks
}

log "apply ${PREV:0:7} → ${TARGET:0:7} in $ROOT"
sleep 1    # let the launching server finish its tick

if ! server_stop; then
    result stop_failed "the server at $BASE_URL still answers after '$STOP_CMD' — nothing changed"
    exit 0      # it is still serving the old code, and reports this itself
fi

head=$(git rev-parse HEAD)
if [ "$head" != "$PREV" ]; then
    result skipped "checkout HEAD ${head:0:7} is not the expected ${PREV:0:7} — someone changed it"
    server_start
    exit 0
fi

if ! out=$(git merge --ff-only -q "$TARGET" 2>&1); then
    result merge_failed "git merge --ff-only $TARGET: $out"
    server_start
    exit 0
fi

server_start
if healthy; then
    result applied "health and smoke checks passed"
    exit 0
fi
why="$FAIL"
log "unhealthy on ${TARGET:0:7}: $why — rolling back to ${PREV:0:7}"

if ! server_stop; then
    # still serving the target's code: moving the checkout back now would leave the checkout and
    # the running server disagreeing, and the rollback's checks would judge THIS server (review)
    result rollback_failed "unhealthy on ${TARGET:0:7} ($why), and that server will not stop — checkout left on it"
    exit 1
fi
if ! out=$(git reset -q --keep "$PREV" 2>&1); then
    result rollback_failed "unhealthy ($why); git reset --keep $PREV failed: $out"
    server_start    # best effort: a server that comes up at all can report this (review)
    exit 1
fi
server_start
if healthy; then
    result rolled_back "unhealthy on ${TARGET:0:7}: $why"
    exit 0
fi
result rollback_failed "unhealthy on ${TARGET:0:7}: $why; and again on ${PREV:0:7}: $FAIL"
exit 1
