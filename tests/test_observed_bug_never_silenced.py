"""관측된 버그를 침묵시키고 검수완료를 찍던 경로를 막는다.

## 무슨 일이 있었나 (2026-07-31, 프로젝트 90)

    00:52  #2988 [CODE REVIEW] 페이지네이션 추가 → Accounts.tsx 커밋 (무인, 새벽)
    01:10  브라우저 테스트가 /admin/accounts 런타임 크래시를 관측
           "(0 , _client.buildQuery) is not a function"
    01:10~06:39  같은 버그 19번 재신고 → 수정 커밋 0건
    15:34  무관한 티켓이 Accounts.tsx 를 다시 쓰면서 부수적으로 해소

**이건 오탐이 아니라 진짜 회귀였다.** 그런데 수정 티켓 19건이 전부 "고칠 것 없음"으로
끝났다 — 소스가 실제로 정상이었기 때문이다(`buildQuery` 는 `client.ts:64` 에 정상
export, import 도 옳음). 버그는 소스가 아니라 **배포된 번들**에 있었고, 소스만 보는
수정자는 원리적으로 못 고친다.

## 세 가지 결함

1. **신고가 관찰과 추측을 섞어 보냈다.** 신고문이 원인을 `api.ts` /
   `social-links.ts` / `unlinked-page.test.tsx` 로 지목했고 셋 다 틀렸다. 수정자는
   검증 가능한 것(=추측)만 확인할 수 있어서, 추측을 반증하고 신고 전체를 기각했다.
2. **"소스는 정상인데 관측은 사실"을 표현할 상태가 없었다.** 그 결론은 전부
   `no_code_change`(AI 태만)로 기록됐다.
3. **못 고치면 신고자를 침묵시켰다.** 3진 아웃 → park → 자동취소 → 재발행 영구 차단
   → 다음 사이클에 `created==0 and persistent==0` 으로 **검수완료**. `is_verified` 는
   prod 배포 게이트를 여는 값이다.
"""

import pytest

from app.services.browser_test_service import BrowserTestService

svc = BrowserTestService


# --- P1: park 은 자동취소 대상이 아니다 --------------------------------------

MAX = svc.MAX_FIX_VERIFY_ATTEMPTS
BUG = {"title": "list section renders error fallback"}
TITLE = "[Browser Test] list section renders error fallback"


def _actions(bugs=(BUG,), open_titles=(), done_titles=(), live_parks=()):
    return [d.action for d in svc.decide_bug_actions(
        list(bugs), list(open_titles), list(done_titles), list(live_parks), MAX
    )]


def test_park_kind_is_excluded_from_auto_cancel_query():
    """자동취소가 park(`fix_unverified`)을 건드리면 사람 호출이 사라진다."""
    from app.services.failure_gate import ALWAYS_BLOCKING_FAILURE_KINDS
    assert "fix_unverified" in ALWAYS_BLOCKING_FAILURE_KINDS


def test_live_park_suppresses_instead_of_creating_a_ticket():
    """살아 있는 park 이 있으면 시도 횟수와 무관하게 아무 티켓도 만들지 않는다."""
    assert _actions(live_parks=[TITLE]) == ["suppress"]
    assert _actions(done_titles=[TITLE] * 9, live_parks=[TITLE]) == ["suppress"]


def test_suppression_is_not_counted_as_a_plain_skip():
    """`skipped` 로 합쳐지면 호출부가 검수완료로 넘어간다 — 반드시 갈라져 있어야 한다."""
    assert _actions(open_titles=[TITLE]) == ["skip_open"]
    assert _actions(live_parks=[TITLE]) == ["suppress"]


def test_exhausted_budget_without_a_live_park_re_files_the_park():
    """F1: 사람이 park 을 취소하면 다시 세운다 — 무한 재테스트 루프의 출구.

    예전에는 취소된 제목도 park 으로 쳐서, 취소 이후 같은 버그가 재관측되면 티켓도
    신호도 없이 억제되고 10분마다 E2E 만 영원히 돌았다(is_verified 는 영영 안 켜짐).
    """
    assert _actions(done_titles=[TITLE] * MAX) == ["park"]


def test_budget_ladder():
    assert _actions() == ["create"]                       # 첫 관측
    assert _actions(done_titles=[TITLE]) == ["recur"]     # 예산 내 재발
    assert _actions(done_titles=[TITLE] * MAX) == ["park"]  # 예산 소진


def test_second_identical_bug_in_one_batch_is_not_double_filed():
    assert _actions(bugs=[BUG, dict(BUG)]) == ["create", "skip_open"]


def test_unrelated_bug_is_unaffected_by_a_park():
    other = {"title": "CSV export downloads an empty file"}
    assert _actions(bugs=[other], live_parks=[TITLE]) == ["create"]


class _FakeResult:
    def __init__(self, rows, scalar=0):
        self._rows = rows
        self._scalar = scalar

    def all(self):
        return self._rows

    def scalar(self):
        """`SELECT count(*)` — 발행 레이트 상한이 쓰는 형태."""
        return self._scalar


class _FakeSession:
    """`_create_bug_tickets` 가 실제로 쓰는 것만 흉내낸다: execute/add/commit."""

    def __init__(self, results):
        self._results = list(results)
        self.added = []

    async def execute(self, _stmt):
        return _FakeResult(self._results.pop(0) if self._results else [])

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_create_bug_tickets_executes_the_db_glue(monkeypatch):
    """F5 나머지 절반 — 순수 함수 **밖**의 글루를 한 번은 실행한다.

    `live_parked_titles` 를 만드는 코드는 `decide_bug_actions` 의 인자를 준비하는
    자리라, 순수 함수 테스트로는 전혀 닿지 않는다. 실제로 이 줄에서 이름 하나가
    import 되지 않아 `NameError` 가 났는데 테스트 99건이 전부 통과했다 — 그러면
    `len(bugs) > 0` 인 모든 사이클이 죽고, 예외를 상위 `except` 가 삼켜 **버그가
    관측돼도 티켓이 하나도 안 만들어진다**(원래 버그보다 넓은 침묵).
    """
    import app.models as models
    from app.models.ticket import TicketStatus

    # 1) 열린 티켓 조회 → 없음  2) done 티켓 조회 → 살아 있는 park 하나
    session = _FakeSession([
        [],
        [(TITLE, TicketStatus.FAILED, "fix_unverified")],
    ])
    monkeypatch.setattr(models, "async_session_maker", lambda: session)

    result = await svc._create_bug_tickets(90, [BUG])

    assert result["suppressed"] == 1, "살아 있는 park 이 있으면 억제돼야 한다"
    assert result["created"] == 0
    assert session.added == [], "park 대기 중에는 티켓을 만들지 않는다"


@pytest.mark.asyncio
async def test_create_bug_tickets_files_a_new_bug(monkeypatch):
    """정상 경로도 같은 글루를 통과하는지 — 첫 관측이면 티켓이 만들어진다."""
    import app.models as models

    session = _FakeSession([[], []])
    monkeypatch.setattr(models, "async_session_maker", lambda: session)

    result = await svc._create_bug_tickets(90, [BUG])

    assert result["created"] == 1
    assert len(session.added) == 1
    assert session.added[0].title == TITLE


def test_suppressed_observation_blocks_verification():
    """P1 의 최종 계약 — `is_verified` 는 prod 배포 게이트를 여는 값이다."""
    assert svc.should_mark_verified(created=0, persistent=0, suppressed=1) is False


def test_all_duplicates_still_verify():
    """관측된 버그가 전부 이미 열린 티켓의 중복이면 검수완료가 맞다(기존 동작)."""
    assert svc.should_mark_verified(created=0, persistent=0, suppressed=0) is True


@pytest.mark.parametrize("created, persistent", [(1, 0), (0, 1), (2, 3)])
def test_new_or_recurring_bugs_never_verify(created, persistent):
    assert svc.should_mark_verified(created, persistent, suppressed=0) is False


# --- P2: 관찰과 추측의 분리 --------------------------------------------------

OBSERVED_BUG = {
    "title": "buildQuery is not a function on /admin/accounts",
    "observed": {
        "url": "http://10.0.142.111:3090/admin/accounts",
        "what_you_saw": "both list sections render the error fallback",
        "console": "(0 , _client.buildQuery) is not a function",
        "steps": "1. log in as admin\n2. open /admin/accounts",
    },
    "expected": "both sections render the account lists",
    "suspected_cause": "buildQuery may not be exported from api.ts",
}


def test_observation_is_marked_as_primary_fact():
    body = svc._compose_bug_description(OBSERVED_BUG)
    assert "관측된 현상" in body
    assert "1차 사실" in body
    assert "http://10.0.142.111:3090/admin/accounts" in body
    assert "(0 , _client.buildQuery) is not a function" in body


def test_suspected_cause_is_marked_unverified():
    """추측이 사실처럼 실리면 수정자가 그 파일만 확인하고 신고를 기각한다."""
    body = svc._compose_bug_description(OBSERVED_BUG)
    assert "검증되지 않음" in body
    assert "가설" in body
    # 추측이 관측보다 뒤에 와야 한다 — 읽는 순서가 곧 우선순위다.
    assert body.index("관측된 현상") < body.index("원인 추정")


def test_fixer_is_told_not_to_close_on_a_wrong_guess():
    """p90 19건을 만든 바로 그 실패 모드를 문장으로 막는다."""
    body = svc._compose_bug_description(OBSERVED_BUG)
    assert "추정만 반증하고" in body
    assert "다른 원인을 찾아라" in body


def test_suspected_cause_may_be_omitted():
    """추측이 없는 신고가 정상 경로다 — 없다고 섹션을 지어내지 않는다.

    (`_FIXER_DISCIPLINE` 은 추측을 어떻게 다룰지 항상 설명하므로, 없어야 하는 것은
    본문의 **추정 섹션**이다.)
    """
    bug = {"title": "x", "observed": {"url": "http://h/p", "what_you_saw": "blank page"}}
    body = svc._compose_bug_description(bug)
    assert "## ⚠️ 원인 추정" not in body
    assert "blank page" in body


def test_legacy_description_only_bug_still_works():
    """모델이 옛 형식으로 답해도 신고를 잃지 않는다(파싱은 관대하게)."""
    body = svc._compose_bug_description({"title": "x", "description": "old style body"})
    assert "old style body" in body
    assert "이 티켓을 고칠 때 지켜야 할 것" in body


def test_prompt_schema_asks_for_observation_fields():
    from app.services.browser_test_service import _BUG_OUTPUT_FORMAT

    for field in ("observed", "url", "what_you_saw", "console", "steps", "suspected_cause"):
        assert field in _BUG_OUTPUT_FORMAT
    assert "Only `observed` is treated as fact" in _BUG_OUTPUT_FORMAT


def test_both_prompts_actually_render_the_shared_schema():
    """full/diff 두 프롬프트가 갈라지면 한쪽만 고쳐지는 일이 생긴다.

    소스에 상수명이 있는지가 아니라, **렌더된 프롬프트**에 스키마가 실렸는지를 본다.
    """
    from app.services.browser_test_service import _BUG_OUTPUT_FORMAT

    s = svc()
    full = s._build_test_prompt(1, "proj", "http://h:3001", "desc")
    diff = s._build_diff_prompt(
        1, "proj", "http://h:3001", "desc", "",
        {"file_list": ["src/app/page.tsx"], "production_files": ["src/app/page.tsx"],
         "diff_text": "x", "base_commit": "a" * 40, "head_commit": "b" * 40},
    )
    for rendered in (full, diff):
        assert '"observed"' in rendered
        assert "suspected_cause" in rendered
        assert "Only `observed` is treated as fact" in rendered
    assert _BUG_OUTPUT_FORMAT.strip() in full
    assert _BUG_OUTPUT_FORMAT.strip() in diff


# --- P3: 배포 산출물 진단 ----------------------------------------------------

def test_deploy_artifact_marker_is_shared_between_reporter_and_executor():
    """수정자에게 요구하는 문자열과 실행기가 찾는 문자열이 어긋나면 기능이 죽는다."""
    from app.services.ticket_executor import DEPLOY_ARTIFACT_MARKER

    assert DEPLOY_ARTIFACT_MARKER in svc._FIXER_DISCIPLINE
    body = svc._compose_bug_description(OBSERVED_BUG)
    assert DEPLOY_ARTIFACT_MARKER in body


# --- F2: 마커 판정은 마커만 있는 줄이어야 한다 --------------------------------

def test_marker_claim_requires_a_line_of_its_own():
    from app.services.ticket_executor import _claims_deploy_artifact

    assert _claims_deploy_artifact("DEPLOY_ARTIFACT_SUSPECTED\n소스는 정상입니다") is True
    assert _claims_deploy_artifact("  DEPLOY_ARTIFACT_SUSPECTED  \n근거: client.ts:64") is True
    assert _claims_deploy_artifact("조사 결과\n\nDEPLOY_ARTIFACT_SUSPECTED\n\n근거…") is True


def test_marker_with_trailing_text_on_the_same_line_is_not_a_claim():
    """줄머리 startswith 로는 부족하다 — **부정문도 마커로 시작할 수 있다**.

    같은 줄에 설명을 붙인 정직한 응답까지 떨어지지만, 그 방향의 오판은 지금까지의
    동작(사람이 보는 no_code_change)일 뿐이다. 반대 방향은 침묵이라 훨씬 비싸다.
    지시문이 "그 줄에 다른 글자를 붙이지 말 것"을 명시하므로 계약과도 맞다.
    """
    from app.services.ticket_executor import _claims_deploy_artifact

    assert _claims_deploy_artifact("DEPLOY_ARTIFACT_SUSPECTED 조건에는 해당하지 않습니다.") is False


def test_negated_mention_is_not_a_claim():
    """마커는 티켓 본문과 재시도 지시문 양쪽에 들어가므로, 모델이 그것을 **언급**한다.

    부분문자열 판정이면 이 문장들이 전부 긍정으로 읽혀, 진짜 태만이 '정확한 진단'으로
    기록되고 재등록도 안 되고 조용히 멈춘다.
    """
    from app.services.ticket_executor import _claims_deploy_artifact

    for text in (
        "DEPLOY_ARTIFACT_SUSPECTED 조건에는 해당하지 않습니다.",
        "이번 건은 DEPLOY_ARTIFACT_SUSPECTED 가 아닙니다 — 소스 문제입니다.",
        "가이드가 DEPLOY_ARTIFACT_SUSPECTED 를 명시하라고 했으나 해당 없음",
    ):
        assert _claims_deploy_artifact(text) is False, text


def test_empty_response_is_not_a_claim():
    from app.services.ticket_executor import _claims_deploy_artifact

    assert _claims_deploy_artifact("") is False
    assert _claims_deploy_artifact(None) is False


def test_deploy_artifact_failure_is_not_auto_retried():
    """소스가 그대로인데 재등록하면 같은 결론이 반복된다."""
    from app.services.ticket_executor import (
        DEPLOY_ARTIFACT_KIND,
        _NO_AUTO_RETRY_FAILURE_KINDS,
    )

    assert DEPLOY_ARTIFACT_KIND in _NO_AUTO_RETRY_FAILURE_KINDS


def test_deploy_artifact_is_distinct_from_no_code_change():
    """사람이 할 일이 다르다 — 재등록이 아니라 재배포/컨테이너 확인."""
    from app.services.ticket_executor import DEPLOY_ARTIFACT_KIND, NO_CODE_CHANGE_KIND

    assert DEPLOY_ARTIFACT_KIND != NO_CODE_CHANGE_KIND


def test_forced_retry_directive_offers_the_diagnosis_path():
    """강제 재시도에서도 이 출구가 보여야 한다 — 거기서 결론이 나기 때문이다."""
    from app.services.ticket_executor import (
        DEPLOY_ARTIFACT_MARKER,
        _NO_CHANGE_ESCALATION,
    )

    assert DEPLOY_ARTIFACT_MARKER in _NO_CHANGE_ESCALATION


# --- P4: 게이트 전파 ---------------------------------------------------------

@pytest.mark.parametrize("module_path, fn_name", [
    ("app.services.browser_test_service", "_get_eligible_projects"),
    ("app.services.code_review_service", "_eligible_for_review"),
])
def test_eligibility_gates_use_the_shared_failure_rule(module_path, fn_name):
    """FAILED 를 '진행 중'으로 세던 것을 공용 판정으로 바꿨는지."""
    import importlib
    import inspect

    mod = importlib.import_module(module_path)
    cls = next(
        obj for _, obj in vars(mod).items()
        if isinstance(obj, type) and hasattr(obj, fn_name)
    )
    src = inspect.getsource(getattr(cls, fn_name))
    assert "has_blocking_failure" in src
    assert "TicketStatus.FAILED" not in src, (
        "자격 검사에서 FAILED 를 직접 세면 오래된 실패가 다시 프로젝트를 잠근다"
    )
