"""BM25 + haiku Part relevance selection."""
import asyncio

from app.services.guide_parts import split_guide_parts, assemble_selected
from app.services.guide_relevance import select_relevant_parts

GUIDE = """# Web Development Guide
intro

# Part 0: Core DB
foundational db rules

# Part 11: Stripe Payment Webhook Retry (MANDATORY — Ticket #111)
Handle stripe webhook idempotency and payment retry logic carefully.

# Part 12: Calendar Date Formatting (MANDATORY — Ticket #112)
Never render raw ISO date strings; format calendar dates before display.

# Part 13: Dropdown Duplicate Labels (MANDATORY — Ticket #113)
Disambiguate dropdown option labels when records share a name.
"""


def _run(coro):
    return asyncio.run(coro)


def test_bm25_ranks_distinctive_part_first():
    parts = split_guide_parts(GUIDE)
    res = _run(select_relevant_parts(
        parts, "Fix stripe payment webhook idempotency", "payment retry bug",
        mode="bm25"))
    assert res.method == "bm25"
    # the stripe/payment part must rank first
    top_header = {p.index: p.header for p in parts}[res.selected_ids[0]]
    assert "Stripe Payment" in top_header
    # core is never returned here (handled by assemble)
    core_ids = {p.index for p in parts if p.is_core}
    assert not (set(res.selected_ids) & core_ids)


def test_assemble_core_always_plus_selected_within_budget():
    parts = split_guide_parts(GUIDE)
    res = _run(select_relevant_parts(parts, "calendar date format", "iso", mode="bm25"))
    out = assemble_selected(parts, res.selected_ids, budget_chars=100_000)
    assert "# Part 0: Core DB" in out                  # core always
    assert "# Part 12: Calendar Date Formatting" in out  # selected
    # tiny budget => rule parts drop out, core still ships WHOLE (the budget was
    # never meant to shrink the foundation; doing so cost the real guide its
    # Security/Accessibility Parts silently — see assemble_selected)
    only_core = assemble_selected(parts, res.selected_ids, budget_chars=60)
    assert only_core == "".join(p.body for p in parts if p.is_core)
    assert "# Part 12: Calendar Date Formatting" not in only_core


def test_haiku_refinement_used_when_ambiguous():
    parts = split_guide_parts(GUIDE)
    picked = []

    # ids are list-indices (as shown by extract_headings), not Part numbers
    part13_idx = next(p.index for p in parts if p.header and "Part 13" in p.header)

    async def fake_runner(prompt):
        picked.append(prompt)
        return f"Relevant parts: [{part13_idx}]"

    # a query that BM25 can't match (no shared tokens) -> ambiguous -> haiku
    res = _run(select_relevant_parts(
        parts, "사용자 목록 화면", "라벨 모호성", mode="auto", runner=fake_runner))
    assert picked, "runner should have been called on ambiguous BM25"
    assert part13_idx in res.selected_ids
    assert res.method in ("bm25+haiku", "bm25_fallback")


def test_haiku_failure_falls_back_to_bm25():
    parts = split_guide_parts(GUIDE)

    async def broken_runner(prompt):
        raise RuntimeError("rate limited")

    res = _run(select_relevant_parts(
        parts, "unrelated xyzzy", "qux", mode="auto", runner=broken_runner))
    assert res.method == "bm25_fallback"


def test_bm25_mode_ignores_runner():
    parts = split_guide_parts(GUIDE)
    called = []

    async def runner(prompt):
        called.append(1)
        return "[11]"

    _run(select_relevant_parts(parts, "anything", "", mode="bm25", runner=runner))
    assert not called
