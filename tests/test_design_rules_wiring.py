"""디자인 규율이 실제 티켓 프롬프트에 **실려 나가는지** 배선 테스트.

`design_rules_service` 자체는 `tests/test_design_rules_service.py`가 다룬다. 여기서 막는 건
다른 실패다 — 서비스는 멀쩡한데 `execute_ticket`의 프롬프트 f-string에서 `{design_rules_section}`
자리가 사라지는 경우. 그러면 아무 테스트도 깨지지 않은 채 규칙이 조용히 증발한다.

순서도 함께 고정한다: 요약을 거친 일반 가이드(`guides_section`)보다 **뒤**에 와야 상충 시
원문 상한이 남는다.
"""

from types import SimpleNamespace

import pytest

from app.services.claude_service import ClaudeService

TOKENS_CSS = ":root {\n  --volt: #CBF23C;\n  --s4: 16px;\n}\n"


def _ok_result():
    """`_run_phase_via_pty`의 성공 반환값 최소 형태."""
    return SimpleNamespace(
        status="success",
        output_text="작업 완료",
        raw_output_text="작업 완료",
        marker_payload=None,
        failure_reason=None,
        session_id="test-session",
        exit_code=0,
    )


@pytest.fixture
def capture_prompt(monkeypatch):
    """`execute_ticket`이 조립한 최종 프롬프트를 돌려준다.

    예외로 가로채지 않는다 — `execute_ticket`이 넓은 try/except로 감싸고 있어서
    예외를 던지면 프롬프트가 아니라 `None`만 돌아온다(실제로 그렇게 한 번 헛다리를 짚었다).
    """

    def _run(svc, working_directory, ticket_type="web"):
        seen = {}

        async def fake_phase(**kwargs):
            seen["prompt"] = kwargs["prompt"]
            return _ok_result()

        monkeypatch.setattr(svc, "_run_phase_via_pty", fake_phase)

        async def _go():
            await svc.execute_ticket(
                ticket_title="프로필 화면에 팔로워 수 배지 추가",
                ticket_description="프로필 상단에 배지를 넣는다",
                ticket_type=ticket_type,
                working_directory=str(working_directory),
                ticket_id=4242,
                project_id=241,
                guides="# Guide: web_dev_guide.md\n요약된 일반 가이드 본문\n",
            )
            assert "prompt" in seen, "프롬프트가 조립되지 않았다"
            return seen["prompt"]

        return _go()

    return _run


@pytest.mark.asyncio
async def test_web_ticket_prompt_carries_rules_and_project_tokens(tmp_path, capture_prompt):
    (tmp_path / "src/app").mkdir(parents=True)
    (tmp_path / "src/app/globals.css").write_text(TOKENS_CSS, encoding="utf-8")

    prompt = await capture_prompt(ClaudeService(), tmp_path)

    assert "디자인 규율" in prompt
    assert "--volt: #CBF23C" in prompt, "프로젝트 토큰이 프롬프트에 실려야 한다"
    assert "letter-spacing" in prompt, "정량 상한이 프롬프트에 실려야 한다"
    assert "판단형 원칙" in prompt


@pytest.mark.asyncio
async def test_design_rules_come_after_the_summarized_guides(tmp_path, capture_prompt):
    """요약된 일반 가이드를 덮어써야 하므로 뒤에 온다."""
    prompt = await capture_prompt(ClaudeService(), tmp_path)

    assert prompt.index("요약된 일반 가이드 본문") < prompt.index("디자인 규율")


@pytest.mark.asyncio
async def test_design_rules_come_after_the_base_template(tmp_path, capture_prompt):
    """base_ticket_execution.md 의 「the guide wins」를 덮어야 하므로 그 뒤에 와야 한다.

    실측(#99051·#99052): 앞에 뒀더니 「the guide wins」가 뒤에 남아, 지정받은 `#FFD400`·
    `border-radius:28px`·`uppercase` 를 전부 토큰·상한값으로 바꿔치기했다.
    """
    prompt = await capture_prompt(ClaudeService(), tmp_path)

    guide_wins = prompt.index("follow the GUIDE, not the description")
    assert guide_wins < prompt.index("디자인 규율"), (
        "디자인 규율이 base_template 보다 앞에 있으면 「the guide wins」가 뒤에 남아 이긴다"
    )


@pytest.mark.asyncio
async def test_precedence_clause_scopes_the_guide_wins_rule_to_platform_contract(
    tmp_path, capture_prompt
):
    """플랫폼 계약(env·엔드포인트·스키마·라이브러리)에서는 여전히 가이드가 이겨야 한다.

    티켓 #2005(결제 전면 파손)의 근거를 약화시키면 안 된다.
    """
    prompt = await capture_prompt(ClaudeService(), tmp_path)
    clause = prompt[prompt.index("디자인 규율"):]

    assert "플랫폼 계약 전용" in clause
    assert "환경변수 이름" in clause and "DB 스키마" in clause
    assert "거기서는 여전히 가이드가 이긴다" in clause
    assert "토큰으로\n  치환하지 않는다" in clause or "치환하지 않는다" in clause


@pytest.mark.asyncio
@pytest.mark.parametrize("ptype", ["mobile", "api"])
async def test_non_web_ticket_prompt_has_no_design_section(tmp_path, capture_prompt, ptype):
    (tmp_path / "src/app").mkdir(parents=True)
    (tmp_path / "src/app/globals.css").write_text(TOKENS_CSS, encoding="utf-8")

    prompt = await capture_prompt(ClaudeService(), tmp_path, ticket_type=ptype)

    assert "디자인 규율" not in prompt
