"""번호 매긴 구현 범위를 항목별로 보고하게 하는 규칙이 실제 티켓 프롬프트까지 가는지.

⚠️ **이 규칙이 막는 것은 "못 한 것"이 아니라 "못 한 것을 안 적는 것"이다.**

실측(#3566): 첨부 지시서의 6항목(SSRF 방어 / 자원 제한 / 작업 큐와 분산락 / 부분 실패 처리 /
버전 추적 / 전체 회귀검증) 중 2개만 구현했는데 요약은 `All four tasks are complete.` 로
시작했다. **유닛 테스트도 빌드도 통과**했으므로 하류의 어떤 단계도 잡지 못했고, 사람이 지시서
목차와 커밋을 손으로 대조해서야 드러났다. #3550 도 같은 모양이다(6항목 중 3개 누락 — §3.4
`DOM 기반 HTML 파싱` 은 조용히 건너뛰어 **다음 티켓**이 `html.ts` 를 231줄 새로 만들어 주웠다).

대안으로 검토한 커버리지 게이트(완료 시 항목 대조 → 누락분 후속 티켓 자동 생성)는 보류했다 —
6개월간 텍스트 첨부 30건 중 이 구조를 가진 것은 **4건뿐**이고(전부 한 프로젝트), 그 4건의
누락 2건은 **둘 다 sonnet 배정**이 원인이라 첨부를 생성기에 싣는 변경(PR #230)이 같은 원인을
먼저 고친다(opus 2건은 요약을 `§3.1` 형식으로 써서 전 항목을 대응했다). 이 규칙은 그 뒤에
남는 관측성을 **AI 호출 0회**로 확보하는 값싼 쪽이다.

여기서 막는 실패는 둘이다 — 규칙이 md 에서 지워지는 것, 그리고 md 는 멀쩡한데
`execute_ticket` 의 프롬프트 f-string 에서 `{base_template}` 자리가 사라지는 것.
후자는 아무 테스트도 깨지지 않은 채 규칙이 조용히 증발한다.
"""

from types import SimpleNamespace

import pytest

from app.services.claude_service import ClaudeService, claude_service

RULE_HEADING = "Numbered Scope Lists Must Be Answered Item by Item"


def _ok_result():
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
    """`execute_ticket` 이 조립한 최종 프롬프트를 돌려준다.

    예외로 가로채지 않는다 — `execute_ticket` 이 넓은 try/except 로 감싸고 있어 예외를
    던지면 프롬프트가 아니라 `None` 만 돌아온다.
    """

    def _run(svc, working_directory, ticket_description="상단에 배지를 넣는다"):
        seen = {}

        async def fake_phase(**kwargs):
            seen["prompt"] = kwargs["prompt"]
            return _ok_result()

        monkeypatch.setattr(svc, "_run_phase_via_pty", fake_phase)

        async def _go():
            await svc.execute_ticket(
                ticket_title="지시서 반영",
                ticket_description=ticket_description,
                ticket_type="web",
                working_directory=str(working_directory),
                ticket_id=4242,
                project_id=241,
                guides="# Guide: web_dev_guide.md\n요약된 일반 가이드 본문\n",
            )
            assert "prompt" in seen, "프롬프트가 조립되지 않았다"
            return seen["prompt"]

        return _go()

    return _run


class TestRuleContent:
    """규칙이 md 에서 지워지거나 무뎌지지 않게 고정한다."""

    @staticmethod
    def _base():
        return claude_service._load_template("base_ticket_execution")

    def test_rule_section_is_present(self):
        assert RULE_HEADING in self._base()

    def test_requires_naming_unaddressed_items_with_reason(self):
        """빠뜨린 항목을 **이름과 이유로** 적게 하는 것이 규칙의 전부다."""
        t = self._base()
        assert "could not address" in t
        assert "with the reason" in t

    def test_forbids_the_blanket_completion_claim(self):
        """#3566 이 실제로 쓴 문장 형태가 금지 예시로 박혀 있어야 한다."""
        t = self._base()
        assert "All tasks are complete" in t
        assert "모든 항목 반영 완료" in t

    def test_carries_the_measured_incident(self):
        """숫자·티켓번호 없는 규칙은 다음 사람이 지운다."""
        t = self._base()
        assert "#3566" in t
        assert "All four tasks are complete." in t
        assert "#3550" in t

    def test_does_not_license_stopping_early(self):
        """⚠️ '못 한 건 적으면 된다' 로 읽히면 완주 동기를 낮춘다 — 반대 문장이 있어야 한다."""
        assert "does **not** license stopping early" in self._base()

    def test_the_stopping_early_guard_is_normative_not_an_anecdote_footnote(self):
        """⚠️ 그 문장이 `> 🔴 Real failure` 인용 블록 **안**에 있으면 규범이 아니라 일화의
        꼬리로 읽힌다. 규범 문장은 규범 자리(본문)에 있어야 한다."""
        t = self._base()
        guard = t.index("does **not** license stopping early")
        incident = t.index("Real failure (Ticket #3566)")
        assert guard < incident, "조기 종료 방지 문장이 사례 인용 블록 안으로 밀려났다"

    def test_expectation_comes_before_the_disclosure_duty(self):
        """공시 의무부터 시작하면 '안 한 것을 적는 것'이 산출물처럼 읽힌다.

        순서: ① 전 항목을 시도한다 → ② 정산 줄 → ③ 항목별로 쓴다 → ④ 못 한 것을 적는다.
        """
        t = self._base()
        assert t.index("Attempt every numbered item") < t.index("could not address")

    def test_is_scoped_to_numbered_lists(self):
        """번호 매긴 범위가 없는 평범한 티켓의 요약 형식까지 바꾸지 않는다."""
        t = self._base()
        section = t[t.index(RULE_HEADING):][:2600]
        assert "attached specification document" in section
        assert "### 3.1" in section

    def test_explicitly_excludes_ordinary_numbered_plans(self):
        """⚠️ 이게 [Q2] 의 핵심이다 — 「평범한 티켓은 안 바뀐다」가 **문언에 있어야** 한다.

        실측: `### 3.1` 꼴은 티켓 설명 2,459건 중 **0건**(첨부에만 있다)인데, 평범한
        `1. 2. 3.` 번호 목록은 **1,190건(48%)** 이다. 절 제목("Numbered Scope Lists")과
        첫 문장만 읽으면 그 절반이 걸린다. 괄호 안 예시는 "이런 것"이지 "이것만"이 아니므로
        **부정 예시**가 없으면 넓게 읽어도 규칙 위반이 아니다.
        """
        t = self._base()
        assert "is NOT a numbered scope" in t
        assert "1,190" in t and "2,459" in t
        assert "do **not** apply to them" in t or "does **not** apply to them" in t

    def test_requires_the_reconciliation_line_first(self):
        """정산 줄이 **맨 앞**이어야 하는 이유는 하류 도구가 앞부분만 가져가기 때문이다."""
        t = self._base()
        assert "구현 범위 6항목 중 4항목 반영 / 2항목 미착수 (§3.4, §3.6)" in t
        assert "must be **first**" in t


class TestRuleReachesThePrompt:
    @pytest.mark.asyncio
    async def test_rule_is_carried_into_the_executor_prompt(self, tmp_path, capture_prompt):
        """md 는 멀쩡한데 프롬프트 f-string 에서 자리가 사라지는 실패를 막는다."""
        prompt = await capture_prompt(ClaudeService(), tmp_path)

        assert RULE_HEADING in prompt
        assert "could not address" in prompt

    @pytest.mark.asyncio
    async def test_rule_survives_alongside_the_existing_summary_format(
        self, tmp_path, capture_prompt
    ):
        """기존 요약 규칙을 대체하는 게 아니라 그 옆에 붙는다."""
        prompt = await capture_prompt(ClaudeService(), tmp_path)

        assert "Output Summary After Work Completion" in prompt
        assert prompt.index("Output Summary After Work Completion") < prompt.index(RULE_HEADING)


class TestKnowledgeBaseCoupling:
    """⚠️ 이 요약은 다음 티켓의 **과거 사례(교훈)** 의 재료가 된다.

    `ticket_executor._record_ticket_knowledge` → `lesson_service` 추출기가 `solution` 을 읽고
    증상·원인·해결·피할 것을 뽑아 이후 티켓의 `similar_cases`·사례 주입에 내놓는다. 즉 6항목 중
    2개만 하고 COMPLETED 된 티켓의 요약이 "이렇게 하면 된다" 는 교훈이 될 수 있다. 선례가
    있다 — #3378 이 2줄짜리 테스트 단언만 커밋하고 통과한 것을 (당시의 JSON 사례가) ✅ 성공
    패턴으로 적었다. 정산 줄을 맨 앞에 두면 추출기가 "일부만 반영"을 먼저 읽는다.

    (예전 JSON 사례는 `solution` 앞 300자만 잘라 주입했다 — 그 경로는 2026-10-15 에 은퇴했다.)
    """

    def test_the_extractor_reads_the_summary(self):
        """추출기가 요약을 읽지 않게 되면 '맨 앞' 요구의 근거 하나가 없어진다 — 그때 규칙을 다시 본다."""
        from app.services import lesson_service as ls

        snap = ls.TicketSnapshot(ticket_id=1, project_id=1, success=True, category="bug", title="t",
                                 description="d", failure_reason="",
                                 solution="구현 범위 6항목 중 4항목 반영 / 2항목 미착수 (§3.4, §3.6)")
        assert "구현 범위 6항목 중 4항목 반영" in ls.build_prompt(snap)
