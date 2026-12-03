"""첫 티켓 한정 빌드 게이트 단위 테스트.

핵심 계약:
- web + 완료 티켓 0건(첫 티켓) → 빌드 통과 조건 섹션 주입
- 그 외 모든 경우(둘째 티켓 이후 / mobile·api / project_id 없음 / DB 예외) → 빈 문자열
  = **종전 동작 유지**. 이 게이트는 어떤 경우에도 티켓 실행을 막지 않는다.
"""

import pytest

import app.models.database as app_db
from app.services import first_ticket_build_gate as gate


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar(self):
        return self._value


class _FakeSession:
    """execute()가 정해진 개수를 돌려주는 최소 세션."""

    def __init__(self, count, raises=None):
        self._count = count
        self._raises = raises
        self.executed = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, _stmt):
        self.executed += 1
        if self._raises:
            raise self._raises
        return _FakeResult(self._count)


def _patch_session(monkeypatch, count=0, raises=None):
    session = _FakeSession(count, raises)
    monkeypatch.setattr(app_db, "async_session_maker", lambda: session)
    return session


@pytest.mark.asyncio
async def test_web_first_ticket_injects_section(monkeypatch):
    """web + 완료 티켓 0건 → 섹션 주입."""
    _patch_session(monkeypatch, count=0)

    out = await gate.build_first_ticket_build_gate_section(
        project_id=88, ticket_id=2647, project_type="web"
    )

    assert out.strip(), "첫 티켓에는 섹션이 주입되어야 한다"
    # 완료 조건이 명시되어야 한다 (이관 가이드와 같은 계약)
    assert "npm run build" in out
    assert "끝난 것이 아니다" in out
    # tsc 만으로 부족하다는 근거가 함께 있어야 한다
    assert "tsc --noEmit" in out


@pytest.mark.asyncio
async def test_web_second_ticket_returns_empty(monkeypatch):
    """완료 티켓이 이미 있으면 → 빈 문자열(종전 동작)."""
    _patch_session(monkeypatch, count=1)

    out = await gate.build_first_ticket_build_gate_section(
        project_id=88, ticket_id=2700, project_type="web"
    )

    assert out == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("ptype", ["mobile", "", None])
async def test_non_web_returns_empty_without_db(monkeypatch, ptype):
    """web 도 api 도 아니면 DB를 조회하지도 않고 빈 문자열. (api 는 TypeScript API 만 스택일 수
    있어 스택을 한 번 조회한다 — 아래 테스트.)"""
    session = _patch_session(monkeypatch, count=0)

    out = await gate.build_first_ticket_build_gate_section(
        project_id=88, ticket_id=1, project_type=ptype
    )

    assert out == ""
    assert session.executed == 0, "web 이 아니면 DB 조회를 하지 않아야 한다"


@pytest.mark.asyncio
async def test_an_api_project_is_gated_only_when_it_is_the_typescript_api_stack(monkeypatch):
    session = _patch_session(monkeypatch, count=0)

    async def not_ts(pid):
        return False
    monkeypatch.setattr(gate, "_is_ts_stack", not_ts)
    assert await gate.build_first_ticket_build_gate_section(project_id=88, ticket_id=1, project_type="api") == ""
    assert session.executed == 0

    async def ts(pid):
        return True
    monkeypatch.setattr(gate, "_is_ts_stack", ts)
    assert "npm run build" in await gate.build_first_ticket_build_gate_section(
        project_id=88, ticket_id=1, project_type="api")


@pytest.mark.asyncio
async def test_missing_project_id_returns_empty(monkeypatch):
    session = _patch_session(monkeypatch, count=0)

    out = await gate.build_first_ticket_build_gate_section(
        project_id=None, ticket_id=1, project_type="web"
    )

    assert out == ""
    assert session.executed == 0


@pytest.mark.asyncio
async def test_db_failure_returns_empty_and_never_raises(monkeypatch):
    """DB 예외 시 예외를 밖으로 던지지 않고 빈 문자열 — 티켓 실행을 막지 않는다."""
    _patch_session(monkeypatch, count=0, raises=RuntimeError("db down"))

    out = await gate.build_first_ticket_build_gate_section(
        project_id=88, ticket_id=2647, project_type="web"
    )

    assert out == ""


@pytest.mark.asyncio
async def test_case_insensitive_project_type(monkeypatch):
    _patch_session(monkeypatch, count=0)

    out = await gate.build_first_ticket_build_gate_section(
        project_id=88, ticket_id=2647, project_type="WEB"
    )

    assert out.strip()


@pytest.mark.asyncio
async def test_self_excluded_from_completed_count(monkeypatch):
    """자기 자신은 완료 집계에서 제외한다 — 재실행 시에도 첫 티켓 판정이 유지되도록."""
    from sqlalchemy import select, func
    from app.models.ticket import Ticket

    captured = {}

    class _CapturingSession(_FakeSession):
        async def execute(self, stmt):
            captured["stmt"] = str(stmt.compile(compile_kwargs={"literal_binds": True}))
            return _FakeResult(0)

    monkeypatch.setattr(app_db, "async_session_maker", lambda: _CapturingSession(0))

    await gate.build_first_ticket_build_gate_section(
        project_id=88, ticket_id=2647, project_type="web"
    )

    assert "2647" in captured["stmt"], "ticket_id 제외 조건이 쿼리에 있어야 한다"
    assert "88" in captured["stmt"]


# ---------------------------------------------------------------------------
# 배선 확인: execute_ticket 이 실제로 이 섹션을 프롬프트에 싣는가
# (게이트 함수만 맞고 f-string 에 안 끼워졌으면 프로덕션에서 무효다)
# ---------------------------------------------------------------------------

import types


def _fake_pty_result():
    return types.SimpleNamespace(
        status="success",
        output_text="done",
        raw_output_text="",
        marker_payload=None,
        session_id="test",
        failure_reason=None,
        exit_code=0,
        timed_out=False,
        idle_timed_out=False,
    )


async def _capture_prompt(monkeypatch, tmp_path, completed_count, project_type="web"):
    """execute_ticket 을 돌리되 Claude 호출만 가로채 프롬프트를 돌려준다."""
    from app.services.claude_service import ClaudeService

    _patch_session(monkeypatch, count=completed_count)

    captured = {}

    async def fake_run_phase(self, **kwargs):
        captured["prompt"] = kwargs.get("prompt", "")
        return _fake_pty_result()

    monkeypatch.setattr(ClaudeService, "_run_phase_via_pty", fake_run_phase)

    svc = ClaudeService()
    await svc.execute_ticket(
        ticket_title="체크리스트 앱",
        ticket_description="할 일 추가/체크/삭제",
        ticket_type=project_type,
        working_directory=str(tmp_path),
        ticket_id=2647,
        project_id=88,
        guides="(guides)",
    )
    return captured.get("prompt", "")


@pytest.mark.asyncio
async def test_execute_ticket_includes_gate_on_first_ticket(monkeypatch, tmp_path):
    prompt = await _capture_prompt(monkeypatch, tmp_path, completed_count=0)
    assert "npm run build" in prompt
    assert "이 티켓의 완료 조건" in prompt


@pytest.mark.asyncio
async def test_execute_ticket_omits_gate_on_later_ticket(monkeypatch, tmp_path):
    prompt = await _capture_prompt(monkeypatch, tmp_path, completed_count=3)
    assert prompt.strip(), "프롬프트가 비어 있으면 부정 단언이 무의미하다"
    assert "이 티켓의 완료 조건" not in prompt


@pytest.mark.asyncio
async def test_execute_ticket_omits_gate_for_mobile(monkeypatch, tmp_path):
    prompt = await _capture_prompt(monkeypatch, tmp_path, completed_count=0, project_type="mobile")
    assert prompt.strip(), "프롬프트가 비어 있으면 부정 단언이 무의미하다"
    assert "이 티켓의 완료 조건" not in prompt
