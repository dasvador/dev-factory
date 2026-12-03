"""Step 3 — which tickets go to Codex, and reading `codex exec --json`."""
import types

from app.services import codex_phase


def _t(**kw):
    return types.SimpleNamespace(**{"engine": None, "title": "t", "description": "", "recommended_model": None, **kw})


def _p(routing=None):
    return types.SimpleNamespace(codex_routing=routing)


def test_choose():
    assert codex_phase.choose(_t(), _p()) == ("claude", False)
    assert codex_phase.choose(_t(recommended_model="opus"), _p()) == ("codex", False)          # 가: heavy
    assert codex_phase.choose(_t(recommended_model="opus"), _p("off")) == ("claude", False)
    assert codex_phase.choose(_t(), _p("all")) == ("codex", False)
    assert codex_phase.choose(_t(description="이거 [Codex] 로"), _p("off")) == ("codex", True)  # 다: wins
    assert codex_phase.choose(_t(recommended_model="opus", title="[claude] 급함"), _p()) == ("claude", True)
    assert codex_phase.choose(_t(engine="codex"), _p("off")) == ("codex", True)               # inherited


def test_parse_events():
    jsonl = "\n".join([
        '{"type":"thread.started","thread_id":"abc"}',
        '{"type":"item.completed","item":{"type":"agent_message","text":"첫 메시지"}}',
        '{"type":"item.completed","item":{"type":"agent_message","text":"마지막"}}',
        '{"type":"turn.completed","usage":{"input_tokens":100,"cached_input_tokens":40,"output_tokens":7}}',
        'not json',
    ])
    ev = codex_phase.parse_events(jsonl)
    assert ev["session_id"] == "abc" and ev["last_message"] == "마지막"
    assert (ev["input_tokens"], ev["cached_input_tokens"], ev["output_tokens"]) == (100, 40, 7)
