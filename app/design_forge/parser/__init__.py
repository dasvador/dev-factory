"""기획서 파서 모듈.

기획서를 다양한 형식(Markdown, JSON, YAML)으로 파싱하여
SpecDocument 객체로 변환합니다.

사용 예시:
    >>> from app.design_forge.parser import parse_spec
    >>>
    >>> # 자동 형식 감지
    >>> spec = parse_spec(content)
    >>>
    >>> # 형식 지정
    >>> spec = parse_spec(content, format="markdown")
    >>> spec = parse_spec(content, format="json")
    >>> spec = parse_spec(content, format="yaml")
"""

from __future__ import annotations

from typing import Literal

from app.design_forge.models import SpecDocument
from app.design_forge.parser.base import BaseParser, ParseError
from app.design_forge.parser.json_parser import (
    JsonParser,
    YamlParser,
    validate_spec_data,
)
from app.design_forge.parser.markdown_parser import MarkdownParser

FormatType = Literal["auto", "markdown", "json", "yaml"]

# 등록된 파서들 (우선순위 순서)
_PARSERS: list[type[BaseParser]] = [
    JsonParser,
    MarkdownParser,
]

# YAML 파서는 PyYAML이 설치된 경우에만 등록
try:
    from app.design_forge.parser.json_parser import YAML_AVAILABLE

    if YAML_AVAILABLE:
        _PARSERS.insert(1, YamlParser)  # JSON 다음, Markdown 전에 배치
except ImportError:
    pass


def parse_spec(content: str, format: FormatType = "auto") -> SpecDocument:
    """기획서를 파싱하여 SpecDocument를 반환합니다.

    Args:
        content: 기획서 원본 텍스트
        format: 파싱 형식
            - "auto": 자동 감지 (기본값)
            - "markdown": 마크다운 형식
            - "json": JSON 형식
            - "yaml": YAML 형식

    Returns:
        파싱된 SpecDocument 객체

    Raises:
        ParseError: 파싱 실패 시
        ValueError: 지원하지 않는 형식일 때

    Examples:
        >>> # 자동 형식 감지
        >>> spec = parse_spec(markdown_content)
        >>> spec = parse_spec(json_content)

        >>> # 명시적 형식 지정
        >>> spec = parse_spec(content, format="json")
    """
    if not content or not content.strip():
        raise ParseError("빈 콘텐츠입니다")

    if format == "auto":
        return _parse_auto(content)

    parser = _get_parser_for_format(format)
    return parser.parse(content)


def _parse_auto(content: str) -> SpecDocument:
    """형식을 자동 감지하여 파싱합니다."""
    content = content.strip()

    # 각 파서가 파싱 가능한지 확인
    for parser_class in _PARSERS:
        if parser_class.can_parse(content):
            try:
                parser = parser_class()
                return parser.parse(content)
            except ParseError:
                continue

    # 모든 파서가 실패한 경우
    raise ParseError(
        "지원하는 형식(Markdown, JSON, YAML)을 감지할 수 없습니다. "
        "콘텐츠가 올바른 형식인지 확인해주세요."
    )


def _get_parser_for_format(format: FormatType) -> BaseParser:
    """지정된 형식에 맞는 파서를 반환합니다."""
    parsers = {
        "markdown": MarkdownParser,
        "json": JsonParser,
        "yaml": YamlParser,
    }

    if format not in parsers:
        raise ValueError(f"지원하지 않는 형식입니다: {format}")

    return parsers[format]()


def detect_format(content: str) -> FormatType | None:
    """콘텐츠의 형식을 감지합니다.

    Args:
        content: 형식을 감지할 콘텐츠

    Returns:
        감지된 형식 ("json", "yaml", "markdown") 또는 None
    """
    if not content:
        return None

    content = content.strip()

    if JsonParser.can_parse(content):
        return "json"

    try:
        if YamlParser.can_parse(content):
            return "yaml"
    except ImportError:
        pass

    if MarkdownParser.can_parse(content):
        return "markdown"

    return None


__all__ = [
    # 메인 함수
    "parse_spec",
    "detect_format",
    "validate_spec_data",
    # 파서 클래스
    "BaseParser",
    "MarkdownParser",
    "JsonParser",
    "YamlParser",
    # 예외
    "ParseError",
    # 타입
    "FormatType",
]
