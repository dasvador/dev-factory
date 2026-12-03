"""Acceptance-judge eval, the judge-first half: audit the judge's verdicts (A) and strip the diff it
cites (B). The blind half (C — people label without seeing the judge) is `acceptance_eval_store`,
which never reads anything of the judge; this module is the one that does.

A. Audit — the judge runs first (`scripts/acceptance_eval.py run --judge-only`, answers cached by
   (prompt, model)); a person checks one verdict at a time against its evidence lines instead of
   reading a 500-line diff per criterion. Sample: every not_met, one met per case, 20 % of unclear
   (fixed hashes), plus every met that survived B. Answers live in `acceptance_audit.json`, keyed
   by (case, criterion, prompt version, model): a changed prompt or model starts a fresh audit —
   an old answer is about the old verdict.
B. Ablation — for a met verdict whose evidence names diff files, those files' changes are cut
   from the diff and the one criterion is judged again. met → not_met / unclear is expected; met
   kept means the verdict did not rest on the evidence it gave (or another file did the same
   work — so kept cases go to the audit). Run by the script, results in `acceptance_ablation.json`.

What each measures and cannot: A can be pulled by the verdict on screen and says next to nothing
about recall (a not_met the judge missed is a met nobody audits unless sampled); B measures "does
the verdict rest on its evidence", not accuracy; C is small and leans to short diffs. The run
prints all three with their sample sizes.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from app.services import acceptance_eval_store as store

STATUSES = store.STATUSES
ANSWERS = STATUSES + ("unknown",)          # the person's answer: the right status, or "모르겠음"
UNCLEAR_SHARE = 0.20


def audit_path() -> Path:
    return store.eval_dir() / "acceptance_audit.json"


def cache_path() -> Path:
    return store.eval_dir() / "acceptance_cache.json"


def ablation_path() -> Path:
    return store.eval_dir() / "acceptance_ablation.json"


def _load(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


# ------------------------------------------------------------------ the judge's answer ----

def prompt_version() -> str:
    """Which judge prompt + parser produced a verdict (audits and the baseline are tied to it)."""
    from app.services import acceptance_judge as aj
    src = inspect.getsource(aj.build_prompt) + inspect.getsource(aj.parse) + inspect.getsource(aj._verdicts_json)
    return hashlib.sha256(src.encode()).hexdigest()[:12]


def cache_key(prompt: str, model: str) -> str:
    return hashlib.sha256(f"{model}\n{prompt}".encode()).hexdigest()


def case_prompt(case: dict, criteria: Optional[Sequence[str]] = None, diff: Optional[dict] = None) -> str:
    from app.services import acceptance_judge as aj
    return aj.build_prompt(case.get("request_text") or "", list(criteria or case["criteria"]),
                           diff if diff is not None else case["diff"], case.get("solution") or "")


def verdicts(case: dict, model: str, cache: dict) -> Optional[List[dict]]:
    """The cached judge verdicts for a case ([{criterion, status, evidence}]), or None (not judged)."""
    from app.services import acceptance_judge as aj
    hit = cache.get(cache_key(case_prompt(case), model))
    return aj.parse(hit.get("answer"), case["criteria"]) if hit else None


# ------------------------------------------------------------------ evidence → diff files ----

_DIFF_HEAD = re.compile(r'^diff --git "?a/(.+?)"? "?b/(.+?)"?$', re.M)


def split_diff(text: str) -> List[tuple]:
    """[(path, block)] — one block per file, from its `diff --git` line to the next."""
    heads = list(_DIFF_HEAD.finditer(text or ""))
    return [(m.group(2), text[m.start(): heads[i + 1].start() if i + 1 < len(heads) else len(text)])
            for i, m in enumerate(heads)]


def evidence_files(evidence: str, files: Sequence[str]) -> List[str]:
    """The diff files an evidence sentence names: a full path first; else a file name, or its stem
    without extensions (`CarePlanTab`, `billing-checkout.test` — measured: half the met evidences
    name a component, not a file), when it is unique among the diff's files and the stem is 5+
    characters (`page.tsx` names nothing when two files are called that; `page` names nothing)."""
    ev = evidence or ""

    def found(word):
        # a whole token: not inside a path ("contract-status/route.ts" is a directory, not the file
        # contract-status.test.ts) nor before an extension ("stripe.test.ts" is not stripe.ts) — review
        # (a sentence-final "." is fine — only ".ext" rules a name out)
        return re.search(rf"(?<![\w./-]){re.escape(word)}(?![\w/-]|\.[A-Za-z0-9])", ev)

    # path-like tokens of the evidence ("contract-status/route.ts"): a file whose path ends with one
    # quotes / trailing punctuation only — "[aid]/route.ts" keeps its "[" (Next.js dynamic segment; review)
    tokens = [t.lstrip("`'\"").rstrip("`'\",:)") for t in re.findall(r"[\w.\-/\[\]()@]+/[\w.\-\[\]()@]+\.[A-Za-z0-9]{1,6}", ev)]
    names = [Path(f).name for f in files]
    stems = [n.split(".")[0] if not n.startswith(".") else n for n in names]
    full_stems = [re.sub(r"\.[A-Za-z0-9]{1,6}$", "", n) for n in names]       # billing-checkout.test
    out = []
    for f, name, stem, fstem in zip(files, names, stems, full_stems):
        suffix = [t for t in tokens if f == t or f.endswith("/" + t)]
        if (f and f in ev) or (suffix and sum(1 for g in files if any(g == t or g.endswith("/" + t) for t in suffix)) == 1):
            out.append(f)
        elif names.count(name) == 1 and found(name):
            out.append(f)
        elif len(fstem) >= 5 and full_stems.count(fstem) == 1 and found(fstem):
            out.append(f)
        elif len(stem) >= 5 and stems.count(stem) == 1 and found(stem):
            out.append(f)
    return out


def diff_files(diff: dict) -> List[str]:
    """The files that HAVE a block in the diff text — a truncated diff lists more files than it
    carries, and cutting a file with no block cuts nothing (review)."""
    return [p for p, _ in split_diff(diff.get("diff") or "")]


def file_blocks(diff_text: str, paths: Sequence[str]) -> str:
    """Only these files' changes (their whole blocks) — the evidence view."""
    want = set(paths)
    return "".join(b for p, b in split_diff(diff_text) if p in want)


def without_files(diff: dict, paths: Sequence[str]) -> dict:
    """The diff with these files' changes cut out — every other file's block left byte for byte."""
    drop = set(paths)
    text = diff.get("diff") or ""
    first = _DIFF_HEAD.search(text)
    head = text[: first.start()] if first else text            # `git show`'s "<sha> <subject>" line
    kept = "".join(b for p, b in split_diff(text) if p not in drop)
    return {"files": [f for f in diff.get("files") or [] if f not in drop],
            "diff": (head + kept) if kept else "", "truncated": bool(diff.get("truncated"))}


_PATHLIKE = re.compile(r"[\w.\-/\[\]()@]+\.[A-Za-z]{1,6}\b")


def evidence_cites_file(evidence: str) -> bool:
    return bool(_PATHLIKE.search(evidence or ""))


# ------------------------------------------------------------------ the audit sample ----

def _u(*parts) -> float:
    """A fixed number in [0, 1) for these parts — the sample's coin."""
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:12], 16) / 16 ** 12


def sample_sets(cases: Sequence[dict], model: str, cache: dict, kept: Sequence[tuple] = (), seed: int = 7) -> Dict[str, set]:
    """The audit's strata, each a set of (case, criterion): every not_met; one met per case drawn
    WITHOUT regard to the ablation (a random sample — kept mets must not displace it); UNCLEAR_SHARE
    of unclear; and the mets the ablation kept (a suspicious, selected set). The numbers are
    reported per stratum — mixing the kept mets into the random one biased its precision (review)."""
    kept = {tuple(k) for k in kept}
    sets: Dict[str, set] = {"not_met": set(), "met_random": set(), "unclear_random": set(), "met_kept": set()}
    for c in cases:
        if c.get("kind") != "normal":
            continue
        items = verdicts(c, model, cache)
        if not items:
            continue
        mets = [i for i, it in enumerate(items) if it["status"] == "met"]
        if mets:
            sets["met_random"].add((c["case_id"], min(mets, key=lambda i: _u(seed, c["case_id"], "met", i))))
        for i, it in enumerate(items):
            key = (c["case_id"], i)
            if it["status"] == "not_met":
                sets["not_met"].add(key)
            elif it["status"] == "unclear" and _u(seed, c["case_id"], "unclear", i) < UNCLEAR_SHARE:
                sets["unclear_random"].add(key)
            if it["status"] == "met" and key in kept:
                sets["met_kept"].add(key)
    return sets


WHY = {"not_met": "not_met (all)", "met_random": "met (1 per case)", "unclear_random": "unclear (20%)",
       "met_kept": "met kept after ablation"}


def audit_targets(cases: Sequence[dict], model: str, cache: dict, kept: Sequence[tuple] = (), seed: int = 7) -> List[dict]:
    """Which verdicts a person audits (the union of the strata) — same seed, same targets. A
    criterion in two strata is audited once and counts in both."""
    sets = sample_sets(cases, model, cache, kept, seed)
    out = []
    for c in cases:
        items = verdicts(c, model, cache) if c.get("kind") == "normal" else None
        for i, it in enumerate(items or []):
            whys = [WHY[k] for k in WHY if (c["case_id"], i) in sets[k]]
            if whys:
                out.append({"case_id": c["case_id"], "index": i, "status": it["status"], "why": " + ".join(whys)})
    return out


# ------------------------------------------------------------------ audit answers ----

def audit_key(case_id: str, index: int, version: str, model: str) -> str:
    return f"{case_id}|{index}|{version}|{model}"


def load_audits(path: Optional[Path] = None) -> Dict[str, dict]:
    return _load(path or audit_path(), {})


def save_audit(case_id: str, index: int, answer: Optional[str], *, judged: str, version: str, model: str,
               note=store._UNSET, path: Optional[Path] = None) -> dict:
    """Record a person's answer about one verdict: the right status (= "판정 맞음" when it equals
    `judged`), or "unknown"; None clears it. Written at once, atomically, 0600."""
    path = path or audit_path()
    if answer is not None and answer not in ANSWERS:
        raise store.LabelError(f"answer must be one of {ANSWERS}")
    if judged not in STATUSES:
        raise store.LabelError("no verdict to audit")
    key = audit_key(case_id, index, version, model)
    with store.locked(path):
        audits = load_audits(path)
        a = dict(audits.get(key) or {"case_id": case_id, "index": index, "prompt_version": version, "model": model})
        a["judged"] = judged
        if answer is not None or "answer" in a:
            a["answer"] = answer
        if note is not store._UNSET:
            a["note"] = (note or "").strip()[:2000] or None
        a["at"] = datetime.now().isoformat(timespec="seconds")
        if a.get("answer") is None and not a.get("note"):
            audits.pop(key, None)
        else:
            audits[key] = a
        store.write_private(path, audits)
    return a


def audits_for(audits: Dict[str, dict], version: str, model: str) -> Dict[tuple, dict]:
    """The answers about THIS prompt version and model, by (case, criterion)."""
    return {(a["case_id"], a["index"]): a for a in audits.values()
            if a.get("prompt_version") == version and a.get("model") == model and a.get("answer")}


# ------------------------------------------------------------------ numbers ----

def audit_metrics(cases: Sequence[dict], model: str, cache: dict, audits: Dict[tuple, dict],
                  kept: Sequence[tuple] = ()) -> dict:
    """A's numbers per stratum — always with the sample they stand on. "모르겠음" answers are left
    out of the precisions (n counts decided answers only) and counted apart."""
    sets = sample_sets(cases, model, cache, kept)

    def prec(stratum, status):
        rows = [a for k, a in audits.items() if k in sets[stratum] and a["judged"] == status and a["answer"] in STATUSES]
        return {"n": len(rows), "precision": round(sum(a["answer"] == status for a in rows) / len(rows), 3) if rows else None}

    # unclear verdicts a person could decide from the same diff — "모르겠음" is the person not
    # deciding either, so it stays in the denominator (leaving it out pushed the share up — review)
    unclear = [a for k, a in audits.items() if k in sets["unclear_random"] and a["judged"] == "unclear"]
    cited = matched = 0
    for c in cases:
        if c.get("kind") != "normal":
            continue
        for it in verdicts(c, model, cache) or []:
            if evidence_cites_file(it["evidence"]):
                cited += 1
                matched += bool(evidence_files(it["evidence"], c["diff"].get("files") or []))
    return {
        "audited": len(audits), "unknown": sum(a["answer"] == "unknown" for a in audits.values()),
        "not_met": prec("not_met", "not_met"), "met_sample": prec("met_random", "met"),
        "met_kept_after_ablation": prec("met_kept", "met"),
        "unclear_decidable": {"n": len(unclear), "share": round(sum(a["answer"] in ("met", "not_met") for a in unclear) / len(unclear), 3) if unclear else None},
        # evidence that names a file: does that file exist in the diff it was judging?
        "evidence_file_match": {"n": cited, "share": round(matched / cited, 3) if cited else None},
    }


def ablation_summary(results: Dict[str, dict], excluded: int = 0) -> dict:
    rows = list(results.values())
    flipped = [r for r in rows if r.get("after") in ("not_met", "unclear")]
    kept = [r for r in rows if r.get("after") == "met"]
    return {"targets": len(rows), "excluded_no_file": excluded,
            "flipped": len(flipped), "flip_rate": round(len(flipped) / len(rows), 3) if rows else None,
            "kept": [(r["case_id"], r["index"]) for r in kept],
            "unusable": sum(1 for r in rows if r.get("after") is None)}


def blind_metrics(cases: Sequence[dict], model: str, cache: dict, audits: Dict[tuple, dict],
                  blind_ids: Sequence[str]) -> dict:
    """C: people's blind labels vs the judge, and vs A's answers on the same criterion (how far the
    verdict on screen pulled the audit)."""
    agree = n = disagree_ac = both = 0
    ids = set(blind_ids)
    for c in cases:
        if c["case_id"] not in ids:
            continue
        items = verdicts(c, model, cache) or []
        # the labels as they stood when the blind case was finished (before its audit could open)
        labels = (c.get("blind_snapshot") or {}).get("labels") or c.get("labels") or []
        for i, lab in enumerate(labels):
            if lab is None:
                continue
            if i < len(items):
                n += 1
                agree += items[i]["status"] == lab
            a = audits.get((c["case_id"], i))
            if a and a["answer"] in STATUSES:
                both += 1
                disagree_ac += a["answer"] != lab
    return {"labelled": n, "agreement": round(agree / n, 3) if n else None,
            "audited_too": both, "audit_vs_blind_disagree": disagree_ac}


# ------------------------------------------------------------------ automatic checks (no person) ----
# 2026-10-20: the person-audit (A) came back as 67 of 71 "판단 불가" at 1 s each — reading code per
# verdict is the burden. These two need no person; the one thing left to a person is the short list
# where two models disagree about a not_met (`compare_*`, below).

_BACKTICK = re.compile(r"`([^`\n]{2,80})`")
# camelCase / PascalCase / snake_case names; bounded by non-ASCII-word characters, not \b — a Korean
# particle glued on ("userId를") must not hide the name (review: 44 met evidences lost one that way)
_IDENT = re.compile(r"(?<![A-Za-z0-9_])(?:[A-Za-z_]*[a-z][A-Z][A-Za-z0-9_]*|[A-Za-z0-9]+_[A-Za-z0-9_]+)(?![A-Za-z0-9_])")
_PROSE = {"iPhone", "iPad", "iOS", "macOS", "YouTube", "JavaScript", "TypeScript", "GitHub", "PostgreSQL", "MySQL",
          "NextAuth", "OAuth", "WordPress", "LinkedIn", "PowerPoint"}


def code_tokens(evidence: str) -> List[str]:
    """What an evidence sentence quotes from code: `backticked` text and code-style names. A backtick
    span that is elided ("…", "...") or a phrase (spaces) is a paraphrase, not a quote — only the names
    inside it count. Product names in prose are not code."""
    ev = evidence or ""
    toks = set()
    for span in _BACKTICK.findall(ev):
        if "..." in span or "…" in span or " " in span.strip():
            toks |= set(_IDENT.findall(span))
        else:
            toks.add(span)
    toks |= set(_IDENT.findall(ev))
    return sorted(t for t in toks if t not in _PROSE)


def _new_side(diff_text: str) -> str:
    """The code a change leaves: added and context lines, without `+`/` ` — not removed lines, not the
    commit subject above the first file (a met resting on deleted code is not supported by it)."""
    out = []
    for line in store.diff_body(diff_text or "").splitlines():
        if line.startswith(("+++", "---", "diff --git", "index ", "@@")):
            continue
        if line.startswith(("+", " ")):
            out.append(line[1:])
    return "\n".join(out)


def quote_check(evidence: str, diff_text: str) -> dict:
    """Do the evidence's quoted names exist in what the diff leaves? A floor on verbatim quoting:
    a miss is a paraphrase, code outside the diff, or a made-up name — a place to look, not an error."""
    toks = code_tokens(evidence)
    new = _new_side(diff_text)
    return {"tokens": len(toks), "missing": [t for t in toks if t not in new]}


def quote_metrics(cases: Sequence[dict], model: str, cache: dict) -> dict:
    """Does a met verdict's quoted code exist in the diff it judged? (A not_met's evidence is often
    what is missing, so only mets are counted.) A met quoting code the diff lacks either leans on code
    outside the diff or made it up — worth a look, not proof of an error."""
    with_tokens = all_found = 0
    suspects = []
    for c in cases:
        if c.get("kind") != "normal":
            continue
        for i, it in enumerate(verdicts(c, model, cache) or []):
            if it["status"] != "met":
                continue
            q = quote_check(it["evidence"], (c.get("diff") or {}).get("diff") or "")
            if not q["tokens"]:
                continue
            with_tokens += 1
            if q["missing"]:
                suspects.append((c["case_id"], i))
            else:
                all_found += 1
    return {"met_with_quotes": with_tokens, "all_found": all_found,
            "share": round(all_found / with_tokens, 3) if with_tokens else None, "suspects": suspects}


def cross_models(cases: Sequence[dict], cache: dict, a: str = "sonnet", b: str = "opus") -> dict:
    """The same verdicts from two models: a status × status matrix over the criteria both judged, and
    the not_met disagreements — `a` says not_met and `b` does not (does a's not_met hold up?), or
    `b` says not_met and `a` does not (a not_met `a` may have missed)."""
    matrix = {x: {y: 0 for y in STATUSES} for x in STATUSES}
    disagree = []
    judged = 0
    for c in cases:
        if c.get("kind") != "normal":
            continue
        va, vb = verdicts(c, a, cache), verdicts(c, b, cache)
        if not va or not vb:
            continue
        judged += 1
        for i, (x, y) in enumerate(zip(va, vb)):
            matrix[x["status"]][y["status"]] += 1
            if (x["status"] == "not_met") != (y["status"] == "not_met"):
                disagree.append({"case_id": c["case_id"], "index": i, a: x["status"], b: y["status"],
                                 "kind": f"{a} not_met" if x["status"] == "not_met" else f"{b} not_met"})
    n = sum(sum(r.values()) for r in matrix.values())
    agree = sum(matrix[s][s] for s in STATUSES)
    return {"models": [a, b], "cases": judged, "criteria": n, "agreement": round(agree / n, 3) if n else None,
            "matrix": matrix, "not_met_disagreements": disagree}


# ------------------------------------------------------------------ compare answers ----

def compare_path() -> Path:
    return store.eval_dir() / "acceptance_compare.json"


def sides(case_id: str, index: int, a: str, b: str) -> Dict[str, str]:
    """Which model shows as "A" / "B" for this item — a fixed coin, so a person cannot learn that one
    side is always the same model (and lean on it)."""
    return {"A": a, "B": b} if _u("side", case_id, index) < 0.5 else {"A": b, "B": a}


def compare_key(case_id: str, index: int, version: str, a: str, b: str) -> str:
    return f"{case_id}|{index}|{version}|{a}|{b}"


# "neither" = both explanations are wrong (the person decided); "unknown" = the person cannot tell —
# not an answer (review: the first audit died of exactly this, 67 of 71 "can't tell")
PICKS = ("A", "B", "neither", "unknown")


def save_compare(case_id: str, index: int, pick=store._UNSET, *, version: str, a: str, b: str,
                 statuses: Dict[str, str], note=store._UNSET, path: Optional[Path] = None) -> dict:
    """A person's pick between the two explanations — stored as the MODEL it names ("A"/"B" are only
    what the screen showed). None clears it; leaving `pick` out (a note alone) keeps it — review: a
    note saved after picking wiped the pick. Written at once, atomically, 0600."""
    path = path or compare_path()
    if pick is not store._UNSET and pick is not None and pick not in PICKS:
        raise store.LabelError(f"pick must be one of {PICKS}")
    key = compare_key(case_id, index, version, a, b)
    with store.locked(path):
        rows = _load(path, {})
        r = dict(rows.get(key) or {"case_id": case_id, "index": index, "prompt_version": version, "models": [a, b]})
        r["statuses"] = statuses
        if pick is not store._UNSET:
            r["winner"] = None if pick is None else (pick if pick in ("neither", "unknown") else sides(case_id, index, a, b)[pick])
        if note is not store._UNSET:
            r["note"] = (note or "").strip()[:2000] or None
        r["at"] = datetime.now().isoformat(timespec="seconds")
        if r.get("winner") is None and not r.get("note"):
            rows.pop(key, None)
        else:
            rows[key] = r
        store.write_private(path, rows)
    return r


def compare_answers(version: str, a: str, b: str, path: Optional[Path] = None) -> Dict[tuple, dict]:
    return {(r["case_id"], r["index"]): r for r in _load(path or compare_path(), {}).values()
            if r.get("prompt_version") == version and r.get("models") == [a, b] and r.get("winner")}


def compare_metrics(cross: dict, answers: Dict[tuple, dict]) -> dict:
    """`a`'s not_met precision, estimated: the not_mets both models gave are counted right (an
    assumption — two models can share a mistake); where they split, the person's pick decides."""
    a, b = cross["models"]
    both = cross["matrix"]["not_met"]["not_met"]
    a_nm = [d for d in cross["not_met_disagreements"] if d[a] == "not_met"]
    b_nm = [d for d in cross["not_met_disagreements"] if d[b] == "not_met"]

    def tally(rows):
        got = [answers.get((d["case_id"], d["index"])) for d in rows]
        w = [g["winner"] for g in got if g]
        return {"n": len(rows), "answered": sum(1 for x in w if x != "unknown"),      # 모르겠다 is not an answer
                a: w.count(a), b: w.count(b), "neither": w.count("neither"), "unknown": w.count("unknown")}

    ta, tb = tally(a_nm), tally(b_nm)
    a_total = both + len(a_nm)
    # "neither" on a split where `a` said not_met: the person says that not_met is wrong too
    est = round((both + ta[a]) / a_total, 3) if a_total and ta["answered"] == ta["n"] else None
    return {"both_not_met": both, f"{a}_not_met_split": ta, f"{b}_not_met_split": tb,
            f"{a}_not_met_precision_est": est,
            # not_mets the other model found and the person confirmed — misses of `a` (a recall signal)
            f"{a}_missed_not_met": tb[b]}
