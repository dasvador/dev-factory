# Factory PR verification image (app/services/factory_verify.py).
#
# Runs a factory PR's own code — model-written — so it gets the CI sandbox treatment
# (app/services/ci_sandbox.py): read-only root, no capabilities, one bind-mounted clone,
# and an environment allowlist. Dependencies are installed into a venv BESIDE the clone
# by an install container (deps network); tests and the boot probe run on an --internal
# network whose only other member is a throwaway MySQL.
#
# - Python matches the factory host (local venv 3.10); override with --build-arg.
# - git: tests drive real git repositories (tests/test_factory_pr.py and others).
# - tzdata: the factory runs in Asia/Seoul and some tests assume that zone (TZ is passed in).
# - uid 1000 `node` + /home/node: ci_sandbox's HOME/tmpfs layout is shared with the Node
#   runner image, so the same run() works unchanged.
ARG PYTHON_VERSION=3.10
FROM python:${PYTHON_VERSION}-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates curl tzdata \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 1000 --create-home --home-dir /home/node node

USER node
ENV HOME=/home/node \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8
WORKDIR /home/node
CMD ["python", "--version"]
