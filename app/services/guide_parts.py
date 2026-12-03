"""Fence-aware splitting of large structured guides into ``# Part`` sections.

Shared by the runtime guide selector (``claude_service``), the SDK memory tools and
the rule review so they all agree on exactly where Part boundaries are. (The
guide-update cron that used to rotate Parts was retired — new learning goes to the
lessons store, docs/architecture/lessons.md.)

Why a dedicated splitter: a naive ``line.startswith("# ")`` split is WRONG for
these guides because they embed ``#`` comment lines inside ``` fenced code
blocks (bash / python examples). On ``web_dev_guide.md`` a naive split finds
~194 "sections" when there are really 91 (1 title block + 90 ``# Part``). Treating
an in-code ``#`` line as a heading would cut a code fragment off as if it were a
Part — corrupting the surrounding Part. This module is fence-aware so every caller
is immune to that.

Pure / dependency-free so it is trivially unit-testable.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional

# Opening/closing code fence: 3+ backticks or 3+ tildes, optionally indented,
# optionally followed by an info string. We track the marker char so a ``` line
# never closes a ~~~ fence (and vice versa).
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_TICKET_TAG_RE = re.compile(r"Ticket\s*#(\d+)", re.IGNORECASE)
_PART_NUM_RE = re.compile(r"^#\s+Part\s+(\d+(?:\.\d+)?)\b", re.IGNORECASE)

DEFAULT_CORE_PART_MAX = 10


@dataclass
class Part:
    """One top-level (``# ``) section of a guide.

    ``header`` is ``None`` for the leading title/preamble block that precedes the
    first ``# Part``. ``body`` includes the heading line and trailing newlines so
    that ``"".join(p.body for p in parts) == original_text`` round-trips exactly.
    """

    index: int
    header: Optional[str]
    body: str
    is_core: bool
    ticket_ids: List[int] = field(default_factory=list)

    @property
    def char_len(self) -> int:
        return len(self.body)


def _h1_line_indices(lines: List[str]) -> List[int]:
    """Indices of fence-aware top-level (``# ``) heading lines."""
    out: List[int] = []
    in_fence = False
    fence_char = ""
    for i, line in enumerate(lines):
        m = _FENCE_RE.match(line)
        if m:
            ch = m.group(1)[0]
            if not in_fence:
                in_fence, fence_char = True, ch
            elif ch == fence_char:
                in_fence, fence_char = False, ""
            continue
        if not in_fence and line.startswith("# "):
            out.append(i)
    return out


def parse_part_number(header: Optional[str]) -> Optional[float]:
    """Return the numeric Part id (e.g. 49.5) from a ``# Part N:`` header."""
    if not header:
        return None
    m = _PART_NUM_RE.match(header)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def split_guide_parts(text: str, core_part_max: int = DEFAULT_CORE_PART_MAX) -> List[Part]:
    """Split a guide into fence-aware ``# `` sections.

    ``is_core`` (always kept in prompts / was never rotated by the retired cron) is true for:
    the leading title block, any untagged Part, or any ``# Part N`` with
    ``N <= core_part_max``. Tagged higher-numbered Parts are bug-learnings and are
    the rotatable / selectable set.
    """
    lines = text.splitlines(keepends=True)
    starts = _h1_line_indices(lines)

    # (start_line, header) segments, including a leading headerless block.
    segs: List[tuple] = []
    if not starts:
        segs.append((0, None))
    else:
        if starts[0] > 0:
            segs.append((0, None))
        for s in starts:
            segs.append((s, lines[s].rstrip("\n")))

    parts: List[Part] = []
    for i, (s, header) in enumerate(segs):
        e = segs[i + 1][0] if i + 1 < len(segs) else len(lines)
        body = "".join(lines[s:e])
        ticket_ids = [int(x) for x in _TICKET_TAG_RE.findall(header or "")]
        pn = parse_part_number(header)
        # Core = always kept in prompts (the retired cron never rotated it either):
        #   - the leading title/preamble block (header is None),
        #   - a non-Part H1 like the document title (pn is None),
        #   - foundational Parts numbered <= core_part_max.
        # Untagged-but-high-numbered Parts (e.g. old learnings without a Ticket
        # tag) are NOT core — they are selectable/rotatable. (Classifying every
        # untagged Part as core made "core" 459K, defeating the budget.)
        if header is None or pn is None:
            is_core = True
        else:
            is_core = pn <= core_part_max
        parts.append(
            Part(index=i, header=header, body=body, is_core=is_core, ticket_ids=ticket_ids)
        )
    return parts


def extract_headings(parts: List[Part]) -> str:
    """Compact one-line-per-Part list for a cheap relevance pass (haiku).

    Format: ``<index>\t[CORE] <header>``. The title block is shown as
    ``<index>\t[CORE] (intro)``. Small (~6K chars for 90 parts).
    """
    out = []
    for p in parts:
        tag = "[CORE] " if p.is_core else ""
        head = p.header if p.header is not None else "(intro)"
        out.append(f"{p.index}\t{tag}{head}")
    return "\n".join(out)


def core_chars(parts: List[Part]) -> int:
    """Total size of the foundational core. Callers use this to decide whether
    the core alone has outgrown its ceiling (see ``assemble_selected``)."""
    return sum(p.char_len for p in parts if p.is_core)


def assemble_selected(
    parts: List[Part], selected_ids, budget_chars: int
) -> str:
    """Concatenate the FULL core + as many selected rule Parts as ``budget_chars``
    allows. Emitted in DOCUMENT order so the guide still reads coherently.

    ⚠️ **The budget bounds the rule Parts only — core is never dropped.**

    It used to bound the whole slice, fitting core Parts one by one until the
    budget ran out. That silently deleted foundational guidance the moment core
    outgrew the budget, and core HAD outgrown it: the constant was sized when
    core was ~219K (``claude_service`` comment) and core is now 448K. Simulated
    on the live 2026-08-06 guide at the old 300K budget, the slice would have
    dropped **Part 6 (API Route) · Part 7 (Security Best Practices) · Part 8
    (Accessibility, MANDATORY) · Part 9 — 148,389 chars** and left **351 chars**
    for the rule Parts it exists to select. Nothing logged it.

    That never fired only because ``_maybe_select_parts`` short-circuits when a
    guide has zero rule Parts, which is exactly the state the rotation cap had
    forced web_dev_guide.md into. Restoring rule Parts would have armed it.

    Silently shipping a guide minus its security section is worse than shipping
    a long one — the model reads what it is given as the whole rule set. So core
    is unconditional here, and the caller is responsible for shouting when core
    alone gets too big (``core_chars`` + the CORE_CEILING warning in
    ``claude_service``); a bound nobody can see is the failure this codebase
    keeps re-learning.
    """
    by_index = {p.index: p for p in parts}
    keep: set = {p.index for p in parts if p.is_core}   # core: unconditional
    used = 0
    for idx in selected_ids:              # rule parts, ranked, under budget
        p = by_index.get(idx)
        if p is None or p.is_core or p.index in keep:
            continue
        if used + p.char_len <= budget_chars:
            keep.add(p.index)
            used += p.char_len
    return "".join(p.body for p in parts if p.index in keep)
