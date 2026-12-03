"""
Tests for the OpenAI Vision / OCR form auto-population guide template.

Verifies that:
- The guide markdown file exists and is non-empty.
- It is registered in guide_config.json scoped to web projects only.
- ClaudeService loads it for web tickets and excludes it for mobile/api tickets.
"""
import json
from pathlib import Path

import pytest

PROMPT_TEMPLATES_DIR = (
    Path(__file__).resolve().parent.parent / "app" / "prompt_templates"
)
GUIDE_NAME = "openai_vision_guide"


class TestOpenAIVisionGuideFile:
    def test_guide_file_exists_and_non_empty(self):
        guide_path = PROMPT_TEMPLATES_DIR / f"{GUIDE_NAME}.md"
        assert guide_path.exists(), f"{guide_path} should exist"
        assert guide_path.read_text(encoding="utf-8").strip() != ""

    def test_guide_documents_vision_essentials(self):
        """Guide must document the key contract points it exists to convey."""
        content = (PROMPT_TEMPLATES_DIR / f"{GUIDE_NAME}.md").read_text(encoding="utf-8")
        # gpt-4o vision model and the own-backend proxy route
        assert "gpt-4o" in content
        assert "/api/openai/vision" in content
        # The missing-key contract from ai_api_guide.md (HTTP 200, not 503)
        assert "OPENAI_API_KEY" in content
        assert "force-dynamic" in content


class TestGuideConfigRegistration:
    def _load_config(self) -> dict:
        config_path = PROMPT_TEMPLATES_DIR / "guide_config.json"
        return json.loads(config_path.read_text(encoding="utf-8"))

    def test_config_is_valid_json_and_includes_guide(self):
        guides = self._load_config().get("guides", {})
        assert GUIDE_NAME in guides, "vision guide must be registered in guide_config.json"

    def test_guide_scoped_to_web_only(self):
        conditions = self._load_config()["guides"][GUIDE_NAME]["conditions"]
        assert conditions.get("project_types") == ["web"]
        # Must not be an always-on or evolution-only guide
        assert not conditions.get("always", False)
        assert not conditions.get("evolution_only", False)


class TestClaudeServiceLoadsVisionGuide:
    @pytest.fixture
    def service(self):
        from app.services.claude_service import ClaudeService

        return ClaudeService()

    def test_applicable_for_web(self, service):
        config = service._load_guide_config()
        conditions = config["guides"][GUIDE_NAME]["conditions"]
        assert service._is_guide_applicable(
            conditions, project_type="web", ticket_category="spec"
        )

    @pytest.mark.parametrize("project_type", ["mobile", "api"])
    def test_not_applicable_for_non_web(self, service, project_type):
        config = service._load_guide_config()
        conditions = config["guides"][GUIDE_NAME]["conditions"]
        assert not service._is_guide_applicable(
            conditions, project_type=project_type, ticket_category="spec"
        )

    def test_collected_in_web_guide_bundle(self, service):
        _, guide_names = service.collect_applicable_guides(
            project_type="web", ticket_category="spec"
        )
        # collect_applicable_guides returns names with the ".md" suffix
        assert f"{GUIDE_NAME}.md" in guide_names

    def test_excluded_from_api_guide_bundle(self, service):
        _, guide_names = service.collect_applicable_guides(
            project_type="api", ticket_category="spec"
        )
        assert f"{GUIDE_NAME}.md" not in guide_names
