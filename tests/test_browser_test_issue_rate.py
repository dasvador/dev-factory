"""브라우저 테스트 재발 판정 — 오류 서명 키 + 미해결 적체 상한.

## 무엇을 막는가 (실측)

프로젝트 90 은 2026-07-31 하룻밤에 **같은 버그 하나로 19건**을 발행했다. 제목이 매 사이클
새로 쓰였기 때문에 제목 유사도(0.6)가 한 번도 매치하지 못했고, 그래서 19건 전부
`fix_verify_attempts=0` = "신규 버그"로 들어갔다. 3회 상한은 발동조차 못 했다.

    01:10  buildQuery is not a function — Accounts page social-links and unlinked sections…
    01:20  '(0 , _client.buildQuery) is not a function' error on /admin/accounts — both…
    01:29  '연결 목록' and '미연결 로그인 계정' sections both render error state: '(0 , _client…

## 왜 "열린 티켓 상한"도 "발행 레이트 상한"도 아닌가

같은 19건의 `updated_time` 이 전부 생성 4~18분 뒤 `:X8:43` 에 균일하다 — 사람이 아니라
`_auto_cancel_stale_browser_test_tickets` 가 매 사이클 FAILED → CANCELED 로 지운 것이다
(그 함수는 이름과 달리 나이 조건이 없다). 그래서 **매 검사 시점의 열린 [Browser Test] 는
0~1건**이었고, 열린 건수 상한은 어떤 값이어도 걸리지 않는다.

발행 **레이트** 로 세는 것도 틀렸다(PR #198 의 첫 판). 30일 코퍼스 재생 실측:
레이트 상한은 실제로 완료된 신고를 **32건** 막았고, 적체로 세면 그 부수 피해가
**1건** 이 된다. 병리는 속도가 아니라 **고쳐지지 않는 신고가 쌓이는 것** 이다.

## 왜 제목 규칙을 안 건드리는가

제목에서 식별자·경로만 뽑아 containment 로 묶는 규칙을 만들어 실측했더니 재현은 크게
올랐지만 **새로 묶는 157쌍 대부분이 서로 다른 버그**였다(같은 페이지라는 이유로). 그중엔
`/nurse` 401 과 "위조 쿠키로 타 간호사 PHI 노출"이 묶이는 쌍이 있었다 — 보안 신고가 조용히
억제된다. 그래서 재현은 **오류 서명**으로 올리고 제목 규칙은 그대로 둔다.
"""

import pytest

from app.services.browser_test_service import BrowserTestService as B


# 실제 발행된 제목(git·DB 원문에서 그대로)
REAL_TITLES = [
    "[Browser Test] buildQuery is not a function — Accounts page social-links and unlinked sections both show error",
    "[Browser Test] '(0 , _client.buildQuery) is not a function' error on /admin/accounts — both data sections fail",
    "[Browser Test] '연결 목록' and '미연결 로그인 계정' sections both render error state: '(0 , _client.buildQuery) is not a function'",
    "[Browser Test] buildQuery not exported from api.ts causes runtime TypeError on /admin/accounts",
    "[Browser Test] `buildQuery` undefined at runtime in browser — social-links and unlinked-accounts sections show error",
]

CONSOLE_VARIANTS = [
    "Uncaught TypeError: (0 , _client.buildQuery) is not a function\n    at AccountsPage (page-4f2a91c.js:1:2841)",
    "TypeError: (0 , _client2.buildQuery) is not a function",
    "Uncaught TypeError: buildQuery is not a function\n    at http://10.0.142.111:3090/_next/static/chunks/page-8bd1.js:2:9911",
]


# --- 오류 서명 -------------------------------------------------------------------

def test_the_same_runtime_error_normalises_to_one_key():
    """번들 해시·줄:열·포트·모듈 접두가 달라도 같은 키여야 한다 — 그게 exact 키의 전제."""
    sigs = {B._normalize_error(c) for c in CONSOLE_VARIANTS}
    assert len(sigs) == 1, sigs
    assert "buildquery is not a function" in sigs.pop()


def test_a_different_error_gets_a_different_key():
    a = B._normalize_error("Uncaught TypeError: (0 , _client.buildQuery) is not a function")
    b = B._normalize_error("Uncaught TypeError: Cannot read properties of undefined (reading 'map')")
    assert a and b and a != b


def test_signature_reads_both_a_report_and_a_stored_ticket_body():
    bug = {"title": "x", "observed": {"console": CONSOLE_VARIANTS[0], "url": "/admin/accounts"}}
    from_report = B._error_signature(bug)
    stored_body = B._compose_bug_description(bug)
    from_ticket = B._error_signature(stored_body)
    assert from_report and from_report == from_ticket


def test_a_short_or_missing_console_yields_no_key():
    """변별력 없는 값으로 묶으면 제목 규칙보다 나빠진다 — 빈 키는 '판정 안 함'이다."""
    assert B._error_signature({"title": "x"}) == ""
    assert B._error_signature({"observed": {"console": "error"}}) == ""
    assert B._error_signature("본문에 콘솔 블록이 없다") == ""


# --- 서명은 제목 규칙을 보완할 뿐, 뒤집지 않는다 -------------------------------------

def test_signature_merges_what_titles_could_not():
    sig = B._normalize_error(CONSOLE_VARIANTS[0])
    assert not B._title_matches(REAL_TITLES[0], REAL_TITLES[3]), "전제: 제목으로는 안 묶인다"
    assert B._same_bug(REAL_TITLES[0], sig, REAL_TITLES[3], sig)


def test_a_differing_signature_does_not_override_the_title_rule():
    """서명이 다르다고 제목 판정을 뒤집으면 정밀도가 아니라 재현을 잃는다."""
    a = "[Browser Test] login button does nothing on /login page"
    b = "[Browser Test] login button does nothing on /login screen"
    assert B._title_matches(a, b)
    assert B._same_bug(a, "error one here", b, "error two here")


def test_recurrence_counter_uses_the_signature_too():
    """dedup 에만 먹이면 19건이 '1건 + 18번 조용한 억제'가 될 뿐 사람이 안 불린다.

    park(`fix_unverified`)은 이 카운터에 걸려 있다.
    """
    sig = B._normalize_error(CONSOLE_VARIANTS[0])
    done = REAL_TITLES[1:]
    sig_by_title = {t: sig for t in done}
    assert B._count_prior_attempts(REAL_TITLES[0], done) < len(done), "전제: 제목만으로는 못 센다"
    assert B._count_prior_attempts(REAL_TITLES[0], done, sig, sig_by_title) == len(done)


# --- 미해결 적체 상한 ---------------------------------------------------------------

_DISTINCT = [
    "checkout total ignores the shipping surcharge",
    "profile avatar upload rejects PNG files silently",
    "sidebar collapses when the window is resized",
    "date picker opens behind the modal overlay",
    "search results paginate to an empty last page",
    "invoice PDF download names every file the same",
    "notification badge keeps a stale unread count",
    "language toggle reverts after a hard refresh",
    "table sort arrow points the wrong direction",
]


def _bugs(n):
    """서로 **다른** 버그. 제목이 닮으면 dedup 에 걸려 예산 테스트가 무의미해진다."""
    assert n <= len(_DISTINCT)
    return [{"title": t} for t in _DISTINCT[:n]]


def test_budget_stops_a_pile_up_and_files_nothing_more():
    acts = B.decide_bug_actions(_bugs(4), [], [], [], 3,
                                unresolved_in_window=B.MAX_UNRESOLVED_IN_WINDOW, max_unresolved=None)
    assert [a.action for a in acts] == ["backlog_park"] * 4


def test_normal_operation_never_reaches_the_cap():
    """근거는 **발행 시점의 적체 분포**다(30일 코퍼스 177건 재생).

        적체 0건에서 발행: 118회 ┐
        적체 1건에서 발행:  20회 │ 정상 운영은 여기까지
        적체 2건에서 발행:  13회 │
        적체 3건에서 발행:   7회 │
        적체 4건에서 발행:   2회 ┘
        ─────────────────────────  절벽
        적체 5~20건에서 발행: 각 1~2회 — **전부 같은 한 사건**(p90 buildQuery 밤)

    ⚠️ 이 테스트의 옛 판(PR #198)은 **달력일 발행 건수**를 근거로 삼았다("7건인 날이
    0개"). 그 분류가 파일업 탐지기가 아니었다 — 그 기준의 9일 중 7일이 COMPLETED 다수,
    즉 버그를 많이 찾아 **많이 고친 날**이었다. 그리고 구현은 rolling 24h 인데 근거는
    달력일이라 **서로 다른 주장**이었고, 실제로 정상일 2일이 깎였다.
    """
    assert B.MAX_UNRESOLVED_IN_WINDOW == 5
    acts = B.decide_bug_actions(_bugs(4), [], [], [], 3, unresolved_in_window=0)
    assert all(a.action == "create" for a in acts), "정상 운영 구간(적체 ≤4)은 안 건드린다"


def test_the_p64_shape_still_gets_through_but_the_margin_is_one():
    """실측 회귀 픽스처 — **여유가 1 뿐이라는 사실**을 고정한다.

    p64 AI Rescue(2026-04-08~09): [Browser Test] 74건, COMPLETED 70 / CANCELED 4.
    끝내 완료되지 않은 그 4건이 24시간 창의 **영구 바닥**이 되어, 이 건강한 프로젝트는
    적체 정확히 4 에서 **46회** 발행했다. 30일 창만 보면 적체 4 는 2회로 보이지만 전
    기간으로는 48회고 그중 46회가 여기다.

    카운터는 속도가 아니라 **바닥 + 진행분**이다. 바닥이 4면 여유는 1이다.
    """
    FLOOR = 4                                   # 끝내 완료되지 않은 4건
    # 바닥 위에서 계속 발행할 수 있어야 한다 (p64 가 46회 그렇게 했다)
    assert B.decide_bug_actions(_bugs(1), [], [], [], 3,
                                unresolved_in_window=FLOOR)[0].action == "create"
    # 그런데 바닥 + 1 이면 곧바로 막힌다 — 이게 여유 1의 의미다
    assert B.decide_bug_actions(_bugs(1), [], [], [], 3,
                                unresolved_in_window=FLOOR + 1)[0].action == "backlog_park"


def test_the_cap_counts_within_one_cycle_too():
    """한 사이클이 예산을 통째로 넘겨도 막혀야 한다 — 방금 발행한 것도 적체다."""
    acts = B.decide_bug_actions(_bugs(9), [], [], [], 3, unresolved_in_window=0)
    assert [a.action for a in acts].count("create") == B.MAX_UNRESOLVED_IN_WINDOW
    assert [a.action for a in acts].count("backlog_park") == 9 - B.MAX_UNRESOLVED_IN_WINDOW


def test_the_parked_decision_carries_the_live_backlog_not_the_starting_one():
    """로그가 이 값을 찍는다. 배치 시작값을 찍으면 '0 unfinished 인데 cap' 이라는 모순이 되고,
    그러면 이 경보의 오탐 판정법(최근 BT 가 대부분 COMPLETED 인가)을 아예 쓸 수 없다.

    실측 2026-08-10 11:04 #70 — 7건 발견 → 5건 발행 → 6·7번째 파킹인데 로그는 0 을 찍었다.
    """
    acts = B.decide_bug_actions(_bugs(7), [], [], [], 3, unresolved_in_window=0)
    parked = [a for a in acts if a.action == "backlog_park"]
    assert len(parked) == 7 - B.MAX_UNRESOLVED_IN_WINDOW
    # 파킹 시점의 적체 = 이번 사이클에서 발행한 5건 (시작값 0 이 아니다)
    assert all(a.backlog_at_decision == B.MAX_UNRESOLVED_IN_WINDOW for a in parked)


def test_the_live_backlog_includes_what_was_carried_in():
    """이월분이 있으면 그것까지 더해진 값이어야 한다 — 로그가 이월/신규를 갈라 적는 근거."""
    acts = B.decide_bug_actions(_bugs(3), [], [], [], 3, unresolved_in_window=4)
    assert [a.action for a in acts] == ["create", "backlog_park", "backlog_park"]
    assert [a.backlog_at_decision for a in acts if a.action == "backlog_park"] == [5, 5]


def test_every_branch_records_the_backlog_it_was_judged_against():
    """일부만 채우면 기본값 0 이 '적체 0' 으로 읽힌다 — 실제로는 '안 쟀음' 이다."""
    title = "[Browser Test] " + _bugs(1)[0]["title"]
    acts = B.decide_bug_actions(_bugs(1), [title], [], [], 3, unresolved_in_window=7)
    assert [a.action for a in acts] == ["skip_open"]
    assert acts[0].backlog_at_decision == 7

    acts = B.decide_bug_actions(_bugs(1), [], [], [title], 3, unresolved_in_window=7)
    assert [a.action for a in acts] == ["suppress"]
    assert acts[0].backlog_at_decision == 7


# ─────────── 경고 문장 자체 (신고된 버그가 정확히 여기 있었다) ───────────

def test_the_cap_warning_separates_carried_in_from_filed_in_this_cycle():
    """포맷 인자를 서로 바꿔도 위 판정 테스트는 전부 통과한다 — 문장을 직접 단언해야 한다.

    실측 2026-08-10 11:04 #70: 이월 0 + 이번 사이클 5건 발행 → 적체 5 에서 파킹.
    옛 로그는 이걸 `0 unfinished ... cap 5` 로 찍어 모순처럼 읽혔다.
    """
    msg = B.backlog_cap_message(70, backlog_at_decision=5, carried_in=0,
                                raw_title="/care-plan URL returns bare 404")
    assert "Project #70" in msg
    assert "5 unfinished" in msg
    assert "0 carried into this cycle" in msg
    assert "5 filed in it" in msg
    assert "/care-plan URL returns bare 404" in msg


def test_the_cap_warning_shows_a_real_carry_over():
    msg = B.backlog_cap_message(91, backlog_at_decision=6, carried_in=4, raw_title="x")
    assert "6 unfinished" in msg
    assert "4 carried into this cycle" in msg
    assert "2 filed in it" in msg


def test_a_completed_ticket_frees_budget_but_a_cancelled_one_does_not():
    """개념의 핵심. 이 계약이 깨지면 상한이 '발행 레이트'로 되돌아간다.

    호출부가 `status != COMPLETED` 로 세므로, 고쳐진 신고는 예산을 돌려주고 실패·취소된
    신고는 돌려주지 않는다. **CANCELED 를 빼면 안 된다** — 자동취소가 매 사이클 FAILED 를
    CANCELED 로 지우므로 카운터가 항상 0 이 되어 상한이 한 번도 발동하지 못한다.
    """
    # 완료돼서 적체가 0 인 상태 → 통과
    assert B.decide_bug_actions(_bugs(1), [], [], [], 3,
                                unresolved_in_window=0)[0].action == "create"
    # 취소·실패로 적체가 남은 상태 → 차단
    assert B.decide_bug_actions(_bugs(1), [], [], [], 3,
                                unresolved_in_window=5)[0].action == "backlog_park"


def test_a_human_call_is_never_swallowed_by_the_backlog_cap():
    """🔴 **순서 계약.** 시도 예산(3회)이 소진됐으면 적체 예산과 무관하게 park 이다.

    두 예산의 강도가 다르다:
        park       FAILED(fix_unverified) → 프로젝트가 자격에서 빠져 **E2E 가 멈춘다**
        backlog_park  아무것도 안 남김       → 10분마다 계속 돈다

    적체 검사가 앞서면 **적체가 쌓인 상황에서만** 3진 아웃이 막히는데, 그 상황이 바로
    재발이 반복되는 상황이다 — 사람을 불러야 할 때에만 호출이 사라진다.
    """
    title = "[Browser Test] " + _DISTINCT[0]
    acts = B.decide_bug_actions(_bugs(1), [], [title] * 3, [], 3,
                                unresolved_in_window=B.MAX_UNRESOLVED_IN_WINDOW)
    assert acts[0].action == "park", "적체 상한이 사람 호출을 삼켰다"


def test_the_budget_still_applies_to_a_new_bug():
    """반대 방향 — park 예외가 적체 상한을 통째로 무력화하면 안 된다."""
    acts = B.decide_bug_actions(_bugs(1), [], [], [], 3,
                                unresolved_in_window=B.MAX_UNRESOLVED_IN_WINDOW)
    assert acts[0].action == "backlog_park"


def test_a_recurrence_within_the_retry_budget_still_yields_to_the_backlog_cap():
    """recur 은 새 티켓을 만든다 — 그건 적체 상한 대상이다(park 과 다르다)."""
    title = "[Browser Test] " + _DISTINCT[0]
    acts = B.decide_bug_actions(_bugs(1), [], [title], [], 3,
                                unresolved_in_window=B.MAX_UNRESOLVED_IN_WINDOW)
    assert acts[0].action == "backlog_park"


def test_an_open_ticket_still_wins_over_the_budget():
    """이미 열린 티켓이 있으면 예산과 무관하게 skip 이다 — 중복 억제가 우선순위 1번."""
    title = "[Browser Test] " + _DISTINCT[0]
    acts = B.decide_bug_actions(_bugs(1), [title], [], [], 3,
                                unresolved_in_window=B.MAX_UNRESOLVED_IN_WINDOW)
    assert acts[0].action == "skip_open"


# --- 실측 19건 재생 -----------------------------------------------------------------

@pytest.mark.parametrize("with_console", [False, True])
def test_the_p90_pile_up_cannot_happen_again(with_console):
    """19 사이클을 재생한다. 콘솔 원문이 있든(에러형) 없든(UI형) 19건은 안 나온다.

    - 콘솔 있음: 서명이 2번째부터 재발로 잡아 3회에서 park → 사람이 불린다
    - 콘솔 없음: 제목이 매번 달라 dedup 은 여전히 못 잡지만, 적체 상한이 끊는다(재생에서 앞선 신고가 완료되지 않으므로 적체가 쌓인다)
    """
    console = CONSOLE_VARIANTS[0] if with_console else None
    issued = 0
    done_titles, sig_by_title, parked = [], {}, []
    filed = 0

    for cycle in range(19):
        title = REAL_TITLES[cycle % len(REAL_TITLES)] + f" (cycle {cycle})"
        bug = {"title": title.replace("[Browser Test] ", "")}
        if console:
            bug["observed"] = {"console": console, "url": "/admin/accounts"}

        acts = B.decide_bug_actions([bug], [], done_titles, parked, 3,
                                    sig_by_title=sig_by_title, unresolved_in_window=issued)
        act = acts[0]
        if act.action in ("create", "recur"):
            filed += 1
            issued += 1
            # 자동 취소가 매 사이클 지우므로 열린 목록은 비지만 done 에는 남는다
            done_titles.append(act.title)
            if console:
                sig_by_title[act.title] = B._error_signature(bug)
        elif act.action == "park":
            parked.append(act.title)

    assert filed <= B.MAX_UNRESOLVED_IN_WINDOW, f"{filed}건 발행 — 상한이 안 걸렸다"
    if console:
        assert filed <= 3, "서명이 있으면 재발 예산(3)에서 먼저 멈춰야 한다"
        assert parked, "3회 소진이면 사람을 부르는 park 이 있어야 한다"
