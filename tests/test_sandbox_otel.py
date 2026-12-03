"""샌드박스 안 CLI 의 자기 span(llm_trace 2단계) — span 중계기를 거쳐 호스트 수신기로.

internal 네트워크엔 호스트로 가는 길이 없다. span 중계기(docker/egress-proxy/otel_relay.py)가
`POST /internal/otel/v1/traces` 한 경로만 넘기고, 컨테이너엔 트레이스 키를 미리 `-e KEY` 로 올린다 —
티켓 phase 는 wrap 이 게이트웨이 호출(=트레이스 env)보다 먼저라 값이 spawn 때 docker 클라이언트
env 에서 읽혀야 한다. 엔드포인트만 중계기 주소로 고정한다.
"""
import asyncio
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from app.services import llm_trace as lt
from app.services import sandbox_runner
from app.services.sandbox_runner import SandboxConfig, wrap_phase

IMAGE = sandbox_runner.DEFAULT_IMAGE
CMD = ["/host/bin/claude", "--print"]
RELAY_URL = sandbox_runner.DEFAULT_OTEL_RELAY + lt.CLI_SPAN_PATH


def _e_args(command):
    head = command[:command.index(IMAGE)]
    return [head[i + 1] for i, a in enumerate(head) if a == "-e"]


def _trace_env():
    return lt.cli_env(trace_id="a" * 32, span_id="b" * 16,
                      environ={"LANGFUSE_HOST": "http://lf", "LANGFUSE_PUBLIC_KEY": "pk",
                               "LANGFUSE_SECRET_KEY": "sk-lf-x-123456"})


def test_the_key_list_is_exactly_what_cli_env_sets():
    assert set(_trace_env()) == set(lt.CLI_TRACE_ENV_KEYS)
    assert lt.CLI_TRACE_ENDPOINT_KEY in lt.CLI_TRACE_ENV_KEYS


@pytest.mark.parametrize("phase,cfg", [
    ("execute_ticket", SandboxConfig(mode="docker")),
    ("chat_turn", SandboxConfig(chat_mode="docker")),
])
def test_every_trace_key_is_listed_even_before_the_values_exist(phase, cfg):
    """A ticket phase is wrapped BEFORE its gateway call creates the trace env: the keys must
    already be on the docker command, so the values merged into the client env at spawn go in."""
    spec = wrap_phase(command=CMD, cwd="/tmp", env={}, phase_name=phase, config=cfg)
    args = _e_args(spec.command)
    for key in lt.CLI_TRACE_ENV_KEYS:
        if key == lt.CLI_TRACE_ENDPOINT_KEY:
            assert f"{key}={RELAY_URL}" in args          # the relay, literally
            assert key not in args                      # never the client's (host) value
        else:
            assert key in args, key


def test_the_host_endpoint_never_reaches_the_container():
    env = _trace_env()
    assert env[lt.CLI_TRACE_ENDPOINT_KEY].startswith("http://127.0.0.1:")
    spec = wrap_phase(command=CMD, cwd="/tmp", env=env, phase_name="execute_ticket",
                      config=SandboxConfig(mode="docker"))
    assert "127.0.0.1" not in " ".join(spec.command)
    assert env["OTEL_EXPORTER_OTLP_TRACES_HEADERS"] not in " ".join(spec.command)   # the token: by name only


def test_the_span_relay_bypasses_the_connect_proxy():
    spec = wrap_phase(command=CMD, cwd="/tmp", env={}, phase_name="execute_ticket",
                      config=SandboxConfig(mode="docker"))
    assert spec.env["NO_PROXY"] == spec.env["no_proxy"] == "factory-otel-relay"
    assert {"NO_PROXY", "no_proxy"} <= set(_e_args(spec.command))


def test_without_a_relay_the_trace_env_is_dropped():
    spec = wrap_phase(command=CMD, cwd="/tmp", env=_trace_env(), phase_name="execute_ticket",
                      config=SandboxConfig(mode="docker", otel_relay=""))
    args = " ".join(_e_args(spec.command))
    assert not any(k in args for k in lt.CLI_TRACE_ENV_KEYS)
    assert spec.env["NO_PROXY"] == ""
    assert set(lt.CLI_TRACE_ENV_KEYS) <= set(spec.dropped_env_keys)


def test_the_relay_is_configurable_and_off_by_empty_string():
    assert SandboxConfig.from_env({}).otel_relay == sandbox_runner.DEFAULT_OTEL_RELAY
    assert SandboxConfig.from_env({"FACTORY_SANDBOX_OTEL_RELAY": "http://r:9/"}).otel_relay == "http://r:9"
    assert SandboxConfig.from_env({"FACTORY_SANDBOX_OTEL_RELAY": ""}).otel_relay == ""


def test_a_pty_phase_hands_the_late_trace_env_to_docker(tmp_path, monkeypatch):
    """End to end on the PTY path: the gateway merges the trace env into the client env at run
    time; the (fake) docker client must see every trace value for its `-e KEY` list."""
    from unittest.mock import MagicMock

    from app.services import llm_gateway as gw
    from app.services.claude_pty_runtime import (PhaseWatchdogConfig, PTYPhaseRequest, PTYPhaseSession,
                                                 build_runtime_env)

    for k, v in {"LANGFUSE_HOST": "http://lf", "LANGFUSE_PUBLIC_KEY": "pk",
                 "LANGFUSE_SECRET_KEY": "sk-lf-x-123456", "FACTORY_LLM_GATEWAY": "on"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("app.services.ticket_claim.worker_id", lambda environ=None: "w1")
    monkeypatch.setattr(gw, "_default_store", gw.MemoryGatewayStore())
    spans = []
    monkeypatch.setattr(lt, "_get_exporter", lambda cfg: MagicMock(put=lambda s, **k: spans.append(s) or True))

    rec = tmp_path / "docker_call.json"
    fake = tmp_path / "docker"
    fake.write_text("#!/usr/bin/env python3\nimport json, os, sys\nsys.stdin.read()\n"
                    f"json.dump({{'argv': sys.argv[1:], 'env': dict(os.environ)}}, open({str(rec)!r}, 'w'))\n"
                    "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'ok'}))\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    spec = wrap_phase(command=CMD, cwd=str(tmp_path), env=build_runtime_env({"PATH": os.environ["PATH"]}),
                      phase_name="execute_ticket", ticket_id=42,
                      config=SandboxConfig(mode="docker", docker_cmd=str(fake)))
    req = PTYPhaseRequest(session_key="t", phase_name="execute_ticket", command=spec.command, prompt="p",
                          cwd=spec.cwd, env=spec.env, ticket_id=42, expect_completion_marker=False,
                          watchdog=PhaseWatchdogConfig(timeout_seconds=20))
    assert asyncio.run(PTYPhaseSession(request=req).run()).status == "success"
    got = json.loads(rec.read_text())
    [gateway_span] = spans
    assert got["env"]["TRACEPARENT"] == f"00-{gateway_span['traceId']}-{gateway_span['spanId']}-01"
    assert "TRACEPARENT" in got["argv"] and f"{lt.CLI_TRACE_ENDPOINT_KEY}={RELAY_URL}" in got["argv"]


# ------------------------------------------------------------------ the relay ----

RELAY = Path(__file__).resolve().parent.parent / "docker" / "egress-proxy" / "otel_relay.py"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def relay_env():
    return {}


@pytest.fixture
def relay(relay_env):
    """A fake receiver + the relay in front of it. Yields (relay port, what the receiver got)."""
    got = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            got.append({"path": self.path, "body": body, "token": self.headers.get("X-Factory-Trace-Token"),
                        "ctype": self.headers.get("Content-Type"), "other": self.headers.get("X-Other")})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    recv = HTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=recv.serve_forever, daemon=True).start()
    port = _free_port()
    proc = subprocess.Popen([sys.executable, str(RELAY)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env={"RELAY_TARGET": f"127.0.0.1:{recv.server_port}", "RELAY_PORT": str(port),
                                 **relay_env})
    deadline = time.time() + 10
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            if time.time() > deadline:
                raise
            time.sleep(0.05)
    yield port, got
    proc.kill()
    proc.wait()
    recv.shutdown()


def _post(port, path, body=b"{}", headers=None, method="POST"):
    import http.client

    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request(method, path, body=body if method == "POST" else None,
              headers={"Content-Type": "application/json", **(headers or {})})
    r = c.getresponse()
    return r.status, r.read()


def test_the_relay_forwards_the_one_path_with_its_token(relay):
    port, got = relay
    status, body = _post(port, lt.CLI_SPAN_PATH, b'{"resourceSpans": []}',
                         {"X-Factory-Trace-Token": "tok", "X-Other": "dropped"})
    assert (status, body) == (200, b"{}")
    assert got == [{"path": lt.CLI_SPAN_PATH, "body": b'{"resourceSpans": []}', "token": "tok",
                    "ctype": "application/json", "other": None}]


@pytest.mark.parametrize("method,path", [("POST", "/api/tickets/"), ("GET", "/internal/otel/v1/traces"),
                                         ("POST", "/internal/otel/v1/traces/../../api"),
                                         ("POST", "/internal/otel/v1/traces?x=1"), ("GET", "/health")])
def test_the_relay_refuses_everything_else(relay, method, path):
    port, got = relay
    status, _ = _post(port, path, method=method)
    assert status == 404 and got == []


def test_the_relay_refuses_an_oversized_body(relay):
    port, got = relay
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:   # refused on the header alone
        sock.sendall(f"POST {lt.CLI_SPAN_PATH} HTTP/1.1\r\nHost: r\r\nContent-Type: application/json\r\n"
                     f"Content-Length: {2 * 1024 * 1024 + 1}\r\n\r\n".encode())
        assert sock.recv(64).startswith(b"HTTP/1.1 413")
    assert got == []


@pytest.mark.parametrize("relay_env", [{"RELAY_ALLOW_FROM": "10.99.0.0/16,10.98.0.0/16"}])
def test_the_relay_refuses_peers_outside_the_sandbox_subnets(relay):
    port, got = relay
    status, _ = _post(port, lt.CLI_SPAN_PATH)
    assert status == 403 and got == []



# ------------------------------------------------------------------ re-review ----

def test_the_processs_own_trace_values_never_reach_the_box_with_tracing_off():
    """A ticket's env is the whole process env. With every trace key listed as `-e KEY`, the
    factory's own OTEL_* (say an exporter auth header) went into the container (#review)."""
    host = {"OTEL_EXPORTER_OTLP_TRACES_HEADERS": "Authorization=Bearer factory-own", "TRACEPARENT": "00-x",
            "CLAUDE_CODE_ENABLE_TELEMETRY": "1", "PATH": "/usr/bin"}
    spec = wrap_phase(command=CMD, cwd="/tmp", env=host, phase_name="execute_ticket",
                      config=SandboxConfig(mode="docker"))
    for k in ("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "TRACEPARENT", "CLAUDE_CODE_ENABLE_TELEMETRY"):
        assert k not in spec.env, k            # listed as -e KEY, but nothing for docker to read
    assert "factory-own" not in " ".join(spec.command)


def test_this_calls_trace_env_is_passed_apart_and_reaches_the_box():
    trace = _trace_env()
    host = {"OTEL_EXPORTER_OTLP_TRACES_HEADERS": "Authorization=Bearer factory-own"}
    spec = wrap_phase(command=CMD, cwd="/tmp", env=host, phase_name="chat_turn",
                      config=SandboxConfig(chat_mode="docker"), trace_env=trace)
    assert spec.env["OTEL_EXPORTER_OTLP_TRACES_HEADERS"] == trace["OTEL_EXPORTER_OTLP_TRACES_HEADERS"]
    assert spec.env["TRACEPARENT"] == trace["TRACEPARENT"]
    # off: the trace env is not handed over at all
    spec = wrap_phase(command=CMD, cwd="/tmp", env={}, phase_name="chat_turn",
                      config=SandboxConfig(chat_mode="docker", otel_relay=""), trace_env=trace)
    assert "TRACEPARENT" not in spec.env
    # not sandboxed: merged like before
    spec = wrap_phase(command=CMD, cwd="/tmp", env={"A": "1"}, phase_name="chat_turn",
                      config=SandboxConfig(), trace_env=trace)
    assert spec.env["A"] == "1" and spec.env["TRACEPARENT"] == trace["TRACEPARENT"]


def test_no_relay_on_a_network_that_reaches_nothing():
    spec = wrap_phase(command=CMD, cwd="/tmp", env={}, phase_name="execute_ticket",
                      config=SandboxConfig(mode="docker", network="none"), trace_env=_trace_env())
    assert not any("OTEL" in a or "TRACEPARENT" in a for a in spec.command)


def test_a_relay_given_as_host_port_gets_a_scheme():
    spec = wrap_phase(command=CMD, cwd="/tmp", env={}, phase_name="execute_ticket",
                      config=SandboxConfig(mode="docker", otel_relay="factory-otel-relay:4318"))
    assert f"{lt.CLI_TRACE_ENDPOINT_KEY}=http://factory-otel-relay:4318{lt.CLI_SPAN_PATH}" in _e_args(spec.command)
    assert spec.env["NO_PROXY"] == "factory-otel-relay"


def _raw(port, data: bytes, read=True, timeout=5):
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(data)
        return sock.recv(256) if read else b""


def _req(length, extra=""):
    return (f"POST {lt.CLI_SPAN_PATH} HTTP/1.1\r\nHost: r\r\nContent-Type: application/json\r\n"
            f"{extra}Content-Length: {length}\r\n\r\n").encode()


@pytest.mark.parametrize("relay_env", [{"RELAY_DEADLINE": "1"}])
def test_a_body_that_never_finishes_is_cut_off(relay):
    port, got = relay
    t = time.time()
    reply = _raw(port, _req(100) + b"{", timeout=10)
    assert reply.startswith(b"HTTP/1.1 504") and time.time() - t < 5 and got == []


@pytest.mark.parametrize("relay_env", [{"RELAY_MAX_CONN": "2", "RELAY_DEADLINE": "5"}])
def test_connections_beyond_the_cap_are_turned_away(relay):
    port, got = relay
    held = []
    for _ in range(2):                              # two half-sent bodies hold both slots
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(_req(100) + b"{")
        held.append(sock)
    time.sleep(0.3)
    try:
        assert _raw(port, _req(2) + b"{}").startswith(b"HTTP/1.1 503")
    finally:
        for sock in held:
            sock.close()


@pytest.mark.parametrize("extra,code", [("Transfer-Encoding: chunked\r\n", b"413"),
                                        ("Content-Length: 2\r\n", b"400")])
def test_ambiguous_bodies_are_refused(relay, extra, code):
    port, got = relay
    assert _raw(port, _req(2, extra) + b"{}").startswith(b"HTTP/1.1 " + code) and got == []


@pytest.mark.parametrize("relay_env", [{"RELAY_ALLOW_FROM": ""}, {"RELAY_ALLOW_FROM": " , "}])
def test_an_empty_allowlist_admits_nobody(relay):
    port, got = relay
    assert _raw(port, _req(2) + b"{}").startswith(b"HTTP/1.1 403") and got == []


@pytest.mark.parametrize("relay_env", [{"RELAY_ALLOW_FROM": "10.99.0.0/16"}])
def test_a_refused_peer_is_answered_before_it_sends_anything(relay):
    port, _ = relay
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        assert sock.recv(64).startswith(b"HTTP/1.1 403")     # nothing sent, already refused


def test_a_broken_upstream_is_a_502_not_a_dead_relay():
    bad = socket.socket()
    bad.bind(("127.0.0.1", 0))
    bad.listen(4)

    def serve():
        for _ in range(2):
            conn, _ = bad.accept()
            conn.recv(65536)
            conn.sendall(b"garbage-not-http")
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    port = _free_port()
    proc = subprocess.Popen([sys.executable, str(RELAY)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env={"RELAY_TARGET": f"127.0.0.1:{bad.getsockname()[1]}", "RELAY_PORT": str(port)})
    try:
        deadline = time.time() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(0.05)
        first = _raw(port, _req(2) + b"{}")
        assert first == b"garbage-not-http" or first.startswith(b"HTTP/1.1 502")
        assert proc.poll() is None                              # still serving
    finally:
        proc.kill()
        proc.wait()
        bad.close()


def test_the_mysql_relay_fails_closed_on_an_empty_allowlist():
    import importlib.util

    path = Path(__file__).resolve().parent.parent / "docker" / "egress-proxy" / "mysql_relay.py"
    for raw, admits in ((None, True), ("", False), ("10.1.0.0/16", False)):
        env = os.environ.copy()
        env.pop("RELAY_ALLOW_FROM", None)
        if raw is not None:
            env["RELAY_ALLOW_FROM"] = raw
        out = subprocess.run([sys.executable, "-c",
                              "import importlib.util, sys; s = importlib.util.spec_from_file_location('m', sys.argv[1]); "
                              "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                              "import ipaddress; a = m.ALLOW_FROM; "
                              "print(a is None or ipaddress.ip_address('127.0.0.1') in a)", str(path)],
                             capture_output=True, text=True, env=env, timeout=30)
        assert out.stdout.strip() == str(admits), (raw, out.stderr)



@pytest.mark.parametrize("extra", ["X-Note: a\nX-Forwarded-For: 1.2.3.4\r\n", "X-Note: a\rb\r\n",
                                   "X-Note: a\x00b\r\n", "X-Note: a\x7fb\r\n"])
def test_a_header_cannot_smuggle_another_header(relay, extra):
    port, got = relay
    assert _raw(port, _req(2, extra) + b"{}").startswith(b"HTTP/1.1 400") and got == []


def test_headers_over_16kb_are_refused(relay):
    port, got = relay
    ok = _raw(port, _req(2, "X-Pad: " + "a" * 15000 + "\r\n") + b"{}")
    assert b" 200 " in ok[:16]                                    # relayed (the fake receiver speaks 1.0)
    big = _raw(port, _req(2, "X-Pad: " + "a" * 17000 + "\r\n") + b"{}")
    assert big.startswith(b"HTTP/1.1 413") and len(got) == 1


def test_a_slow_upstream_reply_is_relayed_whole():
    """The receiver's reply written in pieces: the relay reads to EOF, not one chunk."""
    up = socket.socket()
    up.bind(("127.0.0.1", 0))
    up.listen(2)

    def serve():
        conn, _ = up.accept()
        conn.recv(65536)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n")
        time.sleep(0.2)
        conn.sendall(b"{}")
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    port = _free_port()
    proc = subprocess.Popen([sys.executable, str(RELAY)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env={"RELAY_TARGET": f"127.0.0.1:{up.getsockname()[1]}", "RELAY_PORT": str(port)})
    try:
        deadline = time.time() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(0.05)
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(_req(2) + b"{}")
            reply = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                reply += chunk
        assert reply.endswith(b"\r\n\r\n{}")
    finally:
        proc.kill()
        proc.wait()
        up.close()
