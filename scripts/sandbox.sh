#!/usr/bin/env bash
# Docker sandbox for ticket execution — build / up / down / status / smoke.
# See app/services/sandbox_runner.py and docs/architecture/sandbox-execution.md.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DOCKER="${FACTORY_SANDBOX_DOCKER:-docker}"
NETWORK="${FACTORY_SANDBOX_NETWORK:-factory-sandbox}"
IMAGE="${FACTORY_SANDBOX_IMAGE:-factory-ticket-runner:latest}"
PROXY_IMAGE="${FACTORY_SANDBOX_PROXY_IMAGE:-factory-egress-proxy:latest}"
# factory PR verification (app/services/factory_verify.py): the PR's pytest + boot probe
VERIFY_IMAGE="${FACTORY_VERIFY_IMAGE:-dev-factory-verify:latest}"
PYTHON_CI_IMAGE="${FACTORY_CI_PYTHON_IMAGE:-factory-ci-python:latest}"
PROXY_NAME="${FACTORY_SANDBOX_PROXY_NAME:-factory-egress}"
EGRESS_ALLOW="${FACTORY_SANDBOX_EGRESS_ALLOW:-api.anthropic.com:443}"
# chat / Q&A containers get their own --internal network: the proxy AND the MySQL relay
# (docker/egress-proxy/mysql_relay.py — one target, project reader accounts only). Ticket
# containers stay on $NETWORK, where the relay does not exist.
CHAT_NETWORK="${FACTORY_SANDBOX_CHAT_NETWORK:-factory-sandbox-chat}"
RELAY_NAME="${FACTORY_SANDBOX_DB_RELAY:-factory-db-relay}"
RELAY_TARGET="${FACTORY_SANDBOX_DB_TARGET:-host.docker.internal:3306}"
# a sandboxed CLI's own OTel spans reach the factory's receiver through ONE path on this relay
# (docker/egress-proxy/otel_relay.py) — both sandbox networks, nothing else of the factory API
OTEL_RELAY_NAME="${FACTORY_SANDBOX_OTEL_RELAY_NAME:-factory-otel-relay}"
OTEL_RELAY_TARGET="${FACTORY_SANDBOX_OTEL_TARGET:-host.docker.internal:8888}"
CLAUDE_CODE_VERSION="${CLAUDE_CODE_VERSION:-$(claude --version 2>/dev/null | awk '{print $1}')}"
CLAUDE_CODE_VERSION="${CLAUDE_CODE_VERSION:-2.1.281}"

usage() {
  cat <<USAGE
usage: scripts/sandbox.sh <build|up|down|status|smoke>

  build   build $IMAGE (claude-code $CLAUDE_CODE_VERSION), $PROXY_IMAGE and $VERIFY_IMAGE
  up      create the --internal networks '$NETWORK' (tickets) and '$CHAT_NETWORK' (chat / Q&A),
          start the egress proxy '$PROXY_NAME' (both) and the DB relay '$RELAY_NAME' (chat only,
          -> $RELAY_TARGET), and the span relay '$OTEL_RELAY_NAME' (both, -> $OTEL_RELAY_TARGET)
  down    stop the proxy and remove the network (leftover sandbox containers too)
  status  show network / proxy / running sandbox containers
  smoke   prove the chain: claude --print inside the sandbox answers, github.com is unreachable
          (needs ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN in this shell)
USAGE
}

cmd_build() {
  "$DOCKER" build --build-arg "CLAUDE_CODE_VERSION=$CLAUDE_CODE_VERSION" -t "$IMAGE" "$HERE/docker/ticket-runner"
  "$DOCKER" build -t "$PROXY_IMAGE" "$HERE/docker/egress-proxy"
  "$DOCKER" build -t "$VERIFY_IMAGE" "$HERE/docker/factory-verify"
  "$DOCKER" build -t "$PYTHON_CI_IMAGE" "$HERE/docker/ci-python"
}

# the IPv4 subnet of a docker network — or exit: an empty value would make a relay's
# RELAY_ALLOW_FROM admit nobody (otel) or, worse, an older relay admit everybody
_subnet4() {
  local s
  s="$("$DOCKER" network inspect "$1" --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' | tr ' ' '\n' | grep -v ':' | grep . | head -1 || true)"
  if [ -z "$s" ]; then echo "sandbox.sh: no IPv4 subnet for network $1 — refusing to start relays" >&2; exit 1; fi
  echo "$s"
}

# relays are reachable by every sandbox container: cap what one can make them hold
RELAY_LIMITS=(--memory 128m --pids-limit 64)

cmd_up() {
  for net in "$NETWORK" "$CHAT_NETWORK"; do
    if ! "$DOCKER" network inspect "$net" >/dev/null 2>&1; then
      "$DOCKER" network create --internal "$net" >/dev/null
      echo "created internal network $net"
    fi
  done
  if "$DOCKER" container inspect "$PROXY_NAME" >/dev/null 2>&1; then
    "$DOCKER" start "$PROXY_NAME" >/dev/null
  else
    # bridge = the way out; the sandbox network is attached second.
    "$DOCKER" run -d --name "$PROXY_NAME" --restart unless-stopped \
      --network bridge -e "EGRESS_ALLOW=$EGRESS_ALLOW" "$PROXY_IMAGE" >/dev/null
    "$DOCKER" network connect "$NETWORK" "$PROXY_NAME"
  fi
  # the proxy serves the chat network too (an already-attached proxy just errors here)
  "$DOCKER" network connect "$CHAT_NETWORK" "$PROXY_NAME" >/dev/null 2>&1 || true
  echo "egress proxy $PROXY_NAME up (allow=$EGRESS_ALLOW)"
  # stateless — always recreated, so an older relay (or one left on $NETWORK) never lingers
  "$DOCKER" rm -f "$RELAY_NAME" >/dev/null 2>&1 || true
  # it must sit on bridge to reach the host, so it admits peers from the chat subnet only
  local chat_subnet
  chat_subnet="$(_subnet4 "$CHAT_NETWORK")"
  "$DOCKER" run -d --name "$RELAY_NAME" --restart unless-stopped "${RELAY_LIMITS[@]}" \
    --network bridge -e "RELAY_TARGET=$RELAY_TARGET" -e "RELAY_ALLOW_FROM=$chat_subnet" \
    "$PROXY_IMAGE" python -u /mysql_relay.py >/dev/null
  "$DOCKER" network connect "$CHAT_NETWORK" "$RELAY_NAME"
  echo "db relay $RELAY_NAME up for $CHAT_NETWORK ($chat_subnet) only (-> $RELAY_TARGET, project readers only)"
  local ticket_subnet
  ticket_subnet="$(_subnet4 "$NETWORK")"
  "$DOCKER" rm -f "$OTEL_RELAY_NAME" >/dev/null 2>&1 || true
  "$DOCKER" run -d --name "$OTEL_RELAY_NAME" --restart unless-stopped "${RELAY_LIMITS[@]}" \
    --network bridge -e "RELAY_TARGET=$OTEL_RELAY_TARGET" -e "RELAY_ALLOW_FROM=$ticket_subnet,$chat_subnet" \
    "$PROXY_IMAGE" python -u /otel_relay.py >/dev/null
  "$DOCKER" network connect "$NETWORK" "$OTEL_RELAY_NAME"
  "$DOCKER" network connect "$CHAT_NETWORK" "$OTEL_RELAY_NAME"
  echo "span relay $OTEL_RELAY_NAME up for $NETWORK + $CHAT_NETWORK (POST /internal/otel/v1/traces -> $OTEL_RELAY_TARGET)"
}

cmd_down() {
  "$DOCKER" ps -aq --filter label=factory.sandbox=1 | xargs -r "$DOCKER" rm -f >/dev/null || true
  "$DOCKER" rm -f "$PROXY_NAME" >/dev/null 2>&1 || true
  "$DOCKER" rm -f "$RELAY_NAME" >/dev/null 2>&1 || true
  "$DOCKER" rm -f "$OTEL_RELAY_NAME" >/dev/null 2>&1 || true
  "$DOCKER" network rm "$NETWORK" "$CHAT_NETWORK" >/dev/null 2>&1 || true
  echo "sandbox down"
}

cmd_status() {
  echo "networks:"; "$DOCKER" network inspect "$NETWORK" "$CHAT_NETWORK" --format '  {{.Name}} internal={{.Internal}}' 2>/dev/null || echo "  (absent)"
  echo "proxy:";   "$DOCKER" ps -a --filter "name=^${PROXY_NAME}$" --format '  {{.Names}} {{.Status}}' | grep . || echo "  (absent)"
  echo "db relay:"; "$DOCKER" ps -a --filter "name=^${RELAY_NAME}$" --format '  {{.Names}} {{.Status}}' | grep . || echo "  (absent)"
  echo "span relay:"; "$DOCKER" ps -a --filter "name=^${OTEL_RELAY_NAME}$" --format '  {{.Names}} {{.Status}}' | grep . || echo "  (absent)"
  echo "sandbox containers:"; "$DOCKER" ps -a --filter label=factory.sandbox=1 --format '  {{.Names}} {{.Status}}' | grep . || echo "  (none)"
}

cmd_smoke() {
  if [[ -z "${ANTHROPIC_API_KEY:-}" && -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]]; then
    echo "smoke: set ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN (claude setup-token) first" >&2; exit 2
  fi
  local common=(--rm --network "$NETWORK" -e "HTTPS_PROXY=http://$PROXY_NAME:3128" -e "HTTP_PROXY=http://$PROXY_NAME:3128" -e NO_PROXY=
                -e ANTHROPIC_API_KEY -e CLAUDE_CODE_OAUTH_TOKEN --cap-drop ALL --security-opt no-new-privileges)
  echo "1) blocked egress (expect failure):"
  # curl exits 0 only when the request completed. Judge by that exit code alone —
  # with `pipefail` a text match downstream of a failing curl reads as failure.
  if "$DOCKER" run "${common[@]}" "$IMAGE" curl -sS -m 8 -o /dev/null https://github.com >/dev/null 2>&1; then
    echo "   github.com WAS reachable — sandbox leak"; exit 1
  else
    echo "   github.com unreachable — OK"
  fi
  echo "2) model API through the proxy:"
  printf 'Reply with exactly: pong' | "$DOCKER" run -i "${common[@]}" "$IMAGE" \
    claude --print --output-format json --dangerously-skip-permissions --model sonnet \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); print("   result:", (d.get("result") or "")[:80]); sys.exit(0 if not d.get("is_error") else 1)'
  echo "smoke OK"
}

case "${1:-}" in
  build) cmd_build ;;
  up) cmd_up ;;
  down) cmd_down ;;
  status) cmd_status ;;
  smoke) cmd_smoke ;;
  *) usage; exit 2 ;;
esac
