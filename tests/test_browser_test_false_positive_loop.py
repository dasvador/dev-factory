"""브라우저 테스트 오탐이 영원히 재발행되던 회로를 끊는다.

## 무슨 일이 있었나 (2026-08-03, 프로젝트 91)

같은 버그가 43분 동안 5번 등록됐다 — 전부 `fix_verify_attempts=0`, 즉 매번 "신규 버그":

    #3124 19:51 → #3125 20:02 → #3126 20:15 → #3127 20:25 → #3128 20:34

## 근본 원인 — 3진 아웃 장치가 도입 시점부터 죽어 있었다

    2026-04-06  `_auto_cancel_stale_browser_test_tickets` (브라우저 테스트 최초 구현)
                매 사이클 [Browser Test] FAILED → CANCELED 로 바꿔 프로젝트를 풀어 준다.
                ⚠️ 자격 검사보다 **먼저** 돌기 때문에 FAILED 로 두어도 루프가 멈추지 않는다.

    2026-07-14  PR #122 재발 카운터(`_count_prior_attempts`) 도입
                재시도를 3회로 묶으려 했으나 `done_titles` 를 COMPLETED+FAILED 로만 조회.

자동 취소가 FAILED 를 CANCELED 로 바꾸는데 카운터는 CANCELED 를 세지 않으므로, 카운터는
**매 사이클 0 으로 리셋**된다. 실측: 07-14 이후 [Browser Test] 146건 중 137건이
`fix_verify_attempts=0`, park(사람 검토 중단) 티켓 생성 **0건** — 20일간 한 번도 발동하지 않았다.

## 왜 지금까지 안 터졌나

카운터가 죽어 있어도 **고칠 수 있는 버그**면 고쳐지고 사라진다. 오늘 처음으로 **고칠 수 없는
오탐**(이미 지운 기능을 복원하라)이 나오면서 무한 루프가 드러났다.
"""

import pytest

from app.services.browser_test_service import BrowserTestService, _is_production_file

svc = BrowserTestService


# --- 제목 유사도: 이 오탐들은 원래 잡혔어야 한다 ---------------------------

#: 실측된 반복 티켓 제목 (#3124 / #3125)
T_3124 = ("[Browser Test] RecordFeed: .titleRow .calBtn lost font-size design token "
          "— calendar button renders with wrong text size")
T_3125 = ("[Browser Test] RecordFeed: .titleRow .calBtn font-size rule missing "
          "— calendar button loses --text-sub token")


def test_the_repeated_titles_are_similar_enough_to_dedupe():
    """겹침 0.714 ≥ 임계 0.6 — 상태만 봤다면 두 번째는 막혔다.
    즉 실패 원인은 제목 매칭이 아니라 조회 대상 상태였다."""
    assert svc._title_matches(T_3125, T_3124)


def test_unrelated_bugs_are_not_merged():
    """가드가 과해져 서로 다른 버그를 한 건으로 뭉개지 않는지."""
    other = "[Browser Test] Login page returns 500 when password is empty"
    assert not svc._title_matches(T_3124, other)


# --- 재발 카운터: CANCELED 도 세어야 3진 아웃이 작동한다 --------------------

def test_counter_sees_canceled_history():
    """자동 취소된 이력이 카운터에 남아야 재시도 예산이 소모된다."""
    history = [T_3124, T_3125]          # 이미 두 번 등록됐다가 취소된 상태
    assert svc._count_prior_attempts(T_3125, history) == 2


def test_counter_reaches_the_bound_after_three():
    """3회에 도달하면 park 경로로 넘어가야 한다(MAX_FIX_VERIFY_ATTEMPTS)."""
    history = [T_3124, T_3125, T_3124]
    assert svc._count_prior_attempts(T_3125, history) >= svc.MAX_FIX_VERIFY_ATTEMPTS


def test_empty_history_is_a_new_bug():
    assert svc._count_prior_attempts(T_3124, []) == 0


# --- diff 는 운영 파일만 실린다 ---------------------------------------------

@pytest.mark.parametrize("path", [
    "src/test/design-tokens.test.ts",     # ← #3124 가 근거로 인용한 파일
    "src/test/app/record-feed.test.tsx",
    "tests/foo.py",
    "src/lib/db.test.ts",
    "project_structure.md",
    "README.md",
])
def test_non_production_files_are_excluded(path):
    assert not _is_production_file(path)


@pytest.mark.parametrize("path", [
    "src/app/nursing-records/RecordFeed.module.css",
    "src/app/nursing-records/RecordFeed.tsx",
    "src/lib/queries/records.ts",
    "public/index.html",
])
def test_production_files_are_kept(path):
    assert _is_production_file(path)


def test_a_mixed_diff_keeps_only_production_files():
    """#3124 의 실제 상황: CSS 변경과 테스트 변경이 같은 diff 에 있었고,
    에이전트는 테스트 파일을 읽고 버그를 판정했다."""
    changed = [
        "src/app/nursing-records/RecordFeed.module.css",
        "src/test/design-tokens.test.ts",
        "project_structure.md",
    ]
    kept = [f for f in changed if _is_production_file(f)]
    assert kept == ["src/app/nursing-records/RecordFeed.module.css"]


# --- 프롬프트가 관측을 강제하는지 -------------------------------------------

def test_prompt_forbids_source_inferred_bugs():
    """'테스트가 그렇다고 하니 버그' 유형을 프롬프트에서 막는다."""
    src = open(
        "app/services/browser_test_service.py", encoding="utf-8"
    ).read()
    assert "REPORT ONLY WHAT YOU OBSERVED ON THE SCREEN" in src
    assert "does not exist on the page, that is not a bug" in src
    # 두 모드(diff/full) 프롬프트 모두에 들어가야 한다
    assert src.count("REPORT ONLY WHAT YOU OBSERVED ON THE SCREEN") == 2


# --- Known Bugs 목록: 취소·실패한 오탐도 "이미 보고됨" 으로 알려야 한다 -------

def test_known_bugs_query_includes_failed_and_canceled():
    """프롬프트의 'ALREADY REPORTED — DO NOT report these again' 목록을 만드는 쿼리.

    오탐은 실행 후 FAILED(no_code_change) → 자동 취소로 CANCELED 가 된다. 두 상태를
    빼면 취소된 오탐이 목록에서 사라져 에이전트가 매번 "새로운 발견" 으로 다시 신고한다.
    실측: #3124~#3129, 54분 동안 6번.

    ①재발 카운터·②park 은 만들어진 뒤 걸러내지만, 여기가 **애초에 만들지 않게** 하는 지점이다.
    """
    import inspect
    src = inspect.getsource(BrowserTestService._get_existing_bug_titles)
    for state in ("REGISTERED", "PROCESSING", "COMPLETED", "FAILED", "CANCELED"):
        assert f"TicketStatus.{state}" in src, f"{state} 가 Known Bugs 조회에서 빠졌다"
