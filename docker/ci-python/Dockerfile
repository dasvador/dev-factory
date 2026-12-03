# Python CI image: the post-commit steps of the Python API stack (py_api — app/services/ci_sandbox.py).
#
# The project's own virtualenv is made IN the mounted workspace (`python3 -m venv .venv`), so the
# image only needs a python with venv + pip. Same posture as the Node runner: non-root `node`
# user (uid 1000) with a tmpfs HOME, read-only root, the workspace the only mount.
FROM python:3.12-slim-bookworm

RUN useradd --create-home --uid 1000 --shell /bin/sh node
USER node
ENV HOME=/home/node \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LANG=C.UTF-8
WORKDIR /home/node
CMD ["python3", "--version"]
