"""파서 인터페이스 정의."""

from __future__ import annotations

from abc import ABC, abstractmethod

from app.design_forge.models import SpecDocument


class BaseParser(ABC):
    """기획서 파서 추상 베이스 클래스."""

    @abstractmethod
    def parse(self, content: str) -> SpecDocument:
        """기획서 콘텐츠를 파싱하여 SpecDocument를 반환합니다.

        Args:
            content: 파싱할 기획서 원본 텍스트

        Returns:
            파싱된 SpecDocument 객체

        Raises:
            ValueError: 파싱 실패 시
        """
        pass

    @classmethod
    def can_parse(cls, content: str) -> bool:
        """해당 파서가 주어진 콘텐츠를 파싱할 수 있는지 확인합니다.

        Args:
            content: 확인할 콘텐츠

        Returns:
            파싱 가능 여부
        """
        return False


class ParseError(Exception):
    """파싱 에러."""

    def __init__(self, message: str, line: int | None = None):
        self.message = message
        self.line = line
        super().__init__(f"파싱 에러{f' (라인 {line})' if line else ''}: {message}")
