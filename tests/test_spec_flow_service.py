"""화면 흐름(mermaid) 블록 — 코드가 판정하고, 목차는 건드리지 않는다.

QA·기획자에게 기준 문서는 원래 Figma였다. 그 자리를 사양서가 대신해야 하는데, 화면 흐름을
산문으로 풀면 길어져 안 읽힌다 → 다이어그램. 다만 그림이라고 해서 지어내도 되는 건 아니다:
블록에 인용된 화면 문구(「…」)가 전부 실제 코드에 있어야 채택한다.
"""

import pytest

from app.services import spec_flow_service as flow

CODE = """
export const LABELS = { register: '+ 新規登録', submit: '登録する' };
const err = '画像の解析に失敗しました';
"""

GOOD = {
    "mermaid": 'flowchart TD\n  A(["이용자 목록에서 「+ 新規登録」 클릭"]) --> B["「登録する」"]',
    "entry": "이용자 목록의 「+ 新規登録」 버튼",
    "steps": "등록 종류 선택 → 기본정보 입력 → 「登録する」",
    "after_save": "등록한 이용자 상세 화면으로 이동",
    "exceptions": ["이미지 분석 실패 시 입력값을 유지한 채 「画像の解析に失敗しました」 안내"],
}


class TestGate:
    def test_accepts_a_block_whose_labels_all_exist_in_code(self):
        ok, missing = flow.gate_flow(flow.render_block(GOOD), CODE)
        assert ok and not missing

    def test_rejects_a_hallucinated_label(self):
        bad = dict(GOOD, entry="목록의 「一括登録」 버튼")   # 코드에 없는 버튼
        ok, missing = flow.gate_flow(flow.render_block(bad), CODE)
        assert not ok and missing == ["一括登録"]

    def test_rejects_a_non_flowchart_diagram(self):
        bad = dict(GOOD, mermaid="sequenceDiagram\n  A->>B: x")
        ok, missing = flow.gate_flow(flow.render_block(bad), CODE)
        assert not ok

    def test_rejects_a_block_with_no_quoted_screen_text(self):
        """코드로 확인할 수 있는 값이 하나도 없으면 검증할 수 없는 흐름이다 → 버린다."""
        bad = {"mermaid": 'flowchart TD\n  A(["시작"]) --> B["끝"]', "entry": "어딘가에서 진입"}
        ok, _ = flow.gate_flow(flow.render_block(bad), CODE)
        assert not ok


class TestBlockShape:
    def test_renders_qa_requested_axes(self):
        """QA 요구: 진입 - 주요 단계 - 저장 후 동작 - 예외 상태."""
        block = flow.render_block(GOOD)
        assert block.startswith("### 화면 흐름")
        assert "```mermaid" in block
        for axis in ("- **진입**:", "- **단계**:", "- **저장 후**:", "- **예외**:"):
            assert axis in block

    def test_exceptions_are_capped(self):
        block = flow.render_block(dict(GOOD, exceptions=[f"실패 {i}" for i in range(5)]))
        assert block.count("- **예외**:") == 2   # 대표 실패만 — 나열은 섹션 본문의 몫


class TestSectionSelection:
    def _sections(self):
        return [
            {"title": "목차", "text": "## 목차\n- x" + "y" * 2000},
            {"title": "1. 인증", "text": "## 1. 인증\n" + "가" * 1200},        # 복잡 → 대상
            {"title": "2. 알림", "text": "## 2. 알림\n- 푸시 알림을 보낸다."},   # 짧음 → 제외
        ]

    def test_picks_only_complex_sections(self):
        picked = [s["title"] for s in flow.target_sections(self._sections())]
        assert picked == ["1. 인증"]

    def test_skips_sections_that_already_have_a_flow(self):
        secs = self._sections()
        secs[1]["text"] += "\n\n### 화면 흐름\n```mermaid\nflowchart TD\n A-->B\n```\n"
        assert flow.target_sections(secs) == []

    def test_explicit_titles_override_the_size_heuristic(self):
        picked = [s["title"] for s in flow.target_sections(self._sections(), only_titles=["2. 알림"])]
        assert picked == ["2. 알림"]


class TestFlowSurvivesPatching:
    """자동 갱신이 섹션을 다시 쓸 때 다이어그램을 모델에게 넘기면 뭉갠다 → 떼었다 다시 붙인다."""

    SECTION = (
        "## 3. 이용자 등록\n- 등록은 모달에서 한다.\n\n"
        "### 화면 흐름\n\n```mermaid\nflowchart TD\n  A --> B\n```\n\n- **진입**: 「+ 新規登録」\n"
    )

    def test_split_separates_body_and_flow(self):
        body, block = flow.split_flow(self.SECTION)
        assert "등록은 모달에서 한다" in body
        assert "```mermaid" not in body          # 모델에게 넘어가는 쪽엔 다이어그램이 없다
        assert block.startswith("### 화면 흐름") and "flowchart TD" in block

    def test_split_is_a_noop_without_a_flow(self):
        body, block = flow.split_flow("## 2. 알림\n- 푸시")
        assert body == "## 2. 알림\n- 푸시" and block == ""

    def test_has_flow_detects_the_block(self):
        assert flow.has_flow(self.SECTION)
        assert not flow.has_flow("## 2. 알림\n- 푸시")


@pytest.mark.asyncio
async def test_patch_path_reattaches_the_flow_block(monkeypatch):
    """섹션 패치 후에도 다이어그램이 원본 그대로 남아 있어야 한다."""
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    from app.services import project_spec_service as svc

    base = (
        "# 사양\n\n## 1. 인증\n- 로그인\n\n"
        "### 화면 흐름\n\n```mermaid\nflowchart TD\n  A --> B\n```\n\n- **진입**: 「ログイン」\n"
    )
    monkeypatch.setattr(svc, "_classify_delta", AsyncMock(return_value={1: "1. 인증"}))
    monkeypatch.setattr(svc, "_patch_section", AsyncMock(return_value="## 1. 인증\n- 로그인\n- 2FA"))
    ticket = SimpleNamespace(id=1, title="2FA", description=None, solution=None,
                             category=None, created_time=None)

    out = await svc._incremental_patch("proj", base, [ticket])
    assert "- 2FA" in out                     # 패치는 반영되고
    assert "```mermaid" in out                # 다이어그램은 살아남는다
    assert "flowchart TD\n  A --> B" in out
