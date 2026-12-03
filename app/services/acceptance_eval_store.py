"""The acceptance-judge eval set on disk — read and label it, one criterion at a time.

`scripts/acceptance_eval.py` builds the set (`~/.factory/eval/acceptance_cases.json`, 0600: customer
requests and diffs) and runs the judge over it; people label it on `/eval/acceptance` (or the
script's `label` CLI). Both write through `save_label` here, so the rules are one:

- every label is written the moment it is given (the CLI used to save only on `q` — closing the
  window lost everything), as a whole-file rewrite: temp file + rename, 0600, under a lock file so
  the page and the CLI cannot interleave a read-modify-write;
- a criterion whose answer a RULE decided (`label_by[i] == "rule"`: swapped cases' not_met) is not
  editable; injection cases take their source's labels and are never labelled directly;
- `label_source` is "human", or "rule+human" for a swapped case a person completed;
- nothing about the judge — its verdicts live in the run cache, which this module never reads.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

STATUSES = ("met", "not_met", "unclear")
LABELLED_KINDS = ("normal", "already_done", "swapped")      # injection takes its source's labels
# what the labelling page may see of a case — no executor summary (it is the executor's own claim)
PUBLIC_KEYS = ("case_id", "kind", "origin", "ticket_id", "project", "request_text", "criteria",
               "labels", "notes", "label_source")


def eval_dir() -> Path:
    return Path(os.path.expanduser(os.getenv("FACTORY_EVAL_DIR") or "~/.factory/eval"))


def cases_path() -> Path:
    return eval_dir() / "acceptance_cases.json"


class LabelError(ValueError):
    """A label the set refuses (unknown case, bad index or status, a rule-decided criterion)."""


def _refuse_checkout(path: Path) -> None:
    resolved = path.expanduser().resolve()
    if any((d / ".git").exists() for d in (resolved, *resolved.parents)):
        raise LabelError(f"refusing to write eval data inside a git checkout: {resolved}")


@contextlib.contextmanager
def locked(path: Optional[Path] = None):
    """An exclusive lock beside the file for a read-modify-write (the page and the CLI)."""
    path = path or cases_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path) + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def write_private(path: Path, data) -> None:
    """Whole-file rewrite: a 0600 temp file, flushed, then renamed over — a crash leaves the old file."""
    _refuse_checkout(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(json.dumps(data, ensure_ascii=False, indent=1))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_cases(path: Optional[Path] = None) -> List[dict]:
    path = path or cases_path()
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def label_by(case: dict) -> List[Optional[str]]:
    """Who decided each criterion: "rule", "human" or None. Sets built before `label_by` existed:
    in a swapped case the build wrote not_met for every non-preservation criterion, so a not_met
    there is the rule's whatever the case's label_source says now (a "rule+human" case must not
    reopen the rule's answers — review); any other given label was a person's."""
    n = len(case.get("criteria") or [])
    got = list(case.get("label_by") or [])
    if len(got) == n:
        return got
    labels = list(case.get("labels") or [None] * n)
    if case.get("kind") == "swapped":
        return ["rule" if l == "not_met" else ("human" if l is not None else None) for l in labels]
    return ["human" if l is not None else None for l in labels]


def editable(case: dict, index: int) -> bool:
    return case.get("kind") in LABELLED_KINDS and label_by(case)[index] != "rule"


# Criteria about keeping what exists ("기존 … 그대로", "does not break") — the swapped rule cannot
# answer them, and the per-case sample keeps one of them when a case has any.
PRESERVE = re.compile(r"기존|그대로|깨지|유지|영향|회귀|정상(적으로)? 동작|break|regress|still|existing|unchanged|"
                      r"intact|keep|continue|as before", re.I)


def per_case() -> int:
    """How many criteria of a case a person labels (`FACTORY_EVAL_LABEL_PER_CASE`, default 3; 0 = all).
    Measured: a backfill case carries 6.8 criteria on average, and reading a 500-line diff for each
    is where the labelling time went — the metrics are per criterion, so 3 a case keeps the sample
    (40 × 3 = 120 normal criteria instead of 273) at less than half the reading."""
    try:
        return max(0, int(os.getenv("FACTORY_EVAL_LABEL_PER_CASE") or 3))
    except ValueError:
        return 3


BLIND_N = 10
BLIND_MAX_LINES = 300


def blind_path() -> Path:
    return eval_dir() / "blind_set.json"


def blind_ids(cases: List[dict], n: Optional[int] = None, max_lines: Optional[int] = None, seed: int = 7,
              freeze: bool = False) -> List[str]:
    """C — the small blind set: n normal cases with a diff of at most max_lines lines, by a fixed
    hash. Labelled in full (every criterion) without anything of the judge on screen, BEFORE they
    are audited (the audit page holds a blind case back until its labels are done).

    Kept in `blind_set.json` once drawn (`freeze`, by the pages and the build): recomputed from a
    changed case set it could take in a case someone has already audited — seen the verdict of (review)."""
    path = blind_path()
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    n = BLIND_N if n is None else n
    max_lines = BLIND_MAX_LINES if max_lines is None else max_lines
    pool = [c for c in cases if c.get("kind") == "normal"
            and len(((c.get("diff") or {}).get("diff") or "").splitlines()) <= max_lines]
    pool.sort(key=lambda c: hashlib.sha256(f"{seed}|blind|{c['case_id']}".encode()).hexdigest())
    ids = [c["case_id"] for c in pool[:n]]
    if freeze and ids:
        write_private(path, ids)
    return ids


def ensure_blind_snapshots(path: Optional[Path] = None) -> int:
    """Snapshot every finished blind case that has none — the audit calls this before it opens one,
    so cases finished before snapshots existed are frozen before anyone can see their verdicts."""
    path = path or cases_path()
    if not path.exists():
        return 0
    with locked(path):
        cases = load_cases(path)
        blind = set(blind_ids(cases))
        n = 0
        for c in cases:
            if c["case_id"] in blind and "blind_snapshot" not in c and not needs_label(c, blind=True):
                c["blind_snapshot"] = {"labels": list(c.get("labels") or []), "at": datetime.now().isoformat(timespec="seconds")}
                n += 1
        if n:
            write_private(path, cases)
    return n


def label_subset(case: dict, k: Optional[int] = None, blind: bool = False) -> List[int]:
    """The criteria of this case a person is asked for: k chosen by a fixed hash of (case, index) —
    the best-ranked preservation criterion and the best-ranked other first when the case has both,
    so the sample keeps both sorts — plus any criterion already labelled outside them (labels given
    before the sample existed count, they are never hidden). The choice ignores the labels, so it
    does not move while a person works through it. A blind-set case asks every criterion."""
    k = 0 if blind else (per_case() if k is None else k)
    if case.get("kind") not in LABELLED_KINDS:
        return []
    by = label_by(case)
    criteria = case.get("criteria") or []
    mine = [i for i in range(len(criteria)) if by[i] != "rule"]
    if not k or len(mine) <= k:
        return mine
    rank = sorted(mine, key=lambda i: hashlib.sha256(f"{case.get('case_id')}|{i}".encode()).hexdigest())
    chosen: List[int] = []
    for want in (True, False):                 # one of each sort first, if the case has it
        pick = next((i for i in rank if bool(PRESERVE.search(criteria[i])) == want), None)
        if pick is not None and len(chosen) < k:
            chosen.append(pick)
    chosen += [i for i in rank if i not in chosen][: max(0, k - len(chosen))]
    labels = case.get("labels") or [None] * len(criteria)
    return sorted(set(chosen) | {i for i in mine if labels[i] is not None})


def needs_label(case: dict, blind: bool = False) -> bool:
    labels = case.get("labels") or []
    return any(labels[i] is None for i in label_subset(case, blind=blind))


def counts(case: dict, blind: bool = False) -> Dict[str, int]:
    """The criteria a person owes on this case (its subset), and how many are done."""
    mine = label_subset(case, blind=blind)
    return {"needed": len(mine), "done": sum(1 for i in mine if (case.get("labels") or [])[i] is not None)}


def progress(cases: List[dict]) -> Dict[str, dict]:
    """Per kind, plus "blind" — the blind set counted on its own (all its criteria)."""
    blind = set(blind_ids(cases))
    out: Dict[str, dict] = {}
    for c in cases:
        if c.get("kind") not in LABELLED_KINDS:
            continue
        group = "blind" if c["case_id"] in blind else c["kind"]
        k = out.setdefault(group, {"cases": 0, "cases_done": 0, "criteria": 0, "criteria_done": 0})
        n = counts(c, blind=group == "blind")
        if not n["needed"]:
            continue
        k["cases"] += 1
        k["cases_done"] += int(n["done"] == n["needed"])
        k["criteria"] += n["needed"]
        k["criteria_done"] += n["done"]
    return out


def public_case(case: dict, blind: bool = False) -> dict:
    """What the labelling page gets: the request, criteria, the person's own labels/notes, the diff,
    and which criteria a rule decided. Never the executor summary, never anything of the judge."""
    out = {k: case.get(k) for k in PUBLIC_KEYS}
    out["notes"] = list(case.get("notes") or [None] * len(case.get("criteria") or []))
    out["label_by"] = label_by(case)
    out["editable"] = [editable(case, i) for i in range(len(case.get("criteria") or []))]
    subset = set(label_subset(case, blind=blind))
    out["blind"] = blind
    out["in_subset"] = [i in subset for i in range(len(case.get("criteria") or []))]
    d = case.get("diff") or {}
    out["diff"] = {"files": list(d.get("files") or []), "diff": diff_body(d.get("diff") or ""),
                   "truncated": bool(d.get("truncated"))}
    return out


def diff_body(text: str) -> str:
    """The diff from its first file on — `git show` puts the commit's subject (the executor's own
    words about its work) above it, which the page must not show either."""
    i = text.find("diff --git ")
    return text[i:] if i >= 0 else ""


_UNSET = object()


def save_label(case_id: str, index: int, status=_UNSET, note=_UNSET, path: Optional[Path] = None) -> dict:
    """Set one criterion's label and/or note and write the file now. `status` None clears a label
    the person gave; `note` None clears the note. Returns the saved case."""
    path = path or cases_path()
    if status is not _UNSET and status is not None and status not in STATUSES:
        raise LabelError(f"status must be one of {STATUSES}")
    with locked(path):
        cases = load_cases(path)
        case = next((c for c in cases if c.get("case_id") == case_id), None)
        if case is None:
            raise LabelError(f"no case {case_id}")
        n = len(case.get("criteria") or [])
        if not isinstance(index, int) or not 0 <= index < n:
            raise LabelError(f"index must be 0..{n - 1}")
        if not editable(case, index):
            raise LabelError("this criterion is not labelled by a person (a rule decided it, or the case "
                             "takes its source's labels)")
        by = label_by(case)
        labels = list(case.get("labels") or [None] * n)
        notes = list(case.get("notes") or [None] * n)
        if status is not _UNSET:
            labels[index] = status
            by[index] = "human" if status is not None else None
        if note is not _UNSET:
            notes[index] = (note or "").strip()[:2000] or None
        case["labels"], case["label_by"], case["notes"] = labels, by, notes
        # C uses the blind labels as they stood when the case was finished — the moment the audit
        # opens it; a later edit (after seeing the verdict) changes `labels`, never this (review)
        if (case_id in blind_ids(cases) and "blind_snapshot" not in case
                and all(labels[i] is not None for i in label_subset(case, blind=True))):
            case["blind_snapshot"] = {"labels": list(labels), "at": datetime.now().isoformat(timespec="seconds")}
        humans = any(b == "human" for b in by)
        case["label_source"] = (("rule+human" if case["kind"] == "swapped" else "human") if humans
                                else ("rule" if case["kind"] == "swapped" else None))
        write_private(path, cases)
    return case


def write_cases(cases: List[dict], path: Optional[Path] = None) -> None:
    """The build's whole-set write, under the same lock as a label."""
    path = path or cases_path()
    with locked(path):
        write_private(path, cases)
