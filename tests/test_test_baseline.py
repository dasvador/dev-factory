"""파이프라인 Unit Test 단계의 탐지 + 실패 베이스라인 테스트.

실측 사고: 파이프라인이 `test/`·`tests/`만 보는데 우리 자신의 가이드
(`unit_test_writing_guide.md`)는 Next.js 테스트를 `src/test/`에 두라고 지시한다.
그 결과 alpha 로그에 **Unit Test 556건 전부 SKIP, PASS/FAIL 0건** — minnanocare-jp
한 곳에만 테스트 파일이 327개 쌓여 있는데도.

그렇다고 그냥 켜면 안 된다. CI가 한 번도 안 돌린 탓에 이미 썩어서 실측 **72 스위트 /
298 테스트 실패(전체 6,419)** 였다. 절대 결과로 게이트를 걸면 매 티켓마다 298건 덤프가
Auto-Bug로 나간다. 그래서 knip과 같은 베이스라인 래칫을 쓴다.
"""

import json
from pathlib import Path

import pytest

from app.services.test_baseline import (
    NPM_PLACEHOLDER_TEST,
    build_test_delta,
    build_test_summary,
    detect_test_setup,
    extract_failing_suites,
    extract_suite_failures,
)


# ── 탐지: src/test 를 못 보던 것이 사고의 원인 ────────────────────────────

def _pkg(tmp_path, scripts):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": scripts}), encoding="utf-8")


def test_nextjs_tests_in_src_test_are_detected(tmp_path):
    """실제 minnanocare 배치 — 종전 규칙(`test/`|`tests/`)으로는 영원히 SKIP 이었다."""
    (tmp_path / "src" / "test").mkdir(parents=True)
    _pkg(tmp_path, {"test": "jest", "build": "next build"})

    setup = detect_test_setup(str(tmp_path), "react")

    assert setup is not None
    assert "src/test" in setup.test_dirs


def test_node_project_without_a_test_script_is_skipped(tmp_path):
    """디렉터리만 있고 `npm test` 가 없으면 실행할 방법이 없다."""
    (tmp_path / "src" / "test").mkdir(parents=True)
    _pkg(tmp_path, {"build": "next build"})
    assert detect_test_setup(str(tmp_path), "react") is None


def test_npm_placeholder_script_is_not_a_test_suite(tmp_path):
    """`npm init` 기본값은 그냥 exit 1 이라, 켜면 모든 프로젝트가 실패로 보인다."""
    _pkg(tmp_path, {"test": NPM_PLACEHOLDER_TEST})
    assert detect_test_setup(str(tmp_path), "react") is None


def test_flutter_still_requires_root_test_dir(tmp_path):
    """`flutter test` 의 관례는 루트 `test/` 다 — 기존 동작을 바꾸지 않는다."""
    _pkg(tmp_path, {"test": "jest"})          # flutter 에선 무의미
    assert detect_test_setup(str(tmp_path), "flutter") is None
    (tmp_path / "test").mkdir()
    assert detect_test_setup(str(tmp_path), "flutter") is not None


def test_python_api_detects_tests_dir_or_root_test_files(tmp_path):
    assert detect_test_setup(str(tmp_path), "python_api") is None
    (tmp_path / "test_thing.py").write_text("x", encoding="utf-8")
    assert detect_test_setup(str(tmp_path), "python_api") is not None


# ── 파싱: 실제 러너 출력 ──────────────────────────────────────────────────

# 실제 jest 출력의 형태를 그대로 옮긴 것: 스위트당 FAIL 줄이 **2번** 나오고(라이브 리포터 +
# 최종 요약), 전부 stderr 로 간다. 실측 minnanocare: 72 스위트 / FAIL 줄 144개 / 6.9MB.
REAL_JEST = """
PASS src/test/lib/facilityCommentRepo.test.ts
FAIL src/test/redirect/queryParams.test.ts
  ● redirect › keeps query params

    expect(received).toContain(expected)

FAIL src/test/app/facilities/detail-page.test.tsx

Summary of all failing tests
FAIL src/test/redirect/queryParams.test.ts
FAIL src/test/app/facilities/detail-page.test.tsx

Test Suites: 2 failed, 1 skipped, 254 passed, 257 of 258 total
Tests:       5 failed, 12 skipped, 6108 passed, 6125 total
Time:        88.261 s
"""

REAL_PYTEST = """
=========================== short test summary info ===========================
FAILED tests/test_questions.py::TestLoadReferencedTickets::test_unknown_id_is_silently_dropped
FAILED tests/test_server_uptime.py::TestGetServerStartTime::test_returns_float
41 failed, 1300 passed, 14 skipped in 38.84s
"""


def test_parses_real_jest_output_and_dedupes_the_double_printed_lines():
    got = extract_failing_suites("react", REAL_JEST)
    assert got == ["src/test/app/facilities/detail-page.test.tsx",
                   "src/test/redirect/queryParams.test.ts"]


def test_truncated_jest_output_is_refused_not_half_parsed():
    """실측으로 걸린 함정: 출력이 6.9MB라 잘리면 FAIL 줄 일부만 남는다.

    그 부분집합으로 베이스라인을 쓰면, 다음 실행의 *다른* 부분집합이 통째로
    '신규 회귀'로 보인다. 요약이 선언한 개수와 안 맞으면 파싱을 포기해야 한다.
    """
    truncated = REAL_JEST.replace("FAIL src/test/app/facilities/detail-page.test.tsx", "", 2)
    assert extract_failing_suites("react", truncated) is None


def test_missing_totals_line_is_refused():
    """요약 줄 자체가 잘려나간 경우 — 몇 개를 놓쳤는지조차 알 수 없다."""
    no_totals = REAL_JEST.split("Test Suites:")[0]
    assert extract_failing_suites("react", no_totals) is None


def test_parses_real_pytest_output():
    got = extract_failing_suites("python_api", REAL_PYTEST)
    assert got == ["tests/test_questions.py", "tests/test_server_uptime.py"]


# 실제 all-green jest 출력. ⚠️ `0 failed` 가 아니라 **"failed" 라는 단어 자체가 없다** —
# jest 가 그 줄을 `(suitesFailed ? f'{n} failed, ' : '')` 로 만들기 때문이다.
# alpha 서버 실측(`npx jest --ci <한 파일>`)을 그대로 옮겼다.
REAL_JEST_GREEN = """
PASS src/test/lib/facilityCommentRepo.test.ts

Test Suites: 1 passed, 1 total
Tests:       24 passed, 24 total
"""


def test_real_green_jest_run_is_an_empty_set_not_unparseable():
    """이걸 놓치면 기능이 가장 지켜야 할 집단에서 통째로 꺼진다.

    green 실행을 '파싱 불가'로 보면 베이스라인 파일이 영영 안 생기고, 그러면 첫 회귀가
    `first_run` 으로 들어와 아무 flag 없이 베이스라인에 흡수된다. 두 번째부터는
    'backlog' 라 영영 안 잡힌다 — 테스트가 건강한 프로젝트에서만 무력화된다.
    """
    assert extract_failing_suites("react", REAL_JEST_GREEN) == []


def test_green_then_regression_is_caught():
    """green → 베이스라인([]) → 다음 실행의 실패는 first_run 이 아니라 회귀여야 한다."""
    base = extract_failing_suites("react", REAL_JEST_GREEN)
    assert base == []
    later = extract_failing_suites("react", REAL_JEST)
    delta = build_test_delta(later, base, first_run=False)
    assert delta.regressed is True
    assert len(delta.new) == 2


def test_unparseable_output_returns_none_so_the_caller_falls_back():
    """오해한 파싱으로 베이스라인을 쓰면 진짜 실패를 조용히 덮는다 — 그게 최악이다."""
    assert extract_failing_suites("react", "something went very wrong\n") is None
    assert extract_failing_suites("react", "") is None
    assert extract_failing_suites("flutter", REAL_JEST) is None   # 미지원 → 기존 동작 유지


# ── 델타: 오늘의 회귀만 잡고 백로그는 남긴다 ─────────────────────────────

def test_first_run_flags_nothing_and_records_the_backlog():
    d = build_test_delta(["a.ts", "b.ts"], [], first_run=True)
    assert d.regressed is False and d.backlog == 2 and d.first_run is True


def test_only_new_failures_are_regressions():
    d = build_test_delta(["a.ts", "b.ts", "c.ts"], ["a.ts", "b.ts"])
    assert d.new == ["c.ts"]
    assert d.backlog == 2
    assert d.regressed is True


def test_unchanged_backlog_is_not_a_regression():
    """298건 백로그가 그대로면 이 티켓은 통과해야 한다 — 이게 이 기능의 핵심이다."""
    backlog = [f"src/test/x{i}.test.ts" for i in range(72)]
    d = build_test_delta(backlog, backlog)
    assert d.regressed is False and d.new == [] and d.backlog == 72


def test_fixed_suites_are_reported_and_leave_the_baseline():
    d = build_test_delta(["a.ts"], ["a.ts", "b.ts"])
    assert d.fixed == ["b.ts"] and d.regressed is False


def test_summary_lines():
    assert "baseline established" in build_test_summary(
        build_test_delta(["a"], [], first_run=True))
    assert build_test_summary(build_test_delta(["a"], ["a"])).startswith("Unit Test: PASS")
    s = build_test_summary(build_test_delta(["a", "b"], ["a"]))
    assert s.startswith("Unit Test: FAIL") and "b" in s
    # 파싱 실패 시의 폴백 표기
    assert build_test_summary(None, raw_ok=True) == "Unit Test: PASS"
    assert build_test_summary(None, raw_ok=False) == "Unit Test: FAIL"
    assert build_test_summary(None) == "Unit Test: SKIP"


@pytest.mark.parametrize("script,should_run", [
    # 조직 실측(2026-07-28): jest ×4, vitest ×2, watch 플래그 ×0.
    # 즉 이 가드는 예방적이며, 그래서 오탐(=false skip)이 더 비싸다.
    ("jest", True),
    ("vitest run", True),
    ("jest --ci", True),
    ("jest --watch", False),
    ("jest --watchAll", False),
    ("vitest --watch", False),
    # ⚠️ 경계: watch 를 **끄는** 표기. CRA/Next.js 계열 CI 스크립트의 표준형이라
    # 이걸 SKIP 하면 그 프로젝트에서 기능이 통째로 꺼지고 로그엔
    # "no runnable test setup detected" 만 남는다 — green-jest 버그와 같은 실패 모양.
    ("jest --watchAll=false", True),
    ("jest --watch=false", True),
    ("react-scripts test --watchAll=false", True),
])
def test_only_watch_ON_is_skipped(tmp_path, script, should_run):
    _pkg(tmp_path, {"test": script})
    got = detect_test_setup(str(tmp_path), "react")
    assert (got is not None) is should_run, f"{script!r} -> {got}"


NOISY_JEST = """
console.log
  Test Suites: something a test printed

FAIL src/test/a.test.ts
FAIL src/test/a.test.ts

Test Suites: 1 failed, 253 passed, 254 total
"""


def test_totals_line_uses_the_last_match_not_the_first():
    """테스트가 `Test Suites:` 를 그냥 출력할 수도 있다 — 최종 요약은 항상 마지막이다.

    옛 정규식은 실패 개수를 요구해서 그런 줄을 그냥 지나쳤지만, 지금은 아무
    `Test Suites:` 줄이나 잡히므로 첫 매치를 쓰면 want=0 이 되어 멀쩡한 실행이
    '개수 불일치'로 거부된다.
    """
    assert extract_failing_suites("react", NOISY_JEST) == ["src/test/a.test.ts"]


def test_skipped_suites_do_not_look_like_a_partial_run():
    """실측: 완주한 minnanocare 실행도 `326 of 327 total` 을 찍는다(스킵 1건).

    'N of M' 을 부분 실행 신호로 보고 거부하면, 이 기능을 만든 바로 그 프로젝트에서
    파싱이 항상 None 이 되어 기능이 꺼진다.
    """
    real = (
        "FAIL src/test/a.test.ts\n"
        "Test Suites: 1 failed, 1 skipped, 254 passed, 326 of 327 total\n"
    )
    assert extract_failing_suites("react", real) == ["src/test/a.test.ts"]


# ── 귀속: 델타는 "무엇이 깨졌나"지 "누가 깼나"가 아니다 ──────────────────────
#
# 2026-08-06 사고. #80 dev → #70 main 머지(1,286커밋) 직후 첫 티켓 #3209 가 파이프라인을
# 돌자, 머지 전 LP 전용 트리에서 뜬 20건짜리 베이스라인 탓에 머지가 데려온 부채가 전부
# NEW 로 계산됐다 — 51건 보고, 그중 **50건이 상속**이고 1건만 진짜. 그 결과 만들어진
# [Auto-Bug] #3210 은 prod 트랙 브랜치에서 51건을 고치라는 지시였고, 열린 auto-bug 가
# 배포를 미루므로 원 티켓 커밋까지 22분간 dev 에 못 나갔다.

from app.services.test_baseline import (  # noqa: E402
    MASS_REGRESSION_CAP,
    build_unattributed_summary,
    classify_attribution,
    find_foreign_commits,
    history_contains,
    pipeline_commit_ticket_id,
)




# 아래 문자열은 **전부 minnanocare-jp 실제 커밋 제목**이다(2026-08-06 측정).
# 1차 구현은 `[Ticket #N]` 대괄호 형식만 알았고, 그 결과 구조/문서 캐시 커밋
# (`Update … (Ticket #N)`)이 남의 커밋으로 읽혀 **회귀가 조용히 면죄**됐다. 실측 300커밋
# 기준 그 커밋을 동반하는 티켓이 main 73/167(44%) · dev 90/163(55%) — 티켓 절반가량이다.
# 테스트가 지어낸 형식을 검증하고 있었기 때문에 초록인 채로 지나갔다.

TICKET_3209 = "[Ticket #3209] LP 로그인 진입점 복구 — ログイン 링크 노출 + 준비중 모달 인터셉트 해제(로그인만)"
TICKET_3208 = "[Ticket #3208] minnanocare-jp 웹: '무료로 시작하기' 버튼 레이블을 '事前登録する'로 변경 및 로그인 버튼 숨김 처리"
CACHE_3209 = "Update project structure and development documents (Ticket #3209)"
MERGE_PR = "Merge pull request #14 from WooDangTT/main_copy"
CLEANUP = "정리: dev→main 승격 전 리허설 유입 파일 제거"
MERGE_RANGE = "origin/main 머지 (#3198~#3208)"
HAND_FIX = "fix(assessment-pdf): 原本の印字文言・選択肢を印刷シート側で忠実に再現する"


def _log(*subjects):
    """git log --format=%H%x1f%s 를 흉내낸다(최신순)."""
    return [(f"{i:040x}", s) for i, s in enumerate(subjects)]


# ── 인식기: 팩토리가 쓴 커밋을 하나도 놓치면 안 된다 ─────────────────────────

def test_recognizer_knows_every_shape_measured_in_the_corpus():
    """실측 600커밋에 나온 형식 전부. 하나라도 놓치면 그만큼이 조용히 면죄된다."""
    assert pipeline_commit_ticket_id(TICKET_3209) == 3209
    assert pipeline_commit_ticket_id(CACHE_3209) == 3209          # 1차 구현이 놓친 형식
    assert pipeline_commit_ticket_id("[Ticket #2965] 제목 (retry)") == 2965
    # AI 자가 커밋(#2612) — 팩토리 형식은 아니지만 파이프라인이 측정하는 커밋이다
    assert pipeline_commit_ticket_id("Update project_structure.md for Ticket #2612") == 2612


def test_recognizer_resolves_a_subject_to_its_own_ticket():
    """제목이 두 티켓을 언급하면 자기 것(맨 앞 대괄호)이 이긴다."""
    assert pipeline_commit_ticket_id("[Ticket #3211] Ticket #3209 회귀 정정") == 3211


def test_recognizer_rejects_commits_no_pipeline_produced():
    for subject in (MERGE_PR, CLEANUP, MERGE_RANGE, HAND_FIX, ""):
        assert pipeline_commit_ticket_id(subject) is None, subject


# ── 귀속 판정 ────────────────────────────────────────────────────────────────

def test_merge_commits_since_last_run_are_foreign():
    """실제 #3209 배치 — 자기 커밋 아래에 머지 3건, 그 아래가 직전 파이프라인 실행."""
    entries = _log(TICKET_3209, MERGE_PR, CLEANUP, MERGE_RANGE, TICKET_3208)

    assert find_foreign_commits(entries, 3209) == [MERGE_PR, CLEANUP, MERGE_RANGE]


def test_cache_commit_does_not_absolve_its_own_ticket():
    """🔴 회귀 방지: 구조/문서 캐시 커밋은 **이 티켓이 만든 것**이라 남의 커밋이 아니다.

    이게 깨지면 티켓 절반가량이 진짜 회귀를 안고도 무죄가 된다(main 44% · dev 55%).
    캐시 커밋은 본 커밋 **뒤에** 푸시되므로 파이프라인이 클론할 때 HEAD 에 있다.
    """
    entries = _log(CACHE_3209, TICKET_3209, TICKET_3208)

    assert find_foreign_commits(entries, 3209) == []


def test_cache_commit_at_head_still_sees_a_real_merge_below():
    """캐시 커밋을 건너뛰되, 그 아래 진짜 혼입은 계속 보여야 한다(반대로 과잉수정 방지)."""
    entries = _log(CACHE_3209, TICKET_3209, MERGE_PR, TICKET_3208)

    assert find_foreign_commits(entries, 3209) == [MERGE_PR]


def test_previous_tickets_cache_commit_ends_the_walk():
    """직전 실행의 표식이 캐시 커밋 형식일 수도 있다 — 거기서 멈춰야 한다."""
    entries = _log(TICKET_3209, MERGE_PR, "Update project structure (Ticket #3208)")

    assert find_foreign_commits(entries, 3209) == [MERGE_PR]


def test_ai_self_commit_is_anchored_by_hash_not_by_message():
    """AI 가 스스로 커밋하면 제목이 제멋대로다(실측 #2798 = `Fix: … (#2798)`).

    표식이 없으니 메시지만으로는 남의 커밋과 구분할 수 없다. 실행기가 기록한 커밋 해시로
    앵커를 잡는다 — 없으면 자기 커밋이 자기를 면죄한다.
    """
    entries = _log("Fix: 로그인 리다이렉트 정리 (#2798)", TICKET_3208)
    own = entries[0][0]

    assert find_foreign_commits(entries, 2798, head_commit=own) == []
    assert find_foreign_commits(entries, 2798) == ["Fix: 로그인 리다이렉트 정리 (#2798)"]  # 앵커 없으면 못 본다


def test_clean_run_has_no_foreign_commits():
    entries = _log("[Ticket #3211] [Test Fix] coming-soon-modal 테스트 6건", TICKET_3209)

    assert find_foreign_commits(entries, 3211) == []


def test_validation_commit_counts_as_the_tickets_own():
    """가이드 검증은 별도 커밋으로 나간다 — 자기 티켓 커밋이 여럿일 수 있다."""
    entries = _log("[Ticket #3211] 테스트 정정 (retry)", "[Ticket #3211] 테스트 정정", TICKET_3209)

    assert find_foreign_commits(entries, 3211) == []


def test_exhausted_history_is_unknown_not_clean():
    """클론이 --depth=10 이라 직전 실행이 안 보일 수 있다. '깨끗함'으로 읽으면 안 된다."""
    entries = _log(TICKET_3209, HAND_FIX)

    assert find_foreign_commits(entries, 3209) is None


def test_foreign_commit_blocks_attribution_regardless_of_volume():
    """머지와 함께 온 1건짜리 회귀도 이 티켓 것이 아니다 — 커밋 검사는 물량에 안 걸린다."""
    verdict = classify_attribution(1, [MERGE_PR])

    assert verdict.attributable is False
    # 문구는 「측정되지 않았다」여야 한다 — 앵커 도입 뒤로 여기 걸리는 것 대부분이
    # **팩토리가 만든** 다른 티켓의 커밋이라, 「파이프라인이 만들지 않았다」는 읽는 사람을
    # 없는 사람·머지를 찾으러 보낸다.
    assert "without being measured" in verdict.reason
    assert "not produced by the pipeline" not in verdict.reason


# ── 앵커: 「표식이 있다」와 「측정됐다」는 다른 사실이다 ──────────────────────
#
# 2026-08-23~30 실측. CI 워커가 큐가 빈 프로젝트에만 파이프라인을 열어서, 연속 등록 중에는
# 커밋이 측정 없이 들어가고 다음에 도는 실행이 그걸 전부 물려받았다(p70 실행률 77% ·
# p71 56%, 한 실행 최대 11티켓). 아래 두 제목은 그 사고의 실제 커밋이다.

TICKET_3722 = "[Ticket #3722] 서비스 전체 <button> 요소를 공통 Button 컴포넌트로 교체"
TICKET_3723 = "[Ticket #3723] 홈화면 최근 문서 섹션을 테이블형 행 레이아웃으로 변경"
TICKET_3721 = "[Ticket #3721] 공통 Button 컴포넌트 신규 추가"


def test_an_unmeasured_factory_commit_is_not_this_tickets():
    """🔴 이 PR 의 핵심. #3722 는 파이프라인을 못 돌았고, 그 파손이 #3723 에 청구됐다.

    표식 폴백은 #3722 에서 멈춰 「깨끗함」을 답한다 — 잡으려던 바로 그 경우에서 침묵한다.
    앵커(직전에 실제로 측정한 커밋 = #3721)를 주면 사이의 #3722 가 보인다.
    """
    entries = _log(TICKET_3723, TICKET_3722, TICKET_3721)
    anchor = entries[2][0]

    assert find_foreign_commits(entries, 3723) == []                      # 표식만 보면 무죄
    assert find_foreign_commits(
        entries, 3723, last_measured_commit=anchor
    ) == [TICKET_3722]                                                    # 앵커가 잡는다


def test_the_anchor_still_lets_a_clean_run_through():
    """직전 측정 커밋이 바로 아래면 사이에 아무것도 없다 — 무고한 티켓을 막지 않는다."""
    entries = _log(TICKET_3723, TICKET_3721)
    anchor = entries[1][0]

    assert find_foreign_commits(entries, 3723, last_measured_commit=anchor) == []


def test_the_anchor_does_not_swallow_the_tickets_own_commits():
    """자기 캐시/검증 커밋은 여전히 자기 것이다 — 앵커가 그 규칙을 덮어쓰면 안 된다."""
    entries = _log(CACHE_3209, TICKET_3209, TICKET_3208)
    anchor = entries[2][0]

    assert find_foreign_commits(entries, 3209, last_measured_commit=anchor) == []


def test_an_anchor_outside_the_window_is_unknown_not_clean():
    """--depth=10 클론이라 앵커가 안 보일 수 있다. 그건 '기권'이지 '무죄'가 아니다."""
    entries = _log(TICKET_3723, TICKET_3722, TICKET_3721)

    assert find_foreign_commits(
        entries, 3723, last_measured_commit="f" * 40
    ) is None


def test_history_contains_separates_the_two_reasons_for_none():
    """None 이 「창이 좁다」인지 「직전 실행이 없다」인지 갈라야 깊이를 만질지 알 수 있다."""
    entries = _log(TICKET_3723, TICKET_3722, TICKET_3721)

    assert history_contains(entries, entries[2][0]) is True
    assert history_contains(entries, entries[2][0][:8]) is True   # 약어 해시도 같은 커밋
    assert history_contains(entries, "f" * 40) is False
    assert history_contains(entries, None) is False


def test_mass_regression_is_capped_even_without_foreign_commits():
    """커밋 판정이 기권(None)해도 물량 백스톱이 남는다 — 사고 당시 실측 51건."""
    verdict = classify_attribution(51, None)

    assert verdict.attributable is False
    assert str(MASS_REGRESSION_CAP) in verdict.reason


def test_measured_normal_volumes_still_file_a_ticket():
    """실측 코퍼스: 파싱 가능한 29건이 N=1 23건, N=2 5건. 상한이 이걸 건드리면 안 된다."""
    for n in (1, 2, MASS_REGRESSION_CAP):
        assert classify_attribution(n, []).attributable is True, n


def test_no_regression_is_trivially_attributable():
    assert classify_attribution(0, [MERGE_PR]).attributable is True


def test_unattributed_summary_states_the_count_and_the_absorption():
    """베이스라인은 그대로 전진하므로, 흡수됐다는 사실이 보이는 곳은 이 줄뿐이다."""
    delta = build_test_delta(
        [f"src/test/s{i}.test.ts" for i in range(51)], ["src/test/old.test.ts"]
    )
    verdict = classify_attribution(len(delta.new), [MERGE_PR])

    summary = build_unattributed_summary(delta, verdict)

    assert "51 new failing suite(s) NOT attributed" in summary
    assert "no bug ticket filed" in summary
    assert MERGE_PR in summary
    assert "absorbed into baseline" in summary
    assert "and 31 more" in summary  # 20건만 나열


def test_corpus_replay_does_not_absolve_a_plain_ticket_run():
    """🔴 거짓 면죄 방향 재생 — 리뷰 요청 사항.

    minnanocare-jp 실제 이력 300커밋씩 두 브랜치를 티켓별로 재생하면, 대괄호 형식만 알던
    1차 구현은 **main 115/166(69%) · dev 129/162(80%)** 를 "혼입 있음"으로 면죄했다.
    거의 전부가 팩토리 자신이 쓴 `Update … (Ticket #N)` 캐시 커밋 — 심지어 **그 티켓 자신의
    것** — 을 남의 커밋으로 읽은 결과다. 아래는 그 배치를 압축한 것이다.
    """
    entries = _log(
        "Update project structure and development documents (Ticket #2636)",
        "[Ticket #2636] 시설 검색 결과 정렬",
        "Update project structure (Ticket #2635)",
        "[Ticket #2635] search_blob 정규화",
    )

    assert find_foreign_commits(entries, 2636) == []


def test_corpus_replay_still_catches_the_real_thing():
    """같은 재생에서 진짜 혼입(사람 커밋·머지)은 계속 잡혀야 한다 — 과잉수정 방지."""
    entries = _log(
        "Update project structure (Ticket #2799)",
        "[Ticket #2799] 후속 작업",
        "Merge branch 'main' into main_copy",
        "로그아웃을 풀 내비게이션으로 변경 — 모든 페이지에서 홈 LP 이미지 누락 근본 수정",
        "chore(structure): project_structure.md 압축 (106,475 -> 22,192자)",
        "[Ticket #2798] 이전 티켓",
    )

    assert find_foreign_commits(entries, 2799) == [
        "Merge branch 'main' into main_copy",
        "로그아웃을 풀 내비게이션으로 변경 — 모든 페이지에서 홈 LP 이미지 누락 근본 수정",
        "chore(structure): project_structure.md 압축 (106,475 -> 22,192자)",
    ]


# 활성 web 프로젝트 16개의 **현재 브랜치 상태**(2026-08-06 실측). 각 항목은 "다음 티켓이
# 도는 순간 최신 티켓 커밋 위에 놓여 있을 커밋"이다. 리뷰 지적대로, 블로커는 가정이 아니라
# 지금 이 프로젝트들이 처한 상태였다.
LIVE_PROJECT_HEADS = [
    # (프로젝트, 최신 티켓 커밋 위의 커밋, 팩토리가 만든 것인가)
    ("#24 금융 계산기", "Update project structure (Ticket #1358)", True),
    ("#78 VoiceScript", "Update project structure (Ticket #1642)", True),
    ("#83 케어브릿지", "Update project structure and development documents (Ticket #2442)", True),
    ("#89 메일투두", "Update project structure (Ticket #2700)", True),
    ("#92 포토카드 마켓", "Update project structure (Ticket #3167)", True),
    ("#56 care_facility_hr", "chore: add public /api/health warm-up route (initDb)", False),
    ("#64 AI Rescue", "chore: 봇 자동 커밋 - 사용자가 ALB 문제를 해결했다고 하며", False),
    ("#75 wedding_budget", "Merge branch 'project_75' of https://github.com/WooDangTT/...", False),
    ("#80 minnanocare-jp-dev", "Merge pull request #13 from WooDangTT/fix-assessment-pdf-fidelity", False),
    ("#82 minnanocare-merge-test", "정리: dev→main 승격 전 리허설 유입 파일 제거", False),
]


@pytest.mark.parametrize("label,subject,factory_made", LIVE_PROJECT_HEADS)
def test_live_project_heads_are_classified_correctly(label, subject, factory_made):
    """실측 상태 재생 — 팩토리 aux 커밋 5건은 구제되고, 진짜 혼입 5건은 계속 잡힌다.

    1차 구현은 이 10건을 **전부** 남의 커밋으로 읽어 다음 티켓을 즉시 면죄했다.
    `if foreign:` 이 상한보다 먼저 평가되므로 1건짜리 회귀도 auto-bug 없이 흡수된다.
    """
    entries = _log("[Ticket #999999] 다음 티켓", subject, "[Ticket #900000] 직전 실행")

    foreign = find_foreign_commits(entries, 999999)

    assert foreign == ([] if factory_made else [subject]), label


# ---------------- Auto-Bug 본문의 러너 출력 발췌 (실제 등록본 fixture) ----------------
#
# 이 절이 잠그는 것: Auto-Bug 본문이 **범인 스위트의 출력**을 담는가.
#
# 실측(라이브 DB, `[NEW failing suites]` + `[runner output]` 을 모두 가진 78건): 종전 구현
# (꼬리 4000자)이 NEW 스위트의 출력을 담은 것은 **24건(31%)** 뿐이고, baseline 백로그가
# 20 → 60건대로 커진 뒤로는 **48건 중 3건(6%)** 이다. 수정 티켓은 워크스페이스에
# `node_modules` 가 없어 jest 를 못 돌리므로 그 본문이 **유일한 증거**다.

_RUNNER_FIXTURES = Path(__file__).parent / "fixtures" / "unit_test_runner_output"


def _runner_fixture(ticket_id):
    manifest = json.loads((_RUNNER_FIXTURES / "manifest.json").read_text(encoding="utf-8"))
    text = (_RUNNER_FIXTURES / f"{ticket_id}.txt").read_text(encoding="utf-8")
    return text, manifest[str(ticket_id)]["new_failing_suites"]


def test_the_excerpt_keeps_the_new_suites_and_drops_the_backlog():
    """🔴 핵심 — #2883 원문에는 FAIL 블록이 4개 있고 그중 2개만 NEW 다.

    종전 구현(꼬리 4000자)은 "무엇이 끝에 있었나"로 골랐다. 이제 이름으로 고른다.
    """
    output, new = _runner_fixture(2883)
    assert len(new) == 2

    focused = extract_suite_failures("react", output, new)

    assert focused is not None
    for suite in new:
        assert suite in focused, suite
    # 기존(baseline) 스위트는 들어오면 안 된다 — 그게 이 함수의 존재 이유다.
    assert "src/test/api/patients.test.ts" not in focused
    assert "src/test/design-tokens.test.ts" not in focused
    # 요약 경계 클램프(`start < summary_at < end`)가 없으면 **마지막 블록이 실행 요약까지
    # 삼킨다** — 실측 +422자(2883: 1,658 → 2,080 / 3077: 1,764 → 2,186). 틀린 증거는
    # 아니지만 `NEW suites only` 라벨과 어긋나고 4,000자 예산을 먹는다. 그 클램프는 예외
    # 처리가 아니라 **매 실행 발화하는 경로**다 — 이 코퍼스에서 `Test Suites:` 는 78/78
    # 항상 존재하고 언제나 마지막 FAIL 블록 안쪽에 온다.
    assert "Test Suites:" not in focused


def test_the_excerpt_carries_the_actual_assertion_not_just_the_header():
    """이름만 담고 스택을 빠뜨리면 종전과 다를 게 없다."""
    output, new = _runner_fixture(2883)

    focused = extract_suite_failures("react", output, new)

    assert "●" in focused, "jest 실패 상세 마커가 없다 = 헤더만 담았다"
    assert len(focused) > 200


def test_it_returns_none_when_the_new_suite_is_absent_from_the_output():
    """🔴 폴백 — 이 PR 을 낳은 #3820. NEW 는 `crmTemplate` 인데 이 창에는
    `members-audit`(기존 실패)밖에 없다. 억지로 무언가를 돌려주면 **틀린 증거를 쥐어주는**
    종전 동작 그대로다. `None` 이 옳은 답이고, 호출부가 꼬리를 붙이되 경고를 적는다."""
    output, new = _runner_fixture(3820)
    assert new == ["src/test/lib/crmTemplate.test.ts"]

    assert extract_suite_failures("react", output, new) is None


def test_it_returns_none_when_none_of_several_new_suites_are_present():
    output, new = _runner_fixture(3803)
    assert len(new) == 4

    assert extract_suite_failures("react", output, new) is None


def test_all_new_suites_present_are_all_returned():
    output, new = _runner_fixture(3077)

    focused = extract_suite_failures("react", output, new)

    assert focused is not None
    for suite in new:
        assert suite in focused, suite


def test_the_corpus_colours_the_bodies_but_not_the_headers():
    """⚠️ **측정 결과를 그대로 적는다** — 처음엔 "fixture 가 색이 켜진 원문이니 ANSI 처리가
    난점"이라고 썼는데, 실제로 세어 보니 **헤더 줄에는 ANSI 가 하나도 없다**(4개 표본,
    FAIL 줄 8개 중 0개). 색은 어써션 본문(`[90m361 |[0m` 등)에만 붙는다.

    그러니 아래 `test_ansi_headers_are_tolerated_if_colours_are_ever_enabled` 는 코퍼스
    사실이 아니라 **가드**다. 둘을 구분해 적지 않으면 다음 사람이 "실측으로 필요했다"고
    잘못 읽는다.
    """
    output, _ = _runner_fixture(2883)
    fail_lines = [l for l in output.splitlines() if "FAIL" in l]
    assert fail_lines, "표본에 FAIL 줄이 없다"
    assert not any("\x1b[" in l for l in fail_lines), "코퍼스 사실이 바뀌었다 — 위 주석 갱신 필요"
    assert "\x1b[" in output, "본문의 색까지 사라졌다면 표본이 가공된 것이다"


def test_the_header_pattern_matches_what_the_pipeline_actually_gets():
    """색이 꺼진 형태(파이프라인이 `CI=1`·비-TTY 로 받는 실제 모양)를 잠근다.

    ⚠️ 헤더 정규식의 ANSI 허용은 `_JEST_FAIL` 과 **관용구를 맞춘 것**이지 검증된 방어가
    아니다 — 위 테스트가 재는 대로 코퍼스 헤더에는 색이 없고, jest 가 실제로 칠하는 형태
    (`\\x1b[7m\\x1b[1m\\x1b[31m FAIL \\x1b[39m…`)는 `FAIL` 뒤에 공백이 아니라 이스케이프가
    와서 **이 패턴으로도 안 맞는다**(`_JEST_FAIL` 도 같다). 색을 켜고 쓸 일이 생기면 두
    정규식을 **함께** 고쳐야 하고, 그때 이 주석이 출발점이다.
    """
    focused = extract_suite_failures(
        "react", "FAIL src/test/a.test.ts\n  ● 상세\nTest Suites: 1 failed, 1 total",
        ["src/test/a.test.ts"])

    assert "상세" in focused


def test_the_excerpt_respects_its_budget_and_says_it_truncated():
    """조용히 자르면 뒤를 '없음'으로 읽는다 — 이 함수가 고치려는 병 그 자체다."""
    output, new = _runner_fixture(2883)

    focused = extract_suite_failures("react", output, new, budget=300)

    assert len(focused) < 500
    assert "생략" in focused


def test_non_jest_frameworks_are_left_alone():
    """pytest 는 블록 구획이 달라 같은 규칙이 안 통한다. `None` → 동작 불변."""
    output, new = _runner_fixture(2883)

    assert extract_suite_failures("python_api", output, new) is None
    assert extract_suite_failures("flutter", output, new) is None


def test_empty_inputs_do_not_raise():
    assert extract_suite_failures("react", "", ["a.test.ts"]) is None
    assert extract_suite_failures("react", "FAIL a.test.ts", []) is None


def test_a_header_only_block_is_still_preferred_over_the_tail():
    """헤더만 있고 상세가 없는 블록도 돌려준다.

    쓸모는 적지만 **틀리지는 않다**. 꼬리 폴백은 남의 스위트 스택이라 적극적으로 오도하므로,
    「맞지만 빈약한 것」이 「그럴듯하지만 틀린 것」보다 낫다. jest 는 실패 스위트마다 상세를
    찍으므로 운영에서 이 모양이 나오는 것은 캡처가 잘렸을 때뿐이다.
    """
    output = "\n".join([
        "FAIL src/test/culprit.test.ts",
        "FAIL src/test/backlog.test.ts",
        "  ● 기존 실패 상세",
        "Test Suites: 2 failed, 200 passed, 202 total",
    ])

    focused = extract_suite_failures("react", output, ["src/test/culprit.test.ts"])

    assert focused == "FAIL src/test/culprit.test.ts"
    assert "기존 실패 상세" not in focused


def test_the_longer_of_the_two_headers_wins():
    """jest 는 `FAIL <path>` 를 스위트마다 두 번 찍고(라이브 리포터 + 최종 요약) 상세는
    한쪽에만 붙는다. 「먼저 만난 것」도 「나중 것」도 아니고 **상세가 붙은 쪽**을 골라야 한다.

    ⚠️ **이 표본은 합성이다.** 이 저장소의 fixture 규율(`입력은 지어내지 않는다`)에 대한
    의도된 예외이고, 이유는 실물을 구할 수 없기 때문이다 — 동결한 4개 표본에는 중복 헤더가
    **하나도 없고**(스위트당 1회) 라이브 `[runner output]` 전량으로 넓혀도 FAIL 스위트 출현
    65건 중 **중복 0건**이다. 꼬리 4000자 창에는 두 번 중 한 번만 살아남기 때문이다.
    중복이 실재한다는 근거는 전체 스트림 실측이다(`extract_failing_suites` 주석:
    `144 lines for 72 suites`).

    ⚠️ **양쪽을 다 잠근다.** 상세를 둘째 헤더에만 두면 「더 긴 쪽」과 「나중 쪽」이 같은
    답을 내서, 규칙을 `if True:`(나중 것이 이긴다)로 바꿔도 초록이었다(실측: 109 passed).
    """
    detail_second = "\n".join([
        "FAIL src/test/a.test.ts",          # 요약용 반복(상세 없음)
        "FAIL src/test/a.test.ts",
        "  ● 진짜 상세",
        "    at Object.toBe (src/test/a.test.ts:12:20)",
        "Test Suites: 1 failed, 1 total",
    ])
    # 상세가 **첫째** 헤더에 붙는 경우 — 나중 것으로 덮어쓰면 빈 헤더를 집는다.
    detail_first = "\n".join([
        "FAIL src/test/a.test.ts",
        "  ● 진짜 상세",
        "    at Object.toBe (src/test/a.test.ts:12:20)",
        "FAIL src/test/a.test.ts",          # 요약용 반복(상세 없음)
        "Test Suites: 1 failed, 1 total",
    ])

    for output in (detail_second, detail_first):
        assert "진짜 상세" in extract_suite_failures(
            "react", output, ["src/test/a.test.ts"])


# ── ts_app: vitest per workspace (2026-11-06, ts-trial-notes #99787) ─────────────────
# Real output, stdout and stderr frozen apart (fixtures/vitest_runner_output/README.md).

_VITEST = Path(__file__).parent / "fixtures" / "vitest_runner_output"
_VT_OUT = (_VITEST / "ts_trial_notes.stdout").read_text(encoding="utf-8").strip()
_VT_ERR = (_VITEST / "ts_trial_notes.stderr").read_text(encoding="utf-8").strip()
_VT_FAILING = ["api/test/auth.test.ts", "api/test/memos.test.ts"]


def test_ts_app_reads_the_pipelines_raw_output():
    # what `_run_step` stores as raw_output: stdout then stderr, unfiltered
    assert extract_failing_suites("ts_app", f"{_VT_OUT}\n{_VT_ERR}") == _VT_FAILING
    assert extract_failing_suites("ts_app", _VT_OUT) == _VT_FAILING      # the FAIL lines are not needed


def test_ts_app_the_filtered_failure_output_is_not_enough():
    # the failure path's `output` keeps only keyword lines of stdout — headers and RUN are gone,
    # so the pipeline must hand the parser raw_output (review repro: None on every failing run)
    kw = ["Error:", "error:", "ERROR", "FAIL", "fail", "Expected:", "Actual:", "Which:", "Some tests failed", "Exception"]
    filtered = "\n".join(l for l in _VT_OUT.splitlines() if any(k in l for k in kw))
    assert extract_failing_suites("ts_app", f"{_VT_ERR}\n\n--- Test Failures ---\n{filtered}") is None


def test_ts_app_shell_merged_output_reads_the_same():
    # stack lines like ` ❯ test/auth.test.ts:90:27` (stderr) are not file-list lines
    merged = _VT_OUT.replace(" ❯ test/auth.test.ts (23 tests", f"{_VT_ERR}\n ❯ test/auth.test.ts (23 tests", 1)
    assert extract_failing_suites("ts_app", merged) == _VT_FAILING


def test_ts_app_all_green_is_an_empty_list():
    green = _VT_OUT.replace(" ❯ test/memos.test.ts (23 tests | 1 failed)", " ✓ test/memos.test.ts (23 tests)") \
                   .replace(" ❯ test/auth.test.ts (23 tests | 11 failed)", " ✓ test/auth.test.ts (23 tests)") \
                   .replace("Test Files  2 failed | 4 passed (6)", "Test Files  6 passed (6)")
    assert extract_failing_suites("ts_app", green) == []


def test_ts_app_same_relative_path_in_two_workspaces_stays_two_suites():
    web = _VT_OUT.split("> web@")[1]
    broken_web = "> web@" + web.replace(" ✓ src/test/App.test.tsx (8 tests)", " ❯ src/test/App.test.tsx (8 tests | 1 failed)") \
                                .replace("Test Files  5 passed (5)", "Test Files  1 failed | 4 passed (5)")
    out = _VT_OUT.split("> web@")[0] + broken_web
    assert extract_failing_suites("ts_app", out) == _VT_FAILING + ["web/src/test/App.test.tsx"]


def test_ts_app_a_file_that_fails_to_load_counts():
    out = _VT_OUT.replace(" ✓ test/csrf.test.ts (3 tests)", " ❯ test/csrf.test.ts (0 test)") \
                 .replace("Test Files  2 failed | 4 passed (6)", "Test Files  3 failed | 3 passed (6)")
    assert "api/test/csrf.test.ts" in extract_failing_suites("ts_app", out)


@pytest.mark.parametrize("out", [
    _VT_OUT.split(" Test Files  2 failed")[0],                           # cut before api's summary
    _VT_OUT.replace(" ❯ test/memos.test.ts (23", " ✓ test/memos.test.ts (23"),  # count mismatch
    _VT_OUT.replace("Test Files  2 failed | 4 passed (6)",
                    "Test Files  2 failed | 4 passed (6)\n      Errors  1 error"),  # unhandled error
    # a workspace whose vitest died before running: never baseline the others as if it had none
    _VT_OUT.split("> web@")[0] + "> web@1.0.0 test\n> vitest run\n\nsh: 1: vitest: not found\n",
    "\n> factory-ts-app@1.0.0 test\n> npm test --workspaces --if-present\n",  # nothing ran
    # a workspace that runs something other than vitest: its failures are not ours to read
    _VT_OUT.split("> web@")[0] + "> web@1.0.0 test\n> npm run test:unit\n\n> web@1.0.0 test:unit\n> vitest run\n"
    "\n RUN  v3.2.7 /w/web\n ❯ src/a.test.ts (1 test | 1 failed)\n Test Files  1 failed (1)\n",
    _VT_OUT.split("> web@")[0] + "> web@1.0.0 test\n> jest\n\nFAIL src/a.test.ts\n",
    "",
])
def test_ts_app_never_baselines_a_fraction(out):
    assert extract_failing_suites("ts_app", out) is None


def test_ts_app_a_failed_run_that_reads_as_no_failures_is_not_a_pass(tmp_path):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch

    import app.services.post_commit_pipeline as pcp

    base_dir = tmp_path / "baselines"
    base_dir.mkdir()
    (base_dir / "p5.json").write_text("[]", encoding="utf-8")
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "vitest run"}}))
    green_text = " RUN  v3.2.7 /w\n ✓ a.test.ts (1 test)\n Test Files  1 passed (1)\n"   # yet rc != 0
    step = pcp.StepResult(success=False, output="boom", raw_output=green_text)
    pipeline = pcp.PostCommitPipeline()
    with patch.object(pcp, "TEST_BASELINE_DIR", base_dir), \
         patch.object(pipeline, "_run_step", AsyncMock(return_value=step)), \
         patch.object(pcp, "execution_logger", MagicMock(
             log_ticket_info=AsyncMock(), log_ticket_warning=AsyncMock(), log_ticket_error=AsyncMock())):
        res = asyncio.run(pipeline._run_unit_tests(
            MagicMock(id=1), MagicMock(id=5), str(tmp_path), "ts_app", {"test": ["npm", "test"]}, commit_hash="h"))
    assert res.success is False


def test_ts_app_header_without_a_version_and_ansi():
    body = "> api test\n> vitest run\n\n RUN  v3.2.7 /w/api\n\x1b[31m ❯ test/a.test.ts (2 tests | 1 failed)\x1b[39m\n" \
           " \x1b[1mTest Files\x1b[22m  \x1b[31m1 failed\x1b[39m (1)"
    assert extract_failing_suites("ts_app", body) == ["api/test/a.test.ts"]


def test_ts_app_unit_step_baselines_from_raw_output_and_then_only_new_failures_count(tmp_path):
    """The pipeline step itself: the step's `output` is the filtered failure text (unparseable),
    `raw_output` the runner's own — the baseline must come from the latter, and once it holds
    the backlog the same failures no longer fail the ticket (no Auto-Bug on every ticket)."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch

    import app.services.post_commit_pipeline as pcp

    base_dir = tmp_path / "baselines"
    base_dir.mkdir()
    (base_dir / "p99787.json").write_text("[]", encoding="utf-8")
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "npm test --workspaces"}}))
    kw = ["Error:", "error:", "ERROR", "FAIL", "fail"]
    filtered = _VT_ERR + "\n\n--- Test Failures ---\n" + "\n".join(
        l for l in _VT_OUT.splitlines() if any(k in l for k in kw))
    step = pcp.StepResult(success=False, output=filtered, raw_output=f"{_VT_OUT}\n{_VT_ERR}")

    def run():
        pipeline = pcp.PostCommitPipeline()
        with patch.object(pcp, "TEST_BASELINE_DIR", base_dir), \
             patch.object(pipeline, "_run_step", AsyncMock(return_value=step)), \
             patch.object(pipeline, "_recent_commits", AsyncMock(return_value=[("h0", "[Ticket #1] x")])), \
             patch.object(pcp, "execution_logger", MagicMock(
                 log_ticket_info=AsyncMock(), log_ticket_warning=AsyncMock(), log_ticket_error=AsyncMock())):
            return asyncio.run(pipeline._run_unit_tests(
                MagicMock(id=1), MagicMock(id=99787), str(tmp_path), "ts_app",
                {"test": ["npm", "test"]}, commit_hash="h0"))

    first = run()
    assert json.loads((base_dir / "p99787.json").read_text()) == _VT_FAILING
    assert first.success is False and "api/test/auth.test.ts" in first.output     # new vs the empty baseline
    second = run()
    assert second.success is True                                                  # backlog, not a new failure
