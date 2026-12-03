"""티켓 제목 길이 계측이 **실제로 배선돼 있는지**.

프롬프트의 Title rules 자체는 모델이 지키는 소프트 제약이라 테스트로 잠글 수 없다
(`GUIDE_SUMMARY_TARGET` 과 같은 성질). 코드로 잠글 수 있는 것은 딱 둘이다.

1. 넘치면 **경고가 실제로 남는가** — 조용히 통과시키면 임계를 재조정할 분포가 안 쌓인다.
   코드리뷰의 `_MAX_DIFF_CHARS` 가 세 번 잘릴 때까지 아무도 몰랐던 이유가 정확히 그것이다.
2. 그 계측이 **티켓을 바꾸지 않는가** — 자르거나 떨어뜨리면 이 규칙이 없애려는 병
   (제목에서 정보가 조용히 사라지는 것)을 계측기 자신이 저지르게 된다.

⚠️ 그래서 이 파일의 본체는 **행동 테스트**다. 프롬프트 문구 존재 검사는 맨 아래 한 건만,
회귀 방지용 보조로 둔다 — 그건 "규칙을 실수로 통째로 지웠다"만 잡을 뿐, 규칙이 지켜지는지는
아무것도 보장하지 않는다.
"""

import importlib
import logging

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

# ⚠️ `from app.services import claude_service` 는 **모듈이 아니라 싱글턴 인스턴스**를 준다 —
# `app/services/__init__.py` 의 `from .claude_service import claude_service` 가 같은 이름으로
# 서브모듈을 가린다. 모듈 전역(상수·순수 함수·logger)을 봐야 하므로 명시적으로 불러온다.
cs = importlib.import_module("app.services.claude_service")


# --------------------------------------------------------------------------
# 1. 계측 자체 (순수 함수)
# --------------------------------------------------------------------------

def _long(n: int) -> str:
    return "가" * n


def test_long_title_is_reported_with_its_length_and_text(caplog):
    """넘치면 길이와 **제목 원문**이 남아야 한다 — 개수만으로는 나중에 규명할 수 없다."""
    title = _long(cs.TICKET_TITLE_WARN_CHARS + 1)
    with caplog.at_level(logging.WARNING, logger=cs.__name__):
        cs.warn_on_long_titles([{"title": title}], project_id=71)

    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert str(cs.TICKET_TITLE_WARN_CHARS + 1) in msg
    assert title in msg
    assert "71" in msg


def test_a_title_at_the_threshold_is_silent():
    """임계는 '넘으면'이다. 경계에서 울리면 배경 소음이 되고, 그러면 아무도 안 본다."""
    with patch.object(cs.logger, "warning") as warn:
        cs.warn_on_long_titles([{"title": _long(cs.TICKET_TITLE_WARN_CHARS)}])
    warn.assert_not_called()


def test_the_target_stays_below_the_warn_threshold():
    """목표(프롬프트에 싣는 값) < 경고 임계(코드가 재는 값).

    둘이 뒤집히면 목표를 지킨 제목마다 경고가 울려 계측이 무의미해진다.
    """
    assert cs.TICKET_TITLE_TARGET_CHARS < cs.TICKET_TITLE_WARN_CHARS


def test_tickets_are_returned_unchanged():
    """🔴 계측은 티켓을 건드리지 않는다 — 같은 객체가 그대로 나와야 한다."""
    tickets = [{"title": _long(200), "description": "d"}]
    out = cs.warn_on_long_titles(tickets, project_id=1)

    assert out is tickets
    assert out[0]["title"] == _long(200)   # 잘리지 않는다
    assert len(out) == 1                   # 떨어지지도 않는다


@pytest.mark.parametrize("tickets", [None, [], [None], ["문자열"], [{}], [{"title": None}]])
def test_malformed_input_never_raises(tickets):
    """부가 기능이므로 어떤 입력에도 티켓 생성을 깨뜨리지 않는다."""
    assert cs.warn_on_long_titles(tickets) is tickets


def test_a_broken_logger_does_not_break_generation():
    """계측이 터져도 티켓은 나온다 — fail-safe 가 이 함수의 존재 조건이다."""
    tickets = [{"title": _long(200)}]
    with patch.object(cs.logger, "warning", side_effect=RuntimeError("boom")):
        assert cs.warn_on_long_titles(tickets) is tickets


# --------------------------------------------------------------------------
# 2. 배선 — 생성기의 **두 반환 경로 모두** 계측을 태우는가
# --------------------------------------------------------------------------

def _service():
    svc = cs.ClaudeService()
    svc._pty_runtime = MagicMock()
    return svc


@pytest.mark.asyncio
async def test_normal_path_measures_and_returns_the_same_tickets():
    generated = [{"title": _long(120), "category": "spec"}]
    svc = _service()

    with patch.object(cs, "_prompt_only_cwd", return_value="."), \
         patch.object(svc, "_run_json_phase_via_pty",
                      new=AsyncMock(return_value=({"tickets": generated}, MagicMock()))), \
         patch.object(cs.logger, "warning") as warn:
        out = await svc.generate_tickets_from_prompt("요청", project_id=71)

    assert out == generated
    assert any("[TICKET-TITLE]" in str(c.args[0]) for c in warn.call_args_list), \
        "정상 경로가 제목 계측을 태우지 않는다"


@pytest.mark.asyncio
async def test_fallback_path_is_measured_too():
    """⚠️ 생성기가 빈 결과를 내면 단일 생성 폴백으로 빠진다. 그 경로도 제목을 만든다 —
    한쪽만 재면 계측에 구멍이 남고, 하필 그쪽이 품질이 더 나쁜 경로다."""
    svc = _service()

    with patch.object(cs, "_prompt_only_cwd", return_value="."), \
         patch.object(svc, "_run_json_phase_via_pty",
                      new=AsyncMock(return_value=({"tickets": []}, MagicMock()))), \
         patch.object(svc, "generate_ticket_from_prompt",
                      new=AsyncMock(return_value={"title": _long(120), "category": "spec"})), \
         patch.object(cs.logger, "warning") as warn:
        out = await svc.generate_tickets_from_prompt("요청", project_id=71)

    assert out == [{"title": _long(120), "category": "spec"}]
    assert any("[TICKET-TITLE]" in str(c.args[0]) for c in warn.call_args_list), \
        "폴백 경로가 제목 계측을 태우지 않는다"


@pytest.mark.asyncio
async def test_a_short_title_passes_through_without_a_warning():
    generated = [{"title": "좌측 메뉴 1뎁스 그룹 간격 16px → 8px 로 좁히기", "category": "spec"}]
    svc = _service()

    with patch.object(cs, "_prompt_only_cwd", return_value="."), \
         patch.object(svc, "_run_json_phase_via_pty",
                      new=AsyncMock(return_value=({"tickets": generated}, MagicMock()))), \
         patch.object(cs.logger, "warning") as warn:
        out = await svc.generate_tickets_from_prompt("요청", project_id=71)

    assert out == generated
    assert not any("[TICKET-TITLE]" in str(c.args[0]) for c in warn.call_args_list)


# --------------------------------------------------------------------------
# 3. 회귀 방지 (보조) — 규칙이 통째로 사라지는 것만 잡는다
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_prompt_still_carries_the_load_bearing_clauses():
    """⚠️ 약한 테스트다. 모델이 규칙을 지키는지는 아무것도 보장하지 않는다.

    잠그는 것은 딱 하나 — 아래 조항들이 **프롬프트에서 사라지면** 빨개진다는 것.
    각 조항은 실측으로 하나씩 얻은 것이라(관찰문 → 작업문 · 식별값 유지 · 이름 나열 금지 ·
    괄호 이유절 금지) 지우면 그때 관측된 실패가 그대로 돌아온다.
    """
    captured = {}

    async def _capture(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return ({"tickets": [{"title": "t"}]}, MagicMock())

    svc = _service()
    with patch.object(cs, "_prompt_only_cwd", return_value="."), \
         patch.object(svc, "_run_json_phase_via_pty", new=AsyncMock(side_effect=_capture)):
        await svc.generate_tickets_from_prompt("요청", project_id=71)

    prompt = captured["prompt"]
    # ⚠️ **공백을 접고 비교한다.** 접지 않으면 줄바꿈·들여쓰기를 그대로 담게 되어,
    # 문구도 의미도 그대로인 채 **한 줄로 합치기만 해도** "조항이 사라졌다"고 빨개진다.
    # 그건 오탐 중에서도 나쁜 쪽이다 — 문단을 손보던 사람이 자기가 조항을 지운 줄 알고
    # 되돌린다. 잠글 것은 조항의 **존재**이지 줄바꿈 위치가 아니다.
    flat = " ".join(prompt.split())
    for clause in (
        "STATEMENT OF WORK",              # 관찰문이 아니라 작업문
        "KEEP the concrete values",       # 16px → 8px 를 지운 v1 의 실패
        "FEATURE AREA",                   # 영역명을 길이 때문에 버리지 않는다
        "At most ONE component",          # 컴포넌트 나열 → 그룹 + 개수
        "never an explanation, and never a list of component or file names",  # 괄호 조항
    ):
        assert " ".join(clause.split()) in flat, f"프롬프트에서 사라진 조항: {clause!r}"

    # 목표 글자수는 상수에서 온다 — 프롬프트에 숫자를 손으로 적으면 두 곳이 갈라진다.
    assert str(cs.TICKET_TITLE_TARGET_CHARS) in prompt

    # 이 한 줄이 v1 의 근본 원인이었다. 되돌아오면 제목이 다시 자족적으로 길어진다.
    assert "an AI reading ONLY the title" not in prompt


# --------------------------------------------------------------------------
# 4. 자동생성 계열 배선 — 프롬프트는 범위 밖이지만 **계측은 범위 안**이다
# --------------------------------------------------------------------------
#
# 실측(alpha, created_time >= '2026-08-20', 407건) — 70자 초과 128건의 출처:
#     (대괄호 없음)     55건 43%  중앙값 64자 / 초과율 34%   ← 생성기(이 PR 이 프롬프트를 고침)
#     [Browser Test]  40건 31%  중앙값 95자 / 초과율 91%
#     기타 대괄호       18건 14%  중앙값 54자 / 초과율 13%
#     [CODE REVIEW]   15건 12%  중앙값 97자 / 초과율 94%
#     ([Auto-Bug] 47건은 고정 템플릿이라 전부 42자 — 문제 없음)
#
# 🔴 이 PR 은 "경고가 쌓는 분포가 다음에 값을 고칠 유일한 근거"라고 말한다. 그렇다면 초과의
# 43%를 만드는 두 계열을 계측에서 빼면 그 주장이 스스로 무너진다. 프롬프트를 안 고치는 것과
# 재지 않는 것은 다른 결정이다.
#
# ⚠️ **여기서 소스 문자열을 검사하면 안 된다.** `assert '... in ("create", "recur", "park")'
# in src` 류는 철자와 순서까지 잠근다. 동작이 같거나 더 나은 변경 — 튜플 순서 바꾸기, 판정을
# 모듈 상수로 추출하기, 계측을 dedup 뒤로 옮기기 — 에도 빨개지면서 "게이트가 사라졌다"고
# **거짓말한다.** 그 메시지를 읽은 사람은 자기가 뭘 지운 줄 알고 되돌린다. 이 파일이 프롬프트
# 문구 테스트에서 이미 한 번 저지른 실수이고, 이 저장소가 두 곳에 적어 둔 판단이다
# (CLAUDE.md 브라우저테스트 절 · tests/test_attachment_text_wiring.py).
#
# 그래서 셋 다 **실제로 함수를 태우고, 재어진 제목 == 실제로 만든 제목** 을 본다.


class _Recorder:
    """`warn_on_long_titles` 대역. 재어진 제목을 모으고 입력을 그대로 돌려준다."""

    def __init__(self):
        self.titles = []

    def __call__(self, tickets, project_id=None):
        for t in tickets or []:
            if isinstance(t, dict) and t.get("title"):
                self.titles.append(t["title"])
        return tickets


class _AnyResult:
    """어떤 모양으로 소비돼도 '비어 있음'을 답하는 결과 객체."""

    def __init__(self, rows=None, scalar=0):
        self._rows = list(rows or [])
        self._scalar = scalar

    def all(self):
        return self._rows

    def scalars(self):
        return self

    def scalar(self):
        return self._scalar

    def scalar_one_or_none(self):
        return None


class _RecordingSession:
    def __init__(self, result=None):
        self._result = result or _AnyResult()
        self.added = []
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, *a, **k):
        return self._result

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed = True

    async def flush(self):
        return None

    async def refresh(self, obj):
        return None


@pytest.mark.asyncio
async def test_code_review_measures_only_the_titles_it_files():
    """🔴 dedup 으로 빠진 지적은 재지 않아야 한다.

    같은 범위에서 `_register_tickets` 는 패스마다 불리고(실측 `RANGE_PASSES` 1·1·2·3,
    상한 4), 리뷰어에겐 클론 전체가 주어져 diff 슬라이스 밖 결함도 신고하므로 앞 패스가
    낸 것을 뒤 패스가 다시 낸다(#3807 → #3808). dedup **앞**에서 재면 한 제목이 최대
    4번 계상돼, 그 계열의 초과율이 실제보다 부풀려진 채로 분포에 남는다.
    """
    from app.services import code_review_service as crs

    long_a, long_b = "가" * 120, "나" * 120
    issues = [
        {"title": long_a, "severity": "critical", "file": "a", "description": "d"},
        {"title": long_b, "severity": "high", "file": "b", "description": "d2"},
    ]
    session = _RecordingSession()
    rec = _Recorder()

    async def dup(_db, _pid, new_title, _existing):
        return long_a in new_title          # 첫 건은 dedup 으로 빠진다

    with patch("app.models.async_session_maker", lambda: session), \
         patch("app.services.browser_test_service.BrowserTestService._is_duplicate_bug",
               new=AsyncMock(side_effect=dup)), \
         patch.object(crs, "warn_on_long_titles", rec):
        created = await crs.code_review_service._register_tickets(project_id=71, issues=issues)

    filed = [t.title for t in session.added]
    assert created == 1 and len(filed) == 1
    assert rec.titles == filed, \
        f"재어진 제목이 실제로 만든 티켓과 다르다 (measured={rec.titles}, filed={filed})"


@pytest.mark.asyncio
async def test_browser_test_measures_only_the_titles_it_files():
    """⚠️ skip/suppress 까지 세면 안 된다.

    미검수 프로젝트는 10분 주기로 계속 도는데, 이미 열린 티켓과 같은 버그는 `skip_open`
    으로 떨어진다. 그 갈래를 세면 한 번 filed 된 제목이 **검수될 때까지 매 주기** 분포에
    다시 들어간다.
    """
    from app.services import browser_test_service as bts

    fresh = "[Browser Test] 새 버그 " + "라" * 110
    dupe = "[Browser Test] 이미 열린 버그 " + "마" * 110

    # 결정 객체의 **모양은 판정 함수가 정본**이므로, 손으로 짓지 않고 실제 함수에서 받아온다
    # (패치 전에 한 번 부른다 — 패치 안에서 부르면 자기 자신을 다시 부른다).
    Decision = type(bts.BrowserTestService.decide_bug_actions(
        [{"title": "seed"}], [], [], [], 3, sig_by_title={}, unresolved_in_window=0)[0])

    def fake_decisions(bugs, *a, **k):
        return [
            Decision("skip_open", {"title": "d"}, dupe, "이미 열린 버그"),
            Decision("create", {"title": "f"}, fresh, "새 버그"),
        ]

    session = _RecordingSession()
    rec = _Recorder()

    with patch("app.models.async_session_maker", lambda: session), \
         patch.object(bts.BrowserTestService, "decide_bug_actions", fake_decisions), \
         patch("app.services.claude_service.warn_on_long_titles", rec):
        await bts.BrowserTestService._create_bug_tickets(71, [{"title": "x"}, {"title": "y"}])

    filed = [t.title for t in session.added]
    assert filed == [fresh], f"만들어진 티켓이 예상과 다르다: {filed}"
    assert rec.titles == filed, (
        "skip 된 제목까지 쟀다 — 10분 주기라 검수될 때까지 매 주기 재계상된다 "
        f"(measured={rec.titles}, filed={filed})"
    )


@pytest.mark.asyncio
async def test_chat_raw_action_fallback_is_measured():
    """⚠️ 이 폴백은 `generate_tickets_from_prompt` 를 거치지 않는다.

    그래서 생성기 안의 계측도 안 탄다. `test_fallback_path_is_measured_too` 가 덮는 것은
    생성기 **내부** 폴백이지 이쪽이 아니다. 하필 구조화 보정이 빠진, 품질이 더 나쁜
    경로다(발화 기록: 2026-08-25 두 턴).
    """
    from app.services import conversation_service as conv
    from app.services.claude_service import claude_service as _claude

    long_title = "다" * 120
    rec = _Recorder()
    session = _RecordingSession()

    async def boom(*a, **kw):
        raise RuntimeError("structured generation failed")

    with patch.object(conv, "async_session_maker", lambda: session), \
         patch.object(_claude, "generate_tickets_from_prompt", boom), \
         patch("app.services.claude_service.warn_on_long_titles", rec):
        out = await conv._create_ticket(
            71, {"title": long_title, "description": "본문", "category": "spec"}, notices=[])

    assert out and out[0]["title"] == long_title, "폴백 티켓이 원문 제목을 잃었다"
    assert rec.titles == [long_title], \
        f"raw-action 폴백이 계측을 안 탄다 (measured={rec.titles})"
