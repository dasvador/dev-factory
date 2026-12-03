"""JSON/YAML 기획서 파서."""

import json
from typing import Any

from pydantic import ValidationError

from app.design_forge.models import SpecDocument
from app.design_forge.parser.base import BaseParser, ParseError

try:
    import yaml

    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False


# JSON 스키마 정의 (검증용)
SPEC_SCHEMA = {
    "type": "object",
    "required": ["title", "screens"],
    "properties": {
        "title": {"type": "string"},
        "description": {"type": ["string", "null"]},
        "design_prompt": {"type": ["string", "null"]},
        "version": {"type": "string"},
        "screens": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "description"],
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "components": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["type"],
                            "properties": {
                                "type": {"type": "string"},
                                "props": {"type": "object"},
                                "children": {"type": "array"},
                            },
                        },
                    },
                    "user_flows": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["action", "target"],
                            "properties": {
                                "action": {"type": "string"},
                                "target": {"type": "string"},
                                "next_screen": {"type": ["string", "null"]},
                                "description": {"type": ["string", "null"]},
                            },
                        },
                    },
                },
            },
        },
        "design_system": {
            "type": "object",
            "properties": {
                "colors": {
                    "type": "object",
                    "properties": {
                        "primary": {"type": "string"},
                        "secondary": {"type": "string"},
                        "background": {"type": "string"},
                        "surface": {"type": "string"},
                        "error": {"type": "string"},
                        "text_primary": {"type": "string"},
                        "text_secondary": {"type": "string"},
                    },
                },
                "typography": {
                    "type": "object",
                    "properties": {
                        "font_family": {"type": "string"},
                        "heading_size": {"type": "integer"},
                        "body_size": {"type": "integer"},
                        "caption_size": {"type": "integer"},
                    },
                },
                "spacing": {
                    "type": "object",
                    "properties": {
                        "xs": {"type": "integer"},
                        "sm": {"type": "integer"},
                        "md": {"type": "integer"},
                        "lg": {"type": "integer"},
                        "xl": {"type": "integer"},
                    },
                },
                "border_radius": {"type": "integer"},
            },
        },
    },
}


class JsonParser(BaseParser):
    """JSON 기획서 파서."""

    def __init__(self, strict: bool = True):
        """JsonParser 초기화.

        Args:
            strict: True면 스키마 검증을 수행, False면 Pydantic 검증만 수행
        """
        self.strict = strict

    def parse(self, content: str) -> SpecDocument:
        """JSON 기획서를 파싱합니다."""
        if not content or not content.strip():
            raise ParseError("빈 콘텐츠입니다")

        try:
            data = json.loads(content)
        except json.JSONDecodeError as e:
            raise ParseError(f"JSON 파싱 실패: {e.msg}", line=e.lineno) from e

        return self._create_spec_document(data)

    @classmethod
    def can_parse(cls, content: str) -> bool:
        """JSON 형식인지 확인합니다."""
        if not content:
            return False
        content = content.strip()
        # JSON 객체는 { 로 시작
        if not content.startswith("{"):
            return False
        try:
            json.loads(content)
            return True
        except json.JSONDecodeError:
            return False

    def _validate_schema(self, data: dict[str, Any]) -> list[str]:
        """간단한 스키마 검증을 수행합니다."""
        errors: list[str] = []

        # 필수 필드 확인
        if "title" not in data:
            errors.append("필수 필드 'title'이 없습니다")
        if "screens" not in data:
            errors.append("필수 필드 'screens'가 없습니다")
        elif not isinstance(data["screens"], list):
            errors.append("'screens'는 배열이어야 합니다")
        else:
            for i, screen in enumerate(data["screens"]):
                if not isinstance(screen, dict):
                    errors.append(f"screens[{i}]는 객체여야 합니다")
                    continue
                if "name" not in screen:
                    errors.append(f"screens[{i}]에 필수 필드 'name'이 없습니다")
                if "description" not in screen:
                    errors.append(f"screens[{i}]에 필수 필드 'description'이 없습니다")

        return errors

    def _create_spec_document(self, data: dict[str, Any]) -> SpecDocument:
        """딕셔너리 데이터로 SpecDocument를 생성합니다."""
        if self.strict:
            errors = self._validate_schema(data)
            if errors:
                raise ParseError("스키마 검증 실패: " + "; ".join(errors))

        try:
            return SpecDocument.model_validate(data)
        except ValidationError as e:
            error_msgs = [f"{err['loc']}: {err['msg']}" for err in e.errors()]
            raise ParseError("데이터 검증 실패: " + "; ".join(error_msgs)) from e


class YamlParser(BaseParser):
    """YAML 기획서 파서."""

    def __init__(self, strict: bool = True):
        """YamlParser 초기화.

        Args:
            strict: True면 스키마 검증을 수행, False면 Pydantic 검증만 수행
        """
        if not YAML_AVAILABLE:
            raise ImportError("PyYAML이 설치되어 있지 않습니다. pip install pyyaml")
        self.strict = strict
        self._json_parser = JsonParser(strict=strict)

    def parse(self, content: str) -> SpecDocument:
        """YAML 기획서를 파싱합니다."""
        if not content or not content.strip():
            raise ParseError("빈 콘텐츠입니다")

        try:
            data = yaml.safe_load(content)
        except yaml.YAMLError as e:
            line = None
            if hasattr(e, "problem_mark") and e.problem_mark is not None:
                line = e.problem_mark.line + 1
            raise ParseError(f"YAML 파싱 실패: {e}", line=line) from e

        if not isinstance(data, dict):
            raise ParseError("YAML 루트는 객체여야 합니다")

        return self._json_parser._create_spec_document(data)

    @classmethod
    def can_parse(cls, content: str) -> bool:
        """YAML 형식인지 확인합니다."""
        if not content or not YAML_AVAILABLE:
            return False
        content = content.strip()

        # JSON이 아니고 YAML로 파싱 가능하면 YAML
        if content.startswith("{") or content.startswith("["):
            return False

        try:
            data = yaml.safe_load(content)
            return isinstance(data, dict) and ("title" in data or "screens" in data)
        except yaml.YAMLError:
            return False


def validate_spec_data(data: dict[str, Any], strict: bool = True) -> list[str]:
    """기획서 데이터의 유효성을 검증합니다.

    Args:
        data: 검증할 딕셔너리 데이터
        strict: True면 스키마 검증 포함

    Returns:
        에러 메시지 목록 (빈 리스트면 유효)
    """
    parser = JsonParser(strict=strict)
    try:
        parser._create_spec_document(data)
        return []
    except ParseError as e:
        return [e.message]
