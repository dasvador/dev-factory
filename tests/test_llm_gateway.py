"""LLM 게이트웨이 — 모든 모델 호출이 지나가는 한 곳, 인스턴스 전체에 걸쳐.

#14~#16 으로 워커를 여러 대 띄울 수 있게 되자 게이트웨이가 필요한 문제가 생겼다. 계정 하나의 한도를
모든 워커가 공유하는데, 지금까지는 각 인스턴스가 **자기 티켓을 실패시키면서** 그 한도를 혼자 발견했다.
세션 한도에 닿으면 대기 중인 티켓이 전부 집혀 rate_limit 으로 실패하고 시간당 재등록을 기다렸다.

이 파일이 지키는 것:

1. **원장** — 호출마다 한 행(단계·티켓·모델·워커·상태·토큰·비용·턴·시간).
2. **함대 쿨다운** — 한 호출이 레이트리밋을 보면 모든 인스턴스가 새 호출을 **돈을 쓰지 않고** 거절하고,
   그 거절은 CLI 자신의 문장으로 보고되어 기존 분류가 그대로 처리한다.
3. **전역 동시 호출 상한** — 기본 off.
4. **프로브** — 헬스체크 ping 은 쿨다운을 우회하고, 성공하면 쿨다운을 푼다(리셋 시각을 잘못 읽어도
   함대가 멈춰 있지 않게).
5. **커버리지** — 모델을 부르는 새 경로가 게이트웨이를 안 지나면 이 파일이 빨개진다.
"""
import ast
import functools
import re
import sys
import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.services import llm_gateway as gw

ROOT = Path(__file__).resolve().parent.parent
ON = {"FACTORY_LLM_GATEWAY": "on", "FACTORY_WORKER_ID": "worker-test"}


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


async def _one_call(store, *, phase="execute_ticket", status="success", output="ok", cli=None, env=ON):
    async with gw.call(channel="cli", phase_name=phase, ticket_id=7, model="sonnet",
                       store=store, environ=env) as h:
        h.record(status=status, output_text=output, cli_result=cli)
    return store


# ------------------------------------------------------------------ switches ----

def test_on_by_default_off_for_the_suite():
    assert gw.gateway_enabled({}) is True
    assert gw.gateway_enabled({"FACTORY_LLM_GATEWAY": "off"}) is False
    import os
    assert os.environ.get("FACTORY_LLM_GATEWAY") == "off", "conftest keeps the suite off the database"


def test_the_inflight_cap_is_off_by_default():
    assert gw.max_inflight({}) == 0
    assert gw.max_inflight({"FACTORY_LLM_MAX_INFLIGHT": "3"}) == 3
    assert gw.max_inflight({"FACTORY_LLM_MAX_INFLIGHT": "x"}) == 0


def test_off_means_no_bookkeeping_at_all():
    store = gw.MemoryGatewayStore()
    _run(_one_call(store, env={"FACTORY_LLM_GATEWAY": "off"}))
    assert store.calls == []


# ------------------------------------------------------------------ the ledger ----

def test_every_call_leaves_one_row_with_cost_and_tokens():
    store = gw.MemoryGatewayStore()
    cli = {"total_cost_usd": 0.42, "num_turns": 9,
           "usage": {"input_tokens": 1200, "output_tokens": 340, "cache_read_input_tokens": 80000}}
    _run(_one_call(store, cli=cli))
    row = store.calls[0]
    assert row["status"] == "success" and row["phase_name"] == "execute_ticket" and row["ticket_id"] == 7
    assert row["cost_usd"] == 0.42 and row["num_turns"] == 9
    assert row["input_tokens"] == 1200 and row["output_tokens"] == 340 and row["cache_read_tokens"] == 80000
    assert row["worker_id"] == "worker-test" and row["duration_ms"] >= 0


def test_a_dead_processs_running_rows_stop_counting_as_in_flight():
    """A process killed mid-call never writes its row's end; the row counted as in flight until
    its lease ran out (35 min for a chat turn — measured after a restart, 2026-10-19), holding up
    the in-flight cap and factory_apply. Only a dead `<this host>:<pid>` is released."""
    import os
    import socket
    import subprocess
    store = gw.MemoryGatewayStore()
    host = socket.gethostname()
    gone = subprocess.Popen(["true"])
    gone.wait()                                              # a pid that existed and is gone now
    for owner in (f"{host}:{gone.pid}",                     # dead, this host → released
                  f"{host}:{os.getpid()}",                   # this (live) process → kept
                  f"other-host:{gone.pid}",                  # another host → its own lease
                  "pod-7"):                                  # a named worker → its own lease
        _run(store.begin({"status": "running", "worker_id": owner, "phase_name": "chat_turn"}, 2100))
    assert _run(store.count_inflight()) == 4
    assert _run(gw.release_dead_owners(store)) == 1
    assert _run(store.count_inflight()) == 3
    assert [c["worker_id"] for c in store.calls if c.get("lease_expired")] == [f"{host}:{gone.pid}"]
    assert _run(gw.release_dead_owners(store)) == 0          # idempotent


def test_the_dead_owner_sweep_never_raises():
    class Broken(gw.MemoryGatewayStore):
        async def running_owners(self):
            raise RuntimeError("db down")
    assert _run(gw.release_dead_owners(Broken())) == 0


def _dead_owner_store():
    import socket
    import subprocess
    gone = subprocess.Popen(["true"])
    gone.wait()
    store = gw.MemoryGatewayStore()
    _run(store.begin({"status": "running", "worker_id": f"{socket.gethostname()}:{gone.pid}",
                      "phase_name": "execute_ticket"}, 2100))
    return store


def test_nothing_is_released_while_the_dead_processs_sandbox_cannot_be_checked(monkeypatch):
    """review [medium]: in a Docker sandbox the CLI — and its model call — outlives the killed
    factory process; nothing reaped those containers. They go first; if Docker cannot be asked,
    the rows keep counting as in flight."""
    from app.services import sandbox_runner
    store = _dead_owner_store()

    async def docker_down(config=None):
        raise RuntimeError("docker ps exit 1")
    monkeypatch.setattr(sandbox_runner, "reap_dead_owners", docker_down)
    assert _run(gw.release_dead_owners(store)) == 0 and _run(store.count_inflight()) == 1

    reaped = []

    async def reaps(config=None):
        reaped.append(True)
        return 1
    monkeypatch.setattr(sandbox_runner, "reap_dead_owners", reaps)
    assert _run(gw.release_dead_owners(store)) == 1 and reaped == [True]


def test_a_cut_short_worker_id_is_never_judged_dead(monkeypatch):
    """review: worker_id() is host:pid[:64] — at 64 chars the pid may be truncated, and a live
    owner would read as gone."""
    from app.services import factory_verify
    store = gw.MemoryGatewayStore()
    _run(store.begin({"status": "running", "worker_id": "h" * 60 + ":123", "phase_name": "x"}, 2100))
    monkeypatch.setattr(factory_verify, "owner_is_gone", lambda owner: True)
    assert _run(gw.release_dead_owners(store)) == 0


def test_the_sandbox_reaps_only_a_dead_owners_containers(monkeypatch):
    import dataclasses
    import os
    import socket
    from app.services import sandbox_runner
    cfg = dataclasses.replace(sandbox_runner.SandboxConfig.from_env(), chat_mode="docker")
    host = socket.gethostname()
    listing = (f"aaa {host}:999999\nbbb {host}:{os.getpid()}\nccc other:999999\n"
               f"ddd {'h' * 60}:12\n")
    calls = []

    async def fake_docker(cmd, *args, timeout=60):
        calls.append(args)
        return (0, listing) if args[0] == "ps" else (0, "")
    monkeypatch.setattr(sandbox_runner, "_docker", fake_docker)
    assert _run(sandbox_runner.reap_dead_owners(cfg)) == 1
    assert calls[-1][:3] == ("rm", "-f", "aaa")


def test_a_call_that_raises_is_still_recorded():
    store = gw.MemoryGatewayStore()

    async def boom():
        async with gw.call(channel="sdk", phase_name="execute_ticket", store=store, environ=ON):
            raise RuntimeError("docker create failed")

    with pytest.raises(RuntimeError):
        _run(boom())
    assert store.calls[0]["status"] == "failed" and store.calls[0]["failure_kind"] == "no_result"


# ------------------------------------------------------------------ the cooldown ----

def test_a_rate_limit_puts_the_whole_fleet_in_cooldown():
    store = gw.MemoryGatewayStore()
    _run(_one_call(store, status="persistent_error",
                   output="You've hit your Sonnet limit · resets 9pm (Asia/Seoul)"))
    assert store.calls[0]["status"] == "rate_limited" and store.calls[0]["failure_kind"] == "rate_limit"
    assert store.cooldown is not None


def test_the_next_call_is_refused_without_spending():
    store = gw.MemoryGatewayStore()
    store.cooldown = (datetime.now() + timedelta(minutes=10), "limit")
    spent = []

    async def attempt():
        async with gw.call(channel="cli", phase_name="execute_ticket", store=store, environ=ON):
            spent.append("model was called")

    with pytest.raises(gw.GatewayRefused) as info:
        _run(attempt())
    assert not spent
    assert info.value.kind == "cooldown"
    assert store.calls[-1]["status"] == "refused"


def test_the_refusal_reads_as_a_rate_limit_to_the_existing_classifier():
    """하류는 게이트웨이를 몰라도 된다 — 거절 문구가 기존 정규식에 걸리면 non-attempt rate_limit 이 된다."""
    from app.services.claude_service import ClaudeRateLimitError, _detect_persistent_error

    refused = gw.GatewayRefused("cooldown", "cooling", datetime.now() + timedelta(minutes=5))
    err = _detect_persistent_error(refused.as_cli_text(), "")
    assert isinstance(err, ClaudeRateLimitError)


def test_an_expired_cooldown_lets_calls_through():
    store = gw.MemoryGatewayStore()
    store.cooldown = (datetime.now() - timedelta(seconds=1), "old")
    _run(_one_call(store))
    assert store.calls[-1]["status"] == "success"


def test_a_summary_that_mentions_rate_limiting_is_not_a_rate_limit():
    """기존 규칙 그대로: 성공 응답에는 엄격한 정규식만 적용한다."""
    store = gw.MemoryGatewayStore()
    _run(_one_call(store, output="Added a rate limit of 10 requests per minute to /api/memo"))
    assert store.calls[0]["status"] == "success" and store.cooldown is None


# ------------------------------------------------------------------ the probe ----

def test_the_health_ping_bypasses_the_cooldown_and_clears_it_on_success():
    """리셋 시각을 잘못 읽어도 함대가 그때까지 멈춰 있지 않게 — 시간당 ping 이 회복을 알아챈다."""
    store = gw.MemoryGatewayStore()
    store.cooldown = (datetime.now() + timedelta(hours=3), "limit")
    _run(_one_call(store, phase="claude_health_ping", output="OK"))
    assert store.calls[-1]["status"] == "success"
    assert store.cooldown is None


def test_a_failing_ping_keeps_the_cooldown():
    store = gw.MemoryGatewayStore()
    until = datetime.now() + timedelta(hours=1)
    store.cooldown = (until, "limit")
    _run(_one_call(store, phase="claude_health_ping", status="persistent_error",
                   output="You've hit your usage limit · resets 11pm"))
    assert store.cooldown is not None and store.cooldown[0] >= until


# ------------------------------------------------------------------ the cap ----

def test_the_cap_refuses_when_full_and_admits_when_free():
    store = gw.MemoryGatewayStore()
    env = {**ON, "FACTORY_LLM_MAX_INFLIGHT": "1", "FACTORY_LLM_ADMIT_TIMEOUT": "1"}

    async def scenario():
        async with gw.call(channel="cli", phase_name="a", store=store, environ=env) as first:
            with pytest.raises(gw.GatewayRefused) as info:
                async with gw.call(channel="cli", phase_name="b", store=store, environ=env):
                    pass
            assert info.value.kind == "inflight_cap"
            first.record(status="success", output_text="ok")
        async with gw.call(channel="cli", phase_name="c", store=store, environ=env) as third:
            third.record(status="success", output_text="ok")

    _run(scenario())
    assert [c["phase_name"] for c in store.calls] == ["a", "c"]


def test_the_ping_is_not_held_by_the_cap():
    store = gw.MemoryGatewayStore()
    env = {**ON, "FACTORY_LLM_MAX_INFLIGHT": "1", "FACTORY_LLM_ADMIT_TIMEOUT": "1"}

    async def scenario():
        async with gw.call(channel="cli", phase_name="busy", store=store, environ=env):
            await _one_call(store, phase="claude_health_ping", env=env)

    _run(scenario())


# ------------------------------------------------------------------ fail-open ----

class _BrokenStore(gw.GatewayStore):
    async def active_cooldown(self):
        raise ConnectionError("db down")

    async def begin(self, row, lease_seconds):
        raise ConnectionError("db down")

    async def end(self, call_id, fields):
        raise ConnectionError("db down")


def test_a_broken_ledger_never_blocks_a_model_call():
    """게이트웨이는 모델 용량을 아끼려고 있다 — 자기 테이블이 죽었다고 호출을 막으면 본말전도다."""
    ran = []

    async def scenario():
        async with gw.call(channel="cli", phase_name="x", store=_BrokenStore(), environ=ON) as h:
            ran.append(True)
            h.record(status="success", output_text="ok")

    _run(scenario())
    assert ran == [True]


# The SHARED check is the executor's rule and nothing wider (PR #35 final review): on the
# executor/SDK paths a failed call's text can be a whole work summary, and these — all real
# phrasing a model writes about the app it is building — must not cool the fleet.
EXECUTOR_FAILURE_SUMMARIES = [
    "Daily limit reached",
    "Session limit reached",
    "Error: SendGrid: Daily limit reached",
    "You have hit your free tier limit",
    "Claude hit the turn limit reached",
    "You’ve hit your weekly limit",                 # former cron-only shape (envelope is_error)
    "You have hit your usage limit",                # former cron-only shape
    "Claude Opus 4 limit reached",                  # former cron-only shape
    "Weekly limit reached · resets Mon 9am",        # former cron-only shape
]


@pytest.mark.parametrize("text", EXECUTOR_FAILURE_SUMMARIES)
def test_the_shared_check_is_not_widened_beyond_the_executors_rule(text):
    assert not gw.is_rate_limited("failed", text)
    # …and the executor's own verdict agrees (one judgement, not two)
    from app.services.claude_service import _RATE_LIMIT_PATTERNS, _RATE_LIMIT_REGEX
    assert not (_RATE_LIMIT_REGEX.search(text) or any(p in text.lower() for p in _RATE_LIMIT_PATTERNS))


@pytest.mark.parametrize("text", [
    "You've hit your usage limit · resets 9pm",
    "5-hour limit reached",                         # the executor regex's own `\d+-hour limit`
    "Claude AI usage limit reached|1759500000",
    "429 Too Many Requests",
])
def test_the_shared_check_still_catches_the_executors_shapes(text):
    assert gw.is_rate_limited("failed", text)


def test_record_takes_an_explicit_verdict_and_defaults_to_the_shared_check():
    h = gw.LlmCallHandle(channel="cli", phase_name="x")
    h.record(status="failed", output_text="You've hit your usage limit · resets 9pm")
    assert h.rate_limited and h.status == "rate_limited"           # None → shared check
    h.record(status="failed", output_text="Weekly limit reached", rate_limited=True)
    assert h.rate_limited and h.fields["failure_kind"] == "rate_limit"
    h.record(status="failed", output_text="You've hit your usage limit · resets 9pm", rate_limited=False)
    assert not h.rate_limited and h.status == "failed"


@pytest.mark.parametrize("text", [
    "Context limit reached",
    "Prompt is too long",
    "Tool permission denied",
    "Reached maximum number of turns",
])
def test_other_failures_are_not_rate_limits(text):
    assert not gw.is_rate_limited("failed", text)


# ------------------------------------------------------------------ reset parsing ----

@pytest.mark.parametrize("text,hour,minute", [
    ("You've hit your Sonnet limit · resets 9pm (Asia/Seoul)", 21, 0),
    ("limit · resets 6:40pm", 18, 40),
    ("resets 12am", 0, 0),
    ("resets 21:30", 21, 30),
])
def test_reset_times_are_parsed_into_the_next_occurrence(text, hour, minute):
    now = datetime(2026, 10, 2, 12, 0, 0)
    got = gw.parse_reset_time(text, now)
    assert got is not None and got > now
    # +60s margin, local time (Asia/Seoul here)
    assert (got - timedelta(seconds=60)).hour == hour and (got - timedelta(seconds=60)).minute == minute


def test_a_reset_earlier_today_means_tomorrow():
    now = datetime(2026, 10, 2, 23, 0, 0)
    got = gw.parse_reset_time("resets 9pm", now)
    assert got.date() == datetime(2026, 10, 3).date()


@pytest.mark.parametrize("text,weekday,hour", [
    ("Weekly limit reached · resets Mon 9am", 0, 9),
    ("You've hit your weekly limit · resets Thu 3pm (Asia/Seoul)", 3, 15),
    ("resets Friday 12am", 4, 0),
])
def test_a_weekday_reset_means_the_next_such_day(text, weekday, hour):
    now = datetime(2026, 10, 2, 12, 0, 0)                 # a Friday
    got = gw.parse_reset_time(text, now) - timedelta(seconds=60)
    assert got > now and got.weekday() == weekday and got.hour == hour
    assert got - now <= timedelta(days=7)


def test_the_same_weekday_later_today_is_today_and_earlier_is_next_week():
    now = datetime(2026, 10, 2, 12, 0, 0)                 # Friday noon
    assert (gw.parse_reset_time("resets Fri 3pm", now) - timedelta(seconds=60)).date() == now.date()
    assert (gw.parse_reset_time("resets Fri 9am", now) - timedelta(seconds=60)).date() == datetime(2026, 10, 9).date()


@pytest.mark.parametrize("text", [
    "resets monthly 1",           # PR #35 final review: "mon" of "monthly" was Monday
    "resets sundayish 9am",
    "resets marching 3pm",
])
def test_a_word_that_starts_like_a_day_or_month_is_not_one(text):
    # the old `(mon|…)[a-z]*` swallowed "monthly" and read "1" as Monday 01:00
    assert gw.parse_reset_time(text, datetime(2026, 10, 2, 12, 0, 0)) is None


def test_a_weekday_is_the_zones_weekday_not_the_local_one():
    from zoneinfo import ZoneInfo

    la = ZoneInfo("America/Los_Angeles")
    # 2026-10-03 03:00 UTC: Saturday in Seoul/UTC, still FRIDAY 20:00 in Los Angeles
    now = datetime(2026, 10, 3, 3, 0, tzinfo=ZoneInfo("UTC")).astimezone().replace(tzinfo=None)
    got = gw.parse_reset_time("resets Sat 9am (America/Los_Angeles)", now) - timedelta(seconds=60)
    expected = datetime(2026, 10, 3, 9, 0, tzinfo=la).astimezone().replace(tzinfo=None)
    assert got == expected                    # tomorrow in LA — not "next week" by the local Saturday


@pytest.mark.parametrize("text,expected", [
    ("You've hit your weekly limit · resets Apr 8, 10am", datetime(2027, 4, 8, 10, 0)),
    ("resets Oct 5 at 9am", datetime(2026, 10, 5, 9, 0)),
    ("resets October 2nd, 3pm", datetime(2026, 10, 2, 15, 0)),
])
def test_a_month_day_reset_means_that_date(text, expected):
    now = datetime(2026, 10, 2, 12, 0, 0)
    assert gw.parse_reset_time(text, now) - timedelta(seconds=60) == expected


def test_an_impossible_date_is_no_parse():
    assert gw.parse_reset_time("resets Feb 30, 9am", datetime(2026, 10, 2, 12, 0)) is None


def test_no_time_means_no_parse_and_the_default_cooldown_applies():
    assert gw.parse_reset_time("You've hit your usage limit") is None


# ------------------------------------------------------------------ the executor gate ----

def test_the_executor_stops_claiming_during_a_cooldown():
    src = (ROOT / "app" / "services" / "ticket_executor.py").read_text(encoding="utf-8")
    fn = src[src.index("async def process_pending_tickets"):]
    fn = fn[:fn.index("\n    def _spawn_ticket_processor")]
    assert "llm_gateway.cooldown_active()" in fn
    # the gate must come BEFORE the claim lock, or a cooling fleet still claims
    assert fn.index("cooldown_active()") < fn.index("claim_lock(db)")


# ------------------------------------------------------------------ coverage ----

# Every place that starts a model call. Adding a new unrouted caller turns this test red.
# File level: the routed entry points (every PTY phase, the SDK paths).
ROUTED = {
    "app/services/claude_pty_runtime.py": "PTYPhaseSession.run() — every CLI phase",
    "app/services/sdk_phase.py": "run_sdk_execute_phase — the SDK executor",
    "app/services/rule_review.py": "run_reviewer — the rule reviewer",
    "sdk_executor/executor.py": "only reached via sdk_phase (routed there)",
}

# Function level: every process spawn whose command mentions `claude` — a literal, a starred
# list (`*_CLAUDE_BASE_ARGS`), or a variable assigned from one in the same function. `-p`,
# `--print`, argument order and `shell=True` strings all count. Each must be listed here.
ROUTED_SPAWNS = {
    ("app/services/conversation_service.py", "stream_turn"): "wraps its CLI in llm_gateway.call()",
    ("app/services/llm_gateway.py", "oneshot_text"): "inside call() — the one-shot helper",
}
NOT_A_MODEL_CALL = {
    ("app/api/health.py", "_check_claude_cli"): "`claude --version`",
    ("app/services/claude_service.py", "_cli_supports_lean_flags"): "`claude --help`",
}
NOT_ROUTED_YET: dict = {}      # (file, function) → why it is not routed yet
_SPAWN_NAMES = {"create_subprocess_exec", "create_subprocess_shell", "run", "Popen", "call",
                "check_output", "check_call"}


def _mentions_claude(src, node) -> bool:
    return "claude" in ast.unparse(node).lower()


def _direct_spawns():
    return _direct_spawns_under(ROOT)


@functools.lru_cache(maxsize=None)
def _direct_spawns_under(root):
    """(file, function) for every spawn whose command mentions claude."""
    found = set()
    for base in ("app", "sdk_executor", "scripts"):
        for path in (root / base).rglob("*.py"):
            rel = str(path.relative_to(root))
            if "claude" not in path.read_text(encoding="utf-8").lower():
                continue
            src = path.read_text(encoding="utf-8")
            try:
                tree = ast.parse(src)
            except SyntaxError:
                continue
            for fn in ast.walk(tree):
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and _claude_spawns_in(src, fn):
                    found.add((rel, fn.name))
    return found


def _claude_spawns_in(src, fn) -> list:
    """The spawn Call nodes in `fn` whose command mentions claude (literal, starred list, or a
    variable assigned from one in the same function)."""
    tainted = {t.id for n in ast.walk(fn) if isinstance(n, ast.Assign) and _mentions_claude(src, n.value)
               for t in n.targets if isinstance(t, ast.Name)}
    out = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = getattr(f, "id", None) or getattr(f, "attr", None)
        if name not in _SPAWN_NAMES or not node.args:
            continue
        if isinstance(f, ast.Attribute) and getattr(f.value, "id", None) == "asyncio" and name == "run":
            continue                                  # asyncio.run(coro) is not a process
        for arg in node.args:
            inner = arg.value if isinstance(arg, ast.Starred) else arg
            # `spec.command` / `cmd[0]` — follow an attribute or subscript to its root variable,
            # or wrapping the command (sandbox_runner.wrap_phase) would hide the spawn.
            root = inner
            while isinstance(root, (ast.Attribute, ast.Subscript)):
                root = root.value
            if _mentions_claude(src, inner) or (isinstance(root, ast.Name) and root.id in tainted):
                out.append(node)
                break
    return out


def _bare_call_is_the_gateway(src) -> bool:
    """A bare `call(...)` counts only where `call` IS the gateway's: inside llm_gateway itself, or
    imported from it. Any other function that happens to be named `call` is not a gateway."""
    if "class GatewayRefused" in src and "\nasync def call(" in src:
        return True
    return bool(re.search(r"from\s+app\.services\.llm_gateway\s+import\s+[^\n]*\bcall\b", src))


def _is_gateway_call(expr, src="") -> bool:
    """`llm_gateway.call(...)` / the gateway's own `call(...)` as an async-with context expression."""
    if not isinstance(expr, ast.Call):
        return False
    f = expr.func
    if isinstance(f, ast.Name) and f.id == "call":
        return _bare_call_is_the_gateway(src)
    return isinstance(f, ast.Attribute) and f.attr == "call" and getattr(f.value, "id", None) == "llm_gateway"


# Known blind spots of this static check (PR #35 re-review, documented, not fixed): a lazy
# genexp / `ensure_future` created inside the block and consumed after it, shadowing `call`,
# an import that only appears in a comment. Conversely an immediately-called lambda in the
# block or a multi-line parenthesised import make it red — the safe direction.
def _spawns_outside_the_gateway(src, fn) -> list:
    """Line numbers of claude spawns in `fn` that are NOT inside an `async with <gateway>.call(...)`
    block. Checked on the AST, not on the text: moving the spawn above the block keeps the
    string `llm_gateway.call(` in the function (PR #32 review mutation)."""
    parents = {}
    for parent in ast.walk(fn):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    outside = []
    for spawn in _claude_spawns_in(src, fn):
        child, inside = spawn, False
        while child in parents:
            node = parents[child]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) and node is not fn:
                break                     # defined in the block, but runs wherever it is CALLED
            if (isinstance(node, ast.AsyncWith) and child in node.body
                    and any(_is_gateway_call(i.context_expr, src) for i in node.items)):
                inside = True             # in the BODY — not inside the `call(...)` arguments
                break
            child = node
        if not inside:
            outside.append(spawn.lineno)
    return outside


def _model_call_sites():
    sites = set()
    for base in ("app", "sdk_executor"):
        for path in (ROOT / base).rglob("*.py"):
            rel = str(path.relative_to(ROOT))
            src = path.read_text(encoding="utf-8")
            try:
                tree = ast.parse(src)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                    if name == "query" and "claude_agent_sdk" in src:
                        sites.add(rel)
                    if name == "PTYPhaseSession":
                        sites.add("app/services/claude_pty_runtime.py")   # all of them end in run()
    return sites


def test_every_model_call_site_is_routed():
    unknown = _model_call_sites() - set(ROUTED)
    assert not unknown, f"model call sites that bypass the LLM gateway: {sorted(unknown)}"


def test_every_direct_claude_spawn_is_accounted_for():
    known = set(ROUTED_SPAWNS) | set(NOT_A_MODEL_CALL) | set(NOT_ROUTED_YET)
    unknown = _direct_spawns() - known
    assert not unknown, f"direct claude spawns that bypass the LLM gateway: {sorted(unknown)}"


def test_routed_spawns_really_sit_inside_the_gateway():
    for rel, fn_name in ROUTED_SPAWNS:
        src = (ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src)
        [fn] = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fn_name]
        assert _claude_spawns_in(src, fn), (rel, fn_name, "no claude spawn found — the check would be vacuous")
        assert _spawns_outside_the_gateway(src, fn) == [], (rel, fn_name)


def test_the_boundary_check_catches_a_spawn_moved_out_of_the_block():
    def check(code):
        tree = ast.parse(code)
        fn = next(n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))
        return _spawns_outside_the_gateway(code, fn)

    inside = (
        "async def f(cmd):\n"
        "    async with llm_gateway.call(channel='cli', phase_name='x') as gw:\n"
        "        r = subprocess.run('claude --print', shell=True)\n")
    moved = (                                   # the PR #32 review mutation: the text still says call(
        "async def f(cmd):\n"
        "    r = subprocess.run('claude --print', shell=True)\n"
        "    async with llm_gateway.call(channel='cli', phase_name='x') as gw:\n"
        "        gw.record(status='success')\n")
    other_ctx = (                               # inside SOME async with, but not the gateway
        "async def f(cmd):\n"
        "    async with lock():\n"
        "        await asyncio.create_subprocess_exec('claude', '-p')\n")
    bare_call = (                               # `from llm_gateway import call` style
        "from app.services.llm_gateway import call\n"
        "async def f():\n"
        "    async with call(channel='cli', phase_name='x'):\n"
        "        await asyncio.create_subprocess_exec('claude', '-p')\n")
    other_call = (                              # some unrelated function named `call`
        "async def f():\n"
        "    async with call(channel='cli', phase_name='x'):\n"
        "        await asyncio.create_subprocess_exec('claude', '-p')\n")
    nested_def = (                              # defined in the block, called after it (PR #35 review)
        "async def f():\n"
        "    async with llm_gateway.call(channel='cli', phase_name='x'):\n"
        "        def go():\n"
        "            return subprocess.run('claude --print', shell=True)\n"
        "    go()\n")
    in_args = (                                 # the spawn runs while BUILDING the context (PR #35 review)
        "async def f():\n"
        "    async with llm_gateway.call(channel='cli', phase_name=subprocess.run('claude -p', shell=True)):\n"
        "        pass\n")
    assert check(inside) == [] and check(bare_call) == []
    assert check(moved) == [2] and check(other_ctx) == [3]
    assert check(other_call) == [3] and check(nested_def) == [4] and check(in_args) == [2]


def test_the_detector_sees_every_shape(tmp_path, monkeypatch):
    # if this goes red the detector rotted, and the test above would pass vacuously
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "x.py").write_text(
        "import asyncio, subprocess\n"
        "async def a():\n    await asyncio.create_subprocess_exec('claude', '-p', 'hi')\n"
        "async def b():\n    await asyncio.create_subprocess_exec('claude', '--model', 'haiku', '--print')\n"
        "def c():\n    cmd = f'claude --print < x'\n    subprocess.run(cmd, shell=True)\n"
        "async def d():\n    await asyncio.create_subprocess_exec(*_CLAUDE_CMD_ARGS)\n"
        "def e():\n    asyncio.run(claude_thing())\n",
        encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    assert _direct_spawns() == {("app/x.py", "a"), ("app/x.py", "b"), ("app/x.py", "c"), ("app/x.py", "d")}


def test_the_lists_are_not_stale():
    for rel in ROUTED:
        assert (ROOT / rel).exists(), f"{rel} no longer exists — drop it from ROUTED"
    spawns = _direct_spawns()
    for key in list(ROUTED_SPAWNS) + list(NOT_A_MODEL_CALL) + list(NOT_ROUTED_YET):
        assert key in spawns, f"{key} no longer spawns claude — drop it from its list"


