"""End-to-end (no real model): part-selection bounds the real (large) web guide."""
import asyncio
import os

from app.services.claude_service import (
    ClaudeService,
    GUIDE_RULE_BUDGET,
    PART_SELECTION_THRESHOLD,
)
from app.services.guide_parts import split_guide_parts

GUIDE = os.path.join(
    os.path.dirname(os.path.dirname(__file__)),
    "app", "prompt_templates", "web_dev_guide.md",
)


def _run(coro):
    return asyncio.run(coro)


def _with_rule_parts(core_text, n=30, chars=2_500):
    """Real core + synthetic rule Parts.

    The live guide currently carries ZERO rule Parts (rotation had archived them
    all), and the on-disk file is not this test's subject anyway — the contract is.
    Synthesising the rule Parts lets us assert against a REAL 448K core, which is
    the only reason the old whole-slice budget was dangerous, without waiting for a
    nightly cron run to put parts back.
    """
    blocks = [core_text]
    for i in range(11, 11 + n):
        blocks.append(
            f"\n# Part {i}: Synthetic learning {i} (MANDATORY — Ticket #{9000 + i})\n"
            + ("auth callback oauth redirect login session cookie. " * (chars // 52))
            + "\n"
        )
    return "".join(blocks)


def test_part_selection_bounds_real_guide(monkeypatch):
    if not os.path.exists(GUIDE):
        return
    core_text = open(GUIDE, encoding="utf-8").read()
    # Large enough that part-selection must engage (avoid hardcoding the exact
    # size, which grows/shrinks as the guide is edited).
    assert len(core_text) > PART_SELECTION_THRESHOLD
    content = _with_rule_parts(core_text)

    svc = ClaudeService()

    # Stub the haiku phase so the test never calls a real model.
    class _PR:
        status = "success"

    async def fake_pty(**kw):
        return "[]", _PR()  # haiku picks nothing extra; BM25 result stands

    monkeypatch.setattr(svc, "_run_text_phase_via_pty", fake_pty)

    sliced, sig = _run(svc._maybe_select_parts(
        content,
        "web_dev_guide.md",
        "Fix Google social login redirect loop on the auth callback page",
        "OAuth callback handler returns to wrong page after login",
        "src/app/api/auth/callback/route.ts",
    ))

    # selection happened and shrank the guide
    assert sig is not None
    assert len(sliced) < len(content)

    # ⚠️ The budget bounds the RULE Parts — NOT the whole slice. Asserting
    # `len(sliced) <= budget` was self-contradictory with the core assertions
    # below once core outgrew the number (448K core vs a 300K whole-slice
    # budget), and the way to satisfy it was to drop core Parts silently.
    sliced_parts = split_guide_parts(sliced, core_part_max=10)
    rule_chars = sum(p.char_len for p in sliced_parts if not p.is_core)
    assert rule_chars <= GUIDE_RULE_BUDGET
    assert rule_chars > 0, "selection kept no rule parts at all"

    # EVERY core Part survives, whatever the budget is. This is the invariant the
    # old code broke: at a 300K whole-slice budget the real guide lost Part 6/7/8/9
    # (148,389 chars, Security and Accessibility among them) with nothing logged.
    for part in split_guide_parts(core_text, core_part_max=10):
        if part.is_core and part.header:
            assert part.header in sliced, f"core part dropped: {part.header}"
    assert "# Web Development Guide" in sliced
    assert "# Part 0: Database Configuration" in sliced
    assert "# Part 7: Security Best Practices" in sliced  # core always kept


def test_small_guide_is_untouched():
    svc = ClaudeService()
    small = "# Part 0: tiny\njust a little guide\n"
    sliced, sig = _run(svc._maybe_select_parts(
        small, "social_login_guide.md", "anything", "desc", ""))
    assert sig is None          # below threshold + not flagged -> unchanged
    assert sliced == small
