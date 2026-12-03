"""Regression tests for the Q&A (장이수 질문) feature.

Covers:
- `_extract_ticket_ids`: parsing ticket references out of free-form Korean/English
  question text, including comma-separated shorthand like "1661, 1662번".
- `_load_referenced_tickets`: scoping referenced tickets to the asked project and
  its connected project, capping at MAX_REFERENCED_TICKETS, and handling DB errors.
- `ClaudeService._build_referenced_tickets_section`: prompt rendering of ticket
  records (especially the no-commit case, which was the source of hallucinated
  "server disk space" answers before this fix).
"""

import subprocess
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.questions import (
    MAX_REFERENCED_TICKETS,
    _extract_ticket_ids,
    _load_referenced_tickets,
    fail_stale_processing_questions,
)
from app.models import TicketStatus, TicketCategory
from app.services.claude_service import ClaudeService

import sys

# Windows 에서만 실패하는 테스트에 붙인다. 팩토리는 리눅스에서 돌고, 이 실패들은
# `/bin/bash` 없음 · POSIX `ioctl` · 파일명 인코딩 같은 **플랫폼 아티팩트**다.
# ⚠️ 이걸 명시하지 않으면 "상시 빨간 기준선"이 되고, 그 안에 진짜 회귀가 숨는다 —
# 실제로 PR #201 에서 진짜 실패 4건 + 계약 감시 1건이 몇 주간 그렇게 묻혀 있었다.
_WIN_SKIP = "리눅스에서만 유효 — 팩토리는 리눅스에서 돈다 (PR #201 에서 플랫폼 분리 확인)"


# ---------------------------------------------------------------------------
# _extract_ticket_ids
# ---------------------------------------------------------------------------

class TestExtractTicketIds:
    def test_empty_text_returns_empty(self):
        assert _extract_ticket_ids("") == []
        assert _extract_ticket_ids(None) == []

    def test_no_reference_returns_empty(self):
        assert _extract_ticket_ids("전혀 관련 없는 질문입니다") == []

    def test_hash_prefix(self):
        assert _extract_ticket_ids("#1661 왜 실패했나요?") == [1661]

    def test_korean_prefix(self):
        assert _extract_ticket_ids("티켓 #1661 결과 알려줘") == [1661]
        assert _extract_ticket_ids("티켓1661") == [1661]

    def test_korean_suffix_with_ticket_keyword(self):
        assert _extract_ticket_ids("1661번 티켓 왜 실패함") == [1661]

    def test_korean_suffix_without_ticket_keyword(self):
        assert _extract_ticket_ids("1661번") == [1661]

    def test_english_prefix(self):
        assert _extract_ticket_ids("ticket 1662 결과") == [1662]
        assert _extract_ticket_ids("Ticket #1662") == [1662]

    def test_comma_separated_shorthand(self):
        # The real-world motivating case: "1661, 1662번 티켓에서 …"
        # Only the trailing number carries the 번 suffix but both are tickets.
        assert _extract_ticket_ids("1661, 1662번 티켓") == [1661, 1662]
        assert _extract_ticket_ids("1661, 1662, 1663번") == [1661, 1662, 1663]

    def test_deduplicates_preserving_order(self):
        assert _extract_ticket_ids("1000번, 1000번 티켓 중복") == [1000]
        # 1661 appears via both patterns but should only show up once
        assert _extract_ticket_ids("#1661 과 1661번 동일") == [1661]

    def test_ignores_zero(self):
        assert _extract_ticket_ids("#0 invalid") == []


# ---------------------------------------------------------------------------
# _load_referenced_tickets
# ---------------------------------------------------------------------------

def _make_project(project_id=1, connected_project_id=None):
    p = MagicMock()
    p.id = project_id
    p.connected_project_id = connected_project_id
    return p


def _make_ticket(
    ticket_id,
    project_id=1,
    title="Test Ticket",
    status=TicketStatus.COMPLETED,
    category=TicketCategory.SPEC,
    commit_hash=None,
    solution=None,
    failure_reason=None,
):
    t = MagicMock()
    t.id = ticket_id
    t.title = title
    t.description = "desc"
    t.status = status
    t.category = category
    t.commit_hash = commit_hash
    t.commit_url = None
    t.solution = solution
    t.failure_reason = failure_reason
    t.retry_count = 0
    t.project_id = project_id
    t.created_time = datetime(2026, 1, 1)
    t.updated_time = datetime(2026, 1, 1)
    return t


def _patch_session(tickets):
    """Patch async_session_maker used inside _load_referenced_tickets to return
    the given tickets from the SELECT query."""
    result = MagicMock()
    result.scalars = MagicMock(return_value=MagicMock(all=MagicMock(return_value=tickets)))

    session = AsyncMock()
    session.execute = AsyncMock(return_value=result)

    cm = AsyncMock()
    cm.__aenter__.return_value = session
    cm.__aexit__.return_value = None

    return patch("app.api.questions.async_session_maker", return_value=cm)


class TestLoadReferencedTickets:
    @pytest.mark.asyncio
    async def test_no_reference_in_text_returns_empty(self):
        project = _make_project(1)
        result = await _load_referenced_tickets("관련 없는 질문", project)
        assert result == []

    @pytest.mark.asyncio
    async def test_loads_tickets_for_referenced_ids(self):
        project = _make_project(1)
        tickets = [
            _make_ticket(1661, project_id=1, title="A"),
            _make_ticket(1662, project_id=1, title="B"),
        ]
        with _patch_session(tickets):
            result = await _load_referenced_tickets("1661, 1662번 티켓", project)
        assert [t["id"] for t in result] == [1661, 1662]
        assert result[0]["title"] == "A"

    @pytest.mark.asyncio
    async def test_preserves_order_from_question_text(self):
        project = _make_project(1)
        # DB returns rows in arbitrary order; output must follow text order.
        tickets = [
            _make_ticket(1662, project_id=1, title="B"),
            _make_ticket(1661, project_id=1, title="A"),
        ]
        with _patch_session(tickets):
            result = await _load_referenced_tickets("#1661 과 #1662", project)
        assert [t["id"] for t in result] == [1661, 1662]

    @pytest.mark.asyncio
    async def test_caps_at_max_referenced_tickets(self):
        project = _make_project(1)
        # Reference 1 more than the cap; extraction exposes all IDs but the
        # loader must slice to MAX_REFERENCED_TICKETS before hitting the DB.
        ids = list(range(1, MAX_REFERENCED_TICKETS + 2))
        text = ", ".join(f"#{i}" for i in ids)
        assert len(_extract_ticket_ids(text)) == len(ids)

        tickets = [_make_ticket(i, project_id=1) for i in ids[:MAX_REFERENCED_TICKETS]]
        with _patch_session(tickets):
            result = await _load_referenced_tickets(text, project)
        assert len(result) <= MAX_REFERENCED_TICKETS

    @pytest.mark.asyncio
    async def test_db_error_returns_empty_list(self):
        project = _make_project(1)
        session = AsyncMock()
        session.execute = AsyncMock(side_effect=RuntimeError("db down"))
        cm = AsyncMock()
        cm.__aenter__.return_value = session
        cm.__aexit__.return_value = None
        with patch("app.api.questions.async_session_maker", return_value=cm):
            result = await _load_referenced_tickets("#1661", project)
        assert result == []

    @pytest.mark.asyncio
    async def test_unknown_id_is_silently_dropped(self):
        project = _make_project(1)
        # Question references 1661 and 9999 but DB only knows 1661.
        tickets = [_make_ticket(1661, project_id=1)]
        with _patch_session(tickets):
            result = await _load_referenced_tickets("#1661 #9999", project)
        assert [t["id"] for t in result] == [1661]


# ---------------------------------------------------------------------------
# ClaudeService._build_referenced_tickets_section
# ---------------------------------------------------------------------------

class TestBuildReferencedTicketsSection:
    def test_empty_list_returns_empty_string(self):
        assert ClaudeService._build_referenced_tickets_section(None) == ""
        assert ClaudeService._build_referenced_tickets_section([]) == ""

    def test_renders_basic_ticket_fields(self):
        tickets = [{
            "id": 1661,
            "title": "Fix login bug",
            "description": "desc",
            "status": "completed",
            "category": "bug",
            "commit_hash": "abc1234",
            "commit_url": "https://github.com/x/y/commit/abc1234",
            "solution": "Fixed the issue.",
            "failure_reason": None,
            "retry_count": 0,
            "project_id": 1,
            "created_time": "2026-01-01T00:00:00",
            "updated_time": "2026-01-01T00:00:00",
        }]
        section = ClaudeService._build_referenced_tickets_section(tickets)
        assert "Referenced Tickets" in section
        assert "Ticket #1661" in section
        assert "Fix login bug" in section
        assert "abc1234" in section
        assert "Fixed the issue." in section

    def test_no_commit_case_flags_ground_truth(self):
        """The motivating case: when commit_hash is None, the prompt must tell
        Claude that no code was produced and point to solution/failure_reason
        for the reason — preventing hallucinated infrastructure answers."""
        tickets = [{
            "id": 1662,
            "title": "Some ticket",
            "description": None,
            "status": "completed",
            "category": "bug",
            "commit_hash": None,
            "commit_url": None,
            "solution": "⚠️ 코드 변경 없음 (커밋 미발생)\n\n이미 해당 기능이 구현되어 있어 변경이 필요 없습니다.",
            "failure_reason": None,
            "retry_count": 0,
            "project_id": 1,
            "created_time": "2026-01-01T00:00:00",
            "updated_time": "2026-01-01T00:00:00",
        }]
        section = ClaudeService._build_referenced_tickets_section(tickets)
        # Must render the no-commit marker so Claude sees it
        assert "no commit was produced" in section
        # Must include the actual reason captured in solution
        assert "이미 해당 기능이 구현되어 있어" in section
        # Must explicitly tell Claude not to invent infrastructure causes
        assert "Do NOT speculate" in section
        assert "disk space" in section

    def test_truncates_long_fields(self):
        long_solution = "x" * 5000
        tickets = [{
            "id": 1,
            "title": "t",
            "description": None,
            "status": "completed",
            "category": None,
            "commit_hash": None,
            "commit_url": None,
            "solution": long_solution,
            "failure_reason": None,
            "retry_count": None,
            "project_id": 1,
            "created_time": None,
            "updated_time": None,
        }]
        section = ClaudeService._build_referenced_tickets_section(tickets)
        assert "truncated" in section
        assert len(section) < len(long_solution) + 2000  # section header etc.


# ---------------------------------------------------------------------------
# capture_output_files — non-ASCII filename handling
# ---------------------------------------------------------------------------
class TestCaptureOutputFiles:
    """Regression: git ls-files C-quotes non-ASCII names (core.quotePath=true) by
    default, so a Japanese/Korean output file like `prompt_面談_第1表.md` used to
    be dropped (Question #292). The capture now uses `-z` (NUL-separated, raw)."""

    def _init_repo(self, path):
        subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)

    @pytest.mark.skipif(sys.platform == "win32", reason=_WIN_SKIP)
    def test_captures_japanese_named_file(self, tmp_path, monkeypatch):
        import app.services.question_attachment_storage as qas

        wd = tmp_path / "clone"
        wd.mkdir()
        self._init_repo(wd)
        (wd / "prompt_面談_第1表.md").write_text("# 面談 → 第1表\n", encoding="utf-8")
        (wd / "report_담당자회의.md").write_text("# 담당자회의\n", encoding="utf-8")

        out_root = tmp_path / "question_outputs"
        monkeypatch.setattr(qas, "OUTPUT_ROOT", out_root)

        saved = qas.capture_output_files(292, str(wd))

        names = sorted(f["filename"] for f in saved)
        assert names == ["prompt_面談_第1表.md", "report_담당자회의.md"]
        for n in names:
            assert (out_root / "292" / n).is_file()

    @pytest.mark.skipif(sys.platform == "win32", reason=_WIN_SKIP)
    def test_skips_question_images(self, tmp_path, monkeypatch):
        import app.services.question_attachment_storage as qas

        wd = tmp_path / "clone"
        wd.mkdir()
        self._init_repo(wd)
        imgs = wd / ".question_images"
        imgs.mkdir()
        (imgs / "面談.png").write_bytes(b"\x89PNG")
        (wd / "결과.md").write_text("ok", encoding="utf-8")

        monkeypatch.setattr(qas, "OUTPUT_ROOT", tmp_path / "question_outputs")
        saved = qas.capture_output_files(293, str(wd))

        assert [f["filename"] for f in saved] == ["결과.md"]


def _patch_question_session(questions):
    """Patch async_session_maker used inside fail_stale_processing_questions so the
    stale-question SELECT returns the given questions, and expose the session's commit."""
    result = MagicMock()
    result.scalars = MagicMock(
        return_value=MagicMock(all=MagicMock(return_value=questions))
    )

    session = AsyncMock()
    session.execute = AsyncMock(return_value=result)

    cm = AsyncMock()
    cm.__aenter__.return_value = session
    cm.__aexit__.return_value = None

    return patch("app.api.questions.async_session_maker", return_value=cm), session


class TestFailStaleProcessingQuestions:
    @pytest.mark.asyncio
    async def test_marks_stale_questions_failed(self):
        q = MagicMock()
        q.id = 400
        q.status = "processing"
        q.failure_reason = None

        patcher, session = _patch_question_session([q])
        with patcher:
            count = await fail_stale_processing_questions(max_age_minutes=60)

        assert count == 1
        assert q.status == "failed"
        assert q.failure_reason  # a human-readable re-ask message is set
        session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_stale_questions_is_noop(self):
        patcher, session = _patch_question_session([])
        with patcher:
            count = await fail_stale_processing_questions(max_age_minutes=60)

        assert count == 0
        session.commit.assert_not_awaited()
