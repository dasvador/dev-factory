#!/usr/bin/env bash
# Self-hosted Langfuse for the LLM gateway's traces (app/services/llm_trace.py).
#
#   scripts/langfuse_local.sh [DIR]        # default DIR = ../langfuse-local (OUTSIDE the repo)
#
# - pins the upstream docker-compose to LANGFUSE_VERSION (default v4.50.0 — the version the
#   OTLP ingestion in llm_trace.py was measured against; v4 accepts traces ONLY over OTLP)
# - binds every port to 127.0.0.1 (upstream publishes web :3000 and MinIO :9090 on all interfaces)
# - turns product telemetry to Langfuse Inc. off
# - turns ClickHouse's unbounded system logs (trace_log, text_log, …) off via a compose override
# - generates random secrets and a headless-initialised org / project / API keys / admin user
#   into DIR/.env (chmod 600). Nothing secret is printed.
# Then put LANGFUSE_HOST / LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY into ~/.factory/langfuse.env
# (chmod 600) — OUTSIDE the factory repo, not its .env.local: model CLIs run inside the repo with
# permission checks off (docs/architecture/ticket-execution-flow.md 「LLM 트레이스」).
set -euo pipefail
# the MAIN checkout, also when run from a worktree (.claude/worktrees/<x>): its parent, not the
# worktree's, so the default never lands inside the repo tree (PR #38 re-review)
if [ -n "${1:-}" ]; then
  DIR="$1"
elif COMMON="$(git -C "$(dirname "$0")" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"; then
  DIR="$(cd "$COMMON/.." && pwd)/../langfuse-local"
else
  echo "not inside a git checkout — pass DIR explicitly: $0 /path/to/langfuse-local" >&2
  exit 1
fi
VERSION="${LANGFUSE_VERSION:-v4.50.0}"
mkdir -p "$DIR"
cd "$DIR"

curl -fsSL "https://raw.githubusercontent.com/langfuse/langfuse/${VERSION}/docker-compose.yml" -o docker-compose.yml
sed -i.bak -e 's#^      - 3000:3000#      - 127.0.0.1:3000:3000#' \
           -e 's#^      - 9090:9000#      - 127.0.0.1:9090:9000#' docker-compose.yml && rm -f docker-compose.yml.bak
if grep -nE '^\s+- "?[0-9]+:[0-9]+' docker-compose.yml; then
  echo "⚠️  a port above is still published on all interfaces — check the upstream compose" >&2
  exit 1
fi

# ClickHouse's own profiling/diagnostic tables have no TTL and only grow. Measured on this box
# (2026-11-04): system.trace_log = 14.94 GiB, text_log 755 MiB, after ~3 weeks of local tracing —
# the Langfuse data itself was a small fraction of the 17.6 GB volume. Drop them via config.d;
# docker compose picks docker-compose.override.yml up on its own. query_log stays (slow queries).
mkdir -p clickhouse-config.d
cat > clickhouse-config.d/factory-no-system-logs.xml <<'EOF'
<clickhouse>
  <trace_log remove="1"/>
  <text_log remove="1"/>
  <metric_log remove="1"/>
  <asynchronous_metric_log remove="1"/>
  <part_log remove="1"/>
  <processors_profile_log remove="1"/>
  <query_metric_log remove="1"/>
  <query_thread_log remove="1"/>
  <opentelemetry_span_log remove="1"/>
</clickhouse>
EOF
cat > docker-compose.override.yml <<'EOF'
services:
  clickhouse:
    volumes:
      - ./clickhouse-config.d/factory-no-system-logs.xml:/etc/clickhouse-server/config.d/factory-no-system-logs.xml:ro
EOF

if [ ! -f .env ]; then
  rnd() { openssl rand -hex "$1"; }
  umask 077
  cat > .env <<EOF
TELEMETRY_ENABLED=false
SALT=$(rnd 16)
ENCRYPTION_KEY=$(rnd 32)
NEXTAUTH_SECRET=$(rnd 32)
POSTGRES_PASSWORD=$(rnd 16)
DATABASE_URL=postgresql://postgres:\${POSTGRES_PASSWORD}@postgres:5432/postgres
CLICKHOUSE_PASSWORD=$(rnd 16)
REDIS_AUTH=$(rnd 16)
MINIO_ROOT_PASSWORD=$(rnd 16)
LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY=\${MINIO_ROOT_PASSWORD}
LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY=\${MINIO_ROOT_PASSWORD}
LANGFUSE_S3_BATCH_EXPORT_SECRET_ACCESS_KEY=\${MINIO_ROOT_PASSWORD}
LANGFUSE_INIT_ORG_ID=factory
LANGFUSE_INIT_ORG_NAME=FACTORY
LANGFUSE_INIT_PROJECT_ID=dev-factory
LANGFUSE_INIT_PROJECT_NAME=dev-factory
LANGFUSE_INIT_PROJECT_PUBLIC_KEY=pk-lf-$(rnd 16)
LANGFUSE_INIT_PROJECT_SECRET_KEY=sk-lf-$(rnd 24)
LANGFUSE_INIT_USER_EMAIL=admin@factory.local
LANGFUSE_INIT_USER_NAME=admin
LANGFUSE_INIT_USER_PASSWORD=$(rnd 12)Aa1!
EOF
fi

docker compose up -d
for _ in $(seq 1 60); do
  if curl -fs http://127.0.0.1:3000/api/public/health >/dev/null; then
    echo "Langfuse is up: http://127.0.0.1:3000 (login: admin@factory.local, password in $DIR/.env)"
    echo "put into ~/.factory/langfuse.env (chmod 600, NOT the repo's .env.local): LANGFUSE_HOST=http://127.0.0.1:3000"
    echo "  and LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY = the two LANGFUSE_INIT_PROJECT_*_KEY values in $DIR/.env"
    exit 0
  fi
  sleep 3
done
echo "Langfuse did not become healthy — docker compose logs langfuse-web" >&2
exit 1
