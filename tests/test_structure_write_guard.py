"""구조문서 쓰기 가드 — 실제로 문서를 파괴한 산출물을 회귀 픽스처로 고정한다.

## 왜 규칙이 줄었나 (2026-08-05)

원래 이 가드는 **매 커밋 문서 전체를 모델 출력으로 다시 쓰는 재생성** 경로를 지켰다.
그 경로에서는 망가진 응답 하나가 몇 달치 누적을 지웠다 — 4개 브랜치 전 이력 실측 **파괴
22건**, 문서가 13~130KB 에서 54~1,959 바이트로 붕괴. 지배적 형태는 "모델이 도구로 파일을
고쳐놓고 그 사실을 산문으로 보고 → 그 보고문이 문서가 됨"이다.

**그 재생성 경로가 제거됐다**(`bootstrap_project_structure` docstring 의 자연실험 참조).
이제 기존 문서를 모델 출력으로 갈아치우는 곳은 없고, 문서는 티켓 AI 가 자기 커밋 안에서
갱신한다. 그래서 기준선 대비 규칙(섹션 붕괴 / 첫 섹션 소실 / 이전 문서 대비 하한)은 비교할
기준선 자체가 없어졌다 — 실제로 그 함수는 `old` 가 비면 **무조건 통과**하는 no-op 이었다.

남은 위험은 하나다: **산문이 그 프로젝트의 '첫' 문서가 되는 것.** 헤더 규칙이 그걸 잡는다.

규칙은 **문서 헤더(H1/H2)가 있어야 한다** 하나다. 파괴 픽스처 **6/6 을 잡는다** — 5건은
헤더가 아예 없고, 6번째('잘린 꼬리')는 `###` 소제목에서 재개하기 때문이다.

⚠️ `#{1,6}` 이 아니라 `#{1,2}` 인 이유가 그 6번째다. 그리고 **크기 하한은 쓰지 않는다** —
정상적인 첫 문서는 작게 시작해 자란다(실측 minnanocare main: 212 → 296 → 401 → … → 1,399
바이트). 176자 잘린 조각과 가를 수 있는 하한이 없다. 오탐이 나도 회복된다: 문서가 안 생긴
채로 남으므로 **다음 티켓이 부트스트랩을 다시 돌린다.**

⚠️ `_sanitize_structure_output` 은 원래 `^# `(H1)만 찾았다. 파괴 22건 중 **H1 을 낸 것은
0건**이라 자기가 막으려던 출력에 대해 완전한 no-op 이었다. 그 수정은 유지된다.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.claude_service import (
    ClaudeService,
    _MD_DOC_HEADER_RE,
    _MD_HEADER_RE,
)

# --- 실제로 커밋되어 문서를 파괴한 산출물 (git 이력에서 그대로 가져옴) -------------
REAL_DESTRUCTIONS = {
    "be5d75bd 산문 보고": (
        "The project structure document has been updated with a new section for Ticket "
        "#1913 documenting the removal of the `interview_type` column from the "
        "`interviews` table and all related code across the codebase.\n\n\n780;\n"
    ),
    "d53c58b3 레이트리밋 문구": "You've hit your Sonnet limit · resets 9pm (Asia/Seoul)\n",
    "482f2c6e CLI 에러": (
        "API Error: The socket connection was closed unexpectedly. For more information, "
        "pass `verbose: true` in the second argument to fetch()\n"
    ),
    "8bc0b368 산문 보고": (
        "All 6 missing Ticket #2881 annotations have been added. The document now "
        "correctly reflects the latest commit across all changed files.\n"
    ),
    "b9784961 산문 보고": (
        "The structure document has been updated with the Ticket #3107 color token changes "
        "appended as a new paragraph. No files were added or deleted in this commit, so the "
        "structure remains unchanged beyond noting the CSS variable value updates and the "
        "new regression test suite.\n"
    ),
    "1c27643a 중간에서 잘린 꼬리": (
        "header textareas (主な日常生活活動 / 週単位以外のサービス) saved onBlur.\n\n"
        "### `src/components/care-plan/Plan4Section.tsx` (Ticket #1831)\n\n"
        "第4表 conference list with nested attendee list per card.\n"
    ),
}

# 헤더 규칙이 잡지 못하는 유일한 픽스처. 위 docstring 참조 — 알고 남긴 구멍이다.
_TRUNCATED_TAIL = "1c27643a 중간에서 잘린 꼬리"


# --- 헤더 규칙이 실제 파괴 산출물을 잡는가 -----------------------------------------

@pytest.mark.parametrize("name", list(REAL_DESTRUCTIONS))
def test_every_real_destruction_is_rejected(name):
    """6/6. 5건은 헤더가 아예 없고, 잘린 꼬리는 `###` 로 재개해 H1/H2 가 아니다."""
    assert not _MD_DOC_HEADER_RE.search(REAL_DESTRUCTIONS[name])


def test_the_truncated_tail_needs_the_narrower_rule():
    """왜 `#{1,6}` 이 아니라 `#{1,2}` 인지를 픽스처로 못박는다.

    넓은 규칙에서는 이 176자가 '헤더 있음'으로 통과했다 — 알고 남긴 구멍이었고, 리뷰가
    공짜로 닫을 수 있다고 짚어 닫았다.
    """
    tail = REAL_DESTRUCTIONS[_TRUNCATED_TAIL]
    assert _MD_HEADER_RE.search(tail)               # 넓은 규칙은 통과시킨다
    assert not _MD_DOC_HEADER_RE.search(tail)       # 좁은 규칙이 잡는다
    assert len(tail) < 2048                         # 하한으로는 못 가른다(정상 첫 문서도 이만하다)


def test_a_real_document_passes_the_header_rule():
    """오탐 방지 — H2 로만 시작하는 문서도 통과해야 한다(실제로 그런 시기가 있었다)."""
    assert _MD_DOC_HEADER_RE.search("## マイページ (src/app/mypage)\n\n- `page.tsx`\n")
    assert _MD_DOC_HEADER_RE.search("# Project Structure\n\n## Auth\n\n- x\n")


# --- 새니타이저 -----------------------------------------------------------------

def test_sanitizer_strips_prose_before_an_h2_heading():
    """종전에는 H1 만 찾아서 H2 문서에는 완전한 no-op 이었다 (파괴 22건 중 H1 은 0건)."""
    raw = "Now I understand the changes.\n\n## マイページ (src/app/mypage)\n\n- `page.tsx`\n"
    out = ClaudeService._sanitize_structure_output(raw)
    assert out.startswith("## マイページ")
    assert "Now I understand" not in out


def test_sanitizer_leaves_a_clean_document_alone():
    raw = "# Project Structure\n\n## Auth\n\n- x\n"
    assert ClaudeService._sanitize_structure_output(raw) == raw.strip()


def test_sanitizer_returns_headerless_prose_unchanged_for_the_guard_to_reject():
    raw = "All six edits are done."
    assert ClaudeService._sanitize_structure_output(raw) == raw


# --- 배선 -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_prose_is_not_saved_as_a_brand_new_document(tmp_path):
    """최초 생성은 되돌릴 문서가 없어서 더 나쁘다: 막지 못하면 산문 한 줄이 그 프로젝트의
    첫 project_structure.md 로 커밋된다."""
    svc = ClaudeService()
    proc = MagicMock(returncode=0, stdout=b"src/app/page.tsx", stderr=b"")
    result = MagicMock(status="success", session_id="s1",
                       output_text="All six edits are done. The document now reflects the commit.")
    warn = AsyncMock()

    with patch("subprocess.run", return_value=proc), \
         patch("app.services.execution_logger.execution_logger.log_ticket_warning", new=warn), \
         patch.object(svc, "_run_phase_via_pty", new=AsyncMock(return_value=result)):
        out = await svc.bootstrap_project_structure(
            working_dir=str(tmp_path), commit_hash="deadbeefcafe",
            current_structure=None, project_id=80, ticket_id=3150,
        )

    assert not out                          # 산문은 문서가 되지 못한다
    warn.assert_awaited_once()
    assert "rejected" in warn.await_args.args[1].lower()


@pytest.mark.asyncio
async def test_an_existing_document_is_never_replaced_by_model_output(tmp_path):
    """이 PR 의 핵심 계약. 문서가 있으면 CLI 를 부르지 않고, 한 글자도 바꾸지 않는다.

    파괴 22건이 전부 이 경로였다 — 경로가 없으면 그 사고 유형도 없다.
    """
    svc = ClaudeService()
    proc = MagicMock(returncode=0, stdout=b"src/app/page.tsx", stderr=b"")
    existing = "# Project Structure\n\n## Auth (src/app/auth)\n\n- `page.tsx`\n"
    pty = AsyncMock(return_value=MagicMock(
        status="success", session_id="s2",
        output_text=REAL_DESTRUCTIONS["8bc0b368 산문 보고"]))

    with patch("subprocess.run", return_value=proc), \
         patch.object(svc, "_run_phase_via_pty", new=pty):
        out = await svc.bootstrap_project_structure(
            working_dir=str(tmp_path), commit_hash="deadbeefcafe",
            current_structure=existing, project_id=80, ticket_id=3150,
        )

    assert out == existing
    pty.assert_not_awaited()
