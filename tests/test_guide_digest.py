"""The guide core as a titles digest + searchable sections (app/services/guide_digest.py)."""
import asyncio

import pytest

from app.services import guide_digest
from app.services.guide_parts import split_guide_parts

GUIDE = """# Web Guide

## ⚠️ MANDATORY - Required Items
1. ✅ **Responsive Design**: width 100%.
2. ✅ **Error Handling**: try-catch everywhere.

# Part 0: Database Configuration

## MySQL Usage
Use mysql2/promise.

### Password Hash — Salt Encoding MUST Match (MANDATORY)
> 🔴 **Ticket #1848:** hex string salt passed to scrypt.
Pass a Buffer to crypto.scrypt on both sides.
```typescript
// ## not a heading
const salt = crypto.randomBytes(16);
```

## Environment Separation
Read DB_NAME from process.env only.

# Part 1: UI Testability
## data-testid everywhere
Every interactive element gets a data-testid.

# Part 12: Learned rule about cookies (Ticket #9)
secure cookies always.
"""


@pytest.fixture
def parts():
    return split_guide_parts(GUIDE, core_part_max=10)


def test_digest_is_intro_plus_heading_tree_without_bodies(parts):
    d = guide_digest.core_digest(parts, "web")
    assert "1. ✅ **Responsive Design**" in d                    # intro verbatim
    assert "# Part 0: Database Configuration" in d and "## MySQL Usage" in d
    assert "### Password Hash — Salt Encoding MUST Match (MANDATORY)" in d
    assert "## Environment Separation" in d and "## data-testid everywhere" in d
    assert "Use mysql2/promise." not in d and "Pass a Buffer" not in d   # no bodies
    assert "// ## not a heading" not in d                                 # fences ignored
    assert "Part 12" not in d and "secure cookies" not in d              # rules are not core
    assert "search_guide" in d                                            # the note
    assert len(d) < len(GUIDE)


def test_sections_cut_core_at_h2_h3_and_keep_rules_whole(parts):
    secs = guide_digest.split_sections(parts, "web")
    labels = [s.label for s in secs]
    core = [s for s in secs if s.is_core]
    rules = [s for s in secs if not s.is_core]
    assert any("[CORE] Part 0: Database Configuration › MySQL Usage" in l for l in labels)
    pw = next(s for s in core if "Password Hash" in s.heading)
    assert "Pass a Buffer" in pw.body and "randomBytes" in pw.body       # body kept, incl. its fence
    assert "Read DB_NAME" not in pw.body                                  # cut at the next heading
    assert len(rules) == 1 and "Part 12" in rules[0].heading and "secure cookies" in rules[0].body
    assert all(s.body.strip() for s in secs)


def test_headings_inside_fences_do_not_split(parts):
    secs = guide_digest.split_sections(parts, "web")
    assert not any("not a heading" in s.heading for s in secs)


def test_search_reaches_core_sections_and_rules(tmp_path, monkeypatch):
    import json
    from app.services import sdk_memory_tools as mt

    root = tmp_path / "pt"
    (root / "_archive").mkdir(parents=True)
    (root / "guide_config.json").write_text(json.dumps({"guides": {"web": {"core_part_max": 10}}}))
    (root / "web.md").write_text(GUIDE, encoding="utf-8")
    monkeypatch.setattr(mt, "PROMPT_TEMPLATES_DIR", root)
    monkeypatch.setattr(mt, "ARCHIVE_DIR", root / "_archive")
    mt._PARTS_CACHE.clear()

    hits = mt.search_guides("scrypt salt hex string Buffer")
    assert hits and hits[0].is_core and "Password Hash" in hits[0].header and "[CORE]" in hits[0].label
    hits = mt.search_guides("secure cookies")
    assert hits and not hits[0].is_core and "Part 12" in hits[0].header
    assert all(not h.is_core for h in mt.load_rule_parts(include_core=False))
    # the prompt index still lists rule Parts only — core is covered by the digest
    idx = mt.guide_index_section(split_guide_parts(GUIDE, core_part_max=10))
    assert "Part 12" in idx and "MySQL Usage" not in idx


def test_prompt_side_uses_the_digest_and_skips_the_summarizer(monkeypatch):
    from app.services import claude_service as cs_mod
    from app.services.claude_service import ClaudeService

    monkeypatch.setenv("FACTORY_EXECUTOR_MODE", "sdk")
    monkeypatch.delenv("FACTORY_SDK_MEMORY_TOOLS", raising=False)
    svc = ClaudeService()
    monkeypatch.setattr(svc, "_load_guide_config", lambda: {"guides": {"web": {"part_selectable": True, "core_part_max": 10}}})
    monkeypatch.setattr(svc, "_load_template", lambda name: GUIDE if name == "web" else "")

    async def _no_summarizer(*a, **kw):
        raise AssertionError("summarizer ran for a digest slice")

    async def _no_haiku(**kw):
        raise AssertionError("haiku ran")

    monkeypatch.setattr(svc, "_summarize_one_guide", _no_summarizer)
    monkeypatch.setattr(svc, "_run_text_phase_via_pty", _no_haiku)
    monkeypatch.setattr(cs_mod, "_load_json_cache", lambda p: {})
    monkeypatch.setattr(cs_mod, "_save_json_cache", lambda p, c: None)

    out = asyncio.run(svc.analyze_and_summarize_guides(
        full_guides="x", guide_names=["web.md"], ticket_title="로그인 실패", ticket_description="시드 계정",
        ticket_type="fe", ticket_category="bug",
    ))
    assert "# Guide: web.md" in out
    assert "### Password Hash — Salt Encoding MUST Match (MANDATORY)" in out     # digest titles
    assert "Pass a Buffer" not in out                                             # no core body
    assert "Part 12" in out and "secure cookies" not in out                       # rule index only


def test_cli_mode_still_summarizes(monkeypatch):
    from app.services import claude_service as cs_mod
    from app.services.claude_service import ClaudeService

    # CLI mode said explicitly: "no env" used to mean cli, but the default is sdk now.
    monkeypatch.setenv("FACTORY_EXECUTOR_MODE", "cli")
    svc = ClaudeService()
    monkeypatch.setattr(svc, "_load_guide_config", lambda: {"guides": {"web": {"part_selectable": True, "core_part_max": 10}}})
    monkeypatch.setattr(svc, "_load_template", lambda name: GUIDE * 40 if name == "web" else "")   # > raw-inject max
    called = {}

    async def _summarizer(*a, **kw):
        called["content"] = kw.get("guide_content") or (a[1] if len(a) > 1 else "")
        return "SUMMARY", True

    monkeypatch.setattr(svc, "_summarize_one_guide", _summarizer)
    monkeypatch.setattr(cs_mod, "_load_json_cache", lambda p: {})
    monkeypatch.setattr(cs_mod, "_save_json_cache", lambda p, c: None)
    out = asyncio.run(svc.analyze_and_summarize_guides(
        full_guides="x", guide_names=["web.md"], ticket_title="scrypt salt", ticket_description="hex",
        ticket_type="fe", ticket_category="bug",
    ))
    assert "SUMMARY" in out and "Pass a Buffer" in called["content"]           # core bodies still pushed to the summarizer
