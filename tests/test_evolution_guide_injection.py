"""팩토리 자기수정 안전 규칙이 자기수정 티켓에 실린다.

⚠️ 2026-04-02 Autopilot 도입 때 만든 `evolution_guide`(불변 파일 목록 · ODD 금지 목록)는
`is_evolution=True` 일 때만 실리는데, `ticket_executor` 가 그 인자를 넘기지 않아
**4개월간 한 번도 주입되지 않았다.** 그동안 `[RCA:factory_issue]` · `[Immune]` 티켓이
팩토리 코드를 자동 수정했고, 그 프롬프트에 "인증·결제 로직 수정 금지" 같은 규칙이 없었다.

증상이 조용했던 이유: 설계 전체(가이드 + 배제 로직)가 함께 죽어 있어서 아무 로그도
남지 않았다. 가이드 본문이 낡은 것(`services 27 files` vs 실제 71개)도 같은 이유다 —
한 번도 안 쓰였으니 아무도 안 봤다.

⚠️ 이 인자 한 줄은 **가이드 구성을 바꾼다** — `is_evolution and not always` 때문에
프로젝트 타입 가이드가 대신 빠진다. 그게 원 설계의 의도이므로 따르되, 무엇이 빠지는지
로그로 드러낸다. 그 배제는 4개월간 발화한 적이 없어 **검증된 적이 없기 때문**이다.
"""
import logging
import sys

import pytest

from app.services.claude_service import ClaudeService  # noqa: F401
from app.services.ticket_executor import TicketExecutor

cs = sys.modules["app.services.claude_service"]


@pytest.fixture
def service():
    return cs.ClaudeService()


class TestEvolutionGuideIsInjected:
    def test_evolution_ticket_gets_the_safety_guide(self, service):
        _, names = service.collect_applicable_guides(
            project_type="api", ticket_category="bug", is_evolution=True,
            ticket_text="RCA: 티켓 실행이 실패한다")
        assert "evolution_guide.md" in names

    def test_normal_ticket_never_gets_it(self, service):
        _, names = service.collect_applicable_guides(
            project_type="api", ticket_category="bug", ticket_text="응답 코드 수정")
        assert "evolution_guide.md" not in names

    def test_unit_test_guide_survives_in_evolution_tickets(self, service):
        """`always: true` 는 배제를 통과한다 — 설계자도 일부 일반 규칙은 필요하다고 봤다."""
        _, names = service.collect_applicable_guides(
            project_type="api", ticket_category="bug", is_evolution=True,
            ticket_text="RCA: 티켓 실행이 실패한다")
        assert "unit_test_writing_guide.md" in names

    def test_excluded_project_type_guides_are_named_in_the_log(self, service, caplog):
        """배제는 의도된 것이지만 **검증된 적이 없다** — 무엇을 잃는지 보여야 한다."""
        with caplog.at_level(logging.INFO, logger="app.services.claude_service"):
            service.collect_applicable_guides(
                project_type="api", ticket_category="bug", is_evolution=True,
                ticket_text="RCA: 티켓 실행이 실패한다")
        msgs = [r.getMessage() for r in caplog.records if "[GUIDE-EVOLUTION]" in r.getMessage()]
        assert msgs, [r.getMessage() for r in caplog.records]
        assert "api_dev_guide" in msgs[0]


class TestEvolutionProjectDetection:
    """판정은 `FACTORY_PROJECT_ID`(identity.is_factory_project) 하나 — 자동 등록·RCA·파이프라인과
    **같은 출처**여야 갈라지지 않는다."""

    def test_matching_project_id_is_evolution(self, monkeypatch):
        monkeypatch.setenv("FACTORY_PROJECT_ID", "76")
        assert TicketExecutor._is_evolution_project(76) is True

    def test_other_project_is_not(self, monkeypatch):
        monkeypatch.setenv("FACTORY_PROJECT_ID", "76")
        assert TicketExecutor._is_evolution_project(70) is False

    def test_unset_setting_is_not_evolution(self, monkeypatch):
        monkeypatch.delenv("FACTORY_PROJECT_ID", raising=False)
        assert TicketExecutor._is_evolution_project(76) is False

    def test_none_project_id_is_not_evolution(self, monkeypatch):
        monkeypatch.setenv("FACTORY_PROJECT_ID", "76")
        assert TicketExecutor._is_evolution_project(None) is False

    def test_broken_setting_fails_to_False_not_True(self, monkeypatch):
        """⚠️ 비대칭이 명확하다 — 잘못 True 면 일반 프로젝트가 가이드를 통째로 잃는다."""
        monkeypatch.setenv("FACTORY_PROJECT_ID", "not-a-number")
        assert TicketExecutor._is_evolution_project(76) is False


class TestGuideIsNotStale:
    """한 번도 안 실리던 가이드는 낡는다 — 되살리면서 그 부분을 걷어냈다."""

    @pytest.fixture
    def guide(self):
        from app.services.claude_service import PROMPT_TEMPLATES_DIR
        return (PROMPT_TEMPLATES_DIR / "evolution_guide.md").read_text(encoding="utf-8")

    def test_no_hardcoded_file_counts_in_the_structure_section(self, guide):
        """`services 27 files` 는 실제 71개였다. 구조는 project_structure.md 가 정본이다.

        ⚠️ **왜 표 안만 보는가**: 이 가이드는 그 낡음을 기록으로 남기고 있어서(§1 의
        경고문에 "27 files 라고 적고 있었으나 실제는 71개") 파일 전체를 grep 하면 그
        설명문에 걸린다. 잡아야 할 것은 **AI 가 사실로 읽는 구조 블록**이지 그 이력이
        아니다.
        """
        i = guide.index("### Directory Structure")
        j = guide.index("## 2. Immutable Files")
        section = guide[i:j]
        assert "```" not in section, "구조 코드블록이 되살아났다 — project_structure.md 와 갈라진다"

    def test_deleted_file_is_gone_from_the_table(self, guide):
        """지워진 파일을 "수정 금지" 목록에 두면 목록 전체의 신뢰가 떨어진다.

        ⚠️ 없는 파일 두 건의 **사정이 다르다**. `evolution_initializer.py` 는
        커밋 `12b4b0b`(2026-04-01)로 의도적으로 삭제됐으므로 빼는 것이 맞고,
        `data/evolution_constitution.json` 은 삭제된 적이 없고 한 번도 만들어지지
        않은 **결번**이라 남긴다(아래 테스트). 병렬로 묶으면 안 된다.
        """
        i = guide.index("## 2. Immutable Files")
        j = guide.index("## 3. Modifiable Files")
        rows = [ln for ln in guide[i:j].splitlines() if ln.startswith("| `")]
        assert rows, "불변 파일 표가 사라졌다"
        joined = chr(10).join(rows)
        assert "evolution_initializer.py" not in joined

    def test_every_immutable_entry_is_real(self, guide):
        """⚠️ 진짜 계약은 문자열 부재가 아니라 **실재 여부**다.

        ⚠️ 다만 "실재" 를 `os.path.exists` 하나로 물으면 **fresh clone 에서 깨진다** —
        `data/` 와 `db_config.json` 은 gitignore 대상이라 새 클론에 없다. 그리고 하필
        그 새 클론이 **evolution 티켓이 도는 자리**다(`factory-workspaces/
        isolated_workspaces/ticket_N/main` 에서 파이프라인이 pytest 를 돌린다).
        이 PR 이 대상으로 삼은 바로 그 티켓들이 빨간불을 만나게 된다.

        런타임 파일에게 실재란 파일이 아니라 **코드가 그 경로를 쓴다는 사실**이다.
        그래서 파일이 없으면 저장소가 그 이름을 참조하는지 본다.
        """
        import os
        import subprocess

        i = guide.index("## 2. Immutable Files")
        j = guide.index("## 3. Modifiable Files")
        missing = []
        for ln in guide[i:j].splitlines():
            if not ln.startswith("| `"):
                continue
            path = ln.split("`")[1]
            probe = path.rstrip("/*") if "*" in path else path
            if os.path.exists(probe):
                continue
            # 런타임에 생기는 파일 — 코드가 그 이름을 쓰면 실재로 본다.
            name = os.path.basename(probe)
            try:
                hit = subprocess.run(["git", "grep", "-l", "-F", name, "--", "app/", "scripts/"],
                                     capture_output=True, text=True, timeout=30)
                # ⚠️ returncode 128 = 저장소가 아님(소스 tarball·설치본). git grep 은
                #    그때 예외를 던지지 않고 빈 stdout 을 돌려주므로, 그냥 두면 **판정
                #    불가가 실패로 보고된다** — 아래 except 의 fail-open 의도가 이
                #    경로에서만 안 지켜진다.
                if hit.returncode == 128 or hit.stdout.strip():
                    continue
            except Exception:  # noqa: BLE001 — grep 실패는 판정 불가 → 통과시킨다
                continue
            missing.append(path)
        assert not missing, f"불변 목록에 실재하지도, 코드가 참조하지도 않는 항목: {missing}"

    def test_the_constitution_file_stays_in_the_list_even_though_it_is_absent(self, guide):
        """⚠️ `data/evolution_constitution.json` 의 부재는 낡은 항목이 아니라 **결번 신호**다.

        그 파일이 없어서 `immutable_paths` 가 빈 목록이 되고, 결과적으로 검증기가 아무
        파일도 보호하지 않는다. 목록에서 빼고 테스트로 재추가까지 막으면 "누가 봐야 할
        결번" 이 "언급하지 않기로 한 것" 이 된다.
        """
        i = guide.index("## 2. Immutable Files")
        j = guide.index("## 3. Modifiable Files")
        assert "evolution_constitution.json" in guide[i:j]


class TestGuideDoesNotPromiseAValidatorThatDoesNotRun:
    """⚠️ 없는 백스톱을 있다고 말하면 모델이 더 과감해진다.

    `validate_diff` 는 `evolution_pipeline._run_pipeline` 에서만 불리고, 그
    `evolution_pipeline.run()` 을 호출하는 프로덕션 코드가 없다. 게다가
    `data/evolution_constitution.json` 이 없어 `immutable_paths` 는 빈 목록이다.
    두 겹으로 작동하지 않는다.

    이 가이드가 실리는 대상이 **팩토리 코드를 자동 수정하는 티켓**이라 방향이 나쁘다.
    """

    @pytest.fixture
    def guide(self):
        from app.services.claude_service import PROMPT_TEMPLATES_DIR
        return (PROMPT_TEMPLATES_DIR / "evolution_guide.md").read_text(encoding="utf-8")

    def test_no_claim_that_violations_are_auto_rejected(self, guide):
        """단 하나 남는 'auto-rejected' 는 그 문구를 **철회하는 인용**뿐이다."""
        lines = [ln for ln in guide.splitlines() if "auto-rejected" in ln]
        assert len(lines) == 1, lines
        assert "사실이 아니다" in lines[0], lines[0]

    def test_it_says_the_validator_does_not_run(self, guide):
        assert "자동 검증기는 현재 동작하지 않는다" in guide

    def test_the_rules_themselves_are_not_weakened(self, guide):
        """근거만 정확해진 것이지 규칙의 구속력이 줄어든 게 아니다."""
        assert "이 파일들은 수정하지 않는다" in guide
        assert "Authentication or security logic" in guide
        assert "Payment or financial logic" in guide
