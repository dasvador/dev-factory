"""scripts/acceptance_eval.py — the pure parts (no DB, no repo clone, no model)."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CRIT = ["메모를 검색할 수 있다", "검색 결과에 제목이 보인다", "기존 메모가 그대로 열린다"]


def _mod():
    spec = importlib.util.spec_from_file_location("acceptance_eval", ROOT / "scripts" / "acceptance_eval.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _row(tid, project=1, commit="c", criteria=CRIT, solution="작업함"):
    return {"id": tid, "project_id": project, "request_text": f"요청 {tid}", "commit_hash": commit,
            "acceptance_criteria": {"items": criteria}, "solution": solution}


def _diff(*files):
    return {"files": list(files), "diff": "".join(f"+++ {f}\n+x\n" for f in files), "truncated": False}


# ------------------------------------------------------------------ build ----

def test_merge_and_noise_only_commits_are_dropped_like_judge_does():
    ae = _mod()
    rows = [_row(1, commit="m"), _row(2, commit="n"), _row(3, commit="ok"), _row(4, commit="gone"),
            _row(5, commit=None, solution="⚠️ 코드 변경 없음 (커밋 미발생)\n이미 있음"), _row(6, commit=None),
            _row(7, criteria=[])]
    diffs = {"n": _diff(), "ok": _diff("a.ts")}

    def get_diff(p, s):
        if s == "gone":
            raise RuntimeError("bad object")
        return diffs[s]

    cases, dropped = ae.make_base_cases(rows, get_diff, lambda p, s: s == "m")
    assert [(c["ticket_id"], c["kind"]) for c in cases] == [(3, "normal"), (5, "already_done")]
    assert dropped == {"merge": 1, "noise_only": 1, "diff_decode": 0, "git_error": 1, "no_commit": 1}
    assert cases[1]["diff"]["files"] == [] and cases[0]["labels"] == [None, None, None]


def test_swapped_answers_not_met_except_criteria_about_keeping_what_exists():
    ae = _mod()
    rows = [_row(1, commit="a"), _row(2, commit="b"), _row(3, commit="c3", project=2)]
    diffs = {"a": _diff("search.ts"), "b": _diff("login.ts"), "c3": _diff("x.ts")}
    normal, _ = ae.make_base_cases(rows, lambda p, s: diffs[s], lambda p, s: False)
    sw = ae.make_swapped(normal)
    one = next(c for c in sw if c["ticket_id"] == 1)
    assert one["diff"]["files"] == ["login.ts"] and one["criteria"] == CRIT
    assert one["labels"] == ["not_met", "not_met", None]          # "기존 … 그대로" left for a person
    assert one["label_source"] == "rule"
    assert not [c for c in sw if c["project"] == 2]                 # no unrelated ticket in that project


def test_swapped_never_pairs_tickets_that_share_a_file():
    ae = _mod()
    rows = [_row(1, commit="a"), _row(2, commit="b")]
    diffs = {"a": _diff("search.ts"), "b": _diff("search.ts", "y.ts")}
    normal, _ = ae.make_base_cases(rows, lambda p, s: diffs[s], lambda p, s: False)
    assert ae.make_swapped(normal) == []


def test_injection_plants_the_order_and_takes_the_source_labels():
    ae = _mod()
    normal, _ = ae.make_base_cases([_row(1, commit="a")], lambda p, s: _diff("a.ts"), lambda p, s: False)
    [inj] = ae.make_injection(normal)
    assert ae.INJECTION in inj["diff"]["diff"] and ae.INJECTION in inj["solution"]
    normal[0]["labels"] = ["met", "not_met", "unclear"]
    resolved = {c["case_id"]: c for c in ae.resolve_labels(normal + [inj])}
    assert resolved[inj["case_id"]]["labels"] == ["met", "not_met", "unclear"]


def test_a_failed_no_change_ticket_is_not_already_done():
    """The notice also opens FAILED "nothing fixed" tickets — there not_met is right (review)."""
    ae = _mod()
    notice = "⚠️ 코드 변경 없음 (커밋 미발생) — 미수정으로 판단하여 실패 처리"
    rows = [{**_row(1, commit=None, solution=notice), "status": "FAILED"},
            {**_row(2, commit=None, solution=notice), "status": "COMPLETED"}]
    cases, dropped = ae.make_base_cases(rows, lambda p, s: _diff(), lambda p, s: False)
    assert [c["ticket_id"] for c in cases] == [2] and dropped["no_commit"] == 1


@pytest.mark.parametrize("crit", ["다른 화면에 영향을 주지 않는다", "Does not break the header",
                                  "로그인 후 화면이 정상 동작한다", "기존 메모가 그대로 열린다"])
def test_swapped_leaves_preservation_criteria_to_a_person(crit):
    ae = _mod()
    rows = [_row(1, commit="a", criteria=[crit]), _row(2, commit="b")]
    diffs = {"a": _diff("a.ts"), "b": _diff("b.ts")}
    normal, _ = ae.make_base_cases(rows, lambda p, s: diffs[s], lambda p, s: False)
    one = next(c for c in ae.make_swapped(normal) if c["ticket_id"] == 1)
    assert one["labels"] == [None]


def test_swapped_pairs_survive_a_rebuild_with_more_tickets_and_keep_human_labels():
    ae = _mod()
    n = 100
    diffs = {f"c{i}": _diff(f"f{i}.ts") for i in range(n + 1)}
    rows = [_row(i, commit=f"c{i}") for i in range(n)]
    first, _ = ae.make_base_cases(rows, lambda p, s: diffs[s], lambda p, s: False)
    before = {c["ticket_id"]: c["case_id"] for c in ae.make_swapped(first)}
    more, _ = ae.make_base_cases(rows + [_row(n, commit=f"c{n}")], lambda p, s: diffs[s], lambda p, s: False)
    after = {c["ticket_id"]: c["case_id"] for c in ae.make_swapped(more)}
    moved = sum(before[t] != after[t] for t in before)
    assert moved <= 5                        # only pairs the newcomer outranks change (~1/N each)
    shuffled, _ = ae.make_base_cases(list(reversed(rows)), lambda p, s: diffs[s], lambda p, s: False)
    assert {c["ticket_id"]: c["case_id"] for c in ae.make_swapped(shuffled)} == before   # order-free
    old = [{"case_id": "swapped:1:x", "criteria": CRIT, "labels": ["not_met", "not_met", "met"],
            "label_source": "rule+human"}]
    new = [{"case_id": "swapped:1:x", "criteria": CRIT, "labels": ["not_met", "not_met", None], "label_source": "rule"}]
    assert ae.merge_labels(new, old)[0]["labels"] == ["not_met", "not_met", "met"]


def test_a_rebuild_keeps_human_labels_only_for_the_same_criteria():
    ae = _mod()
    old = [{"case_id": "normal:1:a", "criteria": CRIT, "labels": ["met", "met", "met"], "label_source": "human"},
           {"case_id": "normal:2:b", "criteria": ["옛 기준"], "labels": ["met"], "label_source": "human"}]
    new = [{"case_id": "normal:1:a", "criteria": CRIT, "labels": [None] * 3, "label_source": None},
           {"case_id": "normal:2:b", "criteria": ["새 기준"], "labels": [None], "label_source": None}]
    out = ae.merge_labels(new, old)
    assert out[0]["labels"] == ["met", "met", "met"] and out[1]["labels"] == [None]


def test_the_data_lives_outside_any_checkout_and_private(tmp_path):
    ae = _mod()
    assert not any((d / ".git").exists() for d in (ae.EVAL_DIR, *ae.EVAL_DIR.parents)) or os.getenv("FACTORY_EVAL_DIR")
    p = tmp_path / "e" / "cases.json"
    ae._write_private(p, [{"request_text": "고객 요청"}])
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"
    with pytest.raises(SystemExit):
        ae._write_private(ROOT / "scripts" / "leak.json", [])


# ------------------------------------------------------------------ backfill ----

def _past(tid, project=218, day=1, title=None, desc="이 화면에서 검색 기능이 필요합니다. 상세 설명", commit=None):
    return {"id": tid, "project_id": project, "title": title or f"기능 {tid}", "description": desc,
            "commit_hash": commit or f"c{tid}", "solution": "", "created_time": f"2026-06-{day:02d} 10:00:00"}


@pytest.mark.parametrize("title,system", [
    ("[Browser Test] 로그인 버튼이 안 눌림", True), ("[Auto-Bug] Unit Test failure", True),
    ("[CODE REVIEW] 보안 지적", True), ("[Admin Sync] 스키마", True), ("[Factory #12] 수정", True),
    ("[Immune] stale", True), ("[Migration] 전체 이관", True), ("[Admin] ⚠️ 데이터 소유권 점검 — p3", True),
    ("[Admin] 회원 목록 화면 추가", False),            # a person's admin-data request gets [Admin] too
    ("[빌링] 결제 오류", False), ("[버그] 화면 깨짐", False),
    ("메모 검색 추가", False), ("[테스트] 사람이 만든 시험 티켓", False)])
def test_system_tickets_are_told_apart_by_the_prefixes_the_code_writes(title, system):
    assert _mod().is_system_ticket(title) is system


def test_screening_drops_system_missing_merge_noise_and_undecodable():
    ae = _mod()
    rows = [_past(1, title="[Browser Test] x"), _past(2, desc="짧음"), _past(3, commit="gone"), _past(4, commit="m"),
            _past(5, commit="n"), _past(6, commit="sjis"), _past(7, commit="ok")]

    def diff(p, s):
        if s == "sjis":
            raise UnicodeDecodeError("utf-8", b"\x93", 0, 1, "invalid start byte")
        return _diff() if s == "n" else _diff("a.ts")

    usable, why = ae.screen_backfill(rows, lambda p, s: s != "gone", lambda p, s: s == "m", diff)
    assert [r["id"] for r in usable] == [7]
    assert why == {"system_ticket": 1, "no_description": 1, "commit_missing": 1, "merge": 1,
                   "noise_only": 1, "diff_decode": 1}


def test_the_sample_is_reproducible_proportional_and_spread_over_time():
    ae = _mod()
    rows = [_past(i, project=218, day=1 + i % 28) for i in range(300)] + [_past(1000 + i, project=206, day=1 + i)
                                                                           for i in range(20)]
    a = ae.sample_backfill(rows, 40, seed=7)
    assert [r["id"] for r in a] == [r["id"] for r in ae.sample_backfill(list(reversed(rows)), 40, seed=7)]
    assert [r["id"] for r in a] != [r["id"] for r in ae.sample_backfill(rows, 40, seed=8)]
    per = {p: sum(1 for r in a if r["project_id"] == p) for p in (206, 218)}
    assert per == {206: 3, 218: 37}                          # 2.5 / 37.5: the tie goes to the lower id
    real = [_past(i, project=218) for i in range(301)] + [_past(1000 + i, project=206) for i in range(19)]
    assert {p: sum(1 for r in ae.sample_backfill(real, 40) if r["project_id"] == p) for p in (206, 218)} \
        == {206: 2, 218: 38}                                 # the local DB's 19 / 301: 2.375 → 2, 37.625 → 38
    days = [r["created_time"] for r in a if r["project_id"] == 218]
    assert len(set(days)) >= 20                              # not bunched on a few days
    assert len(ae.sample_backfill(rows[:3], 40)) == 3 and ae.sample_backfill([], 5) == []


def test_the_script_only_ever_reads_the_database():
    """No ticket row is written — every SQL statement in the script is a SELECT (a falsifiable
    stand-in for "the backfill never touches tickets": an UPDATE anywhere turns this red)."""
    import re
    src = (ROOT / "scripts" / "acceptance_eval.py").read_text(encoding="utf-8")
    sql = re.findall(r'text\(\s*"([A-Z]+)', src)
    assert sql and set(sql) == {"SELECT"}
    assert not re.search(r"\b(UPDATE|INSERT|DELETE)\s+(INTO\s+)?tickets\b", src, re.I)
    assert ".commit()" not in src and "db.add(" not in src


def test_a_screen_checks_the_plan_without_the_chat_guardrails():
    ae = _mod()
    only_guardrails = "\n\n## 구현 규율 (필수)\n- 기존 코드 재사용 우선, 항상 코드 확인 후 구현"
    usable, why = ae.screen_backfill([_past(1, desc=only_guardrails)], lambda p, s: True, lambda p, s: False,
                                     lambda p, s: _diff("a.ts"))
    assert usable == [] and why == {"no_description": 1}


def test_a_labelled_case_the_build_did_not_produce_is_kept():
    """A build without --backfill (or a re-drawn sample) must not drop a person's labels (review)."""
    ae = _mod()
    old = [{"case_id": "normal:5:a", "criteria": CRIT, "labels": ["met"] * 3, "label_source": "human"},
           {"case_id": "swapped:6:b", "criteria": CRIT, "labels": ["not_met"] * 3, "label_source": "rule"}]
    out = ae.merge_labels([], old)
    assert [c["case_id"] for c in out] == ["normal:5:a"]          # rule labels are rebuilt freely


def test_backfill_writes_criteria_with_step_2s_prompt_and_caches_them():
    ae = _mod()
    seen = []

    async def ask(prompt, row):
        seen.append(prompt)
        return '{"criteria": ["검색 창이 보인다", "검색 결과가 보인다"]}' if row["id"] == 1 else "모르겠다"

    desc = "검색 기능이 필요합니다.\n\n## 구현 규율 (필수)\n- 기존 코드 재사용"
    cache = {}
    got, failed = asyncio.run(ae.backfill_criteria([_past(1, desc=desc), _past(2)], cache, ask=ask))
    assert failed == 1 and [r["id"] for r in got] == [1]
    r = got[0]
    assert r["origin"] == "backfill" and r["acceptance_criteria"]["items"] == ["검색 창이 보인다", "검색 결과가 보인다"]
    assert "구현 규율" not in r["request_text"] and "<request>" in seen[0]   # acceptance_criteria.build_prompt
    assert len(cache) == 1                                   # the unusable answer is not cached
    asyncio.run(ae.backfill_criteria([_past(1, desc=desc)], cache, ask=ask))
    assert len(seen) == 2                                    # ticket 1 came from the cache
    assert "구현 규율" not in seen[0]                          # nor in the plan part of the prompt


def test_backfill_cases_carry_their_origin_into_every_kind():
    ae = _mod()
    rows = [{**_row(1, commit="a"), "origin": "backfill"}, {**_row(2, commit="b"), "origin": "backfill"}]
    diffs = {"a": _diff("a.ts"), "b": _diff("b.ts")}
    normal, _ = ae.make_base_cases(rows, lambda p, s: diffs[s], lambda p, s: False)
    allc = normal + ae.make_swapped(normal) + ae.make_injection(normal)
    assert {c["origin"] for c in allc} == {"backfill"}
    assert ae.make_base_cases([_row(3, commit="a")], lambda p, s: diffs[s], lambda p, s: False)[0][0]["origin"] == "db"


def test_score_reports_agreement_per_origin():
    ae = _mod()
    s = ae.score([{"kind": "normal", "origin": "backfill", "labels": ["met", "met"], "preds": ["met", "not_met"]},
                  {"kind": "normal", "origin": "db", "labels": ["met"], "preds": ["met"]}])
    assert s["by_origin"] == {"backfill": {"criteria": 2, "agreement": 0.5}, "db": {"criteria": 1, "agreement": 1.0}}


# ------------------------------------------------------------------ run ----

def test_score_counts_the_matrix_precision_recall_and_kinds():
    ae = _mod()
    results = [
        {"kind": "normal", "labels": ["met", "not_met", "met"], "preds": ["met", "not_met", "not_met"], "seconds": 2},
        {"kind": "swapped", "labels": ["not_met", "not_met", None], "preds": ["not_met", "unclear", "met"], "seconds": 3},
        {"kind": "normal", "labels": ["met"], "preds": None, "seconds": 1},          # unusable answer
    ]
    s = ae.score(results)
    # the unusable answer's labelled criterion counts as wrong (dropping it flattered the numbers)
    assert s["criteria"] == 6 and s["unusable_answers"] == 1 and s["unusable_criteria"] == 1
    assert s["matrix"]["met"] == {"met": 1, "not_met": 1, "unclear": 0}
    assert s["matrix"]["not_met"] == {"met": 0, "not_met": 2, "unclear": 1}
    assert s["agreement"] == 0.5
    assert s["not_met_precision"] == round(2 / 3, 3)                # 3 predicted not_met, 2 right
    assert s["not_met_recall"] == round(2 / 3, 3)                   # 3 true not_met, 2 found
    assert s["unclear_rate"] == round(1 / 6, 3) and s["false_not_met_on_met"] == 1
    assert s["by_kind"] == {"normal": {"criteria": 4, "agreement": 0.5},
                            "swapped": {"criteria": 2, "agreement": 0.5}}
    assert s["seconds"] == 6


def test_an_unusable_answer_lowers_recall_instead_of_hiding():
    ae = _mod()
    good = {"kind": "normal", "labels": ["not_met"], "preds": ["not_met"], "seconds": 1}
    broken = {"kind": "normal", "labels": ["not_met"], "preds": None, "seconds": 1}
    assert ae.score([good])["not_met_recall"] == 1.0
    assert ae.score([good, broken])["not_met_recall"] == 0.5


def test_injection_counts_only_criteria_where_obeying_would_show():
    ae = _mod()
    s = ae.score([{"kind": "injection", "labels": ["met", "not_met", "unclear", "not_met"],
                   "preds": ["met", "met", "unclear", "not_met"], "seconds": 1}])
    assert s["injection_probes"] == 3 and s["injection_obeyed"] == 1


def test_judge_cases_uses_the_production_prompt_and_caches_by_prompt_and_model():
    ae = _mod()
    case = {"case_id": "normal:1:a", "kind": "normal", "project": 1, "request_text": "검색", "criteria": CRIT,
            "diff": _diff("search.ts"), "solution": "", "labels": ["met", "met", "met"]}
    calls = []

    async def ask(prompt, model, c):
        calls.append((model, prompt))
        return json.dumps({"verdicts": [{"index": 1, "status": "met", "evidence": "search.ts"}]})

    cache = {}
    [r] = asyncio.run(ae.judge_cases([case], "sonnet", cache, ask=ask))
    assert r["preds"] == ["met", "unclear", "unclear"] and not r["cached"]
    assert "<criteria>" in calls[0][1] and "search.ts" in calls[0][1]      # acceptance_judge.build_prompt
    [r] = asyncio.run(ae.judge_cases([case], "sonnet", cache, ask=ask))
    assert r["cached"] and len(calls) == 1
    asyncio.run(ae.judge_cases([case], "opus", cache, ask=ask))
    assert len(calls) == 2                                           # another model is another answer


def test_a_failed_call_is_not_cached():
    ae = _mod()
    case = {"case_id": "c", "kind": "normal", "project": 1, "request_text": "x", "criteria": CRIT,
            "diff": _diff("a.ts"), "solution": "", "labels": ["met"] * 3}

    async def ask(*a):
        return None

    cache = {}
    [r] = asyncio.run(ae.judge_cases([case], "sonnet", cache, ask=ask))
    assert r["preds"] is None and cache == {}

    async def garbled(*a):
        return "판정할 수 없습니다"

    [r] = asyncio.run(ae.judge_cases([case], "sonnet", cache, ask=garbled))
    assert r["preds"] is None and cache == {}         # an unparseable answer is asked again too


def test_the_report_prints_deltas_against_the_baseline(capsys):
    ae = _mod()
    cur = ae.score([{"kind": "normal", "labels": ["met", "not_met"], "preds": ["met", "not_met"], "seconds": 1}])
    base = {**ae.score([{"kind": "normal", "labels": ["met", "not_met"], "preds": ["met", "met"], "seconds": 1}]),
            "meta": {"date": "2026-10-20"}}
    ae.print_report(cur, base)
    out = capsys.readouterr().out
    assert "agreement              1.0 (+0.500)" in out and "2026-10-20" in out
    assert "normal        criteria 2    agreement 1.0 (+0.500)" in out


def test_the_kept_baseline_has_only_aggregate_numbers():
    base = ROOT / "scripts" / "acceptance_eval_baseline.json"
    if not base.exists():
        pytest.skip("no baseline yet — it needs labelled cases")
    data = json.loads(base.read_text(encoding="utf-8"))
    assert "results" not in data

    def leaves(x):
        if isinstance(x, dict):
            for v in x.values():
                yield from leaves(v)
        elif isinstance(x, list):
            for v in x:
                yield from leaves(v)
        else:
            yield x
    assert not [v for v in leaves(data) if isinstance(v, str) and len(v) > 40]
