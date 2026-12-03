"""Docker sandbox for CLI phases (1단계: 격리 컨테이너 + 모델 API 만 열린 egress).

티켓 실행 phase 의 `claude --print …` 를 팩토리 호스트에서 직접 띄우는 대신 **일회용
Docker 컨테이너 안에서** 띄운다. 컨테이너는:

- 그 티켓의 워크스페이스 디렉터리(`<isolated_workspaces>/ticket_<id>`) **하나만**,
  **호스트와 같은 절대경로**에 bind-mount 로 본다. 프롬프트에 박힌 경로(작업 클론,
  connected 클론)가 컨테이너 안에서도 그대로 유효하고, 마운트 위 조상 디렉터리는
  존재하지 않으므로 CLI 의 조상 `CLAUDE.md` 자동 로드(토큰 세금)도 구조적으로 없다.
- 팩토리 코드·`db_config.json`·다른 티켓의 클론·`~/.claude` 는 보이지 않는다.
- 환경변수는 **허용 목록만** 넘긴다(`_ENV_PASSTHROUGH_*`). DB_*/MYSQL_*/AWS_*/GITHUB_*
  같은 자격증명은 phase 가 `extra_env` 로 넣었더라도 컨테이너에 들어가지 않는다.
  값은 argv 가 아니라 docker 클라이언트의 env 에서 읽히게 `-e KEY` 형태로만 넘긴다
  (`ps` 에 비밀이 찍히지 않는다).
- 네트워크는 `FACTORY_SANDBOX_NETWORK` 가 가리키는 **`--internal` 도커 네트워크**에 붙는다.
  그 네트워크에는 바깥으로 나가는 경로가 없고, 유일한 출구는 같은 네트워크의
  egress 프록시(`docker/egress-proxy`, CONNECT 허용 목록 = `api.anthropic.com:443`)다.
  CLI 는 `HTTPS_PROXY` 로 그 프록시만 쓴다. dev DB·Coolify·GitHub·npm 은 연결 자체가
  안 된다.

  ⚠️ 왜 `--network none` 이 아닌가: Claude CLI 는 모델 API 에 닿아야 한 글자라도
  낸다. `--network none` 은 loopback 뿐이라 **모든 티켓이 즉시 실패**한다. "모델 API
  하나만 열린 네트워크" 가 그 의도의 실행 가능한 형태이고, 그게 internal 네트워크 +
  허용 목록 프록시다. 리터럴 `--network none` 은 `FACTORY_SANDBOX_NETWORK=none` 으로
  여전히 고를 수 있다(가짜 CLI 테스트나, 나중에 unix-socket 게이트웨이를 붙일 때).

- 자원 상한: `--memory/--cpus/--pids-limit`, `--cap-drop ALL`, `no-new-privileges`,
  `--init`(PID 1 시그널·좀비 처리). 루트 파일시스템 읽기전용(`--read-only`)은 **이 경로에는
  없다** — CLI 가 `$HOME/.claude` 에 세션을 쓰므로 tmpfs 홈과 함께 별도 실증이 필요하고, 이
  경로는 기본 off 인 1단계다. SDK 경로(`sdk_executor/container.py`)는 읽기 전용 루트 +
  tmpfs 로 이미 돌고 있고 실측도 거기서 했다(`FACTORY_SDK_SANDBOX_READONLY`).
- 종료: `--rm` 이라 정상 종료면 스스로 사라진다. 타임아웃·취소로 docker 클라이언트가
  SIGKILL 을 맞으면 컨테이너가 남을 수 있어(클라이언트만 죽고 데몬 쪽은 계속 돈다)
  phase 가 끝날 때마다 이름으로 `docker rm -f` 를 한 번 더 한다(`reap_container`).
  기동 시 `reap_all()` 이 라벨 `factory.sandbox=1` 로 잔여 컨테이너를 쓸어낸다 —
  `cleanup_all_workspaces()` 의 컨테이너 판.

켜는 법(기본 off — 코드 경로는 `FACTORY_SANDBOX_MODE=docker` 일 때만 바뀐다):

    scripts/sandbox.sh build   # 이미지 2개 (ticket-runner, egress-proxy)
    scripts/sandbox.sh up      # internal 네트워크 + 프록시 컨테이너
    scripts/sandbox.sh smoke   # 컨테이너 안에서 `claude --print` 왕복 + 차단 확인
    FACTORY_SANDBOX_MODE=docker ./start-local.sh

컨테이너 안의 CLI 인증은 `ANTHROPIC_API_KEY` 또는 `CLAUDE_CODE_OAUTH_TOKEN`
(`claude setup-token`) 을 팩토리 프로세스 env 에 두면 허용 목록을 타고 들어간다.
macOS 키체인 자격증명은 컨테이너에서 보이지 않는다.

대화하기·Q&A(`FACTORY_SANDBOX_CHAT=docker`, 티켓 스위치와 별개, 기본 off):
대화 턴(`chat_turn`)과 질문 답변(`answer_project_question`)의 CLI 도 같은 컨테이너에서
돈다. 호스트에서 돌면 skip-permissions 모델이 팩토리 사용자가 읽는 모든 파일
(`db_config.json`, `~/.factory/*`, `~/.aws`)을 읽을 수 있다 — env 허용 목록은 디스크를 막지
못한다. 컨테이너는 그 대화의 클론(또는 경량 모드의 임시 디렉터리) 하나만 본다.
대화·Q&A 는 별도 네트워크(`factory-sandbox-chat`)에 붙는다. 프로젝트 DB 는 `DB_HOST` 가
루프백(로컬 모드의 읽기 전용 계정)일 때만 MySQL 중계기(`docker/egress-proxy/mysql_relay.py`,
목적지 하나 = 호스트 MySQL, `factory_ro_p{id}` 계정만 통과)로 바꿔 넘기고, 그 밖의 DB 호스트는
중계기로 닿지 않으므로 DB_* 를 넘기지 않는다. 티켓 네트워크에는 중계기가 없다.

CLI 자신의 트레이스 span(llm_trace 2단계): internal 네트워크엔 호스트의 수신기로 가는 길이 없다.
span 중계기(`docker/egress-proxy/otel_relay.py`, `factory-otel-relay`)가 두 샌드박스 네트워크에 붙어
`POST /internal/otel/v1/traces` 한 경로만 호스트 수신기로 넘긴다. 컨테이너에는 트레이스 키
(`llm_trace.CLI_TRACE_ENV_KEYS`)를 미리 `-e KEY` 로 올리고 — 티켓 phase 는 게이트웨이 호출(=트레이스
env)보다 wrap 이 먼저라 값이 spawn 때 docker 클라이언트 env 에서 읽혀야 한다 — 엔드포인트만 중계기
주소로 고정한다. `FACTORY_SANDBOX_OTEL_RELAY=""` 면 예전처럼 트레이스 키를 버린다.

상세·근거: docs/architecture/sandbox-execution.md
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Mapping, Optional

from app.core import workspace_paths

logger = logging.getLogger(__name__)

SANDBOX_LABEL = "factory.sandbox"
DEFAULT_IMAGE = "factory-ticket-runner:latest"
DEFAULT_NETWORK = "factory-sandbox"
# Chat / Q&A only: the proxy AND the MySQL relay. The relay is not on DEFAULT_NETWORK, so a
# ticket container has no route to any database (scripts/sandbox.sh up).
DEFAULT_CHAT_NETWORK = "factory-sandbox-chat"
DEFAULT_EGRESS_PROXY = "http://factory-egress:3128"
DEFAULT_PHASES = ("execute_ticket", "execute_ticket_with_constraints")
# FACTORY_SANDBOX_CHAT=docker — the user-facing model CLIs (chat turn, Q&A answer).
CHAT_PHASES = ("chat_turn", "answer_project_question")
DEFAULT_DB_RELAY = "factory-db-relay"
DB_RELAY_PORT = "3306"
DEFAULT_AUTH_FILE = "~/.factory/claude_oauth_token"
DEFAULT_OTEL_RELAY = "http://factory-otel-relay:4318"
CONTAINER_WORKDIR_CLAUDE = "claude"

# Env passed INTO the container. Everything else — DB_*, MYSQL_*, AWS_*, GITHUB_*,
# SESSION_SECRET, GOOGLE_* — stays on the host, whatever a phase put in extra_env.
_ENV_PASSTHROUGH_EXACT = frozenset({"NO_COLOR", "LANG", "LC_ALL", "TERM"})
_ENV_PASSTHROUGH_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_")
# The project reader's DB_* — chat phases only, and only rewritten to the DB relay.
_DB_ENV_KEYS = frozenset({"DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_NAME", "SOURCE_DB_NAME"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
# CLI telemetry (llm_trace stage 2) ships spans to the factory's receiver on the host — the
# internal network reaches it only through the span relay; without one these are dropped (the
# CLI would only retry into the void).
# Any of these set → the CLI already has a way to authenticate; the token file stays unread.
_AUTH_ENV_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
_AUTH_ENV_SWITCH_PREFIX = "CLAUDE_CODE_USE_"        # Bedrock / Vertex / Foundry / gateway
# The docker CLIENT (not the container) needs these to find the same daemon the reaper uses;
# a chat turn's env is the model allowlist, which does not carry them.
_DOCKER_CLIENT_KEYS = ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY")
_AUTH_TOKEN_RE = re.compile(r"sk-ant-[A-Za-z0-9_-]+")
# Set by us when an egress proxy is configured; the CLI (Node) honours these.
_PROXY_ENV_KEYS = ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "NO_PROXY", "no_proxy")


@dataclass(frozen=True)
class SandboxConfig:
    mode: str = "off"                       # "off" | "docker"
    image: str = DEFAULT_IMAGE
    network: str = DEFAULT_NETWORK          # docker network name, or "none"
    egress_proxy: str = DEFAULT_EGRESS_PROXY  # "" → no proxy env injected
    phases: tuple = DEFAULT_PHASES
    memory: str = "4g"
    cpus: str = "2"
    pids_limit: str = "512"
    docker_cmd: str = "docker"
    # Optional `--user uid:gid` so files the CLI writes into the bind mount are owned
    # by the host account (Linux hosts; Docker Desktop maps ownership by itself).
    user: str = ""
    chat_mode: str = "off"                  # "off" | "docker" — CHAT_PHASES
    chat_network: str = DEFAULT_CHAT_NETWORK
    db_relay: str = DEFAULT_DB_RELAY        # "" → chat containers get no DB_*
    otel_relay: str = DEFAULT_OTEL_RELAY    # "" → trace env dropped, no CLI spans from the box
    # Chat phases: read into the container's CLAUDE_CODE_OAUTH_TOKEN when the env carries
    # no model credential (local: the host CLI uses the keychain, which no container sees).
    # Not for tickets — their workspace is committed and pushed, a written-out env would leave.
    auth_file: str = ""                     # from_env defaults it to DEFAULT_AUTH_FILE

    @property
    def enabled(self) -> bool:
        return "docker" in (self.mode, self.chat_mode)

    def is_chat_phase(self, phase_name: str) -> bool:
        return self.chat_mode == "docker" and phase_name in CHAT_PHASES

    def applies_to(self, phase_name: str) -> bool:
        return ((self.mode == "docker" and phase_name in self.phases)
                or self.is_chat_phase(phase_name))

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "SandboxConfig":
        e = os.environ if environ is None else environ
        mode = _mode(e, "FACTORY_SANDBOX_MODE")
        chat_mode = _mode(e, "FACTORY_SANDBOX_CHAT")
        phases_raw = e.get("FACTORY_SANDBOX_PHASES")
        phases = tuple(p.strip() for p in phases_raw.split(",") if p.strip()) if phases_raw else DEFAULT_PHASES
        return cls(
            mode=mode,
            image=e.get("FACTORY_SANDBOX_IMAGE") or DEFAULT_IMAGE,
            network=(e.get("FACTORY_SANDBOX_NETWORK") or DEFAULT_NETWORK).strip(),
            egress_proxy=(e.get("FACTORY_SANDBOX_EGRESS_PROXY", DEFAULT_EGRESS_PROXY) or "").strip(),
            phases=phases,
            memory=e.get("FACTORY_SANDBOX_MEMORY") or "4g",
            cpus=e.get("FACTORY_SANDBOX_CPUS") or "2",
            pids_limit=e.get("FACTORY_SANDBOX_PIDS") or "512",
            docker_cmd=e.get("FACTORY_SANDBOX_DOCKER") or "docker",
            user=(e.get("FACTORY_SANDBOX_USER") or "").strip(),
            chat_mode=chat_mode,
            chat_network=(e.get("FACTORY_SANDBOX_CHAT_NETWORK") or DEFAULT_CHAT_NETWORK).strip(),
            db_relay=(e.get("FACTORY_SANDBOX_DB_RELAY", DEFAULT_DB_RELAY) or "").strip(),
            otel_relay=(e.get("FACTORY_SANDBOX_OTEL_RELAY", DEFAULT_OTEL_RELAY) or "").strip().rstrip("/"),
            auth_file=(e.get("FACTORY_SANDBOX_AUTH_FILE", DEFAULT_AUTH_FILE) or "").strip(),
        )


def _mode(e: Mapping[str, str], key: str) -> str:
    mode = (e.get(key) or "off").strip().lower()
    if mode not in ("off", "docker"):
        logger.warning("[Sandbox] unknown %s=%r — treating as off", key, mode)
        return "off"
    return mode


@dataclass
class SandboxSpec:
    """What the phase runtime should actually spawn."""
    command: List[str]
    cwd: str
    env: Dict[str, str]
    sandboxed: bool = False
    container_name: Optional[str] = None
    mount_root: Optional[str] = None
    dropped_env_keys: List[str] = field(default_factory=list)
    docker_cmd: str = "docker"

    @property
    def metadata(self) -> Dict[str, object]:
        if not self.sandboxed:
            return {}
        return {
            "sandbox": "docker",
            "sandbox_container": self.container_name,
            "sandbox_mount": self.mount_root,
            "sandbox_env_dropped": list(self.dropped_env_keys),
        }


def mount_root_for(cwd: str) -> str:
    """The one host directory the container gets to see.

    The ticket's whole `ticket_<id>` directory when `cwd` is inside one (the main
    clone and the connected clone both live there, and the prompt names both by
    absolute path); otherwise just `cwd`.
    """
    resolved = Path(cwd).resolve()
    root = workspace_paths.ISOLATED_WORKSPACES_DIR.resolve()
    try:
        rel = resolved.relative_to(root)
    except ValueError:
        return str(resolved)
    if rel.parts and rel.parts[0].startswith("ticket_"):
        return str(root / rel.parts[0])
    return str(resolved)


def worker_label() -> str:
    """`factory.worker=<id>` — so a sibling instance on the same host reaps only its own
    containers. Without it `reap_all()` at startup kills a running ticket's sandbox."""
    from app.services.ticket_claim import worker_id
    return f"factory.worker={worker_id()}"


def _passthrough(key: str) -> bool:
    from app.core.claude_auth import OAUTH_ENV, api_key_mode
    if key in OAUTH_ENV and api_key_mode():
        return False                    # FACTORY_CLAUDE_AUTH=api_key: the key pays, never the subscription
    return key in _ENV_PASSTHROUGH_EXACT or key.startswith(_ENV_PASSTHROUGH_PREFIXES)


def _normalize_url(url: str) -> str:
    """`factory-otel-relay:4318` → `http://factory-otel-relay:4318` (a bare host:port gave an endpoint
    the CLI could not use and an empty NO_PROXY)."""
    url = (url or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "http://" + url
    return url


def _host_of(url: str) -> str:
    from urllib.parse import urlsplit

    return urlsplit(url).hostname or ""


def _read_auth_file(path: str) -> str:
    """The `sk-ant-…` token in `path` — the file may be the whole `claude setup-token`
    transcript (banner, wrapped lines), and a raw line break in the header fails auth."""
    if not path:
        return ""
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    m = _AUTH_TOKEN_RE.search(text)
    return m.group(0) if m else ""


def container_name_for(ticket_id: Optional[int]) -> str:
    return f"factory-sandbox-t{ticket_id if ticket_id is not None else 'none'}-{uuid.uuid4().hex[:8]}"


def wrap_phase(
    *,
    command: List[str],
    cwd: str,
    env: Dict[str, str],
    phase_name: str,
    ticket_id: Optional[int] = None,
    config: Optional[SandboxConfig] = None,
    trace_env: Optional[Dict[str, str]] = None,
) -> SandboxSpec:
    """Rewrite (command, cwd, env) so the phase runs inside a sandbox container.

    Pure: no docker call happens here. Returns the inputs untouched when the sandbox
    is off or the phase is not in `FACTORY_SANDBOX_PHASES` — with `trace_env` merged in.

    `trace_env` = THIS call's `handle.cli_env()`, passed apart from `env`: inside the box only
    those trace values may reach the CLI. Trace-named keys already in `env` are the factory
    process's own (a ticket's env is the whole process env) and are removed — listing every trace
    key as `-e KEY` would otherwise ship them into the container with tracing off (#review).
    A PTY phase passes none here: its trace env is merged into the client env at spawn.
    """
    cfg = config or SandboxConfig.from_env()
    if not cfg.applies_to(phase_name):
        return SandboxSpec(command=list(command), cwd=cwd, env={**env, **(trace_env or {})})

    if not command:
        raise ValueError("sandbox: empty command")

    mount_root = mount_root_for(cwd)
    # -w must name the path as mounted: a cwd under a symlink (macOS /var → /private/var,
    # where tempfile puts the lightweight chat dir) does not exist inside the container.
    workdir = str(Path(cwd).resolve())
    name = container_name_for(ticket_id)
    chat = cfg.is_chat_phase(phase_name)

    # Container env = allowlisted host/phase env + proxy settings. `-e KEY` (no value)
    # makes docker read the value from the client's own env, so secrets never sit in argv.
    from app.services.llm_trace import CLI_SPAN_PATH, CLI_TRACE_ENDPOINT_KEY, CLI_TRACE_ENV_KEYS

    trace_keys = frozenset(CLI_TRACE_ENV_KEYS)
    # a span relay is usable only on a real network (`--network none` reaches nothing)
    otel_relay = _normalize_url(cfg.otel_relay) if cfg.network != "none" else ""
    client_env = {k: v for k, v in env.items() if k not in trace_keys}
    if otel_relay:
        client_env.update(trace_env or {})
    passed: List[str] = []
    dropped: List[str] = []
    # Only a loopback DB is the relay's one target (the host's MySQL); any other host is
    # out of the relay's reach, so its credentials stay on the host.
    relay_db = bool(chat and cfg.db_relay
                    and (env.get("DB_HOST") or "").strip().lower() in _LOOPBACK_HOSTS)
    for key in sorted(env):
        if key in _PROXY_ENV_KEYS:
            # The host's proxy settings are the host's; the container gets ours below.
            client_env.pop(key, None)
            continue
        if key in trace_keys:
            dropped.append(key)          # the process's own value — never this call's (see above)
            continue
        if key in _DB_ENV_KEYS:
            (passed if relay_db else dropped).append(key)
            continue
        (passed if _passthrough(key) else dropped).append(key)
    if relay_db:
        client_env["DB_HOST"] = cfg.db_relay
        client_env["DB_PORT"] = DB_RELAY_PORT
        if "DB_PORT" not in passed:
            passed.append("DB_PORT")
    has_auth = any(env.get(k) for k in _AUTH_ENV_KEYS) or any(
        k.startswith(_AUTH_ENV_SWITCH_PREFIX) and env.get(k) for k in env)
    from app.core.claude_auth import token_file_allowed
    if chat and not has_auth and token_file_allowed():
        token = _read_auth_file(cfg.auth_file)
        if token:
            from app.services.llm_trace import register_secret
            register_secret(token)      # the model can read its own env and echo it → trace
            client_env["CLAUDE_CODE_OAUTH_TOKEN"] = token
            passed.append("CLAUDE_CODE_OAUTH_TOKEN")
    # literal `-e K=V`: values that are not secrets and must NOT come from the client env
    literal: List[str] = []
    if otel_relay:
        # Every trace key, present now or not: a ticket phase merges its trace env into the
        # client env only at spawn (PTYPhaseSession.run, after this wrap); `-e KEY` for a key the
        # client does not have sets nothing. The endpoint is the relay, whatever the client says.
        passed.extend(k for k in CLI_TRACE_ENV_KEYS if k != CLI_TRACE_ENDPOINT_KEY)
        literal.append(f"{CLI_TRACE_ENDPOINT_KEY}={otel_relay}{CLI_SPAN_PATH}")
    if cfg.egress_proxy:
        for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            client_env[key] = cfg.egress_proxy
            passed.append(key)
        # the span relay is plain HTTP on the same network: never through the CONNECT proxy
        no_proxy = _host_of(otel_relay) if otel_relay else ""
        for key in ("NO_PROXY", "no_proxy"):
            client_env[key] = no_proxy
            passed.append(key)
    # docker itself must still find its socket/config on the host: the client env is
    # the phase env (minus its own proxy vars) plus the factory's DOCKER_*; only `passed`
    # reaches the container.
    for key in _DOCKER_CLIENT_KEYS:
        if key not in client_env and os.environ.get(key):
            client_env[key] = os.environ[key]

    docker_args: List[str] = [
        cfg.docker_cmd, "run", "--rm", "-i", "--init",
        "--name", name,
        "--label", f"{SANDBOX_LABEL}=1",
        "--label", worker_label(),
        "--label", f"factory.ticket={ticket_id if ticket_id is not None else 'none'}",
        "--label", f"factory.phase={phase_name}",
        "--network", cfg.chat_network if chat else cfg.network,
        "--memory", cfg.memory,
        "--cpus", cfg.cpus,
        "--pids-limit", cfg.pids_limit,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "-v", f"{mount_root}:{mount_root}",
        "-w", workdir,
        # The clone is owned by the host account, not the container user; without
        # this git inside the box refuses every command with "dubious ownership".
        "-e", "GIT_CONFIG_COUNT=1", "-e", "GIT_CONFIG_KEY_0=safe.directory", "-e", "GIT_CONFIG_VALUE_0=*",
    ]
    if cfg.user:
        docker_args.extend(["--user", cfg.user])
    for key in passed:
        docker_args.extend(["-e", key])
    for kv in literal:
        docker_args.extend(["-e", kv])
    docker_args.append(cfg.image)
    # command[0] is the HOST's claude binary path; inside the image it's just `claude`.
    docker_args.append(CONTAINER_WORKDIR_CLAUDE)
    docker_args.extend(command[1:])

    if dropped:
        logger.info(
            "[Sandbox] phase=%s ticket=%s container=%s mount=%s env_dropped=%d",
            phase_name, ticket_id, name, mount_root, len(dropped),
        )
    return SandboxSpec(
        command=docker_args,
        cwd=workdir,
        env=client_env,
        sandboxed=True,
        container_name=name,
        mount_root=mount_root,
        dropped_env_keys=dropped,
        docker_cmd=cfg.docker_cmd,
    )


async def _docker(docker_cmd: str, *args: str, timeout: float = 30.0) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            docker_cmd, *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode or 0, (out or b"").decode("utf-8", "replace")
    except FileNotFoundError:
        return 127, f"{docker_cmd}: not found"
    except asyncio.TimeoutError:
        return 124, "docker: timeout"


async def reap_container(name: str, *, docker_cmd: str = "docker") -> None:
    """Best-effort `docker rm -f <name>` after a phase — a no-op when `--rm` already did it."""
    code, out = await _docker(docker_cmd, "rm", "-f", name)
    if code == 0:
        # Routine: `docker rm -f` also succeeds while a `--rm` container is still being removed,
        # so this fires after ordinary phases — INFO read as "something was left behind".
        logger.debug("[Sandbox] reaped leftover container %s", name)
    elif "No such container" not in out and code != 127:
        logger.warning("[Sandbox] reap %s failed (%s): %s", name, code, out.strip()[:200])


async def reap_dead_owners(config: Optional[SandboxConfig] = None) -> int:
    """Remove the sandbox containers whose owner (`factory.worker=<host>:<pid>`) is a process on
    THIS host that is gone. `reap_all` only ever takes our OWN label, so a killed process's
    container kept running its CLI — and its model call — after the process died (review,
    measured: 17 s past the restart, up to the phase timeout in general). A live sibling's,
    another host's and a named worker's containers are left alone (`factory_verify.owner_is_gone`).
    Returns the number removed, 0 when the sandbox is off; RAISES when Docker cannot be listed
    — `llm_gateway.release_dead_owners` must not call such a call finished then."""
    cfg = config or SandboxConfig.from_env()
    if not cfg.enabled:
        return 0
    from app.services.factory_verify import owner_is_gone

    code, out = await _docker(cfg.docker_cmd, "ps", "-a", "--filter", f"label={SANDBOX_LABEL}=1",
                              "--format", '{{.ID}} {{.Label "factory.worker"}}')
    if code != 0:
        raise RuntimeError(f"docker ps exit {code}: {out.strip()[:200]}")
    # the label is `worker_id()`, cut at 64 chars: a 64-char one may name the wrong pid (review)
    ids = [ident for ident, _, owner in (line.strip().partition(" ") for line in out.splitlines())
           if ident and len(owner) < 64 and owner_is_gone(owner)]
    if not ids:
        return 0
    code, out = await _docker(cfg.docker_cmd, "rm", "-f", *ids, timeout=120)
    if code != 0:
        raise RuntimeError(f"docker rm exit {code}: {out.strip()[:200]}")
    logger.info("[Sandbox] removed %d container(s) of a dead factory process", len(ids))
    return len(ids)


async def reap_all(config: Optional[SandboxConfig] = None, *, all_workers: bool = False) -> int:
    """Startup/shutdown sweep of the containers **this instance** labelled.

    ⚠️ Scoped to `factory.worker=<our id>` by default. It used to sweep every
    `factory.sandbox=1` container, which on a host running two instances kills a sibling's
    RUNNING ticket sandbox at startup. `all_workers=True` restores the old behaviour for
    the one case that wants it: cleaning up after instances that are gone (scripts).
    """
    cfg = config or SandboxConfig.from_env()
    if not cfg.enabled:
        return 0
    filters = ["--filter", f"label={SANDBOX_LABEL}=1"]
    if not all_workers:
        filters += ["--filter", f"label={worker_label()}"]
    code, out = await _docker(cfg.docker_cmd, "ps", "-aq", *filters)
    if code != 0:
        logger.warning("[Sandbox] reap_all: docker ps failed (%s): %s", code, out.strip()[:200])
        return 0
    ids = [line.strip() for line in out.splitlines() if line.strip()]
    if not ids:
        return 0
    code, out = await _docker(cfg.docker_cmd, "rm", "-f", *ids, timeout=120)
    if code != 0:
        logger.warning("[Sandbox] reap_all: rm failed (%s): %s", code, out.strip()[:200])
        return 0
    logger.info("[Sandbox] reaped %d leftover sandbox container(s)", len(ids))
    return len(ids)
