"""Per-ticket relevance selection of guide Parts.

A large structured guide (e.g. web_dev_guide.md, 90 bug-learning Parts) is far
bigger than any single ticket needs. This module ranks the *rule* Parts (non-core)
against the current ticket and returns the ids of the relevant ones, so only a
bounded slice (core + relevant rules) is fed to the summarizer / prompt.

Primary scorer: BM25 (the same scorer the retired JSON past cases used — no new deps).
Optional refinement: a cheap model pass over Part HEADINGS ONLY (~9K chars), used
only when BM25 is ambiguous; it falls back to BM25 on any failure.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable, List, Optional

from app.services.guide_parts import Part, extract_headings, parse_part_number

# Backstop only — the binding limit is ``GUIDE_RULE_BUDGET`` in chars, enforced
# once in ``guide_parts.assemble_selected``. A part COUNT is a proxy that breaks
# the moment one part gets fat, so the count is kept deliberately loose and the
# char budget decides. At the measured 2,476 chars/part (2026-08-06 nightly run)
# 40 parts is ~99K, well past the 60K budget, so chars bind first by design.
# This exists so a pathological guide (hundreds of tiny parts) cannot make the
# ranking pass unbounded.
MAX_RULE_PARTS = 40
_AMBIGUOUS_NONZERO = 6         # if BM25 finds <= this many non-zero rule parts -> ambiguous


@dataclass
class SelectionResult:
    selected_ids: List[int]    # rule-part ids, ranked best-first
    method: str                # "bm25" | "hybrid" (+ "+haiku" | "_fallback")
    debug: dict = field(default_factory=dict)


def _tokenize(text: str) -> List[str]:
    if not text:
        return []
    return re.findall(r"[a-z0-9가-힣]+", text.lower())


def _bm25_rank(query: str, docs: List[str]) -> List[tuple]:
    """Return [(score, doc_index), ...] sorted desc, score>0 only. BM25 (k1=1.5,b=0.75)."""
    q_tokens = _tokenize(query)
    if not q_tokens or not docs:
        return []
    doc_tokens = [_tokenize(d) for d in docs]
    k1, b = 1.5, 0.75
    n = len(docs)
    avg_dl = sum(len(dt) for dt in doc_tokens) / n if n else 1.0
    idf = {}
    for token in set(q_tokens):
        df = sum(1 for dt in doc_tokens if token in dt)
        if df > 0:
            idf[token] = math.log((n - df + 0.5) / (df + 0.5) + 1.0)
    scored = []
    for i, dt in enumerate(doc_tokens):
        dl = len(dt)
        tf_map = {}
        for t in dt:
            tf_map[t] = tf_map.get(t, 0) + 1
        score = 0.0
        for token in q_tokens:
            if token not in idf:
                continue
            tf = tf_map.get(token, 0)
            score += idf[token] * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * dl / avg_dl))
        if score > 0:
            scored.append((score, i))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored


_HAIKU_PROMPT = """You pick which development-guide rules are relevant to a coding ticket.

Ticket title: {title}
Ticket description: {description}
Touched files / project structure (paths are strong signals):
{signal}

Below is the list of guide Part ids and their headings (one per line, "id<TAB>heading"). [CORE] parts are always included; do NOT list them.

{headings}

Return ONLY a JSON array of the integer Part ids whose rules are relevant to THIS ticket (non-core only). Example: [12, 35, 47]. If none, return [].
"""


def _parse_id_array(text: str, valid_ids: set) -> Optional[List[int]]:
    if not text:
        return None
    m = re.search(r"\[[\s\d,]*\]", text)
    if not m:
        return None
    try:
        arr = json.loads(m.group(0))
    except Exception:
        return None
    out = [int(x) for x in arr if isinstance(x, (int, float)) and int(x) in valid_ids]
    return out


async def select_relevant_parts(
    parts: List[Part],
    ticket_title: str,
    ticket_description: str,
    project_signal: str = "",
    *,
    mode: str = "auto",
    runner: Optional[Callable[[str], Awaitable[str]]] = None,
) -> SelectionResult:
    """Rank non-core Parts for this ticket, best-first. Core parts are always
    kept by ``assemble_selected`` and are NOT returned here.

    ⚠️ Returns a RANKING, not a fitted set — there is no size budget here on
    purpose. This function used to take ``budget_chars`` and never read it, so
    the only real limit was ``MAX_RULE_PARTS`` while callers believed they were
    passing a char budget. The budget is enforced in exactly one place
    (``assemble_selected``), which is also the only place that knows the core's
    size; two enforcers would be two chances to disagree.

    ``runner(prompt) -> text`` is an injected async callable (wrapping the haiku
    phase) so this module is testable without the model. ``mode``: "bm25" forces
    keyword-only; "auto" adds semantic search (``semantic_search.hybrid_rank`` — BM25 hits plus
    units close in meaning, when the index can answer) and escalates to the runner only when
    BM25 is ambiguous.
    """
    rule_parts = [p for p in parts if not p.is_core]
    if not rule_parts:
        return SelectionResult([], "bm25", {"rule_parts": 0})

    query = f"{ticket_title}\n{ticket_description}\n{project_signal}"
    docs = [f"{p.header or ''}\n{p.body}" for p in rule_parts]
    ranked = _bm25_rank(query, docs)  # [(score, local_idx)]
    bm25_ids = [rule_parts[i].index for _, i in ranked][:MAX_RULE_PARTS]
    # BM25 + semantic (semantic_search.py) when the index can answer; the ambiguity test below
    # stays on BM25's own hits, so when the haiku pass runs does not change
    method = "bm25"
    hybrid = None
    if mode != "bm25":                      # "bm25" means keyword-only (review: it ran hybrid too)
        full = [0.0] * len(rule_parts)
        for s, i in ranked:
            full[i] = s
        import asyncio

        from app.services import semantic_search
        hybrid = await asyncio.to_thread(semantic_search.hybrid_rank, semantic_search.GUIDES, query,
                                         [p.body for p in rule_parts], full)
    if hybrid is not None:
        bm25_hit = {i for _, i in ranked}
        # BM25 hits first (in hybrid order), the semantic-only candidates after them — so that the
        # haiku picks below are merged in BEFORE those, not cut off by MAX_RULE_PARTS (review)
        order = [i for _, i in hybrid if i in bm25_hit] + [i for _, i in hybrid if i not in bm25_hit]
        semantic_only = [rule_parts[i].index for i in order if i not in bm25_hit]
        bm25_ids = [rule_parts[i].index for i in order if i in bm25_hit][:MAX_RULE_PARTS]
        method = "hybrid"
    else:
        semantic_only = []

    use_haiku = (
        mode != "bm25"
        and runner is not None
        and len(ranked) <= _AMBIGUOUS_NONZERO  # BM25 weak/ambiguous
    )
    if not use_haiku:
        return SelectionResult((bm25_ids + semantic_only)[:MAX_RULE_PARTS], method, {"nonzero": len(ranked)})

    valid = {p.index for p in rule_parts}
    prompt = _HAIKU_PROMPT.format(
        title=ticket_title,
        description=(ticket_description or "")[:2000],
        signal=(project_signal or "(none)")[:2000],
        headings=extract_headings(parts),
    )
    try:
        resp = await runner(prompt)
    except Exception:
        resp = ""
    picked = _parse_id_array(resp or "", valid)
    if picked is None:
        # haiku failed -> keep BM25 result
        return SelectionResult((bm25_ids + semantic_only)[:MAX_RULE_PARTS], f"{method}_fallback",
                               {"nonzero": len(ranked)})
    # union: BM25 hits first (ranked), then haiku-only picks, capped
    merged = list(dict.fromkeys(bm25_ids + picked + semantic_only))
    return SelectionResult(merged[:MAX_RULE_PARTS], f"{method}+haiku",
                           {"bm25": len(bm25_ids), "haiku": len(picked)})
