"""대화하기·Q&A CLI 의 컨테이너 격리 — `FACTORY_SANDBOX_CHAT=docker`.

호스트에서 도는 skip-permissions 모델은 env 허용 목록과 무관하게 팩토리 사용자가 읽는 모든
파일(db_config.json, ~/.factory, ~/.aws)을 읽는다. 이 스위치는 대화 턴과 질문 답변 CLI 를 그
대화의 디렉터리 하나만 보는 컨테이너로 옮기고, 프로젝트 DB 는 목적지가 하나뿐인 DB 중계기로만
닿게 한다(sandbox_runner, docker/egress-proxy/mysql_relay.py).
"""
import asyncio
import json
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anyio
import pytest

from app.services import conversation_service as cs
from app.services import llm_gateway as gw
from app.services import sandbox_runner
from app.services.sandbox_runner import CHAT_PHASES, SandboxConfig, wrap_phase

IMAGE = sandbox_runner.DEFAULT_IMAGE
CMD = ["/host/bin/claude", "--print", "--model", "sonnet"]
READER = {"DB_HOST": "127.0.0.1", "DB_PORT": "3307", "DB_USER": "factory_ro_p7",
          "DB_PASSWORD": "reader-pw", "DB_NAME": "p7_db", "SOURCE_DB_NAME": "p3_db"}


def _chat_cfg(**over):
    base = dict(chat_mode="docker", auth_file="")
    base.update(over)
    return SandboxConfig(**base)


def _container_keys(command):
    head = command[:command.index(IMAGE)]
    return [head[i + 1] for i, a in enumerate(head) if a == "-e" and "=" not in head[i + 1]]


# ------------------------------------------------------------------ scope ----

def test_chat_switch_is_separate_from_the_ticket_switch():
    tickets_only = SandboxConfig.from_env({"FACTORY_SANDBOX_MODE": "docker"})
    assert tickets_only.applies_to("execute_ticket")
    assert not any(tickets_only.applies_to(p) for p in CHAT_PHASES)

    chat_only = SandboxConfig.from_env({"FACTORY_SANDBOX_CHAT": "docker"})
    assert all(chat_only.applies_to(p) for p in CHAT_PHASES)
    assert not chat_only.applies_to("execute_ticket")
    assert chat_only.enabled                      # reap_all sweeps chat containers too

    assert not SandboxConfig.from_env({}).enabled
    assert not SandboxConfig.from_env({"FACTORY_SANDBOX_CHAT": "yes"}).enabled   # unknown → off


def test_chat_off_leaves_the_turn_untouched():
    spec = wrap_phase(command=CMD, cwd="/tmp/w", env=dict(READER), phase_name="chat_turn",
                      config=SandboxConfig())
    assert (spec.command, spec.cwd, spec.env, spec.sandboxed) == (CMD, "/tmp/w", READER, False)


# ------------------------------------------------------------------ project DB via the relay ----

def test_a_loopback_reader_is_rewritten_to_the_relay():
    spec = wrap_phase(command=CMD, cwd="/tmp", env=dict(READER), phase_name="chat_turn", config=_chat_cfg())
    keys = _container_keys(spec.command)
    assert set(READER) <= set(keys)
    assert spec.env["DB_HOST"] == sandbox_runner.DEFAULT_DB_RELAY
    assert spec.env["DB_PORT"] == "3306"          # the relay's port, not the host MySQL's
    assert spec.env["DB_PASSWORD"] == "reader-pw"
    assert "reader-pw" not in " ".join(spec.command)
    assert keys.count("DB_PORT") == 1


@pytest.mark.parametrize("host", ["10.0.0.5", "rds.example.com", ""])
def test_a_db_the_relay_cannot_reach_never_enters_the_container(host):
    spec = wrap_phase(command=CMD, cwd="/tmp", env={**READER, "DB_HOST": host}, phase_name="chat_turn",
                      config=_chat_cfg())
    assert not set(READER) & set(_container_keys(spec.command))
    assert set(READER) <= set(spec.dropped_env_keys)


def test_no_relay_configured_means_no_db():
    spec = wrap_phase(command=CMD, cwd="/tmp", env=dict(READER), phase_name="answer_project_question",
                      config=_chat_cfg(db_relay=""))
    assert not set(READER) & set(_container_keys(spec.command))


def test_ticket_phases_never_get_db_credentials_even_on_loopback():
    spec = wrap_phase(command=CMD, cwd="/tmp", env=dict(READER), phase_name="execute_ticket",
                      config=SandboxConfig(mode="docker", chat_mode="docker", auth_file=""))
    assert not set(READER) & set(_container_keys(spec.command))


# ------------------------------------------------------------------ env hygiene ----

def test_without_a_span_relay_cli_telemetry_is_dropped_inside_the_box():
    env = {"CLAUDE_CODE_ENABLE_TELEMETRY": "1", "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
           "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:8888/internal/otel",
           "OTEL_EXPORTER_OTLP_HEADERS": "X-Factory-Trace-Token=abc", "TRACEPARENT": "00-aa-bb-01",
           "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-x"}
    spec = wrap_phase(command=CMD, cwd="/tmp", env=env, phase_name="chat_turn", config=_chat_cfg(otel_relay=""))
    keys = _container_keys(spec.command)
    assert "CLAUDE_CODE_OAUTH_TOKEN" in keys
    for k in ("CLAUDE_CODE_ENABLE_TELEMETRY", "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA",
              "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_HEADERS", "TRACEPARENT"):
        assert k not in keys, k
    assert not any(a.startswith("OTEL_") for a in spec.command)


def test_workdir_is_the_resolved_path_the_mount_exposes(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    spec = wrap_phase(command=CMD, cwd=str(link), env={}, phase_name="chat_turn", config=_chat_cfg())
    head = spec.command[:spec.command.index(IMAGE)]
    resolved = str(real.resolve())
    assert head[head.index("-w") + 1] == resolved
    assert f"{resolved}:{resolved}" in head
    assert spec.cwd == resolved


def test_chat_containers_use_their_own_network_tickets_do_not():
    chat = wrap_phase(command=CMD, cwd="/tmp", env={}, phase_name="chat_turn", config=_chat_cfg())
    head = chat.command[:chat.command.index(IMAGE)]
    assert head[head.index("--network") + 1] == sandbox_runner.DEFAULT_CHAT_NETWORK
    ticket = wrap_phase(command=CMD, cwd="/tmp", env={}, phase_name="execute_ticket",
                        config=SandboxConfig(mode="docker", chat_mode="docker"))
    head = ticket.command[:ticket.command.index(IMAGE)]
    assert head[head.index("--network") + 1] == sandbox_runner.DEFAULT_NETWORK   # no relay there


def test_the_docker_client_keeps_the_factorys_daemon(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/other.sock")
    monkeypatch.setenv("DOCKER_CONTEXT", "colima")
    spec = wrap_phase(command=CMD, cwd="/tmp", env={"NO_COLOR": "1"}, phase_name="chat_turn",
                      config=_chat_cfg())
    assert spec.env["DOCKER_HOST"] == "unix:///tmp/other.sock"      # same daemon the reaper uses
    assert spec.env["DOCKER_CONTEXT"] == "colima"
    assert "DOCKER_HOST" not in _container_keys(spec.command)


# ------------------------------------------------------------------ CLI auth ----

def test_auth_token_is_extracted_from_a_setup_token_transcript(tmp_path, monkeypatch):
    token = "sk-ant-oat01-" + "A1b2_C3-" * 8
    f = tmp_path / "tok"
    f.write_text("Your OAuth token (valid for 1 year):\n\n" + token + "\n\nStore this token securely.\n")
    registered = []
    monkeypatch.setattr("app.services.llm_trace.register_secret", registered.append)
    spec = wrap_phase(command=CMD, cwd="/tmp", env={}, phase_name="chat_turn",
                      config=_chat_cfg(auth_file=str(f)))
    assert spec.env["CLAUDE_CODE_OAUTH_TOKEN"] == token          # no banner, no line break
    assert "CLAUDE_CODE_OAUTH_TOKEN" in _container_keys(spec.command)
    assert token not in " ".join(spec.command)
    assert registered == [token]                                 # masked out of traces


def test_an_env_credential_wins_and_the_file_is_not_read(tmp_path):
    f = tmp_path / "tok"
    f.write_text("sk-ant-oat01-fromfile")
    spec = wrap_phase(command=CMD, cwd="/tmp", env={"ANTHROPIC_API_KEY": "sk-ant-api-env"},
                      phase_name="chat_turn", config=_chat_cfg(auth_file=str(f)))
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in spec.env
    spec = wrap_phase(command=CMD, cwd="/tmp", env={}, phase_name="chat_turn",
                      config=_chat_cfg(auth_file=str(tmp_path / "missing")))
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in spec.env


def test_the_token_file_is_never_read_for_a_ticket(tmp_path):
    f = tmp_path / "tok"
    f.write_text("sk-ant-oat01-fromfile")
    spec = wrap_phase(command=CMD, cwd="/tmp", env={}, phase_name="execute_ticket",
                      config=SandboxConfig(mode="docker", auth_file=str(f)))
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in spec.env      # a ticket's workspace is pushed


@pytest.mark.parametrize("env", [{"ANTHROPIC_AUTH_TOKEN": "x"}, {"CLAUDE_CODE_USE_BEDROCK": "1"},
                                 {"CLAUDE_CODE_USE_VERTEX": "1"}])
def test_any_other_credential_keeps_the_file_unread(tmp_path, env):
    f = tmp_path / "tok"
    f.write_text("sk-ant-oat01-fromfile")
    spec = wrap_phase(command=CMD, cwd="/tmp", env=env, phase_name="chat_turn",
                      config=_chat_cfg(auth_file=str(f)))
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in spec.env


def test_a_non_utf8_token_file_does_not_break_the_phase(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.llm_trace.register_secret", lambda v: None)
    f = tmp_path / "tok"
    f.write_bytes(b"\xff\xfe banner \x80\n sk-ant-oat01-Ok_1\n")
    spec = wrap_phase(command=CMD, cwd="/tmp", env={}, phase_name="chat_turn",
                      config=_chat_cfg(auth_file=str(f)))
    assert spec.env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-Ok_1"


# ------------------------------------------------------------------ the streaming turn ----

@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_GATEWAY", "on")
    monkeypatch.delenv("FACTORY_LLM_MAX_INFLIGHT", raising=False)
    st = gw.MemoryGatewayStore()
    monkeypatch.setattr(gw, "_default_store", st)
    monkeypatch.setattr("app.services.ticket_claim.worker_id", lambda environ=None: "test-worker")
    return st


def _proc(lines):
    lines = list(lines)

    class _Stdout:
        async def readline(self):
            return lines.pop(0) if lines else b""

    class _Stderr:
        async def read(self):
            return b""

    proc = SimpleNamespace(stdout=_Stdout(), stderr=_Stderr(), returncode=0)
    proc.stdin = SimpleNamespace(write=lambda b: None, drain=AsyncMock(), close=lambda: None)
    proc.wait = AsyncMock(return_value=0)
    proc.kill = lambda: None
    return proc


def _text(t):
    return json.dumps({"type": "stream_event", "event": {
        "type": "content_block_delta", "delta": {"type": "text_delta", "text": t}}}).encode()


def _result(text):
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text,
                       "total_cost_usd": 0.01, "num_turns": 1, "usage": {}}).encode()


async def _turn(tmp_path, proc):
    # through a symlink: the docker client must start in the RESOLVED dir (= the mount)
    real = tmp_path / "clone"
    real.mkdir(exist_ok=True)
    link = tmp_path / "link"
    if not link.exists():
        link.symlink_to(real)
    spawn = AsyncMock(return_value=proc)
    reap = AsyncMock()
    with patch.object(cs, "_referenced_tickets_section", AsyncMock(return_value="")), \
         patch.object(cs, "_build_system_context", AsyncMock(return_value="SYS")), \
         patch("app.services.rag_retrieval_service.retrieve_for_context", AsyncMock(return_value=("", []))), \
         patch.object(sandbox_runner, "reap_container", reap), \
         patch.object(cs, "_list_untracked", lambda *a, **kw: set()), \
         patch.object(cs, "_revert_tracked_changes", lambda cwd: []), \
         patch.object(asyncio, "create_subprocess_exec", spawn):
        events = [ev async for ev in cs.stream_turn(
            project_id=7, history=[], user_text="q", image_rel_paths=[], cwd=str(link),
            code_mode=True, db_env=dict(READER))]
    return events, spawn, reap


@pytest.mark.asyncio
async def test_stream_turn_spawns_docker_and_reaps_the_container(tmp_path, store, monkeypatch):
    monkeypatch.setenv("FACTORY_SANDBOX_CHAT", "docker")
    monkeypatch.setenv("FACTORY_SANDBOX_DOCKER", "/fake/docker")
    monkeypatch.setenv("FACTORY_SANDBOX_AUTH_FILE", "")
    monkeypatch.setenv("MYSQL_PASSWORD", "factory-root-pw")
    events, spawn, reap = await _turn(tmp_path, _proc([_text("ok"), _result("ok")]))

    assert events[-1] == {"type": "done", "content": "ok"}
    argv = list(spawn.await_args.args)
    kwargs = spawn.await_args.kwargs
    assert argv[:2] == ["/fake/docker", "run"]
    assert "factory.phase=chat_turn" in argv
    assert kwargs["cwd"] == str((tmp_path / "clone").resolve())
    keys = _container_keys(argv)
    assert "DB_PASSWORD" in keys and kwargs["env"]["DB_HOST"] == sandbox_runner.DEFAULT_DB_RELAY
    assert "MYSQL_PASSWORD" not in keys and "factory-root-pw" not in " ".join(argv)
    reap.assert_awaited_once()
    assert reap.await_args.args[0] == argv[argv.index("--name") + 1]


@pytest.mark.asyncio
async def test_stream_turn_without_the_switch_runs_the_host_cli(tmp_path, store, monkeypatch):
    monkeypatch.delenv("FACTORY_SANDBOX_CHAT", raising=False)
    events, spawn, reap = await _turn(tmp_path, _proc([_text("ok"), _result("ok")]))
    assert spawn.await_args.args[0] == "claude"
    assert spawn.await_args.kwargs["env"]["DB_HOST"] == "127.0.0.1"
    reap.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["asyncio", "anyio"])
async def test_a_disconnect_still_reaps_the_container(tmp_path, store, monkeypatch, mode):
    """Starlette cancels a disconnected stream through an anyio cancel scope, which re-delivers
    the cancel into the generator's cleanup: an awaited reap after `await proc.wait()` never
    ran and the container kept the CLI spending (review repro). The reap is detached now."""
    monkeypatch.setenv("FACTORY_SANDBOX_CHAT", "docker")
    monkeypatch.setenv("FACTORY_SANDBOX_DOCKER", "/fake/docker")
    monkeypatch.setenv("FACTORY_SANDBOX_AUTH_FILE", "")

    class _Stdout:
        async def readline(self):
            await asyncio.sleep(3600)

    class _Stderr:
        async def read(self):
            return b""

    proc = SimpleNamespace(stdout=_Stdout(), stderr=_Stderr(), returncode=None)
    proc.stdin = SimpleNamespace(write=lambda b: None, drain=AsyncMock(), close=lambda: None)

    async def wait():
        await asyncio.sleep(0.05)       # a SIGKILLed docker client takes a loop turn to be reaped
        proc.returncode = -9
        return -9
    proc.wait = wait
    proc.kill = lambda: None
    reap = AsyncMock()

    async def consume():
        async for _ in cs.stream_turn(project_id=7, history=[], user_text="q", image_rel_paths=[],
                                      cwd=str(tmp_path), code_mode=True, db_env=dict(READER)):
            pass

    with patch.object(cs, "_referenced_tickets_section", AsyncMock(return_value="")), \
         patch.object(cs, "_build_system_context", AsyncMock(return_value="SYS")), \
         patch("app.services.rag_retrieval_service.retrieve_for_context", AsyncMock(return_value=("", []))), \
         patch.object(sandbox_runner, "reap_container", reap), \
         patch.object(cs, "_list_untracked", lambda *a, **kw: set()), \
         patch.object(cs, "_revert_tracked_changes", lambda cwd: []), \
         patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)):
        if mode == "anyio":
            async with anyio.create_task_group() as tg:
                tg.start_soon(consume)
                await anyio.sleep(0.3)
                tg.cancel_scope.cancel()
        else:
            t = asyncio.ensure_future(consume())
            await asyncio.sleep(0.3)
            t.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t
        await asyncio.sleep(0.3)
    reap.assert_awaited_once()


# ------------------------------------------------------------------ the MySQL relay ----

RELAY = Path(__file__).resolve().parent.parent / "docker" / "egress-proxy" / "mysql_relay.py"
CLIENT_PROTOCOL_41, CLIENT_SSL, CLIENT_COMPRESS = 0x200, 0x800, 0x20


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _packet(seq, payload):
    n = len(payload)
    return bytes((n & 0xFF, n >> 8 & 0xFF, n >> 16 & 0xFF, seq)) + payload


def _read_packet(sock):
    head = b""
    while len(head) < 4:
        chunk = sock.recv(4 - len(head))
        if not chunk:
            return None
        head += chunk
    n = head[0] | head[1] << 8 | head[2] << 16
    body = b""
    while len(body) < n:
        body += sock.recv(n - len(body))
    return head[3], body


def _greeting():
    caps = CLIENT_PROTOCOL_41 | CLIENT_SSL | CLIENT_COMPRESS | 0x8000
    return (b"\x0a" + b"9.6.0\0" + struct.pack("<I", 42) + b"abcdefgh" + b"\0"
            + struct.pack("<H", caps) + b"\x21" + struct.pack("<H", 2) + struct.pack("<H", 0) + b"\x15" + b"\0" * 10)


def _response(user, caps=CLIENT_PROTOCOL_41 | 0x8000):
    return struct.pack("<I", caps) + struct.pack("<I", 1 << 24) + b"\x21" + b"\0" * 23 + user.encode() + b"\0" + b"\x00"


@pytest.fixture
def relay_env():
    return {}


@pytest.fixture
def relay(relay_env):
    target_port, relay_port = _free_port(), _free_port()
    upstream = socket.socket()
    upstream.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    upstream.bind(("127.0.0.1", target_port))
    upstream.listen(4)
    upstream.settimeout(5)
    proc = subprocess.Popen([sys.executable, str(RELAY)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            env={"RELAY_TARGET": f"127.0.0.1:{target_port}", "RELAY_PORT": str(relay_port),
                                 **relay_env})
    deadline = time.time() + 10
    while True:                                   # wait for the relay to listen
        try:
            socket.create_connection(("127.0.0.1", relay_port), timeout=1).close()
            if not relay_env.get("RELAY_ALLOW_FROM"):
                upstream.accept()[0].close()      # drain the probe's upstream leg
            break
        except OSError:
            if time.time() > deadline:
                raise
            time.sleep(0.05)

    def connect(response):
        """(what the client saw as greeting, what upstream received after the greeting, client)"""
        client = socket.create_connection(("127.0.0.1", relay_port), timeout=5)
        try:
            server, _ = upstream.accept()
        except socket.timeout:
            return None, None, client, None
        server.settimeout(2)
        server.sendall(_packet(0, _greeting()))
        seen = _read_packet(client)
        client.sendall(_packet(1, response))
        try:
            got = _read_packet(server)
        except OSError:
            got = None
        return seen, got, client, server

    yield connect
    proc.kill()
    proc.wait()
    upstream.close()


def test_relay_hides_ssl_and_admits_a_project_reader(relay):
    (seq, greeting), got, client, server = relay(_response("factory_ro_p245"))
    flags_at = greeting.index(b"\0", 1) + 1 + 4 + 8 + 1
    assert not struct.unpack_from("<H", greeting, flags_at)[0] & CLIENT_SSL   # client can't upgrade
    assert not struct.unpack_from("<H", greeting, flags_at)[0] & CLIENT_COMPRESS
    assert greeting[flags_at + 2:] == _greeting()[flags_at + 2:]              # rest untouched
    assert got == (1, _response("factory_ro_p245"))                              # forwarded as is
    server.sendall(b"pong")                                                   # then a plain pipe
    assert client.recv(4) == b"pong"


@pytest.mark.parametrize("user", ["root", "factory_app", "factory_ro", "factory_ro_p245x", "FACTORY_RO_P1", ""])
def test_relay_refuses_every_other_account(relay, user):
    _, got, client, _ = relay(_response(user))
    assert got is None                                   # nothing reached MySQL
    assert client.recv(1) == b""                         # and the client was dropped


@pytest.mark.parametrize("response", [
    # a real SSLRequest (32 bytes, no username)
    struct.pack("<I", CLIENT_PROTOCOL_41 | CLIENT_SSL) + struct.pack("<I", 1 << 24) + b"\x21" + b"\0" * 23,
    # an allowed username, but the SSL bit still set: what follows would be TLS we cannot read
    _response("factory_ro_p1", caps=CLIENT_PROTOCOL_41 | CLIENT_SSL | 0x8000),
    # pre-4.1 client
    _response("factory_ro_p1", caps=0x8000),
    # compression would hide every later packet from the COM_CHANGE_USER check
    _response("factory_ro_p1", caps=CLIENT_PROTOCOL_41 | CLIENT_COMPRESS | 0x8000),
])
def test_relay_refuses_a_client_that_still_asks_for_tls(relay, response):
    _, got, client, _ = relay(response)
    assert got is None
    assert client.recv(1) == b""


def test_relay_passes_commands_but_refuses_a_change_of_user(relay):
    _, got, client, server = relay(_response("factory_ro_p245"))
    assert got is not None
    server.sendall(_packet(2, b"\x00\x00\x00\x02\x00\x00\x00"))         # OK
    assert _read_packet(client)[0] == 2
    query = b"\x03SELECT 1"
    client.sendall(_packet(0, query))                                    # COM_QUERY -> forwarded
    assert _read_packet(server) == (0, query)
    # a continuation (seq > 0) that happens to start with 0x11 is data, not a command
    client.sendall(_packet(1, b"\x11not-a-command"))
    assert _read_packet(server) == (1, b"\x11not-a-command")
    change_user = b"\x11root\x00" + b"\x14" + b"x" * 20 + b"\x00"
    client.sendall(_packet(0, change_user))                              # COM_CHANGE_USER -> closed
    assert _read_packet(server) is None
    assert client.recv(1) == b""


@pytest.mark.parametrize("relay_env", [{"RELAY_ALLOW_FROM": "10.99.0.0/16"}])
def test_relay_refuses_peers_outside_the_chat_subnet(relay):
    seen, got, client, server = relay(_response("factory_ro_p245"))
    assert server is None and got is None                                # MySQL never dialled
