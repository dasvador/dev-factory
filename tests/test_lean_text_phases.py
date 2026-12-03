"""Helper phases run lean, and the workspace root warns when it would pay the ancestor tax.

Measured 2026-10-03 (claude_service.TEXT_ONLY_PHASES comment): a one-line prompt costs
$0.049 with Claude Code's default tools / MCP / dynamic system prompt and $0.0076 without;
through the factory's own code path the recent-tickets summary went $0.085 → $0.063 and a
guide summary $0.126 → $0.100 with the same output. Separately, a workspace root nested
under another repo's CLAUDE.md cost every CLI phase ~27K extra tokens ($0.156 vs $0.049).
"""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import workspace_paths
from app.services import claude_service as cs

ROOT = Path(__file__).resolve().parents[1]


def test_text_phases_get_the_lean_args():
    for phase in cs.TEXT_ONLY_PHASES:
        assert cs.text_phase_cli_args(phase) == ["--tools", "", "--strict-mcp-config",
                                                  "--exclude-dynamic-system-prompt-sections"]


@pytest.mark.parametrize("phase", ["execute_ticket", "execute_ticket_with_constraints", "analyze_logs_for_issues",
                                   "answer_project_question", "claude_health_ping"])
def test_tool_using_and_probe_phases_are_left_alone(phase):
    """Log analysis Reads a file, question answering Reads images, the health ping must test
    the CLI as configured — none of them may lose their tools."""
    assert cs.text_phase_cli_args(phase) == []


def test_the_switch_turns_it_off():
    assert cs.text_phase_cli_args("summarize_recent_tickets_context", {"FACTORY_LEAN_TEXT_PHASES": "off"}) == []


def test_settings_are_not_skipped_by_default():
    """`--setting-sources ""` would drop user env / hooks we cannot inspect on a server."""
    assert "--setting-sources" not in cs.TEXT_ONLY_CLI_ARGS


def test_every_listed_phase_exists_and_runs_at_the_prompt_only_cwd():
    """A renamed phase would silently fall out of the list; a phase moved to a real
    workspace would start needing tools."""
    src = (ROOT / "app" / "services" / "claude_service.py").read_text(encoding="utf-8")
    for phase in cs.TEXT_ONLY_PHASES:
        i = src.find(f'phase_name="{phase}"')
        assert i != -1, phase
        assert "_prompt_only_cwd()" in src[i:i + 400], phase


def test_the_command_carries_the_lean_args_only_for_text_phases(monkeypatch):
    seen = {}

    class _Session:
        def __init__(self, request):
            seen[request.phase_name] = request.command

        async def run(self):
            return MagicMock(status="success", output_text="ok", failure_reason=None)

    monkeypatch.setattr(cs, "PTYPhaseSession", _Session)
    svc = cs.ClaudeService()

    async def go():
        for phase in ("summarize_recent_tickets_context", "analyze_logs_for_issues"):
            await svc._run_phase_via_pty(phase_name=phase, prompt="p", model="sonnet", cwd="/tmp",
                                         session_key=phase)

    asyncio.run(go())
    lean = seen["summarize_recent_tickets_context"]
    assert lean[lean.index("--tools") + 1] == "" and "--strict-mcp-config" in lean
    assert "--tools" not in seen["analyze_logs_for_issues"]


def test_ancestor_memory_is_found(tmp_path):
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "CLAUDE.md").write_text("# big memory")
    nested = tmp_path / "repo" / ".claude" / "worktrees" / "factory-workspaces"
    nested.mkdir(parents=True)
    assert workspace_paths.ancestor_memory_files(nested) == [(tmp_path / "repo" / "CLAUDE.md").resolve()]


def test_a_clean_root_has_no_ancestor_memory(tmp_path):
    clean = tmp_path / "factory-workspaces"
    clean.mkdir()
    assert workspace_paths.ancestor_memory_files(clean) == []


def test_startup_warns_about_ancestor_memory():
    import inspect

    from app import main as app_main

    src = inspect.getsource(app_main.lifespan)
    assert "ancestor_memory_files()" in src
    assert src.index("ancestor_memory_files()") < src.index("await init_db()")


# ------------------------------------------------------------------ review follow-ups ----

def test_an_older_cli_without_the_flags_gets_none_of_them(monkeypatch):
    """Unknown options would make the summarizers return nothing, silently, on every ticket."""
    monkeypatch.setattr(cs, "_LEAN_FLAGS_SUPPORTED", False)
    assert cs.text_phase_cli_args("summarize_recent_tickets_context") == []


def test_flag_support_is_read_from_the_cli_help_once(monkeypatch):
    import subprocess

    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return MagicMock(stdout="  --tools <tools...>\n  --strict-mcp-config\n", stderr="")

    monkeypatch.setattr(cs, "_LEAN_FLAGS_SUPPORTED", None)
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert cs._cli_supports_lean_flags("/x/claude") is False          # one flag missing
    assert cs._cli_supports_lean_flags("/x/claude") is False
    assert len(calls) == 1 and calls[0] == ["/x/claude", "--help"]


def test_a_cli_that_cannot_be_run_means_no_flags(monkeypatch):
    import subprocess

    monkeypatch.setattr(cs, "_LEAN_FLAGS_SUPPORTED", None)
    monkeypatch.setattr(subprocess, "run", MagicMock(side_effect=FileNotFoundError("claude")))
    assert cs._cli_supports_lean_flags() is False


def test_every_call_site_of_a_listed_phase_runs_prompt_only():
    src = (ROOT / "app" / "services" / "claude_service.py").read_text(encoding="utf-8")
    for phase in cs.TEXT_ONLY_PHASES:
        starts = [i for i in range(len(src)) if src.startswith(f'phase_name="{phase}"', i)]
        assert starts, phase
        for i in starts:
            assert "_prompt_only_cwd()" in src[i:i + 400], (phase, src[i:i + 120])


def test_the_users_own_memory_is_not_reported(tmp_path, monkeypatch):
    """~/.claude/CLAUDE.md loads whatever the cwd — moving the root cannot fix it, so it is
    not an actionable warning (the alpha layout /home/ec2-user/factory-workspaces is under it)."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "CLAUDE.md").write_text("user memory")
    root = home / "factory-workspaces"
    root.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert workspace_paths.ancestor_memory_files(root) == []


def test_the_roots_own_and_local_memory_files_are_reported(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "CLAUDE.md").write_text("x")
    (tmp_path / "CLAUDE.local.md").write_text("y")
    found = {p.name for p in workspace_paths.ancestor_memory_files(root)}
    assert found == {"CLAUDE.md", "CLAUDE.local.md"}


def test_the_startup_warning_names_the_files(monkeypatch, tmp_path, caplog):
    """Behaviour, not source text: run the exact block lifespan runs."""
    import logging

    from app import main as app_main

    monkeypatch.setattr(workspace_paths, "ancestor_memory_files", lambda: [tmp_path / "CLAUDE.md"])
    src = inspect_lifespan_block(app_main)
    with caplog.at_level(logging.WARNING):
        exec(src, {"workspace_paths": workspace_paths, "logger": logging.getLogger("t")})
    assert any("CLAUDE.md" in r.getMessage() and "FACTORY_WORKSPACES_ROOT" in r.getMessage() for r in caplog.records)


def inspect_lifespan_block(app_main) -> str:
    import inspect
    import textwrap

    src = inspect.getsource(app_main.lifespan)
    start = src.index("    _ancestor_memory = workspace_paths.ancestor_memory_files()")
    end = src.index("\n    # ", start)
    return textwrap.dedent(src[start:end])
