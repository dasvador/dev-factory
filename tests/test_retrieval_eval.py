"""scripts/retrieval_eval.py — the pure parts (no DB, no index, no model)."""
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _mod():
    spec = importlib.util.spec_from_file_location("retrieval_eval", ROOT / "scripts" / "retrieval_eval.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_rule_names_its_source_tickets_by_hash_number():
    re_ = _mod()
    assert re_.ticket_refs("## Rule (#1848)\nlearned from #2169 and Ticket #99 — see #12345") == {1848, 2169, 12345}
    assert re_.ticket_refs("") == set()


def test_a_colour_is_not_a_ticket():
    """web_dev_guide has `color: #333;` — it made memo-app's #333 a query with a CSS block as gold."""
    re_ = _mod()
    for css in ("  color: #333;", "border: 1px solid #ddd", "배경 `#121212` 이", "background:#444",
                "fill: #555 }", "&#8212;"):
        assert re_.ticket_refs(css) == set(), css
    assert re_.ticket_refs("color rules came from #2441 and (#758)") == {2441, 758}
    assert re_.ticket_refs("(Ticket #3278; see) `Ticket #1189` #1649번에서 #2402의") == {3278, 1189, 1649, 2402}


def test_queries_lose_their_ticket_numbers():
    """A query naming another ticket its gold rule also names is found by the number."""
    re_ = _mod()
    assert re_.strip_refs("로그인 실패 (#1844 와 같은 증상) #12") == "로그인 실패 ( 와 같은 증상)"
    assert "1844" not in re_.strip_refs("see #1844")
    assert re_.strip_refs("#1649번에서 본 오류, #2402의 원인") == "번에서 본 오류, 의 원인"     # no \b before Korean


def test_a_query_the_index_cannot_answer_is_not_scored_as_mix(monkeypatch):
    """The production rankers fall back to BM25 silently; the eval must leave such a query out of
    the vector and mix rows instead of reporting BM25 under the mix name (review: run1's lesson
    mix equalled its BM25 row with no warning)."""
    re_ = _mod()
    from app.services import semantic_search as ss

    calls = []

    def fake_vector_scores(collection, query, ids, indexable=None, restrict=False):
        calls.append(query)
        return None

    monkeypatch.setattr(ss, "vector_scores", fake_vector_scores)
    parts = [SimpleNamespace(header="h", body="로그인 세션 쿠키 규칙"), SimpleNamespace(header="h", body="날짜 KST 규칙")]
    uids = [ss.unit_id(p.body) for p in parts]
    monkeypatch.setattr(re_, "guide_units", lambda: (parts, uids))
    out = re_.eval_guides([{"ticket_id": 1, "query_original": "로그인 세션", "gold_units": uids[:1]}], "original")
    assert out["bm25"]["n"] == 1 and "mix" not in out and "vector" not in out
    assert "could not answer 1 of 1" in out["note"]
    assert calls == ["로그인 세션"]           # one embedding per query: hybrid_rank reused it
    assert ss.vector_scores is fake_vector_scores    # restored after the run


def test_hit_at_k_is_any_gold_in_the_top_k():
    re_ = _mod()
    h = re_._hits(["a", "b", "c", "g"], {"g"})
    assert h == {"@1": False, "@3": False, "@10": True}
    assert re_._score([h, re_._hits(["g"], {"g"})]) == {"@1": 0.5, "@3": 0.5, "@10": 1.0}
    assert re_._score([]) == {"@1": 0.0, "@3": 0.0, "@10": 0.0}


def test_the_data_lives_outside_the_repo_and_private(tmp_path, monkeypatch):
    """Customer ticket text: never under the repo; written 0600."""
    re_ = _mod()
    assert ROOT not in re_.EVAL_DIR.parents and re_.EVAL_DIR != ROOT
    p = tmp_path / "x" / "set.json"
    re_._write_private(p, [{"q": "티켓"}])
    assert json.loads(p.read_text(encoding="utf-8")) == [{"q": "티켓"}]
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"
    (tmp_path / "repo" / ".git").mkdir(parents=True)          # any checkout, not only this one
    for leak in (ROOT / "scripts" / "leak.json", tmp_path / "repo" / "data" / "leak.json"):
        with pytest.raises(SystemExit):
            re_._write_private(leak, [{"q": "티켓"}])
        assert not leak.exists()


def test_the_kept_baseline_has_only_aggregate_numbers():
    """The committed baseline must not carry query text — only counts and rates."""
    base = ROOT / "scripts" / "retrieval_eval_baseline.json"
    data = json.loads(base.read_text(encoding="utf-8"))
    assert data["guide_rewritten"]["mix"]["n"] > 0 and "note" not in data["guide_rewritten"]

    def leaves(x):
        if isinstance(x, dict):
            for v in x.values():
                yield from leaves(v)
        elif isinstance(x, list):
            for v in x:
                yield from leaves(v)
        else:
            yield x
    long_text = [v for v in leaves(data) if isinstance(v, str) and len(v) > 120]
    assert not long_text, "the baseline carries text — keep the data in $FACTORY_EVAL_DIR"
