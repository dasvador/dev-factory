"""디자인 원본 첨부(html/css/zip)의 처리 안내 테스트.

**왜 필요한가** (alpha 실측, p70 minnanocare LP):
사용자가 `minnanocare_260729.zip`(원본 HTML/CSS/에셋)을 주고 "그대로 만들라"고 했는데,
정작 LP를 만든 티켓 #2951 에는 그 zip 이 붙어 있지 않았고(첨부는 에셋 복사용 #2948 에만
있었다) 설명은 산문 요약이었다. AI 는 원본을 못 본 채 **변수명·색상값·버튼 클래스명·
섹션 id·히어로 카피를 전부 새로 지었다.** 되돌리는 데 #3017(항목별 복원) → #3029(원안
index.html 기준 전면 교체) 두 티켓이 더 들었다.

zip 이 붙어 있었더라도 종전 안내는 **데이터 임포트 전용**("extract into `data_imports/raw/`,
then apply the data-file rules")이라 디자인 원본을 정본으로 다루라는 말이 없었다.
"""

from types import SimpleNamespace

import pytest

from app.services.claude_service import ClaudeService


def _att(filename, content_type="application/octet-stream"):
    return {"filename": filename, "path": f"/ws/.ticket_inbox/{filename}",
            "content_type": content_type}


def _ok_result():
    return SimpleNamespace(status="success", output_text="done", raw_output_text="done",
                           marker_payload=None, failure_reason=None,
                           session_id="s", exit_code=0)


@pytest.fixture
def prompt_with(monkeypatch, tmp_path):
    """첨부를 붙여 execute_ticket 을 돌리고 조립된 프롬프트를 돌려준다."""
    def _run(attachments):
        svc = ClaudeService()
        seen = {}

        async def fake_phase(**kwargs):
            seen["prompt"] = kwargs["prompt"]
            return _ok_result()

        monkeypatch.setattr(svc, "_run_phase_via_pty", fake_phase)

        async def _go():
            await svc.execute_ticket(
                ticket_title="LP 디자인 전면 교체",
                ticket_description="첨부 원본대로 페이지를 만든다",
                ticket_type="web",
                working_directory=str(tmp_path),
                ticket_id=7001, project_id=70,
                attachments=attachments,
            )
            return seen["prompt"]
        return _go()
    return _run


@pytest.mark.asyncio
async def test_html_attachment_is_labelled_a_design_source(prompt_with):
    prompt = await prompt_with([_att("index.html", "text/html")])

    assert "[Design source] index.html" in prompt, "html 이 'File' 로 떨어지면 안내가 안 붙는다"
    assert "NOT reference docs and NOT inspiration" in prompt
    assert "reproduce it as-is" in prompt


@pytest.mark.asyncio
async def test_design_note_names_what_must_be_copied_literally(prompt_with):
    """#3017 이 되돌려야 했던 항목들 — 변수명·색·클래스명·섹션 id·카피."""
    prompt = await prompt_with([_att("styles.css", "text/css")])

    for term in ("custom-property", "class names", "ids", "copy", "DOM order"):
        assert term in prompt, f"복원 대상 항목이 안내에 빠졌다: {term}"
    assert "reinterpretation, not implementation" in prompt


@pytest.mark.asyncio
async def test_archive_note_branches_instead_of_assuming_data_import(prompt_with):
    """zip 은 데이터일 수도 디자인일 수도 있다 — 열어보고 갈라야 한다."""
    prompt = await prompt_with([_att("minnanocare_260729.zip", "application/zip")])

    assert "Extract them **first**" in prompt
    assert "ls -R" in prompt
    assert "design sources" in prompt, "종전엔 데이터 임포트만 안내했다"
    # 데이터 경로 안내는 그대로 남아야 한다 (working process 를 깨지 않는다)
    assert "data_imports/raw/" in prompt
    assert "python3 -m zipfile -e" in prompt


@pytest.mark.asyncio
async def test_attachment_wins_over_the_hand_written_description(prompt_with):
    """#2951 의 실패 모드 — 손으로 옮겨 적은 설명이 원본보다 앞설 수 없다."""
    prompt = await prompt_with([_att("index.html", "text/html")])

    assert "the attachment wins" in prompt
    assert "single source of truth" in prompt


@pytest.mark.asyncio
async def test_data_attachment_keeps_its_own_rules_untouched(prompt_with):
    """디자인 안내를 넣었다고 데이터 임포트 규칙이 흔들리면 안 된다."""
    prompt = await prompt_with([_att("rows.csv", "text/csv")])

    assert "[Data] rows.csv" in prompt
    assert "populate the database with that data" in prompt
    assert "Do NOT stop at DDL" in prompt
    assert "NOT reference docs and NOT inspiration" not in prompt, \
        "csv 만 붙었는데 디자인 안내가 붙으면 안 된다"


@pytest.mark.asyncio
async def test_svg_stays_an_image_not_a_design_source(prompt_with):
    """아이콘 svg 는 Read 로 보는 이미지지, 재현 대상 원본이 아니다."""
    prompt = await prompt_with([_att("icon.svg", "image/svg+xml")])
    assert "[Image] icon.svg" in prompt
