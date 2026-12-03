# Ticket-runner image: one `claude --print` per container (app/services/sandbox_runner.py).
#
# - Non-root on purpose: the CLI refuses `--dangerously-skip-permissions` as root.
# - mysql client: chat / Q&A code mode queries its project DB through the DB relay.
# - python3-venv: a Python repo's `.venv` is made by THIS python3 before the task container
#   (sdk_executor/deps.py `prepare_python_venv`) — Debian's python3 alone has no venv/ensurepip.
# - Nothing factory-specific is baked in. The ticket's workspace arrives as a bind
#   mount at its host path; the model API is reached only through the egress proxy.
# - Pin the CLI to the version the host runs (build arg) so a phase behaves the same
#   in and out of the sandbox.
# - Node 22 by default (was 20): an existing repository registered with the branch flow may
#   require it (TypeScript run without a build step needs Node ≥ 22.18 — docs/architecture/
#   branch-flow.md), and the model runs that repository's type check and tests in this image.
#   ⚠️ This image serves EVERY project's tool calls, not only branch-flow ones. A project that
#   still needs Node 20: `docker build --build-arg NODE_MAJOR=20 …`.
ARG NODE_MAJOR=22
FROM node:${NODE_MAJOR}-bookworm-slim

ARG CLAUDE_CODE_VERSION=2.1.281

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates curl python3 python3-venv default-mysql-client \
 && rm -rf /var/lib/apt/lists/*

RUN npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
 && npm cache clean --force

# The `node` user (uid 1000) ships with the base image; HOME must be writable
# because the CLI keeps its session state in ~/.claude.
USER node
ENV HOME=/home/node \
    NO_COLOR=1 \
    LANG=en_US.UTF-8 \
    LC_ALL=en_US.UTF-8
WORKDIR /home/node

# No ENTRYPOINT: the runner passes the full `claude …` argv.
CMD ["claude", "--version"]
