"""Regression tests for GET /api/tickets and GET /api/tickets/{id} endpoints."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime

from app.models import Ticket, TicketStatus, TicketCategory


def _make_mock_project(project_id=1, name="Test Project", project_type="web", is_active=True):
    project = MagicMock()
    project.id = project_id
    project.name = name
    project.project_type = project_type
    project.is_active = is_active
    return project


def _make_mock_ticket(
    ticket_id=1,
    project=None,
    api_catalogs=None,
    blocked_by_ticket_id=None,
    required_inputs=None,
):
    if project is None:
        project = _make_mock_project()

    ticket = MagicMock(spec=Ticket)
    ticket.id = ticket_id
    ticket.title = "Test Ticket"
    ticket.description = "Test description"
    ticket.project_id = project.id
    ticket.project = project
    ticket.category = TicketCategory.SPEC
    ticket.status = TicketStatus.REGISTERED
    ticket.commit_hash = None
    ticket.commit_url = None
    ticket.solution = None
    ticket.failure_reason = None
    ticket.recommended_model = "sonnet"
    ticket.api_catalogs = api_catalogs
    ticket.blocked_by_ticket_id = blocked_by_ticket_id
    ticket.required_inputs = required_inputs
    ticket.created_time = datetime(2026, 1, 1, 0, 0, 0)
    ticket.updated_time = datetime(2026, 1, 1, 0, 0, 0)
    return ticket


class TestTicketListIncludesRequiredFields:
    """GET /api/tickets must include api_catalogs, blocked_by_ticket_id, required_inputs."""

    def test_ticket_dict_includes_api_catalogs(self):
        """api_catalogs field should appear in the response ticket dict."""
        from app.api.schemas import TicketResponse

        project = _make_mock_project()
        catalogs = [{"catalog_id": 10, "custom_api_key": "key123"}]
        ticket = _make_mock_ticket(project=project, api_catalogs=catalogs)

        ticket_dict = {
            "id": ticket.id,
            "title": ticket.title,
            "description": ticket.description,
            "type": project.project_type,
            "project_id": ticket.project_id,
            "project_name": project.name,
            "project_type": project.project_type,
            "category": ticket.category,
            "status": ticket.status,
            "commit_hash": ticket.commit_hash,
            "commit_url": ticket.commit_url,
            "solution": ticket.solution,
            "failure_reason": ticket.failure_reason,
            "recommended_model": ticket.recommended_model,
            "api_catalogs": ticket.api_catalogs,
            "blocked_by_ticket_id": ticket.blocked_by_ticket_id,
            "required_inputs": ticket.required_inputs,
            "created_time": ticket.created_time,
            "updated_time": ticket.updated_time,
        }

        response = TicketResponse(**ticket_dict)
        assert response.api_catalogs == catalogs
        assert response.blocked_by_ticket_id is None
        assert response.required_inputs is None

    def test_ticket_dict_includes_blocked_by_ticket_id(self):
        """blocked_by_ticket_id field should appear in the response ticket dict."""
        from app.api.schemas import TicketResponse

        project = _make_mock_project()
        ticket = _make_mock_ticket(project=project, blocked_by_ticket_id=42)

        ticket_dict = {
            "id": ticket.id,
            "title": ticket.title,
            "description": ticket.description,
            "type": project.project_type,
            "project_id": ticket.project_id,
            "project_name": project.name,
            "project_type": project.project_type,
            "category": ticket.category,
            "status": ticket.status,
            "commit_hash": ticket.commit_hash,
            "commit_url": ticket.commit_url,
            "solution": ticket.solution,
            "failure_reason": ticket.failure_reason,
            "recommended_model": ticket.recommended_model,
            "api_catalogs": ticket.api_catalogs,
            "blocked_by_ticket_id": ticket.blocked_by_ticket_id,
            "required_inputs": ticket.required_inputs,
            "created_time": ticket.created_time,
            "updated_time": ticket.updated_time,
        }

        response = TicketResponse(**ticket_dict)
        assert response.blocked_by_ticket_id == 42

    def test_ticket_dict_includes_required_inputs(self):
        """required_inputs field should appear in the response ticket dict."""
        from app.api.schemas import TicketResponse

        project = _make_mock_project()
        required = [{"catalog_id": 1, "service_name": "Google OAuth", "fields": []}]
        ticket = _make_mock_ticket(project=project, required_inputs=required)

        ticket_dict = {
            "id": ticket.id,
            "title": ticket.title,
            "description": ticket.description,
            "type": project.project_type,
            "project_id": ticket.project_id,
            "project_name": project.name,
            "project_type": project.project_type,
            "category": ticket.category,
            "status": ticket.status,
            "commit_hash": ticket.commit_hash,
            "commit_url": ticket.commit_url,
            "solution": ticket.solution,
            "failure_reason": ticket.failure_reason,
            "recommended_model": ticket.recommended_model,
            "api_catalogs": ticket.api_catalogs,
            "blocked_by_ticket_id": ticket.blocked_by_ticket_id,
            "required_inputs": ticket.required_inputs,
            "created_time": ticket.created_time,
            "updated_time": ticket.updated_time,
        }

        response = TicketResponse(**ticket_dict)
        assert response.required_inputs == required

    def test_ticket_dict_all_three_fields_null(self):
        """All three fields should default to None when not set on ticket."""
        from app.api.schemas import TicketResponse

        project = _make_mock_project()
        ticket = _make_mock_ticket(project=project)

        ticket_dict = {
            "id": ticket.id,
            "title": ticket.title,
            "description": ticket.description,
            "type": project.project_type,
            "project_id": ticket.project_id,
            "project_name": project.name,
            "project_type": project.project_type,
            "category": ticket.category,
            "status": ticket.status,
            "commit_hash": ticket.commit_hash,
            "commit_url": ticket.commit_url,
            "solution": ticket.solution,
            "failure_reason": ticket.failure_reason,
            "recommended_model": ticket.recommended_model,
            "api_catalogs": ticket.api_catalogs,
            "blocked_by_ticket_id": ticket.blocked_by_ticket_id,
            "required_inputs": ticket.required_inputs,
            "created_time": ticket.created_time,
            "updated_time": ticket.updated_time,
        }

        response = TicketResponse(**ticket_dict)
        assert response.api_catalogs is None
        assert response.blocked_by_ticket_id is None
        assert response.required_inputs is None

    def test_ticket_response_serialization_includes_fields(self):
        """Serialized response dict must contain all three fields as keys."""
        from app.api.schemas import TicketResponse

        project = _make_mock_project()
        catalogs = [{"catalog_id": 5}]
        required = [{"catalog_id": 2, "service_name": "Stripe"}]
        ticket = _make_mock_ticket(
            project=project,
            api_catalogs=catalogs,
            blocked_by_ticket_id=99,
            required_inputs=required,
        )

        ticket_dict = {
            "id": ticket.id,
            "title": ticket.title,
            "description": ticket.description,
            "type": project.project_type,
            "project_id": ticket.project_id,
            "project_name": project.name,
            "project_type": project.project_type,
            "category": ticket.category,
            "status": ticket.status,
            "commit_hash": ticket.commit_hash,
            "commit_url": ticket.commit_url,
            "solution": ticket.solution,
            "failure_reason": ticket.failure_reason,
            "recommended_model": ticket.recommended_model,
            "api_catalogs": ticket.api_catalogs,
            "blocked_by_ticket_id": ticket.blocked_by_ticket_id,
            "required_inputs": ticket.required_inputs,
            "created_time": ticket.created_time,
            "updated_time": ticket.updated_time,
        }

        response = TicketResponse(**ticket_dict)
        serialized = response.model_dump()

        assert "api_catalogs" in serialized
        assert "blocked_by_ticket_id" in serialized
        assert "required_inputs" in serialized
        assert serialized["api_catalogs"] == catalogs
        assert serialized["blocked_by_ticket_id"] == 99
        assert serialized["required_inputs"] == required


class TestDataOwnershipDirective:
    """어드민 프로젝트 티켓 등록 시 기획자가 지정한 '데이터 저장 위치' 지시문 주입 (#2521 대응)."""

    def test_parent_directive_forbids_admin_ddl_and_names_source(self):
        from app.api.tickets import _build_data_ownership_directive

        d = _build_data_ownership_directive("parent", 80)
        assert d  # 비어있지 않음
        assert "#80" in d                       # 소스 프로젝트 명시
        assert "getSourcePool" in d             # DML은 소스 풀
        assert "CREATE" in d                    # 어드민 DB 테이블 생성 금지 언급
        assert "부모" in d
        assert "관리 화면" in d                  # 어드민은 관리화면만
        assert "홈페이지" in d                   # 부모 홈페이지 렌더 금지 명시

    def test_admin_only_directive_uses_own_db(self):
        from app.api.tickets import _build_data_ownership_directive

        d = _build_data_ownership_directive("admin_only", 80)
        assert d
        assert "getPool" in d
        assert "어드민 전용" in d

    def test_unknown_ownership_returns_empty(self):
        from app.api.tickets import _build_data_ownership_directive

        assert _build_data_ownership_directive("none", 80) == ""
        assert _build_data_ownership_directive(None, 80) == ""
        assert _build_data_ownership_directive("bogus", 80) == ""

    def test_schema_accepts_data_ownership_field(self):
        from app.api.schemas import TicketAutoCreateRequest

        req = TicketAutoCreateRequest(free_text="x", project_id=81, data_ownership="parent")
        assert req.data_ownership == "parent"
        # 기본값은 None (미지정)
        assert TicketAutoCreateRequest(free_text="x", project_id=81).data_ownership is None


class TestTicketTypePropertyNoLazyLoad:
    """Regression: Ticket.type must NOT trigger a lazy load when the project
    relationship is unloaded — doing so raised MissingGreenlet in an async session
    and made POST /api/tickets/ return HTTP 500 (the row was still created). The old
    guard used inspect(self).attrs.project.loaded_value, but that returns the enum
    NO_VALUE (which is truthy) when unloaded, so `not loaded_value` never guarded.
    These use a REAL Ticket (not MagicMock) so the actual property is exercised.
    """

    def test_type_returns_none_when_project_unloaded(self):
        t = Ticket(id=1, title="t", project_id=5,
                   category=TicketCategory.SPEC, status=TicketStatus.REGISTERED)
        assert "project" not in t.__dict__
        assert t.type is None  # must not raise

    def test_type_reads_project_when_loaded(self):
        from app.models import Project
        t = Ticket(id=1, title="t", project_id=5,
                   category=TicketCategory.SPEC, status=TicketStatus.REGISTERED)
        t.project = Project(id=5, name="p", project_type="web")
        assert "project" in t.__dict__
        assert t.type == "web"

    def test_ticket_response_serializes_with_unloaded_project(self):
        """The exact POST /api/tickets/ path: serialize an ORM ticket whose
        project relationship is not loaded. Previously raised → 500."""
        from app.api.schemas import TicketResponse

        t = Ticket(id=7, title="t", description=None, project_id=5,
                   category=TicketCategory.SPEC, status=TicketStatus.REGISTERED,
                   commit_hash=None, commit_url=None, solution=None,
                   failure_reason=None, recommended_model=None, api_catalogs=None)
        t.created_time = datetime(2026, 1, 1, 0, 0, 0)
        t.updated_time = datetime(2026, 1, 1, 0, 0, 0)

        resp = TicketResponse.model_validate(t)  # must not raise MissingGreenlet
        assert resp.id == 7
        assert resp.type is None
