"""대화 첨부를 티켓 첨부로 복사하는 테스트.

**왜 필요한가**: 대화 첨부(`conversation_attachments/`)와 티켓 첨부(`attachments/`)는 서랍이
완전히 별개다. 그래서 시안을 대화에 올리고 "이대로 티켓 만들어줘" 하면 파일이 티켓에 따라가지
않았고, 실행 단계 AI 는 원본을 못 본 채 산문 설명만으로 만들었다 — alpha p70 LP 의 실패
(#2951 → 복원 티켓 #3017·#3029)와 같은 상황이다.

**무차별 복사는 위험하다**: 실행 단계 안내가 「첨부가 DATA 파일이면 DB 에 적재하라」를 🔴
Critical 로 걸고 있어서, 대화 앞부분에서 참고로 보여준 엑셀이 디자인 티켓에 딸려가면 엉뚱한
임포트를 시도한다. 그래서 **모델이 지목하고 코드가 대조**한다.
"""

from types import SimpleNamespace

import pytest

from app.services import conversation_service as cs

PNG = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)  # 실제 디코드는 안 하지만 이미지 분기용


def _msg(attachments):
    return SimpleNamespace(attachments=attachments)


@pytest.fixture
def chat_files(tmp_path, monkeypatch):
    """대화 7 에 파일 2개가 올라간 상태를 만든다."""
    root = tmp_path / "conversation_attachments"
    (root / "7").mkdir(parents=True)
    (root / "7" / "0_logo.png").write_bytes(PNG)
    (root / "7" / "1_help.css").write_text(":root{--a:1px}", encoding="utf-8")
    monkeypatch.setattr(cs, "_ATTACH_ROOT", root)

    saved = []          # attachment_storage.save 호출 기록
    rows = []           # DB 에 add 된 TicketAttachment

    class _Scalars:
        def __init__(self, r): self._r = r
        def all(self): return self._r

    class _Result:
        def __init__(self, r): self._r = r
        def scalars(self): return _Scalars(self._r)

    class _Session:
        committed = False
        async def __aenter__(self): return self
        async def __aexit__(self, *e): return False
        async def execute(self, _s):
            return _Result([_msg([
                {"filename": "0_logo.png", "content_type": "image/png"},
                {"filename": "1_help.css", "content_type": "text/css"},
            ])])
        def add(self, row): rows.append(row)
        async def commit(self): _Session.committed = True

    monkeypatch.setattr(cs, "async_session_maker", lambda: _Session())

    async def fake_save(file_data, filename, ticket_id=None):
        saved.append({"filename": filename, "size": len(file_data), "ticket_id": ticket_id})
        return f"attachments/{ticket_id}/{filename}", "sha-stub"

    import app.services.attachment_storage as ast_mod
    monkeypatch.setattr(ast_mod.attachment_storage, "save", fake_save)
    # 이미지 압축은 PIL 실제 디코드를 타지 않게 통과시킨다(여기서 볼 대상이 아님).
    import app.services.image_processor as ip
    monkeypatch.setattr(ip, "is_supported_image", lambda ct: False)
    return SimpleNamespace(saved=saved, rows=rows)


@pytest.mark.asyncio
async def test_named_files_are_copied_with_their_original_names(chat_files):
    copied = await cs._copy_attachments_to_ticket(7, 555, ["0_logo.png", "1_help.css"])

    assert copied == ["logo.png", "help.css"], "저장명의 인덱스 접두사를 떼고 원본 이름으로 붙인다"
    assert [s["filename"] for s in chat_files.saved] == ["logo.png", "help.css"]
    assert all(s["ticket_id"] == 555 for s in chat_files.saved)
    assert len(chat_files.rows) == 2, "TicketAttachment 행이 생겨야 티켓 상세에서 보인다"


@pytest.mark.asyncio
async def test_only_the_named_files_are_copied(chat_files):
    """무차별 복사 금지 — 지목한 것만."""
    copied = await cs._copy_attachments_to_ticket(7, 555, ["1_help.css"])

    assert copied == ["help.css"]
    assert len(chat_files.saved) == 1


@pytest.mark.asyncio
async def test_invented_filename_is_rejected(chat_files):
    """모델이 지어낸 이름은 대화의 실제 첨부 목록에 없으므로 버린다."""
    copied = await cs._copy_attachments_to_ticket(7, 555, ["0_logo.png", "없는파일.psd"])

    assert copied == ["logo.png"]
    assert len(chat_files.saved) == 1


@pytest.mark.asyncio
async def test_file_swept_by_ttl_is_skipped_not_crashed(chat_files, tmp_path):
    """30일 TTL 로 파일이 지워졌어도 메타는 남는다 — 조용히 건너뛴다."""
    (tmp_path / "conversation_attachments" / "7" / "0_logo.png").unlink()
    copied = await cs._copy_attachments_to_ticket(7, 555, ["0_logo.png", "1_help.css"])

    assert copied == ["help.css"]


@pytest.mark.asyncio
async def test_count_is_capped(chat_files):
    copied = await cs._copy_attachments_to_ticket(
        7, 555, ["1_help.css"] * (cs.MAX_TICKET_ATTACHMENTS + 5))
    assert len(copied) <= cs.MAX_TICKET_ATTACHMENTS


@pytest.mark.asyncio
async def test_no_names_copies_nothing(chat_files):
    assert await cs._copy_attachments_to_ticket(7, 555, []) == []
    assert chat_files.saved == []


@pytest.mark.asyncio
async def test_storage_failure_never_breaks_ticket_creation(chat_files, monkeypatch):
    async def boom(**kw):
        raise RuntimeError("disk full")

    import app.services.attachment_storage as ast_mod
    monkeypatch.setattr(ast_mod.attachment_storage, "save", boom)

    copied = await cs._copy_attachments_to_ticket(7, 555, ["1_help.css"])
    assert copied == [], "예외를 삼키고 빈 목록 — 티켓 등록은 이미 끝나 있다"


# --------------------------------------------------------------------------
# ticket-action 스키마
# --------------------------------------------------------------------------


def test_ticket_action_parses_the_attachments_field():
    text = (
        "이대로 등록할게요.\n"
        '```ticket-action\n'
        '{"title": "파비콘 적용", "description": "첨부 이미지로", '
        '"category": "spec", "attachments": ["0_logo.png"]}\n'
        '```'
    )
    action = cs.parse_ticket_action(text)
    assert action["attachments"] == ["0_logo.png"]


def test_ticket_action_without_attachments_still_parses():
    text = ('```ticket-action\n'
            '{"title": "그냥 티켓", "description": "설명", "category": "spec"}\n```')
    action = cs.parse_ticket_action(text)
    assert action["title"] == "그냥 티켓"
    assert action.get("attachments") is None
