"""배선 테스트: 첨부 본문이 **생성기에만** 실리는지.

주입 지점이 하나라는 것이 이 기능의 계약이다. 넓히면 두 가지가 조용히 깨진다.
- `classify_evolution_intent` 에 실리면 지시서의 인프라 용어("작업 큐", "분산락")를 보고
  프로젝트 티켓이 팩토리 자체 저장소로 라우팅될 수 있다.
- 생성 실패 폴백은 `description = free_text` 라, 실리면 설명이 통째로 지시서가 된다.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch


class _Sentinel(Exception):
    """생성기 호출 인자만 잡고 즉시 빠져나오기 위한 표식."""


def _make_project(pid=93):
    p = MagicMock()
    p.id = pid
    p.name = "AEO/GEO 자가진단"
    p.project_type = MagicMock(value="web")
    p.connected_project_id = None
    p.db_source_project_id = None
    return p


def _make_db(project):
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = project
    scalars = MagicMock()
    scalars.all.return_value = []
    result.scalars.return_value = scalars
    db.execute.return_value = result
    return db


class _SessionMaker:
    def __init__(self, db):
        self._db = db

    def __call__(self):
        return self

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *a):
        return False


SPEC_TEXT = (
    "## 3. 구현 범위\n"
    "### 3.1 SSRF 방어 — S-10\n"
    "### 3.3 작업 큐와 분산락\n"
    "### 3.6 전체 회귀검증\n"
)
BARE_REQUEST = "티켓 내용을 진행해줘"


@pytest.mark.asyncio
async def test_attachment_text_reaches_generator_but_not_intent_classifier():
    from app.api import tickets as tickets_api

    project = _make_project()
    db = _make_db(project)

    seen = {}

    async def _fake_generate(text, **kwargs):
        seen["generator"] = text
        raise _Sentinel()

    async def _fake_intent(text, project_info):
        seen["intent"] = text
        return {"is_evolution": False, "confidence": 0.0}

    async def _fake_load(ids, _db):
        return [("4단계.md", SPEC_TEXT)]

    with patch("app.models.async_session_maker", _SessionMaker(db)), \
         patch.object(tickets_api, "load_attachment_texts", _fake_load), \
         patch.object(tickets_api.settings, "ai_primary_provider", "claude"), \
         patch.object(tickets_api.settings, "ai_fallback_provider", ""), \
         patch.object(tickets_api.claude_service, "generate_tickets_from_prompt", _fake_generate), \
         patch.object(tickets_api.claude_service, "classify_evolution_intent", _fake_intent):
        await tickets_api._process_auto_register_background(
            free_text=BARE_REQUEST,
            project_id=93,
            attachment_ids=[283],
        )

    assert "generator" in seen, "생성기가 호출되지 않았다"
    # 생성기는 지시서 전문을 본다.
    for item in ("3.1", "3.3", "3.6"):
        assert f"### {item}" in seen["generator"]
    assert BARE_REQUEST in seen["generator"]

    # 의도 분류기는 사용자가 쓴 말만 본다.
    # ⚠️ 조건부(`if "intent" in seen`)로 두면 분류기가 안 불릴 때 그냥 통과한다 — 하필
    #    이 단언이 오라우팅 경계를 지키는 유일한 장치다. 무조건 단언한다.
    assert "intent" in seen, "의도 분류기가 호출되지 않아 경계를 검증하지 못했다"
    assert seen["intent"] == BARE_REQUEST
    assert "분산락" not in seen["intent"]


@pytest.mark.asyncio
async def test_generator_input_is_unchanged_when_there_is_no_attachment():
    from app.api import tickets as tickets_api

    project = _make_project()
    db = _make_db(project)
    seen = {}

    async def _fake_generate(text, **kwargs):
        seen["generator"] = text
        raise _Sentinel()

    async def _fake_intent(text, project_info):
        return {"is_evolution": False, "confidence": 0.0}

    with patch("app.models.async_session_maker", _SessionMaker(db)), \
         patch.object(tickets_api.settings, "ai_primary_provider", "claude"), \
         patch.object(tickets_api.settings, "ai_fallback_provider", ""), \
         patch.object(tickets_api.claude_service, "generate_tickets_from_prompt", _fake_generate), \
         patch.object(tickets_api.claude_service, "classify_evolution_intent", _fake_intent):
        await tickets_api._process_auto_register_background(
            free_text="재진단하기 버튼 추가해줘",
            project_id=93,
            attachment_ids=None,
        )

    assert seen["generator"] == "재진단하기 버튼 추가해줘"


@pytest.mark.asyncio
async def test_attachment_read_failure_never_blocks_registration():
    """첨부를 못 읽어도 등록은 원문으로 계속된다(부가 기능이므로)."""
    from app.api import tickets as tickets_api

    project = _make_project()
    db = _make_db(project)
    seen = {}

    async def _boom(ids, _db):
        raise RuntimeError("storage down")

    async def _fake_generate(text, **kwargs):
        seen["generator"] = text
        raise _Sentinel()

    async def _fake_intent(text, project_info):
        return {"is_evolution": False, "confidence": 0.0}

    with patch("app.models.async_session_maker", _SessionMaker(db)), \
         patch.object(tickets_api, "load_attachment_texts", _boom), \
         patch.object(tickets_api.settings, "ai_primary_provider", "claude"), \
         patch.object(tickets_api.settings, "ai_fallback_provider", ""), \
         patch.object(tickets_api.claude_service, "generate_tickets_from_prompt", _fake_generate), \
         patch.object(tickets_api.claude_service, "classify_evolution_intent", _fake_intent):
        await tickets_api._process_auto_register_background(
            free_text=BARE_REQUEST,
            project_id=93,
            attachment_ids=[283],
        )

    assert seen["generator"] == BARE_REQUEST


class TestLoadAttachmentTexts:
    """DB 행 → 파일 읽기 경로."""

    @staticmethod
    def _row(rid, filename, path="p/x.md"):
        r = MagicMock()
        r.id = rid
        r.original_filename = filename
        r.storage_path = path
        return r

    @staticmethod
    def _db_with(rows):
        db = AsyncMock()
        result = MagicMock()
        scalars = MagicMock()
        scalars.all.return_value = rows
        result.scalars.return_value = scalars
        db.execute.return_value = result
        return db

    @pytest.mark.asyncio
    async def test_returns_empty_for_no_ids(self):
        from app.services.attachment_text_service import load_attachment_texts
        assert await load_attachment_texts([], AsyncMock()) == []

    @pytest.mark.asyncio
    async def test_reads_text_and_skips_non_text(self):
        from app.services import attachment_text_service as svc

        rows = [self._row(1, "spec.md"), self._row(2, "data.xlsx"), self._row(3, "shot.png")]
        db = self._db_with(rows)

        async def _get(path):
            return "### 3.3 작업 큐".encode("utf-8")

        with patch("app.services.attachment_storage.attachment_storage") as storage:
            storage.get = AsyncMock(side_effect=_get)
            out = await svc.load_attachment_texts([1, 2, 3], db)

        assert [name for name, _ in out] == ["spec.md"]
        assert "3.3 작업 큐" in out[0][1]

    @pytest.mark.asyncio
    async def test_preserves_upload_order(self):
        from app.services import attachment_text_service as svc

        # DB 가 역순으로 돌려줘도 사용자가 올린 순서를 지킨다.
        rows = [self._row(9, "second.md"), self._row(4, "first.md")]
        db = self._db_with(rows)

        with patch("app.services.attachment_storage.attachment_storage") as storage:
            storage.get = AsyncMock(return_value=b"body")
            out = await svc.load_attachment_texts([4, 9], db)

        assert [name for name, _ in out] == ["first.md", "second.md"]

    @pytest.mark.asyncio
    async def test_db_failure_returns_empty_not_raise(self):
        from app.services.attachment_text_service import load_attachment_texts

        db = AsyncMock()
        db.execute.side_effect = RuntimeError("db down")
        assert await load_attachment_texts([1], db) == []


class TestEmptyAttachmentObservability:
    """⚠️ 첨부는 있는데 하나도 못 실은 경우 = 결과가 이 기능 도입 **이전과 동일**하다.

    조용히 지나가면 나중에 모델이 낮게 잡힌 티켓을 보고 원인을 규명할 수 없다.
    """

    @pytest.mark.asyncio
    async def test_non_text_attachments_are_logged_with_extensions(self, caplog):
        import logging
        from app.services import attachment_text_service as svc

        rows = []
        for rid, name in ((1, "지시서.pdf"), (2, "설계.hwp")):
            r = MagicMock()
            r.id, r.original_filename, r.storage_path = rid, name, "p/x"
            rows.append(r)

        db = AsyncMock()
        result = MagicMock()
        scalars = MagicMock()
        scalars.all.return_value = rows
        result.scalars.return_value = scalars
        db.execute.return_value = result

        with caplog.at_level(logging.WARNING, logger="app.services.attachment_text_service"):
            out = await svc.load_attachment_texts([1, 2], db)

        assert out == []
        assert "ATTACHMENT_TEXT_EMPTY" in caplog.text
        assert ".pdf" in caplog.text and ".hwp" in caplog.text
        # 지원 확장자도 함께 남겨야 "왜 안 실렸나"가 로그만으로 풀린다.
        assert ".md" in caplog.text

    @pytest.mark.asyncio
    async def test_successful_read_does_not_log_the_empty_warning(self, caplog):
        import logging
        from app.services import attachment_text_service as svc

        r = MagicMock()
        r.id, r.original_filename, r.storage_path = 1, "spec.md", "p/x.md"
        db = AsyncMock()
        result = MagicMock()
        scalars = MagicMock()
        scalars.all.return_value = [r]
        result.scalars.return_value = scalars
        db.execute.return_value = result

        with patch("app.services.attachment_storage.attachment_storage") as storage:
            storage.get = AsyncMock(return_value="### 3.1".encode("utf-8"))
            with caplog.at_level(logging.WARNING, logger="app.services.attachment_text_service"):
                out = await svc.load_attachment_texts([1], db)

        assert len(out) == 1
        assert "ATTACHMENT_TEXT_EMPTY" not in caplog.text
