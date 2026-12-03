"""The MANDATORY checklist of the real `web_dev_guide.md` — the one block that is
injected **verbatim** in memory-tools mode (`guide_digest.core_digest` keeps the
title block whole and reduces every Part to its headings).

Why this file exists (2026-09-25 measurement, `scripts/sdk_ticket_review.py` over 7
real tickets): every rule below was already in the guide *and* visible in the digest
as a `###` title, yet the executor broke it — because it never called `search_guide`
for a rule it did not suspect existed (3/3 tickets that skipped the search broke a
rule). Rules that routine CSS/markup work trips over must therefore be readable
**in the checklist itself**, not one search away. These assertions keep the four
promoted one-liners from being edited away by a later guide rewrite; the full rule
bodies stay in Part 2 / Part 8 and are asserted to still be there.
"""
import re
from pathlib import Path

import pytest

from app.services.guide_digest import core_digest
from app.services.guide_parts import parse_part_number, split_guide_parts

GUIDE_PATH = Path(__file__).resolve().parent.parent / "app" / "prompt_templates" / "web_dev_guide.md"

# (label, a fragment that must survive in the checklist line)
PROMOTED = [
    ("media queries", "`@media` 가 하나뿐인 새 파일은 이 항목 위반"),
    ("visible label", "`htmlFor`/`id` 로 묶인 _보이는_ `<label>`"),
    ("font-size token", "`*.module.css` 안에 `font-size` 리터럴"),
    ("button align-self", "`align-self: flex-start` 를 명시해야 한다"),
]


@pytest.fixture(scope="module")
def guide_text():
    return GUIDE_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def title_block(guide_text):
    parts = split_guide_parts(guide_text, core_part_max=10)
    # same rule core_digest uses: the leading block is the one whose `# ` heading is not a Part
    intro = [p for p in parts if p.header is None or parse_part_number(p.header) is None]
    assert len(intro) == 1, "the guide must start with exactly one title/preamble block"
    return intro[0].body


@pytest.mark.parametrize("label,fragment", PROMOTED, ids=[p[0] for p in PROMOTED])
def test_promoted_rule_is_in_the_mandatory_checklist(title_block, label, fragment):
    assert fragment in title_block, f"{label}: promoted one-liner missing from the MANDATORY checklist"


def test_checklist_is_a_gapless_numbered_list(title_block):
    numbers = [int(m) for m in re.findall(r"^(\d+)\. ✅ ", title_block, re.MULTILINE)]
    assert numbers == list(range(1, len(numbers) + 1)), f"checklist numbering has a gap or a repeat: {numbers}"
    assert len(numbers) >= 19


@pytest.mark.parametrize("label,fragment", PROMOTED, ids=[p[0] for p in PROMOTED])
def test_promoted_rule_reaches_the_injected_digest(guide_text, label, fragment):
    """The checklist is injected verbatim, so the promotion must show up in core_digest."""
    parts = split_guide_parts(guide_text, core_part_max=10)
    assert fragment in core_digest(parts, "web_dev_guide")


def test_promotion_did_not_delete_the_rule_bodies(guide_text):
    """A promotion is an added line, never a replacement — the bodies stay searchable."""
    for body_marker in (
        "### Font Sizes in Module CSS MUST Use Design Tokens",   # Part 2
        "align-self: flex-start",                                # Part 2 Key Rules
        "Every `<input>` MUST have an associated `<label>` with `htmlFor`/`id` pairing",  # Part 8
    ):
        assert body_marker in guide_text, f"rule body disappeared: {body_marker}"


def test_checklist_stays_cheap(title_block):
    """The whole point is that this block is small enough to inject on every ticket."""
    assert len(title_block) < 12_000, f"title block grew to {len(title_block)} chars — move detail into a Part"
