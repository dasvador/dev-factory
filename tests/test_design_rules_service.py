"""디자인 규율 주입 서비스 테스트.

AI 호출이 하나도 없는 경로라 전부 결정적으로 검사할 수 있다.
"""

import pytest

from app.services import design_rules_service as svc

TOKENS_CSS = """\
@charset "utf-8";
@import url("https://example.com/font.css");

:root {
  --bg: #15171A;
  --volt: #CBF23C;
  --s4: 16px;
  color-scheme: dark;
}

body { background: var(--bg); }

@media (min-width: 768px) {
  :root { --pad: 32px; }
}
"""


# --------------------------------------------------------------------------
# extract_root_tokens — 순수 함수
# --------------------------------------------------------------------------


def test_extracts_all_root_blocks():
    out = svc.extract_root_tokens(TOKENS_CSS)
    assert "--volt: #CBF23C" in out
    assert "--pad: 32px" in out, "미디어 쿼리 안의 :root 덮어쓰기도 담아야 한다"
    assert "body { background" not in out, ":root 밖의 규칙은 담지 않는다"


def test_handles_nested_braces_inside_root():
    css = ":root { --shadow: { }; --a: 1px; }\n.x { color: red }"
    out = svc.extract_root_tokens(css)
    assert out.endswith("}")
    assert "--a: 1px" in out
    assert ".x" not in out


def test_no_root_returns_empty():
    assert svc.extract_root_tokens(".a { color: red }") == ""
    assert svc.extract_root_tokens("") == ""


def test_unclosed_root_block_is_skipped_not_crashed():
    assert svc.extract_root_tokens(":root { --a: 1px;") == ""


def test_pseudo_class_lookalikes_are_not_matched():
    """`:root-ish` 같은 다른 선택자를 :root 로 오인하지 않는다."""
    assert svc.extract_root_tokens(".my-root { --a: 1px; }") == ""


def test_oversized_tokens_are_capped():
    big = ":root {\n" + "\n".join(f"  --v{i}: {i}px;" for i in range(3000)) + "\n}"
    out = svc.extract_root_tokens(big)
    assert len(out) < svc._TOKENS_CHAR_CAP + 200
    assert "잘림" in out


# --------------------------------------------------------------------------
# find_tokens_file
# --------------------------------------------------------------------------


def test_prefers_the_nextjs_convention_path(tmp_path):
    (tmp_path / "src/app").mkdir(parents=True)
    (tmp_path / "src/styles").mkdir(parents=True)
    (tmp_path / "src/app/globals.css").write_text(TOKENS_CSS, encoding="utf-8")
    (tmp_path / "src/styles/globals.css").write_text(TOKENS_CSS, encoding="utf-8")

    assert svc.find_tokens_file(str(tmp_path)).as_posix().endswith("src/app/globals.css")


def test_falls_back_to_scanning_when_conventions_miss(tmp_path):
    (tmp_path / "src/theme").mkdir(parents=True)
    (tmp_path / "src/theme/tokens.css").write_text(TOKENS_CSS, encoding="utf-8")

    assert svc.find_tokens_file(str(tmp_path)).name == "tokens.css"


def test_returns_none_when_no_css_declares_tokens(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.css").write_text(".a { color: red }", encoding="utf-8")
    assert svc.find_tokens_file(str(tmp_path)) is None


def test_convention_file_without_root_is_not_chosen(tmp_path):
    """globals.css 가 있어도 토큰 선언이 없으면 정본이 아니다."""
    (tmp_path / "src/app").mkdir(parents=True)
    (tmp_path / "src/app/globals.css").write_text("body { margin: 0 }", encoding="utf-8")
    assert svc.find_tokens_file(str(tmp_path)) is None


# --------------------------------------------------------------------------
# build_design_rules_section
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_web_project_with_tokens_gets_everything(tmp_path):
    (tmp_path / "src/app").mkdir(parents=True)
    (tmp_path / "src/app/globals.css").write_text(TOKENS_CSS, encoding="utf-8")

    section = await svc.build_design_rules_section("web", str(tmp_path))

    assert "디자인 규율" in section
    assert "src/app/globals.css" in section, "어느 파일이 정본인지 알려줘야 편집할 수 있다"
    assert "--volt: #CBF23C" in section, "프로젝트 토큰이 실려야 한다"
    assert "letter-spacing" in section, "정량 상한이 실려야 한다"
    assert "word-break" in section
    assert "판단형 원칙" in section, "DESIGN_LESSONS 가 실려야 한다"
    assert "다크 배경" in section


@pytest.mark.asyncio
async def test_tokenless_project_still_gets_the_common_rules(tmp_path):
    """minnanocare-jp 처럼 CSS 토큰이 없는 저장소 — 규칙은 그대로, 토큰 절만 폴백."""
    (tmp_path / "src").mkdir()

    section = await svc.build_design_rules_section("web", str(tmp_path))

    assert "찾지 못했다" in section
    assert "발명하지 말고" in section
    assert "letter-spacing" in section, "토큰이 없어도 공통 규칙은 반드시 실린다"
    assert "판단형 원칙" in section


@pytest.mark.asyncio
@pytest.mark.parametrize("ptype", ["mobile", "api", "", None])
async def test_non_web_projects_get_nothing(tmp_path, ptype):
    assert await svc.build_design_rules_section(ptype, str(tmp_path)) == ""


@pytest.mark.asyncio
async def test_missing_working_directory_returns_empty():
    assert await svc.build_design_rules_section("web", None) == ""
    assert await svc.build_design_rules_section("web", "") == ""


@pytest.mark.asyncio
async def test_unreadable_guides_never_break_the_ticket(tmp_path, monkeypatch):
    """가이드 md 를 못 읽어도 예외를 던지지 않고 빈 문자열."""
    monkeypatch.setattr(svc, "_GUIDES_DIR", tmp_path / "nonexistent")
    assert await svc.build_design_rules_section("web", str(tmp_path)) == ""


@pytest.mark.asyncio
async def test_token_extraction_failure_degrades_to_common_rules(tmp_path, monkeypatch):
    def boom(_):
        raise OSError("disk on fire")

    monkeypatch.setattr(svc, "find_tokens_file", boom)
    section = await svc.build_design_rules_section("web", str(tmp_path))

    assert section, "토큰 추출이 실패해도 공통 규칙은 나가야 한다"
    assert "letter-spacing" in section
    assert "찾지 못했다" in section


@pytest.mark.asyncio
async def test_rules_are_the_same_text_the_design_engine_uses(tmp_path):
    """단일 소스 보증 — 디자인 생성과 티켓이 같은 규칙 본문을 본다."""
    from app.design_guide import engine as guide_engine

    section = await svc.build_design_rules_section("web", str(tmp_path))
    engine_rules = guide_engine.load_design_code_rules(
        guide_engine._GUIDES_DIR / guide_engine._CODE_RULES_FILE
    )

    assert engine_rules in section


# --------------------------------------------------------------------------
# 구현 전 디자인 산출물 (documents/shared.css)
#
# /planner 디자인 → 프로젝트 등록 직후의 저장소는 템플릿 그대로라 src/app/globals.css 가
# 아직 없고, 토큰은 confirm-dev 가 올린 documents/shared.css 에만 있다(실측: project 244).
# 정작 디자인 충실도가 가장 중요한 첫 티켓이 토큰을 못 받던 구멍.
# --------------------------------------------------------------------------


def test_falls_back_to_design_artifact_when_app_has_no_tokens(tmp_path):
    (tmp_path / "documents").mkdir()
    (tmp_path / "documents/shared.css").write_text(TOKENS_CSS, encoding="utf-8")

    found = svc.find_tokens_file(str(tmp_path))
    assert found is not None and found.as_posix().endswith("documents/shared.css")


def test_app_source_always_beats_the_design_artifact(tmp_path):
    """구현이 시작되면 앱 소스가 정본 — 산출물은 드리프트한다."""
    (tmp_path / "src/app").mkdir(parents=True)
    (tmp_path / "src/app/globals.css").write_text(":root { --volt: #AAA111; }", encoding="utf-8")
    (tmp_path / "documents").mkdir()
    (tmp_path / "documents/shared.css").write_text(TOKENS_CSS, encoding="utf-8")

    assert svc.find_tokens_file(str(tmp_path)).as_posix().endswith("src/app/globals.css")


def test_non_conventional_app_css_also_beats_the_artifact(tmp_path):
    (tmp_path / "src/theme").mkdir(parents=True)
    (tmp_path / "src/theme/tokens.css").write_text(":root { --a: 1px; }", encoding="utf-8")
    (tmp_path / "documents").mkdir()
    (tmp_path / "documents/shared.css").write_text(TOKENS_CSS, encoding="utf-8")

    assert svc.find_tokens_file(str(tmp_path)).name == "tokens.css"


def test_documents_css_without_tokens_is_ignored(tmp_path):
    (tmp_path / "documents").mkdir()
    (tmp_path / "documents/shared.css").write_text("body { margin: 0 }", encoding="utf-8")
    assert svc.find_tokens_file(str(tmp_path)) is None


@pytest.mark.asyncio
async def test_freshly_designed_project_gets_its_tokens(tmp_path):
    """프로젝트 244 형태 — src 는 템플릿 그대로, 토큰은 documents/shared.css 에만."""
    (tmp_path / "src/app").mkdir(parents=True)
    (tmp_path / "documents").mkdir()
    (tmp_path / "documents/shared.css").write_text(TOKENS_CSS, encoding="utf-8")

    section = await svc.build_design_rules_section("web", str(tmp_path))

    assert "--volt: #CBF23C" in section
    assert "documents/shared.css" in section
    assert "찾지 못했다" not in section


def _section_sync(tmp_path):
    import asyncio
    return asyncio.run(svc.build_design_rules_section("web", str(tmp_path)))


# --------------------------------------------------------------------------
# 우선순위 조항
#
# alpha 실측(티켓 #3038): 참조 CSS를 옮기는 티켓이 `--shift-day:#ffeb83`(HSL 채도 100%)
# 같은 지정값을 요구한다. 규칙 3(accent 채도 ≤60%)·판단형 원칙("신호색 채도를 메인 accent에
# 맞춰라")을 곧이곧대로 적용하면 참조 디자인을 훼손한다. 지정값이 상한을 이겨야 한다.
# --------------------------------------------------------------------------


def test_section_states_that_specified_values_win(tmp_path):
    section = _section_sync(tmp_path)
    assert "우선순위" in section
    assert "이 절의 모든 상한을 이긴다" in section
    assert "그대로 구현한다" in section


def test_section_forbids_swapping_a_specified_value_for_a_token(tmp_path):
    """#99051·#99052 의 실패 모드 — 지정값을 프로젝트 토큰으로 치환해 버렸다."""
    section = _section_sync(tmp_path)
    assert "지정값을 토큰으로" in section and "치환하지 않는다" in section


def test_section_rejects_fix_then_report(tmp_path):
    """두 티켓 다 '바꿨다'를 정직하게 보고했다 — 보고했다고 면제되지 않는다."""
    section = _section_sync(tmp_path)
    assert "고쳐 놓고 보고하는 것은 이 규칙을 어긴 것이다" in section


def test_section_carries_a_concrete_wrong_answer_example(tmp_path):
    """추상 서술만으론 한 번 졌다 — 오답을 명시한다."""
    section = _section_sync(tmp_path)
    assert "#FFD400" in section and "오답" in section


def test_section_forbids_reinterpreting_a_reference(tmp_path):
    """압축/참조 파일을 그대로 옮기는 작업에서 '더 나은 디자인'으로 재해석하지 말 것."""
    section = _section_sync(tmp_path)
    assert "재해석" in section


def test_precedence_clause_comes_before_the_caps(tmp_path):
    """상한을 읽기 전에 예외를 알아야 한다 — 순서가 뒤집히면 이미 값을 고친 뒤다."""
    section = _section_sync(tmp_path)
    assert section.index("우선순위") < section.index("letter-spacing")
