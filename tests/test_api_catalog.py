"""Tests for API Catalog: model, router, schemas, usage logging."""
import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.api_catalog import ApiCatalog
from app.models.project_api_key import ProjectApiKey
from app.models.api_catalog_usage_log import ApiCatalogUsageLog
from app.api.schemas import (
    ApiCatalogCreate,
    ApiCatalogUpdate,
    ApiCatalogResponse,
    ApiCatalogUsageStatsResponse,
)


class TestApiCatalogModel:
    """Test ApiCatalog model properties and fields."""

    def test_has_api_key_true_when_key_set(self):
        catalog = ApiCatalog(service_name="Test", api_key="sk-1234")
        assert catalog.has_api_key is True

    def test_has_api_key_false_when_key_empty(self):
        catalog = ApiCatalog(service_name="Test", api_key="")
        assert catalog.has_api_key is False

    def test_has_api_key_false_when_key_none(self):
        catalog = ApiCatalog(service_name="Test", api_key=None)
        assert catalog.has_api_key is False

    def test_has_api_key_false_when_key_whitespace(self):
        catalog = ApiCatalog(service_name="Test", api_key="   ")
        assert catalog.has_api_key is False

    def test_repr(self):
        catalog = ApiCatalog(id=1, service_name="OpenAI")
        assert "OpenAI" in repr(catalog)
        assert "1" in repr(catalog)

    def test_new_fields_exist(self):
        catalog = ApiCatalog(
            service_name="Test",
            auth_type="bearer",
            docs_url="https://docs.test.com",
            headers_template='{"Authorization": "Bearer {{api_key}}"}',
        )
        assert catalog.auth_type == "bearer"
        assert catalog.docs_url == "https://docs.test.com"
        assert catalog.headers_template == '{"Authorization": "Bearer {{api_key}}"}'

    def test_usage_count_property(self):
        catalog = ApiCatalog(service_name="Test")
        assert catalog.usage_count == 0
        catalog.usage_count = 5
        assert catalog.usage_count == 5


class TestApiCatalogOAuth:
    """Test OAuth credential support in ApiCatalog model."""

    def test_has_oauth_credentials_true_when_both_set(self):
        catalog = ApiCatalog(
            service_name="Google OAuth",
            auth_type="oauth",
            client_id="google-client-id",
            client_secret="google-client-secret",
        )
        assert catalog.has_oauth_credentials is True

    def test_has_oauth_credentials_false_when_only_client_id(self):
        catalog = ApiCatalog(
            service_name="Google OAuth",
            auth_type="oauth",
            client_id="google-client-id",
            client_secret=None,
        )
        assert catalog.has_oauth_credentials is False

    def test_has_oauth_credentials_false_when_only_client_secret(self):
        catalog = ApiCatalog(
            service_name="Google OAuth",
            auth_type="oauth",
            client_id=None,
            client_secret="google-client-secret",
        )
        assert catalog.has_oauth_credentials is False

    def test_has_oauth_credentials_false_when_both_none(self):
        catalog = ApiCatalog(service_name="Test", auth_type="oauth")
        assert catalog.has_oauth_credentials is False

    def test_has_oauth_credentials_false_when_whitespace(self):
        catalog = ApiCatalog(
            service_name="Test",
            auth_type="oauth",
            client_id="  ",
            client_secret="  ",
        )
        assert catalog.has_oauth_credentials is False

    def test_has_credentials_for_oauth_type(self):
        catalog = ApiCatalog(
            service_name="Google OAuth",
            auth_type="oauth",
            client_id="cid",
            client_secret="csecret",
        )
        assert catalog.has_credentials is True

    def test_has_credentials_for_oauth_type_missing_secret(self):
        catalog = ApiCatalog(
            service_name="Google OAuth",
            auth_type="oauth",
            client_id="cid",
            client_secret=None,
        )
        assert catalog.has_credentials is False

    def test_has_credentials_for_api_key_type(self):
        catalog = ApiCatalog(
            service_name="Stripe",
            auth_type="bearer",
            api_key="sk-123",
        )
        assert catalog.has_credentials is True

    def test_has_credentials_for_api_key_type_no_key(self):
        catalog = ApiCatalog(
            service_name="Stripe",
            auth_type="bearer",
            api_key=None,
        )
        assert catalog.has_credentials is False

    def test_oauth_fields_coexist_with_api_key(self):
        catalog = ApiCatalog(
            service_name="Hybrid",
            auth_type="oauth",
            api_key="sk-extra",
            client_id="cid",
            client_secret="csecret",
        )
        assert catalog.has_api_key is True
        assert catalog.has_oauth_credentials is True
        assert catalog.has_credentials is True


class TestProjectApiKeyModel:
    """Test ProjectApiKey model."""

    def test_repr(self):
        pk = ProjectApiKey(project_id=1, api_catalog_id=2)
        assert "1" in repr(pk)
        assert "2" in repr(pk)

    def test_oauth_fields(self):
        pk = ProjectApiKey(
            project_id=1,
            api_catalog_id=2,
            client_id="proj-client-id",
            client_secret="proj-client-secret",
        )
        assert pk.client_id == "proj-client-id"
        assert pk.client_secret == "proj-client-secret"
        assert pk.api_key is None

    def test_api_key_with_no_oauth(self):
        pk = ProjectApiKey(
            project_id=1,
            api_catalog_id=2,
            api_key="sk-proj-123",
        )
        assert pk.api_key == "sk-proj-123"
        assert pk.client_id is None
        assert pk.client_secret is None


class TestApiCatalogUsageLogModel:
    """Test ApiCatalogUsageLog model."""

    def test_repr(self):
        log = ApiCatalogUsageLog(catalog_id=1, ticket_id=10)
        assert "1" in repr(log)
        assert "10" in repr(log)

    def test_fields(self):
        log = ApiCatalogUsageLog(
            catalog_id=1,
            ticket_id=10,
            project_id=5,
        )
        assert log.catalog_id == 1
        assert log.ticket_id == 10
        assert log.project_id == 5


class TestApiCatalogSchemas:
    """Test Pydantic schemas for API catalog."""

    def test_create_schema_defaults(self):
        data = ApiCatalogCreate(service_name="OpenAI")
        assert data.service_name == "OpenAI"
        assert data.is_active is True
        assert data.api_key is None
        assert data.client_id is None
        assert data.client_secret is None
        assert data.auth_type is None
        assert data.docs_url is None
        assert data.headers_template is None

    def test_create_schema_all_fields(self):
        data = ApiCatalogCreate(
            service_name="Stripe",
            description="Payment API",
            base_url="https://api.stripe.com",
            api_key="sk-test-123",
            auth_type="bearer",
            docs_url="https://docs.stripe.com",
            headers_template='{"Authorization": "Bearer {{api_key}}"}',
            is_active=False,
        )
        assert data.service_name == "Stripe"
        assert data.auth_type == "bearer"
        assert data.docs_url == "https://docs.stripe.com"
        assert data.is_active is False

    def test_update_schema_partial(self):
        data = ApiCatalogUpdate(service_name="Updated Name")
        dump = data.model_dump(exclude_unset=True)
        assert "service_name" in dump
        assert "description" not in dump

    def test_update_schema_with_new_fields(self):
        data = ApiCatalogUpdate(
            auth_type="api_key",
            docs_url="https://new-docs.com",
            headers_template='{"X-API-Key": "{{api_key}}"}',
        )
        dump = data.model_dump(exclude_unset=True)
        assert dump["auth_type"] == "api_key"
        assert dump["docs_url"] == "https://new-docs.com"
        assert "headers_template" in dump

    def test_response_schema_has_usage_count(self):
        now = datetime.now()
        data = ApiCatalogResponse(
            id=1,
            service_name="Test",
            description=None,
            base_url=None,
            auth_type=None,
            docs_url=None,
            headers_template=None,
            has_api_key=False,
            is_active=True,
            usage_count=10,
            created_time=now,
            updated_time=now,
        )
        assert data.usage_count == 10

    def test_response_schema_usage_count_defaults_to_zero(self):
        now = datetime.now()
        data = ApiCatalogResponse(
            id=1,
            service_name="Test",
            description=None,
            base_url=None,
            has_api_key=False,
            is_active=True,
            created_time=now,
            updated_time=now,
        )
        assert data.usage_count == 0

    def test_create_schema_oauth_fields(self):
        data = ApiCatalogCreate(
            service_name="Google OAuth",
            auth_type="oauth",
            client_id="google-client-id",
            client_secret="google-client-secret",
        )
        assert data.client_id == "google-client-id"
        assert data.client_secret == "google-client-secret"
        assert data.auth_type == "oauth"

    def test_update_schema_oauth_partial(self):
        data = ApiCatalogUpdate(client_id="new-client-id")
        dump = data.model_dump(exclude_unset=True)
        assert dump["client_id"] == "new-client-id"
        assert "client_secret" not in dump

    def test_response_schema_oauth_credentials(self):
        now = datetime.now()
        data = ApiCatalogResponse(
            id=1,
            service_name="Google OAuth",
            description=None,
            base_url=None,
            auth_type="oauth",
            has_api_key=False,
            has_oauth_credentials=True,
            has_credentials=True,
            is_active=True,
            created_time=now,
            updated_time=now,
        )
        assert data.has_oauth_credentials is True
        assert data.has_credentials is True
        assert data.has_api_key is False

    def test_response_schema_oauth_defaults(self):
        now = datetime.now()
        data = ApiCatalogResponse(
            id=1,
            service_name="Test",
            description=None,
            base_url=None,
            has_api_key=False,
            is_active=True,
            created_time=now,
            updated_time=now,
        )
        assert data.has_oauth_credentials is False
        assert data.has_credentials is False

    def test_usage_stats_schema(self):
        now = datetime.now()
        data = ApiCatalogUsageStatsResponse(
            catalog_id=1,
            service_name="OpenAI",
            total_usage=25,
            last_used_at=now,
            project_usage=[
                {"project_id": 1, "project_name": "MyProject", "count": 15},
                {"project_id": 2, "project_name": "OtherProject", "count": 10},
            ],
        )
        assert data.total_usage == 25
        assert len(data.project_usage) == 2


class TestApiCatalogRouterHelpers:
    """Test helper functions in api_catalog router."""

    @pytest.mark.asyncio
    async def test_check_waiting_tickets_no_waiting(self):
        """No error when there are no waiting tickets."""
        from app.api.api_catalog import _check_waiting_tickets_for_inputs

        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        await _check_waiting_tickets_for_inputs(mock_db)
        mock_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_check_waiting_tickets_handles_exception(self):
        """Exception is caught and logged, not raised."""
        from app.api.api_catalog import _check_waiting_tickets_for_inputs

        mock_db = AsyncMock()
        mock_db.execute.side_effect = Exception("DB error")

        # Should not raise
        await _check_waiting_tickets_for_inputs(mock_db)
