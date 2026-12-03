"""cli_auth_watch — an expired Claude CLI login pauses the fleet and is announced once."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services import claude_service, cli_auth_watch
from app.services.claude_service import PingResult
from app.services.llm_gateway import MemoryGatewayStore

# The ping's own failure text, 2026-10-31 → 11-03 (28 hourly pings).
EXPIRED = ("claude CLI reported error (success/api_error): Failed to authenticate: "
           "OAuth session expired and could not be refreshed")


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _gateway_on(monkeypatch):
    monkeypatch.delenv("FACTORY_LLM_GATEWAY", raising=False)
    monkeypatch.setitem(cli_auth_watch._announced, "auth", False)


def _watch(store, sent, result):
    async def ping():
        return result

    async def send(text):
        sent.append(text)

    return _run(cli_auth_watch.check(ping, store=store, send=send, by="test:1"))


def test_an_expired_login_pauses_the_fleet_and_is_announced_once():
    store, sent = MemoryGatewayStore(), []
    _watch(store, sent, PingResult(False, "auth", EXPIRED))
    until, reason = store.cooldown
    assert reason.startswith("auth:") and "OAuth session expired" in reason
    assert len(sent) == 1 and "🔐" in sent[0] and "멈춥니다" in sent[0]

    _watch(store, sent, PingResult(False, "auth", EXPIRED))       # next hour, still logged out
    assert len(sent) == 1                                          # no second alert
    assert store.cooldown[0] >= until                              # pause renewed


def test_the_pause_outlives_hourly_pings_skipped_while_the_mac_sleeps():
    # 10-31: 18 of 24 hourly runs missed. A pause sized to "the next ping" ran out between
    # pings — replaying the outage gave 9 alerts and 8 false "restored" posts (review repro).
    store, sent = MemoryGatewayStore(), []
    _watch(store, sent, PingResult(False, "auth", EXPIRED))
    assert store.cooldown[0] - datetime.now() > timedelta(hours=12)
    store.cooldown = (store.cooldown[0] - timedelta(hours=11), store.cooldown[1])   # 11 h asleep
    _watch(store, sent, PingResult(False, "auth", EXPIRED))
    assert len(sent) == 1
    assert store.cooldown[0] - datetime.now() > timedelta(hours=23)               # renewed


def test_with_the_gateway_off_nothing_pauses_and_the_alert_says_so_once(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_GATEWAY", "off")
    store, sent = MemoryGatewayStore(), []
    for _ in range(3):
        _watch(store, sent, PingResult(False, "auth", EXPIRED))
    assert store.cooldown is None
    assert len(sent) == 1 and "꺼져" in sent[0]
    _watch(store, sent, PingResult(True, "ok"))
    assert len(sent) == 2 and "✅" in sent[1]


def test_a_longer_rate_limit_cooldown_does_not_repeat_the_alert():
    store, sent = MemoryGatewayStore(), []
    weekly = (datetime.now() + timedelta(days=3), "You've hit your weekly limit · resets Mon 9am")
    store.cooldown = weekly
    for _ in range(3):
        _watch(store, sent, PingResult(False, "auth", EXPIRED))
    assert store.cooldown == weekly                 # set_cooldown keeps the later one
    assert len(sent) == 1
    _watch(store, sent, PingResult(True, "ok"))
    assert len(sent) == 2 and "✅" in sent[1]
    assert store.cooldown == weekly                 # not ours to clear


def test_the_alert_goes_out_even_when_the_pause_cannot_be_written():
    class Broken(MemoryGatewayStore):
        async def set_cooldown(self, until, reason, by):
            raise RuntimeError("db down")

    sent = []
    _watch(Broken(), sent, PingResult(False, "auth", EXPIRED))
    assert len(sent) == 1


def test_recovery_clears_the_pause_and_is_announced_once():
    store, sent = MemoryGatewayStore(), []
    _watch(store, sent, PingResult(False, "auth", EXPIRED))
    _watch(store, sent, PingResult(True, "ok"))
    assert store.cooldown is None
    assert len(sent) == 2 and "✅" in sent[1]
    _watch(store, sent, PingResult(True, "ok"))
    assert len(sent) == 2


def test_other_ping_failures_neither_pause_nor_alert():
    store, sent = MemoryGatewayStore(), []
    res = _watch(store, sent, PingResult(False, "error", "ping timed out (30s)"))
    assert res.ok is False
    assert store.cooldown is None and sent == []


def test_a_rate_limit_cooldown_is_not_taken_for_a_lost_login():
    store, sent = MemoryGatewayStore(), []
    store.cooldown = (datetime.now() + timedelta(minutes=10), "You've hit your limit · resets 9pm")
    _watch(store, sent, PingResult(True, "ok"))
    assert sent == []
    assert store.cooldown is not None          # clearing it is the gateway probe's job, not ours


def test_a_failing_alert_channel_does_not_break_the_check():
    store = MemoryGatewayStore()

    async def ping():
        return PingResult(False, "auth", EXPIRED)

    async def send(text):
        raise RuntimeError("telegram down")

    assert _run(cli_auth_watch.check(ping, store=store, send=send, by="t")).kind == "auth"
    assert store.cooldown is not None


def test_token_shaped_text_never_reaches_the_alert():
    msg = cli_auth_watch.auth_lost_message("Invalid auth token sk-ant-oat01-" + "x" * 40)
    assert "x" * 24 not in msg and "…" in msg


@pytest.mark.parametrize("text,kind", [
    (EXPIRED, "auth"),
    ("Not logged in · Please run /login", "auth"),
    ("invalid_request Invalid auth token · Fix external auth token", "auth"),
    ("You've hit your limit · resets 9pm", "error"),
    ("Prompt is too long", "error"),
])
def test_ping_failure_kinds(monkeypatch, text, kind):
    async def fake_phase(**kw):
        return SimpleNamespace(status="failed", exit_code=1, output_text="", failure_reason=text)

    monkeypatch.setattr(claude_service, "run_claude_print_phase", fake_phase)
    res = _run(claude_service.ClaudeService().ping_check())
    assert (res.ok, res.kind) == (False, kind)


def test_a_pong_is_ok(monkeypatch):
    async def fake_phase(**kw):
        return SimpleNamespace(status="success", exit_code=0, output_text="pong", failure_reason=None)

    monkeypatch.setattr(claude_service, "run_claude_print_phase", fake_phase)
    svc = claude_service.ClaudeService()
    assert _run(svc.ping_check()) == PingResult(True, "ok")
    assert _run(svc.ping()) is True
