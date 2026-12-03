"""LLM 호출 트레이스 → 자체 호스팅 Langfuse (OTLP/JSON). 게이트웨이 한 곳에서 모든 호출이 나간다."""
import asyncio
import json
from datetime import datetime, timedelta

import pytest

from app.services import llm_gateway as gw
from app.services import llm_trace as lt

ENV = {"LANGFUSE_HOST": "http://lf.test", "LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"}


def _attrs(span):
    out = {}
    for a in span["attributes"]:
        v = a["value"]
        out[a["key"]] = v.get("stringValue", v.get("intValue", v.get("doubleValue", v.get("boolValue"))))
    return out


def _span(**kw):
    cfg = lt.TraceConfig.from_env({**ENV, **kw.pop("env", {})})
    base = dict(cfg=cfg, channel="cli", phase_name="execute", ticket_id=42, project_id=7, model="sonnet",
                worker_id="w1", call_id=99, start_ns=1_000, end_ns=2_000,
                fields={"status": "success", "input_tokens": 3, "output_tokens": 5, "cache_read_tokens": 100,
                        "cost_usd": 0.0123, "num_turns": 2, "duration_ms": 1},
                input_text="prompt", output_text="answer")
    base.update(kw)
    return lt.build_span(**base)


# ------------------------------------------------------------------ the span ----

def test_off_unless_host_and_both_keys_are_set():
    assert not lt.TraceConfig.from_env({}).enabled
    assert not lt.TraceConfig.from_env({"LANGFUSE_HOST": "http://x", "LANGFUSE_PUBLIC_KEY": "pk"}).enabled
    assert lt.TraceConfig.from_env(ENV).enabled
    assert lt.emit({}, channel="cli") is False                 # off → nothing queued, no error


def test_a_tickets_calls_share_one_trace_and_other_calls_do_not():
    assert lt.trace_id_for(42) == lt.trace_id_for(42) != lt.trace_id_for(43)
    assert len(lt.trace_id_for(42)) == 32 and int(lt.trace_id_for(42), 16) >= 0
    assert lt.trace_id_for(None) != lt.trace_id_for(None)


def test_a_span_carries_model_usage_cost_and_the_ticket():
    s = _span()
    a = _attrs(s)
    assert s["traceId"] == lt.trace_id_for(42) and s["name"] == "execute"
    assert a["langfuse.observation.type"] == "generation" and a["gen_ai.request.model"] == "sonnet"
    assert a["langfuse.trace.name"] == "ticket #42" and a["langfuse.session.id"] == "project-7"
    assert json.loads(a["langfuse.observation.usage_details"]) == {"input": 3, "output": 5, "cache_read_input_tokens": 100}
    assert json.loads(a["langfuse.observation.cost_details"]) == {"total": 0.0123}
    assert a["langfuse.observation.metadata.ledger_id"] == "99" and a["langfuse.observation.level"] == "DEFAULT"
    assert a["langfuse.observation.input"] == "prompt" and a["langfuse.observation.output"] == "answer"


def test_failures_and_refusals_are_marked():
    a = _attrs(_span(fields={"status": "failed", "failure_kind": "timeout", "failure_reason": "no answer"}))
    assert a["langfuse.observation.level"] == "ERROR" and a["langfuse.observation.status_message"] == "no answer"
    assert _attrs(_span(fields={"status": "refused"}))["langfuse.observation.level"] == "WARNING"


def test_content_can_be_switched_off_and_is_capped():
    a = _attrs(_span(env={"FACTORY_TRACE_CONTENT": "off"}))
    assert "langfuse.observation.input" not in a and "langfuse.observation.output" not in a
    a = _attrs(_span(env={"FACTORY_TRACE_MAX_CHARS": "10"}, input_text="x" * 50))
    assert a["langfuse.observation.input"].startswith("x" * 10) and "truncated: 40" in a["langfuse.observation.input"]


def test_a_call_without_a_ticket_is_named_by_its_phase():
    a = _attrs(_span(ticket_id=None, project_id=None, phase_name="chat_summary"))
    assert a["langfuse.trace.name"] == "chat_summary" and "langfuse.session.id" not in a


# ------------------------------------------------------------------ the exporter ----

def test_the_exporter_batches_and_never_raises(monkeypatch):
    sent = []
    monkeypatch.setattr(lt, "post", lambda cfg, spans, timeout=5.0: sent.append(len(spans)) or 200)
    ex = lt._Exporter(lt.TraceConfig.from_env(ENV))
    for _ in range(3):
        ex.put(_span())
    assert ex.flush(2.0) is True                    # deterministic: flush waits for delivery
    assert sum(sent) == 3 and ex.sent == 3

    def boom(cfg, spans, timeout=5.0):
        raise OSError("connection refused")

    monkeypatch.setattr(lt, "post", boom)
    ex.put(_span())
    assert ex.flush(2.0) is True                    # a dead Langfuse costs a dropped span, nothing else
    assert ex.dropped == 1


def test_flush_waits_for_a_batch_the_thread_already_holds(monkeypatch):
    """The thread takes a span off the queue and waits up to 2 s to fill a batch. A flush that
    only drained the queue lost that span at process exit (review repro: 0 of 1 arrived)."""
    import time

    sent = []
    monkeypatch.setattr(lt, "post", lambda cfg, spans, timeout=5.0: sent.extend(spans) or 200)
    for _ in range(10):                             # it was flaky before — make that visible
        sent.clear()
        ex = lt._Exporter(lt.TraceConfig.from_env(ENV))
        ex.put(_span())
        time.sleep(0.01)                            # let the thread pick it up and start waiting
        assert ex.flush(2.0) is True and len(sent) == 1
        ex.stop()


def test_a_replaced_exporter_stops_its_thread(monkeypatch):
    monkeypatch.setattr(lt, "post", lambda cfg, spans, timeout=5.0: 200)
    ex = lt._Exporter(lt.TraceConfig.from_env(ENV))
    ex.stop()
    ex._thread.join(2.0)
    assert not ex._thread.is_alive()


def test_a_full_queue_drops_instead_of_blocking(monkeypatch):
    monkeypatch.setattr(lt, "_QUEUE_MAX", 2)
    monkeypatch.setattr(lt._Exporter, "_run", lambda self: None)      # nobody drains
    ex = lt._Exporter(lt.TraceConfig.from_env(ENV))
    for _ in range(5):
        ex.put(_span())
    assert ex.dropped == 3


# ------------------------------------------------------------------ through the gateway ----

@pytest.fixture
def captured(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_GATEWAY", "on")
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("app.services.ticket_claim.worker_id", lambda environ=None: "w1")
    store = gw.MemoryGatewayStore()
    monkeypatch.setattr(gw, "_default_store", store)
    spans = []

    class _Ex:
        def put(self, span):
            spans.append(span)

    monkeypatch.setattr(lt, "_get_exporter", lambda cfg: _Ex())
    return store, spans


def test_every_gateway_call_emits_exactly_one_span_with_its_io(captured):
    store, spans = captured

    async def go():
        async with gw.call(channel="cli", phase_name="execute", ticket_id=42, project_id=7, model="sonnet") as h:
            h.io(input="the prompt", output="the answer")
            h.record(status="success", cli_result={"usage": {"input_tokens": 1, "output_tokens": 2},
                                                   "total_cost_usd": 0.5})

    asyncio.run(go())
    [s] = spans
    a = _attrs(s)
    assert s["traceId"] == lt.trace_id_for(42)
    assert a["langfuse.observation.input"] == "the prompt" and a["langfuse.observation.output"] == "the answer"
    assert json.loads(a["langfuse.observation.cost_details"]) == {"total": 0.5}
    assert a["langfuse.observation.metadata.ledger_id"] == str(store.calls[0]["id"])


def test_a_refused_call_is_traced_too(captured):
    store, spans = captured
    store.cooldown = (datetime.now() + timedelta(minutes=5), "limit")

    async def go():
        async with gw.call(channel="cli", phase_name="execute", ticket_id=42):
            pass

    with pytest.raises(gw.GatewayRefused):
        asyncio.run(go())
    [s] = spans
    assert _attrs(s)["langfuse.observation.level"] == "WARNING"


def test_a_broken_tracer_never_breaks_the_call(captured, monkeypatch):
    store, _ = captured
    monkeypatch.setattr(lt, "build_span", lambda **kw: 1 / 0)

    async def go():
        async with gw.call(channel="cli", phase_name="execute") as h:
            h.record(status="success")
        return "done"

    assert asyncio.run(go()) == "done" and store.calls[0]["status"] == "success"


def test_every_routed_caller_hands_the_trace_its_prompt():
    """A new caller that forgets `io()` shows calls with no prompt — catch it here."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    for rel in ("app/services/claude_pty_runtime.py", "app/services/sdk_phase.py", "app/services/rule_review.py",
                "app/services/conversation_service.py", "app/services/llm_gateway.py"):
        src = (root / rel).read_text(encoding="utf-8")
        assert ".io(input=" in src, rel


# ------------------------------------------------------------------ content & secrets ----

def test_content_off_also_withholds_the_failure_reason():
    fields = {"status": "failed", "failure_kind": "timeout", "failure_reason": "the model said: secret plan"}
    a = _attrs(_span(env={"FACTORY_TRACE_CONTENT": "off"}, fields=fields))
    assert a["langfuse.observation.status_message"] == "timeout"
    assert "secret plan" not in json.dumps(a)
    a = _attrs(_span(env={"FACTORY_TRACE_MAX_CHARS": "0"}, fields=fields))      # 0 = no content, not unlimited
    assert "langfuse.observation.input" not in a and "secret plan" not in json.dumps(a)


def test_known_secrets_are_masked_in_every_text_field(monkeypatch):
    monkeypatch.setenv("MYSQL_PASSWORD", "Root@1234-very")
    lt.register_secret("e2e-pass-9f8e7d")
    text = ("pw Root@1234-very / login e2e-pass-9f8e7d / key sk-ant-api03-ABCDEFGHIJKLMNOPQRST "
            "aws AKIAABCDEFGHIJKLMNOP gh ghp_" + "a" * 36)
    a = _attrs(_span(input_text=text, output_text=text,
                     fields={"status": "failed", "failure_reason": text}))
    blob = json.dumps(a)
    for secret in ("Root@1234-very", "e2e-pass-9f8e7d", "sk-ant-api03-ABCDEFGHIJKLMNOPQRST",
                   "AKIAABCDEFGHIJKLMNOP", "ghp_" + "a" * 36):
        assert secret not in blob, secret
    # masks are as long as the secret: a 14-char password becomes 14 `*` (its tag would not fit)
    assert "pw " + "*" * len("Root@1234-very") + " /" in a["langfuse.observation.input"]
    assert "[REDACTED:token]" in a["langfuse.observation.output"]


def test_the_model_facing_envs_never_carry_the_langfuse_config(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    from app.services.claude_pty_runtime import build_runtime_env, model_cli_env
    from sdk_executor.local_workspace import _tool_env

    for env in (build_runtime_env(), build_runtime_env(dict(__import__("os").environ)), model_cli_env(), _tool_env()):
        assert not set(ENV) & set(env)


def test_the_namespace_keeps_two_factories_tickets_apart():
    assert lt.trace_id_for(12, "factory-a") != lt.trace_id_for(12, "factory-b")
    assert _span(env={"FACTORY_TRACE_NAMESPACE": "x"})["traceId"] == lt.trace_id_for(42, "x")


def test_a_call_that_crashes_still_shows_its_prompt(captured):
    _, spans = captured

    async def go():
        async with gw.call(channel="cli", phase_name="execute", ticket_id=42) as h:
            h.io(input="the prompt")
            raise RuntimeError("cli exploded")

    with pytest.raises(RuntimeError):
        asyncio.run(go())
    [s] = spans
    assert _attrs(s)["langfuse.observation.input"] == "the prompt"


# ------------------------------------------------------------------ PR #38 re-review follow-ups ----

def test_model_run_child_processes_never_get_the_langfuse_config(monkeypatch):
    """CI install / test / E2E and intake builds run model-written code on the host."""
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    from app.services.post_commit_pipeline import _child_env
    from app.services.project_intake_service import _build_env

    for env in (_child_env(), _child_env({"X": "1"}), _build_env()):
        assert not set(ENV) & set(env)


def test_a_secret_across_the_cut_is_masked_whole(monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "abcdefghij1234567890")
    text = "x" * 15 + "abcdefghij1234567890" + "y" * 100      # the cut (20) falls inside the key
    a = _attrs(_span(env={"FACTORY_TRACE_MAX_CHARS": "20"}, input_text=text))
    assert "abcde" not in a["langfuse.observation.input"]
    assert "truncated" in a["langfuse.observation.input"]


def test_common_values_and_numbers_are_not_masked(monkeypatch):
    monkeypatch.setenv("DB_PASSWORD", "password")
    monkeypatch.setenv("SERVICE_API_KEY_COUNT", "123456789")
    a = _attrs(_span(input_text="enter your password; retry 123456789 times"))
    assert a["langfuse.observation.input"] == "enter your password; retry 123456789 times"


def test_flush_sends_in_batches_not_one_post_per_span(monkeypatch):
    import time

    posts = []

    def slow(cfg, spans, timeout=5.0):
        time.sleep(0.05)
        posts.append(len(spans))
        return 200

    monkeypatch.setattr(lt, "post", slow)
    ex = lt._Exporter(lt.TraceConfig.from_env(ENV))
    for _ in range(200):
        ex.put(_span())
    assert ex.flush(3.0) is True and sum(posts) == 200
    assert len(posts) <= 10                         # was ~200 POSTs → only 102 delivered in 3 s
    ex.stop()


def test_a_full_secret_registry_warns_instead_of_silently_passing(monkeypatch, caplog):
    import logging

    monkeypatch.setattr(lt, "_registered", set())
    monkeypatch.setattr(lt, "_REGISTER_MAX", 2)
    monkeypatch.setitem(lt._last_warning, "at", 0.0)
    for v in ("secret-one-1", "secret-two-2", "secret-three-3"):
        lt.register_secret(v)
    with caplog.at_level(logging.WARNING):
        lt.register_secret("secret-four-4")
    assert "NOT masked" in caplog.text and len(lt._registered) == 2


def test_the_code_mode_db_password_is_registered(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from app.api import questions
    from app.services import conversation_service as cs
    from app.services import local_app_db

    monkeypatch.setattr(lt, "_registered", set())
    monkeypatch.setenv("CD_MODE", "local")
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)
    info = {"host": "h", "port": "3306", "user": "u", "password": "reader-pw-123", "database": "p1_db"}
    with patch.object(local_app_db, "chat_db_access", AsyncMock(return_value=info)):
        asyncio.run(questions._resolve_deployed_db_info(SimpleNamespace(id=1, project_type="web")))
        assert "reader-pw-123" in lt._registered
        lt._registered.clear()
        asyncio.run(cs.resolve_db_env(SimpleNamespace(id=1, project_type="web")))
        assert "reader-pw-123" in lt._registered


def test_replacing_the_exporter_does_not_hold_the_lock_during_its_flush(monkeypatch):
    import threading
    import time

    monkeypatch.setattr(lt, "post", lambda cfg, spans, timeout=5.0: time.sleep(0.5) or 200)
    monkeypatch.setattr(lt, "_exporter", None)
    a = lt._get_exporter(lt.TraceConfig.from_env(ENV))
    a.put(_span())
    other = lt.TraceConfig.from_env({**ENV, "FACTORY_TRACE_NAMESPACE": "b"})
    t = threading.Thread(target=lt._get_exporter, args=(other,))
    t.start()
    time.sleep(0.05)
    t0 = time.monotonic()
    with lt._lock:                                  # free while the old exporter flushes
        pass
    assert time.monotonic() - t0 < 0.2
    t.join(3)


# ------------------------------------------------------------------ PR #39 review follow-ups ----

def test_a_secret_longer_than_any_window_is_still_masked_whole(monkeypatch):
    key = "K" + "".join(chr(97 + i % 26) for i in range(1599))          # 1600-char key
    monkeypatch.setenv("BIG_API_KEY", key)
    text = "x" * 19000 + key + "tail"                                    # straddles the 20000 cut
    out = lt._clean(text, 20000)
    assert key[:50] not in out and "[REDACTED:BIG_API_KEY]" in out


def test_masks_that_shorten_the_text_cannot_pull_a_secret_under_the_cut(monkeypatch):
    long_one = "L" * 3000                                                # 3000 chars → ~25-char mask
    late = "late-secret-value-xyz"
    monkeypatch.setenv("A_TOKEN", long_one)
    monkeypatch.setenv("B_TOKEN", late)
    text = long_one + "y" * 18000 + late + "z" * 100
    out = lt._clean(text, 20000)
    assert late[:10] not in out and long_one[:20] not in out


@pytest.mark.parametrize("lead", range(80, 101))
def test_no_character_of_a_secret_survives_any_cut_position(monkeypatch, lead):
    monkeypatch.setenv("C_SECRET_LONG_NAME", "secret-value-123-abcdefghijklmnop")
    text = "a" * lead + "secret-value-123-abcdefghijklmnop" + "b" * 40
    out = lt._clean(text, 100)
    body, note = out.split("\n… [truncated: ")
    assert not any(frag in body for frag in ("secret", "value-1", "abcdefg"))
    assert int(note.split()[0]) == len(text) - 100           # exact: masks never move text
    assert lt._clean("short", 100) == "short"


def test_masks_preserve_length(monkeypatch):
    monkeypatch.setenv("X_TOKEN", "abcdefgh12")
    for t in ("abcdefgh12", "pre abcdefgh12 post", "sk-ant-api03-" + "Q" * 40, "AKIA" + "Z" * 16, "nothing"):
        assert len(lt.redact(t)) == len(t)


def test_the_window_gives_exactly_what_whole_text_redaction_would(monkeypatch):
    """The property every earlier window broke: for any text, redact-then-cut on the window must
    equal redacting the whole text and cutting. Random secrets of mixed lengths, nested and
    repeated, token shapes across the window end."""
    import random

    rnd = random.Random(40)
    alphabet = "abcXYZ0123-_ "
    for trial in range(300):
        secrets = {}
        for i in range(rnd.randint(1, 6)):
            n = rnd.choice([8, 9, 20, 300, 1600])
            secrets[f"S{i}_SECRET"] = "".join(rnd.choice("klmnopqrstuv") for _ in range(n))
        for k, v in secrets.items():
            monkeypatch.setenv(k, v)
        parts = []
        for _ in range(rnd.randint(5, 40)):
            r = rnd.random()
            if r < 0.4:
                parts.append(rnd.choice(list(secrets.values())))
            elif r < 0.5:
                parts.append("sk-ant-api03-" + "Q" * rnd.randint(16, 3000))
            else:
                parts.append("".join(rnd.choice(alphabet) for _ in range(rnd.randint(1, 2000))))
        text = "".join(parts)
        limit = rnd.choice([100, 1000, 5000])
        whole = lt.redact(text)[:limit]
        got = lt._clean(text, limit).split("\n… [truncated: ")[0]
        assert got == whole, trial
        for v in secrets.values():
            assert v not in got
        for k in secrets:
            monkeypatch.delenv(k)


def test_many_registered_secrets_on_a_huge_text_stay_cheap(monkeypatch):
    import time

    monkeypatch.setattr(lt, "_registered", {f"registered-secret-{i:05d}" for i in range(5000)})
    text = "z" * 2_000_000
    t0 = time.perf_counter()
    lt._clean(text, 20000)
    assert time.perf_counter() - t0 < 0.5                     # was ~1.8 s per field (PR #40 review)


def test_many_masked_copies_before_the_cut_cannot_pull_a_later_secret_under_it(monkeypatch):
    """With masks SHORTER than secrets, 41 copies of a 1000-char secret shrank the text and a
    later secret slid under the cut (PR #40 re-review). Masks are now as long as the secret."""
    rep = "R" + "".join(chr(97 + i % 26) for i in range(999))
    late = "late-secret-value-xyz"
    monkeypatch.setenv("REP_TOKEN", rep)
    monkeypatch.setenv("LATE_TOKEN", late)
    text = rep * 41 + "y" * 10 + late + "z" * 50000
    out = lt._clean(text, 20000)
    assert late[:8] not in out and rep[:20] not in out and len(out.split("\n… [")[0]) == 20000


SHAPES = {                                         # one representative per _TOKEN_SHAPES alternative
    "anthropic": "sk-ant-api03-" + "A1b2C3d4E5f6G7h8I9j0",
    "langfuse_sk": "sk-lf-" + "0123456789abcdef0123",
    "langfuse_pk": "pk-lf-" + "0123456789abcdef0123",
    "aws": "AKIA" + "ABCDEFGHIJKLMNOP",
    "github": "ghp_" + "a1" * 18,
    "slack": "xoxb-" + "1234567890-abcdef",
    "google": "AIza" + "B" * 35,
}


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_a_token_starting_just_before_the_cut_never_leaks_its_head(monkeypatch, shape):
    """No env secret widens the window here (L = 0): the window alone must give a token that
    starts anywhere in the last 60 chars before the cut enough context to match."""
    for k in list(__import__("os").environ):
        if lt._SECRET_NAME.search(k):
            monkeypatch.delenv(k)
    monkeypatch.setattr(lt, "_registered", set())
    token = SHAPES[shape]
    for offset in range(1, 61):
        text = "q" * 100 + " " + token + " tail" * 40
        cut = text.index(token) + offset
        out = lt._clean(text, cut).split("\n… [")[0]
        assert token[:min(offset, 8)] not in out[cut - offset:], (shape, offset)
        assert lt.redact(text)[:cut] == out, (shape, offset)


def test_an_aws_key_followed_by_a_secret_at_the_window_edge(monkeypatch):
    """`AKIA…\b`: the key matches only once the secret glued to it is masked (brackets give the
    word boundary) — the window must include that secret too."""
    monkeypatch.setattr(lt, "_registered", set())
    secret = "zz" + "Q" * 40
    monkeypatch.setenv("GLUED_SECRET", secret)
    text = "a " * 10 + "AKIA" + "ABCDEFGHIJKLMNOP" + secret + " end"
    cut = text.index("AKIA") + 10
    assert lt._clean(text, cut).split("\n… [")[0] == lt.redact(text)[:cut]


def test_digit_only_registered_values_are_ignored(monkeypatch):
    monkeypatch.setattr(lt, "_registered", set())
    lt.register_secret("123456")
    assert lt._registered == set()


def test_a_registered_common_value_is_ignored(monkeypatch):
    monkeypatch.setattr(lt, "_registered", set())
    lt.register_secret("password")
    lt.register_secret("PassWord")
    assert lt._registered == set()


def test_duration_and_span_start_exclude_the_inflight_wait(captured, monkeypatch):
    """A call that waited 0.3 s for an in-flight slot did not run for that 0.3 s."""
    import time as _t

    store, spans = captured
    monkeypatch.setenv("FACTORY_LLM_MAX_INFLIGHT", "1")
    counts = iter([1, 0])
    monkeypatch.setattr(store, "count_inflight", lambda: _async(next(counts, 0)))

    real_sleep = asyncio.sleep

    async def short_sleep(_):
        await real_sleep(0.3)

    monkeypatch.setattr(gw.asyncio, "sleep", short_sleep)
    before = _t.time_ns()

    async def go():
        async with gw.call(channel="cli", phase_name="execute") as h:
            h.record(status="success")

    asyncio.run(go())
    [s] = spans
    assert int(s["startTimeUnixNano"]) - before >= 250_000_000            # started after the wait
    assert store.calls[0]["duration_ms"] < 250


async def _async_value(v):
    return v


def _async(v):
    return _async_value(v)


def test_coolify_mode_registers_the_db_password_too(monkeypatch):
    from types import SimpleNamespace

    from app.api import questions
    from app.services import conversation_service as cs

    monkeypatch.setattr(lt, "_registered", set())
    monkeypatch.setenv("CD_MODE", "remote")
    monkeypatch.delenv("FACTORY_COOLIFY_ENABLED", raising=False)
    monkeypatch.setattr(questions, "_build_deployed_db_info", lambda p: {"password": "coolify-pw-1"})
    monkeypatch.setattr(cs, "build_db_env", lambda p: {"DB_PASSWORD": "coolify-pw-2"})
    project = SimpleNamespace(id=1, project_type="web")
    asyncio.run(questions._resolve_deployed_db_info(project))
    asyncio.run(cs.resolve_db_env(project))
    assert {"coolify-pw-1", "coolify-pw-2"} <= lt._registered


def test_start_sh_actually_loads_the_out_of_repo_key_file(tmp_path):
    """Run start.sh's own env-loading lines (not a grep: deleting them must fail this test)."""
    import subprocess as sp
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "start.sh").read_text(encoding="utf-8")
    a = src.index('if [ -f "$SCRIPT_DIR/.env.local" ]; then')
    b = src.index("fi\n", src.index('if [ -f "$LANGFUSE_ENV_FILE" ]; then', a)) + 3
    home, repo = tmp_path / "home", tmp_path / "repo"
    (home / ".factory").mkdir(parents=True)
    repo.mkdir()
    (home / ".factory" / "langfuse.env").write_text("LANGFUSE_HOST=http://lf\n", encoding="utf-8")
    (repo / ".env.local").write_text("SOME_FLAG=1\n", encoding="utf-8")
    script = f'SCRIPT_DIR="{repo}"\n' + src[a:b] + 'echo "H=$LANGFUSE_HOST F=$SOME_FLAG"\n'
    env = {k: v for k, v in __import__("os").environ.items() if not k.startswith(("LANGFUSE_", "FACTORY_LANGFUSE"))}
    env["HOME"] = str(home)
    out = sp.run(["bash", "-c", script], capture_output=True, text=True, check=True, env=env).stdout
    assert out.strip() == "H=http://lf F=1"


def test_a_secret_containing_another_is_masked_whole(monkeypatch):
    """Longest first: masking the inner one first would break the outer's match and leave its
    head and tail in clear."""
    inner = "inner-secret-1"
    outer = "outer-head-" + inner + "-tail-xyz"
    monkeypatch.setenv("A_SECRET", inner)
    monkeypatch.setenv("B_SECRET", outer)
    out = lt.redact("x " + outer + " y")
    assert "outer-head" not in out and "tail-xyz" not in out and len(out) == len(outer) + 4
