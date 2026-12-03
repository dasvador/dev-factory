"""Bounded summarization fallback never returns full oversized guide content."""
from app.services.claude_service import _truncate_guide_fallback, GUIDE_FALLBACK_CAP
from app.services import guide_parts


def test_small_content_unchanged():
    txt = "# Part 0\nshort guide\n"
    assert _truncate_guide_fallback(txt) == txt


def test_oversized_prefers_core_and_is_bounded():
    # core (Part 0) small, plus a huge non-core Part -> fallback returns <= cap
    big = "# Web Development Guide\nintro\n\n# Part 0: Core\nfoundational\n\n"
    big += "# Part 50: Huge (MANDATORY — Ticket #999)\n" + ("x" * 500_000) + "\n"
    out = _truncate_guide_fallback(big, cap=50_000)
    assert len(out) <= 50_000 + 80  # cap + short marker
    assert "# Part 0: Core" in out          # core kept
    assert "x" * 1000 not in out            # huge non-core dropped


def test_hard_slice_when_core_alone_exceeds_cap():
    huge_core = "# Part 0: Core\n" + ("y" * 300_000)
    out = _truncate_guide_fallback(huge_core, cap=10_000)
    assert len(out) <= 10_000 + 80
    assert out.startswith("# Part 0")


def test_real_guide_never_returns_full():
    import os
    g = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                     "app", "prompt_templates", "web_dev_guide.md")
    if not os.path.exists(g):
        return
    full = open(g, encoding="utf-8").read()
    out = _truncate_guide_fallback(full)
    assert len(out) < len(full)
    assert len(out) <= GUIDE_FALLBACK_CAP + 80
