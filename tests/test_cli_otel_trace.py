"""관측 2단계 — CLI 자신의 span(도구·모델 요청)을 게이트웨이 span 아래로, 팩토리 수신기를 거쳐 Langfuse 로."""
import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services import llm_gateway as gw
from app.services import llm_trace as lt

ENV = {"LANGFUSE_HOST": "http://lf.test", "LANGFUSE_PUBLIC_KEY": "pk-lf-x", "LANGFUSE_SECRET_KEY": "sk-lf-secret-123"}
TID = "0af7651916cd43dd8448eb211c80319c"
SID = "b7ad6b7169203331"


@pytest.fixture
def lf_env(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    return ENV


def _v(x):
    return {"stringValue": x} if isinstance(x, str) else {"intValue": str(x)}


def _otlp(spans, trace=TID):
    """What the CLI's OTLP/HTTP JSON exporter posts (shape measured on 2.1.287)."""
    return {"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": _v("claude-code")},
                                    {"key": "service.version", "value": _v("2.1.287")}]},
        "scopeSpans": [{"scope": {"name": "com.anthropic.claude_code.tracing"}, "spans": [
            {"traceId": s.get("trace", trace), "spanId": s["id"], "parentSpanId": s.get("parent", SID),
             "name": s["name"], "kind": 1, "startTimeUnixNano": "1", "endTimeUnixNano": "2",
             "attributes": [{"key": k, "value": _v(v)} for k, v in s.get("attrs", {}).items()]}
            for s in spans]}],
    }]}


def _attrs(span):
    return {a["key"]: list(a["value"].values())[0] for a in span["attributes"]}


# ------------------------------------------------------------------ env for the CLI ----

def test_the_cli_env_is_empty_when_tracing_or_cli_tracing_is_off(lf_env, monkeypatch):
    assert lt.cli_env(trace_id=TID, span_id=SID, environ={}) == {}
    assert lt.cli_env(trace_id=TID, span_id=SID, environ={**ENV, "FACTORY_TRACE_CLI": "off"}) == {}
    assert lt.cli_env(trace_id=None, span_id=SID, environ=ENV) == {}


def test_the_cli_env_points_the_cli_at_the_receiver_under_this_call(lf_env):
    env = lt.cli_env(trace_id=TID, span_id=SID, environ={**ENV, "FACTORY_TRACE_RECEIVER_URL": "http://127.0.0.1:8888/"})
    assert env["TRACEPARENT"] == f"00-{TID}-{SID}-01"
    assert env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == "http://127.0.0.1:8888/internal/otel/v1/traces"
    assert env["OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"] == "http/json"
    assert env["CLAUDE_CODE_ENABLE_TELEMETRY"] == "1" and env["CLAUDE_CODE_ENHANCED_TELEMETRY_BETA"] == "1"
    name, token = env["OTEL_EXPORTER_OTLP_TRACES_HEADERS"].split("=", 1)
    assert name == "X-Factory-Trace-Token" and lt.verify_token(token, ENV) == (TID, SID)
    # the Langfuse key itself never reaches the CLI
    assert not any(ENV["LANGFUSE_SECRET_KEY"] in v for v in env.values())
    assert "LANGFUSE_SECRET_KEY" not in env and env["OTEL_LOG_USER_PROMPTS"] == "0"


def test_tool_details_follow_the_content_switch(lf_env):
    assert lt.cli_env(trace_id=TID, span_id=SID, environ=ENV)["OTEL_LOG_TOOL_DETAILS"] == "1"
    off = lt.cli_env(trace_id=TID, span_id=SID, environ={**ENV, "FACTORY_TRACE_CONTENT": "off"})
    assert off["OTEL_LOG_TOOL_DETAILS"] == "0"


# ------------------------------------------------------------------ the token ----

def test_a_token_only_works_for_its_trace_until_it_expires(lf_env):
    cfg = lt.TraceConfig.from_env(ENV)
    tok = lt.issue_token(cfg, TID, 60, SID)
    assert lt.verify_token(tok, ENV) == (TID, SID)
    other_trace = tok.replace(TID, "f" * 32, 1)
    assert lt.verify_token(other_trace, ENV) is None                  # signature covers the trace id
    assert lt.verify_token(tok.replace(SID, "c" * 16, 1), ENV) is None   # … and the gateway span id
    t, sp, exp, sig = tok.split(".")
    assert lt.verify_token(f"{t}.{sp}.{'9' * 5000}.{sig}", ENV) is None  # absurd expiry: no int() of it
    assert lt.verify_token(f"{t}.{sp}.{int(exp) + 1}.{sig}", ENV) is None  # expiry is signed
    assert lt.verify_token(lt.issue_token(cfg, TID, 10 ** 30, SID), ENV) is None   # signed, but absurd
    assert lt.verify_token(lt.issue_token(cfg, TID, -1), ENV) is None   # expired
    assert lt.verify_token(tok, {**ENV, "LANGFUSE_SECRET_KEY": "other"}) is None
    assert lt.verify_token("garbage", ENV) is None and lt.verify_token(None, ENV) is None
    assert lt.verify_token(tok, {}) is None                             # tracing off → nothing accepted


# ------------------------------------------------------------------ sanitizing ----

def test_only_spans_of_the_tokens_trace_are_kept(lf_env):
    body = _otlp([{"id": "1" * 16, "name": "claude_code.llm_request"},
                  {"id": "2" * 16, "name": "claude_code.tool", "trace": "e" * 32}])
    out = lt.sanitize_cli_spans(body, TID, ENV)
    assert [s["spanId"] for s in out] == ["1" * 16] and out[0]["parentSpanId"] == SID


def test_account_identity_is_dropped_and_content_redacted(lf_env, monkeypatch):
    monkeypatch.setenv("DB_PASSWORD", "hunter2-hunter2")
    body = _otlp([{"id": "3" * 16, "name": "claude_code.tool", "attrs": {
        "user.email": "dev@example.com", "user.account_uuid": "u-1", "user.account_id": "a-1",
        "organization.id": "o-1", "user.id": "hash", "terminal.type": "iTerm.app",
        "tool_name": "Bash", "full_command": "mysql -p hunter2-hunter2 -e 'select 1'", "duration_ms": 12}}])
    [s] = lt.sanitize_cli_spans(body, TID)            # the receiver's path: the process env
    a = _attrs(s)
    blob = json.dumps(s)
    for leaked in ("dev@example.com", "u-1", "a-1", "o-1", "iTerm.app", "hunter2-hunter2"):
        assert leaked not in blob, leaked
    assert s["name"] == "tool: Bash"
    assert a["langfuse.observation.type"] == "span"                    # not a generation: no double cost
    assert a["langfuse.observation.metadata.duration_ms"] == "12"
    assert a["langfuse.observation.metadata.cli_version"] == "2.1.287"
    assert "mysql -p " in a["langfuse.observation.metadata.full_command"]


def test_content_off_drops_command_text_entirely(lf_env):
    body = _otlp([{"id": "4" * 16, "name": "claude_code.tool",
                   "attrs": {"tool_name": "Bash", "full_command": "cat secrets.txt"}}])
    [s] = lt.sanitize_cli_spans(body, TID, {**ENV, "FACTORY_TRACE_CONTENT": "off"})
    assert "cat secrets.txt" not in json.dumps(s) and s["name"] == "tool: Bash"


def test_a_flood_of_spans_is_bounded(lf_env, monkeypatch):
    monkeypatch.setattr(lt, "_MAX_CLI_SPANS", 5)
    body = _otlp([{"id": f"{i:016x}", "name": "x"} for i in range(50)])
    assert len(lt.sanitize_cli_spans(body, TID, ENV)) == 5


# ------------------------------------------------------------------ the receiver ----

@pytest.fixture
def client(lf_env, monkeypatch):
    from app.api.otel_receiver import router

    forwarded = []
    monkeypatch.setattr(lt, "forward_cli_spans",
                        lambda spans, environ=None, token_key=None: forwarded.extend(spans) or len(spans))
    app = FastAPI()
    app.include_router(router)
    return TestClient(app), forwarded


def _post(c, body, token=None, ctype="application/json"):
    headers = {"content-type": ctype}
    if token:
        headers["X-Factory-Trace-Token"] = token
    return c.post("/internal/otel/v1/traces", content=json.dumps(body), headers=headers)


def test_the_receiver_rejects_a_missing_or_forged_token(client):
    c, forwarded = client
    assert _post(c, _otlp([{"id": "5" * 16, "name": "x"}])).status_code == 401
    assert _post(c, _otlp([{"id": "5" * 16, "name": "x"}]), token="a.b.c").status_code == 401
    assert forwarded == []


def test_the_receiver_forwards_only_the_tokens_trace(client):
    c, forwarded = client
    tok = lt.issue_token(lt.TraceConfig.from_env(ENV), TID, 60, SID)
    r = _post(c, _otlp([{"id": "6" * 16, "name": "claude_code.interaction"},
                         {"id": "7" * 16, "name": "evil", "trace": "d" * 32}]), token=tok)
    assert r.status_code == 200 and r.json() == {}
    assert [s["spanId"] for s in forwarded] == ["6" * 16]


def test_the_receiver_takes_json_only(client):
    c, _ = client
    tok = lt.issue_token(lt.TraceConfig.from_env(ENV), TID, 60, SID)
    assert _post(c, {}, token=tok, ctype="application/x-protobuf").status_code == 415


def test_the_receiver_is_mounted_in_the_app():
    from app.main import app

    assert any(getattr(r, "path", None) == "/internal/otel/v1/traces" for r in app.routes)


# ------------------------------------------------------------------ the gateway ----

def test_the_call_span_and_the_cli_traceparent_share_ids(lf_env, monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_GATEWAY", "on")
    monkeypatch.setattr("app.services.ticket_claim.worker_id", lambda environ=None: "w1")
    monkeypatch.setattr(gw, "_default_store", gw.MemoryGatewayStore())
    spans = []
    monkeypatch.setattr(lt, "_get_exporter", lambda cfg: MagicMock(put=spans.append))
    seen = {}

    async def go():
        async with gw.call(channel="cli", phase_name="execute", ticket_id=42) as h:
            seen.update(h.cli_env())
            h.record(status="success")

    asyncio.run(go())
    [s] = spans
    assert seen["TRACEPARENT"] == f"00-{s['traceId']}-{s['spanId']}-01"
    assert s["traceId"] == lt.trace_id_for(42)


def test_with_the_gateway_off_there_is_no_cli_env(lf_env, monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_GATEWAY", "off")

    async def go():
        async with gw.call(channel="cli", phase_name="execute") as h:
            return h.cli_env()

    assert asyncio.run(go()) == {}


def test_a_oneshot_cli_gets_the_trace_env_and_not_the_langfuse_key(lf_env, monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_GATEWAY", "on")
    monkeypatch.setattr("app.services.ticket_claim.worker_id", lambda environ=None: "w1")
    monkeypatch.setattr(gw, "_default_store", gw.MemoryGatewayStore())
    monkeypatch.setattr(lt, "_get_exporter", lambda cfg: MagicMock())
    proc = MagicMock()
    proc.communicate = AsyncMock(return_value=(json.dumps({"result": "ok", "is_error": False}).encode(), b""))
    proc.returncode = 0
    spawn = AsyncMock(return_value=proc)
    with patch.object(asyncio, "create_subprocess_exec", spawn):
        assert asyncio.run(gw.oneshot_text("p", phase_name="x")) == "ok"
    env = spawn.call_args.kwargs["env"]
    assert env["TRACEPARENT"].startswith("00-") and "LANGFUSE_SECRET_KEY" not in env


def test_the_sdk_executor_hands_the_env_to_the_cli():
    from sdk_executor.executor import build_options

    container = MagicMock(container_workspace="/w", container_root="/w")
    with patch("sdk_executor.executor.build_sandbox_tools", return_value=[]), \
         patch("sdk_executor.executor.create_sdk_mcp_server", return_value=MagicMock()):
        opts = build_options(container, workspace="/w", env={"TRACEPARENT": "00-x"})
        bare = build_options(container, workspace="/w")
    assert opts.env == {"TRACEPARENT": "00-x"} and not bare.env


# ------------------------------------------------------------------ wiring, by behaviour ----
# The #41 review mutated each injection point away and a grep for `.cli_env()` stayed green
# (10 of 11 survived). These run the real path with a fake process / SDK and look at the env
# the CLI actually got: a TRACEPARENT that names THIS call's gateway span.

@pytest.fixture
def traced(lf_env, monkeypatch):
    """Gateway on (memory store), tracing on, exporter captured: the gateway spans it would ship."""
    monkeypatch.setenv("FACTORY_LLM_GATEWAY", "on")
    monkeypatch.delenv("FACTORY_LLM_MAX_INFLIGHT", raising=False)
    monkeypatch.setattr("app.services.ticket_claim.worker_id", lambda environ=None: "w1")
    monkeypatch.setattr(gw, "_default_store", gw.MemoryGatewayStore())
    spans = []
    monkeypatch.setattr(lt, "_get_exporter", lambda cfg: MagicMock(put=lambda s, **k: spans.append(s) or True))
    return spans


def _assert_traceparent_of(env, spans):
    [gateway_span] = spans
    assert env.get("TRACEPARENT") == f"00-{gateway_span['traceId']}-{gateway_span['spanId']}-01"
    assert env.get("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "").startswith("X-Factory-Trace-Token=")


def test_a_pty_phase_child_gets_the_trace_env(traced, tmp_path):
    import os
    import stat

    from app.services.claude_pty_runtime import (PhaseWatchdogConfig, PTYPhaseRequest, PTYPhaseSession,
                                                 build_runtime_env)

    rec = tmp_path / "env.json"
    fake = tmp_path / "claude"
    fake.write_text("#!/usr/bin/env python3\nimport json, os, sys\nsys.stdin.read()\n"
                    f"json.dump(dict(os.environ), open({str(rec)!r}, 'w'))\n"
                    "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'ok'}))\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    req = PTYPhaseRequest(session_key="t", phase_name="answer_project_question", command=[str(fake), "--print"],
                          prompt="p", cwd=str(tmp_path), env=build_runtime_env({"PATH": os.environ["PATH"]}),
                          ticket_id=42, expect_completion_marker=False,
                          watchdog=PhaseWatchdogConfig(timeout_seconds=20))
    result = asyncio.run(PTYPhaseSession(request=req).run())
    assert result.status == "success", result.failure_reason
    _assert_traceparent_of(json.loads(rec.read_text()), traced)


def test_an_sdk_phase_hands_the_trace_env_to_run_task(traced, tmp_path, monkeypatch):
    from app.services import claude_pty_runtime, sdk_phase

    monkeypatch.setattr(claude_pty_runtime, "SESSION_LOG_DIR", tmp_path / "logs")
    seen = {}

    async def fake_run_task(prompt, workspace, **kw):
        seen.update(kw)
        from sdk_executor.executor import ExecutionResult
        return ExecutionResult(success=True, summary="ok", subtype="success")

    asyncio.run(sdk_phase.run_sdk_execute_phase(
        phase_name="execute_ticket", prompt="p", model="sonnet", cwd=str(tmp_path), ticket_id=42,
        timeout_seconds=30, run_task=fake_run_task))
    _assert_traceparent_of(seen.get("cli_env") or {}, traced)


def test_the_sdk_executor_passes_cli_env_into_the_options_it_queries_with(tmp_path):
    from sdk_executor import executor

    captured = {}

    async def fake_query(prompt, options):
        captured["env"] = options.env
        if False:
            yield None

    with patch.object(executor, "build_sandbox_tools", return_value=[]), \
         patch.object(executor, "create_sdk_mcp_server", return_value=MagicMock()), \
         patch.object(executor, "query", fake_query):
        asyncio.run(executor.run_task("p", str(tmp_path), backend="local", cli_env={"TRACEPARENT": "00-t"}))
    assert captured["env"] == {"TRACEPARENT": "00-t"}


def test_the_rule_reviewer_hands_the_trace_env_to_the_sdk(traced, monkeypatch):
    import claude_agent_sdk

    from app.services import rule_review

    captured = {}

    async def fake_query(prompt, options):
        captured["env"] = options.env
        if False:
            yield None

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    asyncio.run(rule_review.run_reviewer("p", model="sonnet", ticket_id=42))
    _assert_traceparent_of(captured.get("env") or {}, traced)


def test_a_chat_turn_hands_the_trace_env_to_its_cli(traced, tmp_path):
    from types import SimpleNamespace

    from app.services import conversation_service as cs

    lines = [json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "hi"}).encode()]

    class _Out:
        async def readline(self):
            return lines.pop(0) if lines else b""

    class _Err:
        async def read(self):
            return b""

    proc = SimpleNamespace(stdout=_Out(), stderr=_Err(), returncode=0, kill=lambda: None,
                           stdin=SimpleNamespace(write=lambda b: None, drain=AsyncMock(), close=lambda: None),
                           wait=AsyncMock(return_value=0))
    spawn = AsyncMock(return_value=proc)

    async def go():
        async for _ in cs.stream_turn(project_id=7, history=[], user_text="q", image_rel_paths=[],
                                      cwd=str(tmp_path)):
            pass

    with patch.object(cs, "_referenced_tickets_section", AsyncMock(return_value="")), \
         patch.object(cs, "_build_system_context", AsyncMock(return_value="SYS")), \
         patch("app.services.rag_retrieval_service.retrieve_for_context", AsyncMock(return_value=("", []))), \
         patch.object(asyncio, "create_subprocess_exec", spawn):
        asyncio.run(go())
    _assert_traceparent_of(spawn.await_args.kwargs["env"], traced)


# ------------------------------------------------------------------ hostile sender (#41 review) ----

def test_a_token_needs_a_hex_trace_id_even_when_signed(lf_env):
    cfg = lt.TraceConfig.from_env(ENV)
    assert lt.verify_token(lt.issue_token(cfg, "Z" * 32, 60, SID), ENV) is None
    assert lt.verify_token(lt.issue_token(cfg, TID, 60, "not-hex-span-id!"), ENV) is None


def test_the_user_id_hash_is_identity_too(lf_env):
    body = _otlp([{"id": "3" * 16, "name": "x", "attrs": {"user.id": "device-hash-7f3a9c"}}])
    assert "device-hash-7f3a9c" not in json.dumps(lt.sanitize_cli_spans(body, TID, ENV))


def test_long_or_array_values_count_as_content(lf_env):
    long_text = "Z" * 300
    body = _otlp([{"id": "3" * 16, "name": "x"}])
    body["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"] = [
        {"key": "some_new_attr", "value": {"stringValue": long_text}},
        {"key": "an_array", "value": {"arrayValue": {"values": [{"stringValue": "Y" * 300}]}}},
    ]
    off = json.dumps(lt.sanitize_cli_spans(body, TID, {**ENV, "FACTORY_TRACE_CONTENT": "off"}))
    assert long_text not in off and "Y" * 300 not in off


def test_every_span_field_is_rebuilt_not_passed_through(lf_env, monkeypatch):
    monkeypatch.setenv("DB_PASSWORD", "hunter2-hunter2")
    good = "1" * 16
    raw = [
        {"traceId": TID, "spanId": good, "parentSpanId": "<script>", "name": "x", "kind": 99,
         "startTimeUnixNano": "notanumber", "endTimeUnixNano": "9" * 40,
         "attributes": [{"key": "short_note", "value": {"stringValue": "pw=hunter2-hunter2"}}],
         "status": {"code": 2, "message": "failed with hunter2-hunter2 and more"}},
        {"traceId": TID, "spanId": "ZZZZ-not-hex!!", "name": "bad id"},
        {"traceId": TID, "spanId": SID, "name": "overwrite the gateway span"},
    ]
    body = {"resourceSpans": [{"scopeSpans": [{"spans": raw}]}]}
    out = lt.sanitize_cli_spans(body, TID, gateway_span_id=SID)
    assert [s["spanId"] for s in out] == [good]
    [s] = out
    assert "parentSpanId" not in s and s["kind"] == 1
    assert s["startTimeUnixNano"] == "0" and s["endTimeUnixNano"] == "0"
    assert s["status"] == {"code": 2}                         # message dropped
    assert "hunter2" not in json.dumps(s)


def test_cli_spans_never_take_the_gateways_half_of_the_queue(lf_env, monkeypatch):
    monkeypatch.setattr(lt, "_QUEUE_MAX", 10)
    exp = lt._Exporter.__new__(lt._Exporter)               # no thread: just the queue policy
    import queue as _q
    exp.q, exp.dropped = _q.Queue(maxsize=10), 0
    assert sum(exp.put({"n": i}, low_priority=True) for i in range(10)) == 5
    assert all(exp.put({"n": i}) for i in range(5))         # gateway spans still fit


def test_one_token_forwards_a_bounded_number_of_spans(lf_env, monkeypatch):
    monkeypatch.setattr(lt, "_MAX_CLI_SPANS_PER_CALL", 7)
    monkeypatch.setattr(lt, "_cli_span_counts", {})
    put = []
    monkeypatch.setattr(lt, "_get_exporter",
                        lambda cfg: MagicMock(put=lambda s, **k: put.append(k.get("low_priority")) or True))
    spans = [{"spanId": f"{i:016x}"} for i in range(5)]
    assert lt.forward_cli_spans(spans, token_key="tok-a") == 5
    assert lt.forward_cli_spans(spans, token_key="tok-a") == 2     # 7 per token
    assert lt.forward_cli_spans(spans, token_key="tok-b") == 5     # another call has its own
    assert put and all(put)                                         # always the low-priority share


def test_the_receiver_refuses_a_body_over_the_cap_before_reading_it(client, monkeypatch):
    from app.api import otel_receiver

    c, forwarded = client
    monkeypatch.setattr(otel_receiver, "_MAX_BODY", 100)
    tok = lt.issue_token(lt.TraceConfig.from_env(ENV), TID, 60, SID)
    big = _otlp([{"id": f"{i:016x}", "name": "x" * 50} for i in range(20)])
    assert _post(c, big, token=tok).status_code == 413
    # no Content-Length (chunked): the streaming read stops at the cap too
    def chunks():
        yield json.dumps(big).encode()
    r = c.post("/internal/otel/v1/traces", content=chunks(),
               headers={"content-type": "application/json", "X-Factory-Trace-Token": tok})
    assert r.status_code == 413 and forwarded == []


def test_the_receiver_never_parses_on_the_event_loop(client, monkeypatch):
    """Parse + sanitize must run in a worker thread — on the loop, one 8 MB body held every
    request of the factory for ~5 s (#41 review). In a worker thread there is no running loop."""
    c, _ = client
    on_loop = []
    real = lt.sanitize_cli_spans

    def spy(*a, **k):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return real(*a, **k)

    monkeypatch.setattr(lt, "sanitize_cli_spans", spy)
    tok = lt.issue_token(lt.TraceConfig.from_env(ENV), TID, 60, SID)
    assert _post(c, _otlp([{"id": "6" * 16, "name": "x"}]), token=tok).status_code == 200
    assert on_loop == [False]


def test_a_declared_oversize_body_is_refused_unread(client, monkeypatch):
    from app.api import otel_receiver

    c, _ = client
    monkeypatch.setattr(otel_receiver, "_read_capped", lambda *a, **k: pytest.fail("body was read"))
    tok = lt.issue_token(lt.TraceConfig.from_env(ENV), TID, 60, SID)
    r = c.post("/internal/otel/v1/traces", content=b"{}",
               headers={"content-type": "application/json", "X-Factory-Trace-Token": tok,
                        "content-length": str(otel_receiver._MAX_BODY + 1)})
    assert r.status_code == 413


def test_the_receiver_url_follows_the_port_this_server_runs_on():
    assert lt._own_port(["uvicorn", "app.main:app", "--port", "8889"]) == "8889"
    assert lt._own_port(["uvicorn", "app.main:app", "--port=8890"]) == "8890"
    assert lt._own_port(["run.py"]) == "8888"



# ------------------------------------------------------------------ re-review (#41 follow-up) ----

def _receiver_app():
    from app.api.otel_receiver import router

    app = FastAPI()
    app.include_router(router)
    return app


async def _slow_body(seconds, payload=b"{}"):
    await asyncio.sleep(seconds)
    yield payload


def test_one_token_cannot_hold_the_receiver_for_everyone(lf_env, monkeypatch):
    """Two slow uploads on ONE token used to take both global slots: every other ticket got 429."""
    import httpx

    monkeypatch.setattr(lt, "forward_cli_spans", lambda spans, environ=None, token_key=None: len(spans))
    cfg = lt.TraceConfig.from_env(ENV)
    tok_a = lt.issue_token(cfg, TID, 60, SID)
    tok_b = lt.issue_token(cfg, "1" * 32, 60, SID)
    headers = lambda t: {"content-type": "application/json", "X-Factory-Trace-Token": t}

    async def go():
        transport = httpx.ASGITransport(app=_receiver_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            url = "/internal/otel/v1/traces"
            slow = asyncio.ensure_future(c.post(url, content=_slow_body(0.5), headers=headers(tok_a)))
            await asyncio.sleep(0.1)
            same = await c.post(url, content=b"{}", headers=headers(tok_a))
            other = await c.post(url, content=b"{}", headers=headers(tok_b))
            return same.status_code, other.status_code, (await slow).status_code

    assert asyncio.run(go()) == (429, 200, 200)


def test_a_body_that_never_finishes_is_cut_off(lf_env, monkeypatch):
    import httpx

    from app.api import otel_receiver

    monkeypatch.setattr(otel_receiver, "_READ_TIMEOUT", 0.2)
    tok = lt.issue_token(lt.TraceConfig.from_env(ENV), TID, 60, SID)

    async def go():
        transport = httpx.ASGITransport(app=_receiver_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            r = await c.post("/internal/otel/v1/traces", content=_slow_body(2),
                             headers={"content-type": "application/json", "X-Factory-Trace-Token": tok})
            return r.status_code

    assert asyncio.run(go()) == 408


def test_a_spent_token_is_answered_unread(client, monkeypatch):
    from app.api import otel_receiver

    c, _ = client
    tok = lt.issue_token(lt.TraceConfig.from_env(ENV), TID, 60, SID)
    monkeypatch.setattr(lt, "_cli_span_counts", {tok: lt._MAX_CLI_SPANS_PER_CALL})
    monkeypatch.setattr(otel_receiver, "_read_capped", lambda *a, **k: pytest.fail("body was read"))
    assert _post(c, _otlp([{"id": "6" * 16, "name": "x"}]), token=tok).status_code == 200


def test_attribute_values_are_type_checked(lf_env, monkeypatch):
    monkeypatch.setenv("DB_PASSWORD", "hunter2-hunter2")
    body = _otlp([{"id": "3" * 16, "name": "x"}])
    body["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"] = [
        {"key": "dict_as_string", "value": {"stringValue": {"cmd": "mysql -phunter2-hunter2", "pad": "P" * 5000}}},
        {"key": "nan", "value": {"doubleValue": float("nan")}},
        {"key": "inf", "value": {"doubleValue": 1e400}},
        {"key": "bool_as_int", "value": {"intValue": True}},
        {"key": "bad_int", "value": {"intValue": "12abc"}},
        {"key": "not_a_dict", "value": "stringValue"},
        {"key": "deep", "value": {"arrayValue": {"values": [{"arrayValue": {"values": [{"arrayValue": {"values": [
            {"arrayValue": {"values": [{"stringValue": "too deep"}]}}]}}]}}]}}},
        {"key": "ok_int", "value": {"intValue": "12"}},
        {"key": "ok_float", "value": {"doubleValue": 0.5}},
    ]
    for environ in ({**ENV, "FACTORY_TRACE_CONTENT": "off"}, None):
        [span] = lt.sanitize_cli_spans(body, TID, environ)
        out = json.dumps(span, allow_nan=False)                # strict JSON: the batch stays valid
        assert "hunter2" not in out and "P" * 100 not in out and "too deep" not in out
        a = _attrs(span)
        for k in ("dict_as_string", "nan", "inf", "bool_as_int", "bad_int", "not_a_dict"):
            assert f"langfuse.observation.metadata.{k}" not in a, k
        assert a["langfuse.observation.metadata.ok_int"] == "12"
        assert a["langfuse.observation.metadata.ok_float"] == 0.5


def test_the_cli_env_default_receiver_follows_this_servers_port(lf_env, monkeypatch):
    import sys

    monkeypatch.delenv("FACTORY_TRACE_RECEIVER_URL", raising=False)
    monkeypatch.setattr(sys, "argv", ["uvicorn", "app.main:app", "--port", "8899"])
    env = lt.cli_env(trace_id=TID, span_id=SID, environ=ENV)
    assert env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == "http://127.0.0.1:8899/internal/otel/v1/traces"


def test_a_declared_length_must_be_plain_digits_under_the_cap():
    from app.api.otel_receiver import _MAX_BODY, _declared_too_large

    assert not _declared_too_large(None) and not _declared_too_large("123")
    assert _declared_too_large(str(_MAX_BODY + 1))
    assert _declared_too_large("\u00b2")          # isdigit() but int() raises — must not be a 500
    assert _declared_too_large("-1") and _declared_too_large("12a")
