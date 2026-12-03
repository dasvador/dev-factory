"""The guide core as a *digest* (verbatim, small) plus *sections* (searchable).

Why (2026-09-25 measurement on `web_dev_guide.md`): the core Parts 0–10 are
452,076 chars. Under the CLI path the ticket never sees them whole — the 511K
slice (core + selected rules) is condensed by one sonnet call into ~5K chars
(`_summarize_one_guide`), which costs ~130K input tokens per distinct slice and
loses rules on the way (the summarizer demonstrably drops MUST/NEVER lines; see
the `GUIDE_SECTION_BUDGET` comment in claude_service). The core is written as
reference material — 108K / 90K / 84K / 79K Parts full of code examples — not as
a checklist, so "inject it whole" and "summarize it" are both wrong.

This module gives the core two shapes:

- `core_digest(parts)` — what goes into the prompt **verbatim**: the guide's intro
  block (already a numbered checklist) plus every `# Part`, `##` and `###` heading
  of the core. 15,417 chars on the live guide (209 lines). Every rule is visible by
  its title; no model touches it; nothing is lost. Bodies are not included.
- `split_sections(parts, guide)` — what `search_guide` indexes: core Parts cut at
  `##`/`###` (209 sections, median 1.9K chars), rule Parts one section each. A hit
  returns one section body, not a 108K Part.

Fences are respected: a `## ` inside a code block is not a heading.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from app.services.guide_parts import Part, parse_part_number

DIGEST_NOTE = (
    "(핵심 규칙 목차 — 각 항목의 본문·코드 예시는 필요할 때 mcp__sandbox__search_guide 로 가져올 것. "
    "제목만 보고 규칙을 추측하지 말 것.)"
)


@dataclass
class Section:
    guide: str
    part_header: str          # the `# Part N: …` line ("" for the intro block)
    heading: str              # `## …` / `### …` line, or the Part header for rule Parts
    body: str
    is_core: bool
    archived: bool = False

    @property
    def label(self) -> str:
        tag = "[CORE] " if self.is_core else ""
        arch = " (archive)" if self.archived else ""
        base = f"{self.guide}{arch} — {tag}{_short(self.part_header)}"
        if self.heading and self.heading != self.part_header:
            base += f" › {_short(self.heading)}"
        return base


def _short(line: str, limit: int = 110) -> str:
    text = line.lstrip("#").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _iter_lines(body: str):
    """(line, in_fence) pairs — fence-aware so headings inside code stay body."""
    fence = False
    for line in body.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence = not fence
            yield line, True
            continue
        yield line, fence


def core_digest(parts: List[Part], guide: Optional[str] = None) -> str:
    """Intro verbatim + the heading tree of every core Part. No bodies."""
    out: List[str] = []
    for p in parts:
        if not p.is_core:
            continue
        if p.header is None or parse_part_number(p.header) is None:
            # The title block (`# Web Development Guide …` + the numbered MANDATORY
            # checklist) is the one core piece written as rules, not reference —
            # it goes in whole.
            out.append(p.body.rstrip())
            continue
        lines = p.body.splitlines()
        out.append("")
        out.append(lines[0].rstrip())
        for line, in_fence in _iter_lines("\n".join(lines[1:])):
            if in_fence:
                continue
            if line.startswith("## ") or line.startswith("### "):
                out.append(line.rstrip())
    if not out:
        return ""
    head = f"{DIGEST_NOTE}\n" if guide is None else f"{DIGEST_NOTE}\n"
    return head + "\n".join(out).strip() + "\n"


def split_sections(parts: List[Part], guide: str, *, archived: bool = False) -> List[Section]:
    """Core Parts → `##`/`###` sections; rule Parts → one section each."""
    sections: List[Section] = []
    for p in parts:
        if p.header is None:
            continue
        if not p.is_core:
            sections.append(Section(guide=guide, part_header=p.header.strip(), heading=p.header.strip(),
                                    body=p.body, is_core=False, archived=archived))
            continue
        lines = p.body.splitlines()
        part_header = lines[0].strip()
        cur_heading = part_header
        cur: List[str] = [lines[0]]
        for line, in_fence in _iter_lines("\n".join(lines[1:])):
            if not in_fence and (line.startswith("## ") or line.startswith("### ")):
                sections.append(Section(guide, part_header, cur_heading, "\n".join(cur), True, archived))
                cur_heading = line.strip()
                cur = [line]
            else:
                cur.append(line)
        sections.append(Section(guide, part_header, cur_heading, "\n".join(cur), True, archived))
    # drop empty lead-ins (a Part whose first line is followed directly by a heading)
    return [s for s in sections if s.body.strip() and not (s.heading == s.part_header and s.body.strip() == s.part_header)]
