"""Code hygiene reporting — structural duplication + unused/dead code (knip).

Report-only, non-blocking signal for the post-commit pipeline (see PR discussion).
It surfaces two recurring problems the pipeline otherwise can't see:

- **Structural duplication** — the AI builds new features by copy-pasting an
  existing block (e.g. Ticket #2099 copied the 第1表 history block into 第2表),
  which is how cross-wiring sneaks in. Detection normalizes each line
  (identifiers→`ID`, strings→`S`, numbers→`N`; keywords/punctuation kept) so a
  copy is still flagged even when identifiers / data-testids were renamed —
  i.e. structural (AST-like) matching, not exact-text. Pure Python, no external
  toolchain (jscpd is token-exact and missed renamed copies).
- **Unused / dead code** — legacy that "remove legacy" tickets left behind.
  knip reports unreferenced files/exports (parsed here, run by the pipeline).

This module holds only pure logic so it can be unit tested.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class DuplicateClone:
    lines: int
    first: str   # "path:startLine"
    second: str  # "path:startLine"


@dataclass
class KnipCounts:
    # Counts of NEWLY-introduced unused items (vs the project baseline); the
    # pre-existing backlog is suppressed so a ticket only sees what it added.
    new_files: int = 0
    new_exports: int = 0
    backlog: int = 0           # pre-existing unused items still present (baselined)
    first_run: bool = False    # baseline just established → nothing flagged
    sample_new: List[str] = field(default_factory=list)


@dataclass
class HygieneReport:
    files_scanned: int = 0
    clones: List[DuplicateClone] = field(default_factory=list)
    knip: Optional[KnipCounts] = None
    notes: List[str] = field(default_factory=list)   # best-effort skips/errors

    @property
    def clean(self) -> bool:
        dup = bool(self.clones)
        # Only NEWLY-introduced unused code counts as "not clean"; the pre-existing
        # baselined backlog does not.
        unused = bool(self.knip and (self.knip.new_files or self.knip.new_exports))
        return not dup and not unused


# ---- structural duplication (identifier-normalized) -------------------------------

# Keywords/structure tokens kept verbatim during normalization so two blocks that
# differ only in identifiers/strings/numbers normalize to the same shape.
_KEEP = {
    "const", "let", "var", "function", "return", "if", "else", "for", "while",
    "do", "switch", "case", "break", "continue", "new", "await", "async",
    "export", "import", "from", "default", "type", "interface", "class",
    "extends", "implements", "public", "private", "protected", "readonly",
    "static", "get", "set", "of", "in", "instanceof", "typeof", "void", "null",
    "undefined", "true", "false", "this", "super", "as", "enum", "namespace",
    "declare", "yield", "throw", "try", "catch", "finally", "delete", "abstract",
}

_STR_DQ = re.compile(r'"(?:[^"\\]|\\.)*"')
_STR_SQ = re.compile(r"'(?:[^'\\]|\\.)*'")
_STR_BT = re.compile(r"`(?:[^`\\]|\\.)*`")
_NUM = re.compile(r"\b\d+(?:\.\d+)?\b")
_IDENT = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_LINE_COMMENT = re.compile(r"//.*$")


def normalize_ts_line(line: str) -> str:
    """Normalize a TS/TSX line for structural matching.

    Strings→`S`, numbers→`N`, non-keyword identifiers→`ID`; keywords and
    punctuation are kept. Line comments and surrounding whitespace are dropped.
    """
    s = _LINE_COMMENT.sub("", line).strip()
    s = _STR_DQ.sub("S", s)
    s = _STR_SQ.sub("S", s)
    s = _STR_BT.sub("S", s)
    s = _NUM.sub("N", s)
    s = _IDENT.sub(lambda m: m.group(0) if m.group(0) in _KEEP else "ID", s)
    return re.sub(r"\s+", " ", s).strip()


def _is_meaningful(norm_line: str) -> bool:
    # Skip blank / pure-punctuation lines (braces, semicolons) so big bracket
    # regions don't register as duplicates.
    return len(norm_line) >= 4 and any(c.isalnum() for c in norm_line)


def find_structural_duplicates(
    files: Dict[str, str], min_lines: int = 30, meaningful_ratio: float = 0.6,
) -> List[DuplicateClone]:
    """Find duplicated blocks of >= min_lines across/within `files` (path->content).

    Structural: matches blocks identical after identifier/string/number
    normalization (catches renamed copies). Greedy non-overlapping per file so a
    single large duplicated region is reported once, grouped by shape.
    """
    norm: Dict[str, List[str]] = {p: [normalize_ts_line(l) for l in c.splitlines()] for p, c in files.items()}

    def block_hash(lines: List[str]) -> str:
        return hashlib.md5("\n".join(lines).encode()).hexdigest()

    def ok(window: List[str]) -> bool:
        meaningful = sum(1 for x in window if _is_meaningful(x))
        return meaningful >= min_lines * meaningful_ratio

    # 1) global occurrence counts of each window shape
    counts: Dict[str, int] = {}
    for lines in norm.values():
        for s in range(len(lines) - min_lines + 1):
            win = lines[s:s + min_lines]
            if ok(win):
                counts[block_hash(win)] = counts.get(block_hash(win), 0) + 1

    # 2) greedy non-overlapping scan; record positions whose shape repeats
    by_hash: Dict[str, List[str]] = {}
    for path, lines in norm.items():
        s = 0
        while s <= len(lines) - min_lines:
            win = lines[s:s + min_lines]
            if ok(win) and counts.get(block_hash(win), 0) >= 2:
                by_hash.setdefault(block_hash(win), []).append(f"{path}:{s + 1}")
                s += min_lines
            else:
                s += 1

    clones: List[DuplicateClone] = []
    for occ in by_hash.values():
        if len(occ) >= 2:
            clones.append(DuplicateClone(lines=min_lines, first=occ[0], second=occ[1]))
    return clones


# ---- knip (unused/dead code) parsing ----------------------------------------------

_KNIP_EXPORT_KEYS = ("exports", "types", "nsExports", "nsTypes", "enumMembers")


def extract_knip_items(text: str) -> List[str]:
    """Extract stable identifiers of unused items from `knip --reporter json`.

    knip v6 shape: top-level `issues` is a list of per-file entries; an unused
    FILE shows as a non-empty `files` list, unused EXPORTS/TYPES as non-empty
    `exports`/`types`/… lists. Returns ids like `file:<path>` and
    `export:<file>:<name>` so they can be diffed against a baseline.
    """
    if not text or not text.strip():
        return []
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return []
    items: List[str] = []
    for issue in data.get("issues", []) or []:
        if not isinstance(issue, dict):
            continue
        f = issue.get("file", "?")
        for fi in issue.get("files", []) or []:
            name = fi.get("name") if isinstance(fi, dict) else fi
            items.append(f"file:{name or f}")
        for key in _KNIP_EXPORT_KEYS:
            for it in issue.get(key, []) or []:
                name = it.get("name") if isinstance(it, dict) else it
                items.append(f"{key}:{f}:{name}")
    return items


def build_knip_counts(current_items, baseline_items, first_run: bool = False) -> KnipCounts:
    """Diff current unused items against the baseline → counts of NEW items only.

    On first_run (no baseline yet) nothing is flagged; everything becomes backlog.
    """
    cur = set(current_items)
    base = set(baseline_items)
    counts = KnipCounts()
    if first_run:
        counts.first_run = True
        counts.backlog = len(cur)
        return counts
    new = sorted(cur - base)
    counts.new_files = sum(1 for i in new if i.startswith("file:"))
    counts.new_exports = len(new) - counts.new_files
    counts.backlog = len(cur & base)
    counts.sample_new = new[:5]
    return counts


# ---- summary ----------------------------------------------------------------------

def build_hygiene_summary(report: HygieneReport) -> str:
    k = report.knip
    _has_baseline_note = bool(k and (k.first_run or k.backlog))
    if report.clean and not report.notes and not _has_baseline_note:
        return f"Code Hygiene: clean ({report.files_scanned} changed file(s) scanned)"

    parts: List[str] = []
    if report.clones:
        parts.append(f"{len(report.clones)} duplicate block(s)")
    if k and k.new_files:
        parts.append(f"{k.new_files} new unused file(s)")
    if k and k.new_exports:
        parts.append(f"{k.new_exports} new unused export(s)")

    head = "Code Hygiene: " + (", ".join(parts) if parts else "clean")
    backlog = ""
    if k and k.first_run:
        backlog = f" [knip baseline established: {k.backlog} pre-existing]"
    elif k and k.backlog:
        backlog = f" [{k.backlog} pre-existing unused, baselined]"
    lines = [f"{head} ({report.files_scanned} changed file(s) scanned){backlog}", ""]

    for c in report.clones[:10]:
        lines.append(f"  [dup ~{c.lines}+ lines, structural] {c.first}  ==  {c.second}")
    if len(report.clones) > 10:
        lines.append(f"  …and {len(report.clones) - 10} more duplicate block(s)")

    if k and k.sample_new:
        lines.append("  new unused (sample): " + ", ".join(k.sample_new))

    if report.notes:
        lines.append("  notes: " + "; ".join(report.notes))

    lines.append("")
    lines.append("(report-only — does not block deploy; review duplicates for accidental copy-paste / cross-wiring)")
    return "\n".join(lines)
