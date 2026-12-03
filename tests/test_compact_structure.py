"""구조문서 압축 — 프리플라이트에 걸려 얼어붙은 프로젝트의 복구 경로.

압축은 문서를 **의도적으로 크게 줄이는 유일한 경로**다. 그래서 쓰기 가드(#189)가 쓰는
규칙과는 다른 검사가 필요하다 — 가드는 "갑자기 작아졌다"를 의심하지만, 여기서는 그게 목적이다.
대신 여기서 막아야 하는 것은 (a) 산문 응답 (b) 너무 작아진 결과 (c) 압축이 아예 안 된 결과다.
"""

import importlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

cs = importlib.import_module("app.services.claude_service")

from app.services.claude_service import (  # noqa: E402
    STRUCTURE_BANNER,
    STRUCTURE_COMPACT_TARGET_TOKENS,
    STRUCTURE_MIN_CHARS,
    STRUCTURE_REGEN_TOKEN_BUDGET,
    ClaudeService,
    _estimate_tokens,
    _with_structure_banner,
)


def _oversized_doc() -> str:
    """예산을 넘긴 문서. 실측 대상은 p80(27,627토큰)·p82(47,130토큰)이었다."""
    unit = ("## セクション (src/app/x)\n\n- `src/app/x/page.tsx` — 説明 (Ticket #1234)\n"
            "  - **(Ticket #2345)** 過去の変更についての長い説明がここに入る。\n")
    doc = "# Project Structure\n\n" + unit * 900
    assert _estimate_tokens(doc) > STRUCTURE_REGEN_TOKEN_BUDGET
    return doc


def _good_compacted(src: str) -> str:
    out = "# Project Structure\n\n" + "## セクション (src/app/x)\n\n- `src/app/x/page.tsx` — 説明\n" * 60
    assert STRUCTURE_MIN_CHARS < len(out) < len(src)
    return out


def _result(text):
    return MagicMock(status="success", output_text=text, session_id="s1")


@pytest.mark.asyncio
async def test_compaction_returns_the_smaller_document():
    svc = ClaudeService()
    src = _oversized_doc()
    good = _good_compacted(src)
    with patch.object(svc, "_run_phase_via_pty", new=AsyncMock(return_value=_result(good))):
        out = await svc.compact_project_structure(src, project_id=80)
    # 배너는 코드가 붙이므로 산출물 == 모델 응답이 아니다. 내용은 그대로여야 한다.
    assert out == _with_structure_banner(good)
    for line in good.splitlines():
        if line.strip():
            assert line in out
    assert len(out) < len(src)


@pytest.mark.asyncio
async def test_target_and_document_are_both_in_the_prompt():
    """프롬프트가 목표 크기와 '티켓 이력 제거' 지시를 실제로 담고 있어야 한다."""
    svc = ClaudeService()
    src = _oversized_doc()
    pty = AsyncMock(return_value=_result(_good_compacted(src)))
    with patch.object(svc, "_run_phase_via_pty", new=pty):
        await svc.compact_project_structure(src, target_tokens=9_000, project_id=80)
    prompt = pty.await_args.kwargs["prompt"]
    assert "9,000" in prompt
    assert src[:200] in prompt                      # 원문이 실려야 한다
    assert "(Ticket #NNNN)" in prompt               # 무엇을 지울지 명시
    assert "Keep the heading text itself" in prompt  # 제목은 남긴다


@pytest.mark.asyncio
async def test_prose_response_is_rejected():
    svc = ClaudeService()
    src = _oversized_doc()
    prose = "I have compacted the project structure document as requested." * 60
    with patch.object(svc, "_run_phase_via_pty", new=AsyncMock(return_value=_result(prose))):
        assert await svc.compact_project_structure(src, project_id=80) is None


@pytest.mark.asyncio
async def test_output_below_the_floor_is_rejected():
    svc = ClaudeService()
    tiny = "# Project Structure\n\n## Auth\n\n- x\n"
    assert len(tiny) < STRUCTURE_MIN_CHARS
    with patch.object(svc, "_run_phase_via_pty", new=AsyncMock(return_value=_result(tiny))):
        assert await svc.compact_project_structure(_oversized_doc(), project_id=80) is None


@pytest.mark.asyncio
async def test_a_response_that_did_not_shrink_is_rejected():
    """압축이 안 됐는데 커밋하면 아무것도 못 고치고 이력만 더럽힌다."""
    svc = ClaudeService()
    src = _oversized_doc()
    with patch.object(svc, "_run_phase_via_pty", new=AsyncMock(return_value=_result(src + "\n## more\n"))):
        assert await svc.compact_project_structure(src, project_id=80) is None


@pytest.mark.asyncio
async def test_phase_failure_returns_none_without_raising():
    svc = ClaudeService()
    bad = MagicMock(status="failed", failure_reason="phase timeout after 1800s", session_id="s1")
    with patch.object(svc, "_run_phase_via_pty", new=AsyncMock(return_value=bad)):
        assert await svc.compact_project_structure(_oversized_doc(), project_id=80) is None


@pytest.mark.asyncio
async def test_empty_input_is_a_no_op():
    svc = ClaudeService()
    pty = AsyncMock()
    with patch.object(svc, "_run_phase_via_pty", new=pty):
        assert await svc.compact_project_structure("", project_id=80) is None
    pty.assert_not_awaited()


@pytest.mark.asyncio
async def test_runs_prompt_only_so_it_does_not_load_an_ancestor_claude_md():
    """CLAUDE.md 규율: 프롬프트-입력/텍스트-출력 단계는 저장소 밖 빈 디렉토리에서 돈다."""
    svc = ClaudeService()
    src = _oversized_doc()
    pty = AsyncMock(return_value=_result(_good_compacted(src)))
    with patch.object(svc, "_run_phase_via_pty", new=pty):
        await svc.compact_project_structure(src, project_id=80)
    assert pty.await_args.kwargs["cwd"] == cs._prompt_only_cwd()


def test_target_is_well_under_the_regeneration_budget():
    """목표를 예산 바로 아래로 잡으면 며칠치밖에 못 번다 — 두 writer 모두 문서를 키우기만 한다.

    실측 성장률(파괴로 구간 분할): p80 dev 중앙 +3,841 토큰/일, p91 +3,792/일,
    p70 main +211/일. 목표 12,000 이어도 활발한 브랜치는 약 3일이면 예산에 닿는다.
    """
    assert STRUCTURE_COMPACT_TARGET_TOKENS < STRUCTURE_REGEN_TOKEN_BUDGET * 0.6


@pytest.mark.asyncio
async def test_banner_is_added_by_code_even_when_the_model_omits_it():
    """⚠️ 프롬프트가 아니라 **산출물**을 단언한다.

    초판은 모델에게 "첫 줄에 배너를 써라"라고 시키고 프롬프트만 검사했다. 그래서 배너 없는
    응답이 그대로 채택됐다(실측: 5,048자 응답이 배너 없이 통과). 배너는 성장의 76%를 쥔
    티켓 실행 쪽에 닿는 유일한 지렛대라, 조용히 빠지면 그 지렛대가 사라진다.
    """
    svc = ClaudeService()
    src = _oversized_doc()
    no_banner = "# Project Structure\n\n## Home (src/app)\n- page.tsx\n" + "x" * 5_000
    assert STRUCTURE_BANNER not in no_banner
    with patch.object(svc, "_run_phase_via_pty", new=AsyncMock(return_value=_result(no_banner))):
        out = await svc.compact_project_structure(src, project_id=80)
    assert STRUCTURE_BANNER in out
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert lines[0].startswith("# ")          # H1 다음에 온다
    assert lines[1] == STRUCTURE_BANNER


def test_banner_insertion_is_idempotent():
    """이미 압축된 문서를 다시 압축해도 배너가 겹치지 않는다."""
    once = _with_structure_banner("# Project Structure\n\n## A\n- x\n")
    twice = _with_structure_banner(once)
    assert twice == once
    assert once.count(STRUCTURE_BANNER) == 1


def test_banner_goes_to_the_top_when_there_is_no_h1():
    """H1 이 없는 문서도 있다 — 파괴 22건 중 H1 을 낸 것은 0건이었다."""
    out = _with_structure_banner("## マイページ (src/app/mypage)\n\n- x\n")
    assert out.splitlines()[0] == STRUCTURE_BANNER


@pytest.mark.asyncio
async def test_an_existing_document_is_returned_untouched_without_calling_the_cli(tmp_path):
    """압축이 붙인 배너는 **다음 티켓이 문서를 다시 쓰지 않으므로** 그대로 살아남는다.

    예전에는 매 커밋마다 문서를 통째로 재생성했고, 모델이 배너 한 줄을 옮겨 적지 않으면
    압축이 되살린 프로젝트에서 배너가 곧바로 사라졌다. 재생성 자체가 없어졌으므로 그 경로도
    없다 — 그리고 그게 이 PR 의 핵심 계약이다: **문서가 있으면 CLI 를 부르지 않는다.**
    """
    svc = ClaudeService()
    proc = MagicMock(returncode=0, stdout=b"src/app/page.tsx", stderr=b"")
    old = _with_structure_banner("# Project Structure\n\n## A (src/a)\n\n- x\n" + "y" * 5_000)
    pty = AsyncMock(return_value=_result("# Project Structure\n\n## A (src/a)\n\n- x updated\n"))

    with patch("subprocess.run", return_value=proc), \
         patch.object(svc, "_run_phase_via_pty", new=pty):
        out = await svc.bootstrap_project_structure(
            working_dir=str(tmp_path), commit_hash="deadbeefcafe",
            current_structure=old, project_id=80,
        )

    assert out == old                            # 한 글자도 바뀌지 않는다
    assert STRUCTURE_BANNER in out
    pty.assert_not_awaited()                     # 이게 회수하는 시간 전부다


def test_a_stale_banner_variant_is_replaced_not_duplicated():
    old = "# Project Structure\n\n> 이 문서는 코드베이스의 지도다. 옛 문구.\n\n## A\n- x\n"
    out = _with_structure_banner(old)
    assert out.count("> 이 문서는 코드베이스의") == 1
    assert STRUCTURE_BANNER in out
