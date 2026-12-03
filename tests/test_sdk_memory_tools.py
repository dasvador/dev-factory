"""On-demand memory tools for the SDK executor (app/services/sdk_memory_tools.py).

No model, no docker. Guides and the past-case store are temp files; the SDK
`@tool` handlers are called directly; the prompt-side branches are checked on
`claude_service` with the haiku runner stubbed to fail if it is ever called.
"""
import asyncio
import json
from pathlib import Path

import pytest

from app.services import sdk_memory_tools as mt
from app.services import sdk_phase

GUIDE = """# G1 guide

intro text

# Part 0: Core rule about logging
always log

# Part 1: Core rule about DB pool
use getPool

# Part 2: Never Derive Today Via toISOString Slice (MANDATORY — Ticket #3476)
`new Date().toISOString().slice(0, 10)` is the UTC date; use a local formatter.

# Part 3: Payment webhook idempotency (Ticket #2005)
store the provider event id and ignore duplicates.
"""

ARCHIVE = """# G1 guide archive

# Part 9: Old rule about scrypt salt Buffer (Ticket #1848)
scrypt salt must be a Buffer, not a string.
"""


@pytest.fixture
def guides(tmp_path, monkeypatch):
    root = tmp_path / "prompt_templates"
    (root / "_archive").mkdir(parents=True)
    (root / "guide_config.json").write_text(json.dumps({"guides": {"g1": {"core_part_max": 1}, "g2": {}}}))
    (root / "g1.md").write_text(GUIDE, encoding="utf-8")
    (root / "_archive" / "g1.archive.md").write_text(ARCHIVE, encoding="utf-8")
    (root / "g2.md").write_text("# G2\n\n# Part 0: core\nx\n\n# Part 20: Flutter build flavor (Ticket #77)\nuse --flavor\n", encoding="utf-8")
    monkeypatch.setattr(mt, "PROMPT_TEMPLATES_DIR", root)
    monkeypatch.setattr(mt, "ARCHIVE_DIR", root / "_archive")
    mt._PARTS_CACHE.clear()
    return root


# ------------------------------------------------------------------ switches ----

def test_switch_parsing(monkeypatch):
    assert mt.memory_tools_enabled({}) is True
    assert mt.memory_tools_enabled({"FACTORY_SDK_MEMORY_TOOLS": "off"}) is False
    # the bridge's view requires sdk mode too
    assert sdk_phase.memory_tools_enabled({"FACTORY_EXECUTOR_MODE": "cli"}) is False
    assert sdk_phase.memory_tools_enabled({"FACTORY_EXECUTOR_MODE": "sdk"}) is True
    assert sdk_phase.memory_tools_enabled({"FACTORY_EXECUTOR_MODE": "sdk", "FACTORY_SDK_MEMORY_TOOLS": "0"}) is False


# ------------------------------------------------------------------ guides ----

def test_rule_parts_exclude_core_and_include_archive(guides):
    parts = mt.load_rule_parts(include_core=False)
    headers = {(p.guide, p.header.split(":")[0], p.archived) for p in parts}
    assert ("g1", "# Part 2", False) in headers and ("g1", "# Part 3", False) in headers
    assert ("g1", "# Part 9", True) in headers                 # archive is searchable
    assert ("g2", "# Part 20", False) in headers
    assert not any("Part 0" in p.header or "Part 1:" in p.header for p in parts)   # core excluded on request
    # by default the core's sections are searchable too, flagged as such
    core = [p for p in mt.load_rule_parts() if p.is_core]
    assert core and all("[CORE]" in p.label for p in core)


def test_search_finds_the_part_by_symptom_words(guides):
    hits = mt.search_guides("today date shows yesterday toISOString slice")
    assert hits and "Part 2" in hits[0].header
    hits = mt.search_guides("scrypt salt Buffer")
    assert hits[0].archived and "Part 9" in hits[0].header
    assert mt.search_guides("flutter flavor", guide="g1") == [] or "flavor" not in mt.search_guides("flutter flavor", guide="g1")[0].header
    assert "Part 20" in mt.search_guides("flutter flavor", guide="g2")[0].header
    assert mt.search_guides("   ") == []
    assert len(mt.search_guides("rule", top_k=99)) <= mt.MAX_TOP_K


def test_cache_follows_file_mtime(guides):
    assert not any("Part 4" in p.header for p in mt.load_rule_parts("g1"))
    path = guides / "g1.md"
    path.write_text(GUIDE + "\n# Part 4: New rule about cookies (Ticket #9)\nsecure cookies\n", encoding="utf-8")
    import os
    os.utime(path, (path.stat().st_atime + 5, path.stat().st_mtime + 5))
    assert any("Part 4" in p.header for p in mt.load_rule_parts("g1"))


def test_index_section_lists_rule_headers_only():
    from app.services.guide_parts import split_guide_parts
    parts = split_guide_parts(GUIDE, core_part_max=1)
    section = mt.guide_index_section(parts)
    assert "search_guide" in section
    assert "Part 2" in section and "Part 3" in section
    assert "Part 0" not in section and "toISOString().slice" not in section   # headers, not bodies


# ------------------------------------------------------------------ SDK tools ----

def test_tools_are_named_and_answer(guides):
    tools = {t.name: t for t in mt.build_memory_tools()}
    assert set(tools) == {"search_guide", "similar_cases"}
    out = asyncio.run(tools["search_guide"].handler({"query": "toISOString slice today"}))
    assert out["is_error"] is False and "Part 2" in out["content"][0]["text"] and "local formatter" in out["content"][0]["text"]
    out = asyncio.run(tools["search_guide"].handler({"query": " "}))
    assert out["is_error"] is True
    out = asyncio.run(tools["search_guide"].handler({"query": "nothing-here-xyz"}))
    assert out["is_error"] is False and "No guide Part matched" in out["content"][0]["text"]


def test_executor_exposes_extra_tools_next_to_the_sandbox_five(tmp_path):
    from sdk_executor.executor import build_options
    from sdk_executor.tools import build_sandbox_tools, tool_names
    from tests.test_sdk_executor import FakeContainer

    fake = FakeContainer(str(tmp_path))
    opts = build_options(fake, workspace=str(tmp_path), extra_tools=mt.build_memory_tools(),
                         extra_system_prompt=mt.MEMORY_TOOLS_PROMPT)
    assert opts.tools == []                                                # still no built-ins
    assert {"mcp__sandbox__search_guide", "mcp__sandbox__similar_cases"} <= set(opts.allowed_tools)
    assert set(tool_names(build_sandbox_tools(fake))) <= set(opts.allowed_tools)
    assert "search_guide" in opts.system_prompt


def test_bridge_passes_tools_and_prompt_only_when_enabled(tmp_path, monkeypatch):
    from app.services import claude_pty_runtime
    monkeypatch.setattr(claude_pty_runtime, "SESSION_LOG_DIR", tmp_path / "logs")
    from types import SimpleNamespace
    seen = {}

    async def fake_run_task(prompt, workspace, **kw):
        seen.update(kw)
        return SimpleNamespace(success=True, summary="ok", subtype="success", num_turns=1, total_cost_usd=0.0,
                               duration_ms=1, session_id="s", stop_reason="end_turn", tool_calls=[], errors=[],
                               stderr_tail=[], container_name="c")

    monkeypatch.setenv("FACTORY_EXECUTOR_MODE", "sdk")
    monkeypatch.delenv("FACTORY_SDK_MEMORY_TOOLS", raising=False)
    asyncio.run(sdk_phase.run_sdk_execute_phase(phase_name="execute_ticket", prompt="p", model=None, cwd=str(tmp_path),
                                                ticket_id=1, timeout_seconds=10, run_task=fake_run_task))
    assert [t.name for t in seen["extra_tools"]] == ["search_guide", "similar_cases"]
    assert "search_guide" in seen["extra_system_prompt"]

    monkeypatch.setenv("FACTORY_SDK_MEMORY_TOOLS", "off")
    seen.clear()
    asyncio.run(sdk_phase.run_sdk_execute_phase(phase_name="execute_ticket", prompt="p", model=None, cwd=str(tmp_path),
                                                ticket_id=1, timeout_seconds=10, run_task=fake_run_task))
    assert seen["extra_tools"] == [] and seen["extra_system_prompt"] == ""


# ------------------------------------------------------------------ prompt side ----

def test_rule_parts_become_an_index_and_no_haiku_call(monkeypatch):
    from app.services.claude_service import ClaudeService

    monkeypatch.setenv("FACTORY_EXECUTOR_MODE", "sdk")
    monkeypatch.delenv("FACTORY_SDK_MEMORY_TOOLS", raising=False)
    svc = ClaudeService()
    monkeypatch.setattr(svc, "_load_guide_config", lambda: {"guides": {"g1": {"part_selectable": True, "core_part_max": 1}}})

    async def _never(**kw):
        raise AssertionError("haiku selection ran although the model can pull rules itself")

    monkeypatch.setattr(svc, "_run_text_phase_via_pty", _never)
    slice_text, sig = asyncio.run(svc._maybe_select_parts(GUIDE, "g1.md", "오늘 날짜가 어제로 나옴", "자정 무렵", ""))
    assert sig and sig.startswith("memtools:")
    assert "# Part 0: Core rule about logging" in slice_text and "# Part 1: Core rule about DB pool" in slice_text  # core titles
    assert "always log" not in slice_text and "use getPool" not in slice_text   # core bodies pulled on demand
    assert "가이드 규칙 목차" in slice_text and "Part 2" in slice_text            # index of rules
    assert "local formatter" not in slice_text                                # rule bodies not pushed


def test_push_behaviour_is_unchanged_in_cli_mode(monkeypatch):
    from app.services.claude_service import ClaudeService

    # CLI mode said explicitly: "no env" used to mean cli, but the default is sdk now.
    monkeypatch.setenv("FACTORY_EXECUTOR_MODE", "cli")
    svc = ClaudeService()
    monkeypatch.setattr(svc, "_load_guide_config", lambda: {"guides": {"g1": {"part_selectable": True, "core_part_max": 1}}})
    slice_text, sig = asyncio.run(svc._maybe_select_parts(GUIDE, "g1.md", "toISOString today date", "slice(0, 10)", ""))
    assert sig and not sig.startswith("memtools:")
    assert "local formatter" in slice_text                                    # the matching rule is pushed


def test_similar_cases_injection_is_skipped_in_memory_mode():
    src = (Path(__file__).resolve().parent.parent / "app" / "services" / "claude_service.py").read_text(encoding="utf-8")
    i = src.index("=== 8.7 과거 유사 사례 주입")
    block = src[i:i + 1200]
    assert "sdk_phase.memory_tools_enabled()" in block and 'ticket_knowledge_section = ""' in block
