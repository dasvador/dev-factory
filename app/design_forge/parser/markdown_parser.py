"""마크다운 기획서 파서.

자유 형식 기획서를 받아서 Stitch 프롬프트 생성에 필요한 정보만 추출합니다.
형식 강제 없이 화면 구분과 디자인 시스템만 추출합니다.
"""

from __future__ import annotations

import re
from typing import Any

from app.design_forge.models import (
    ColorPalette,
    DesignSystem,
    ScreenSpec,
    SpecDocument,
    Spacing,
    Typography,
)
from app.design_forge.parser.base import BaseParser, ParseError


class MarkdownParser(BaseParser):
    """마크다운 기획서 파서.

    자유 형식 기획서를 지원합니다. ## 헤더로 화면을 구분하고,
    각 화면의 내용은 그대로 프롬프트 생성에 사용됩니다.
    """

    # 정규식 패턴
    TITLE_PATTERN = re.compile(r"^#\s+(.+)$", re.MULTILINE)
    COLOR_HEX_PATTERN = re.compile(r"#[0-9A-Fa-f]{6}")

    def parse(self, content: str) -> SpecDocument:
        """기획서를 파싱합니다. 자유 형식 지원."""
        if not content or not content.strip():
            raise ParseError("빈 콘텐츠입니다")

        # 제목 추출
        title = self._extract_title(content)
        if not title:
            # 제목이 없으면 첫 줄 사용
            first_line = content.strip().split("\n")[0].strip()
            title = first_line.lstrip("#").strip() or "Untitled Project"

        # 설명 추출
        description = self._extract_description(content)

        # 디자인 프롬프트 추출
        design_prompt = self._extract_design_prompt(content)

        # 화면 목록 추출
        screens = self._extract_screens(content)

        # 디자인 시스템 추출
        design_system = self._extract_design_system(content)

        product_type = self._extract_product_type(content)

        return SpecDocument(
            title=title,
            description=description,
            product_type=product_type,
            design_prompt=design_prompt,
            screens=screens,
            design_system=design_system,
        )

    @classmethod
    def can_parse(cls, content: str) -> bool:
        """파싱 가능 여부 확인. 대부분의 텍스트 허용."""
        return bool(content and content.strip())

    def _extract_title(self, content: str) -> str | None:
        """제목을 추출합니다."""
        match = self.TITLE_PATTERN.search(content)
        return match.group(1).strip() if match else None

    def _extract_description(self, content: str) -> str | None:
        """설명을 추출합니다 (제목 다음 첫 문단)."""
        lines = content.strip().split("\n")
        in_title = False
        description_lines: list[str] = []

        for line in lines:
            stripped = line.strip()

            if stripped.startswith("# ") and not stripped.startswith("## "):
                in_title = True
                continue

            if in_title:
                if not stripped:
                    if description_lines:
                        break
                    continue
                if stripped.startswith("#"):
                    break
                description_lines.append(stripped)

        return " ".join(description_lines) if description_lines else None

    def _extract_screens(self, content: str) -> list[ScreenSpec]:
        """화면 목록을 추출합니다. ## 헤더로 화면 구분."""
        screens: list[ScreenSpec] = []

        # ## 헤더로 섹션 분리
        sections = re.split(r"(?=^##\s+)", content, flags=re.MULTILINE)

        for section in sections:
            if not section.strip():
                continue

            # ## 헤더 추출
            header_match = re.match(
                r"^##\s+(?:화면[:\s]*|Screen[:\s]*)?(.+?)$",
                section.strip(),
                re.IGNORECASE | re.MULTILINE,
            )
            if not header_match:
                continue

            screen_name = header_match.group(1).strip()

            # 디자인/설정 관련 섹션 건너뛰기
            skip_keywords = [
                "디자인", "design", "가이드", "guide", "색상", "color",
                "설정", "config", "광고", "ad setting",
                "디자인 프롬프트", "design prompt",
            ]
            if any(kw in screen_name.lower() for kw in skip_keywords):
                continue

            # 화면 내용 추출 (헤더 제외한 나머지)
            lines = section.split("\n")
            content_lines = []
            for line in lines[1:]:  # 헤더 다음부터
                if line.strip().startswith("## "):
                    break
                content_lines.append(line)

            screen_content = "\n".join(content_lines).strip()

            # ScreenSpec 생성 - description에 화면 내용 전체 저장
            screens.append(ScreenSpec(
                name=screen_name,
                description=screen_content or screen_name,
                components=[],  # 컴포넌트 파싱 안 함
                user_flows=[],  # 흐름 파싱 안 함
            ))

        return screens

    def _extract_design_prompt(self, content: str) -> str | None:
        """디자인 프롬프트 섹션을 추출합니다.

        ## 디자인 프롬프트 또는 ## Design Prompt 헤더 아래의
        플레인 텍스트를 그대로 반환합니다.
        """
        sections = re.split(r"(?=^##\s+)", content, flags=re.MULTILINE)

        for section in sections:
            if not section.strip():
                continue

            header_match = re.match(
                r"^##\s+(.+?)$", section.strip(), re.MULTILINE
            )
            if not header_match:
                continue

            header_name = header_match.group(1).strip().lower()
            if header_name not in (
                "디자인 프롬프트", "design prompt", "디자인프롬프트",
            ):
                continue

            # 헤더 이후 본문 추출
            lines = section.split("\n")
            body_lines = []
            for line in lines[1:]:
                if line.strip().startswith("## "):
                    break
                body_lines.append(line)

            body = "\n".join(body_lines).strip()
            return body if body else None

        return None

    def _extract_product_type(self, content: str) -> str:
        """제품 유형을 추출합니다.

        ## 제품 유형 / ## Product Type 섹션을 찾거나,
        본문 키워드로 app/program을 판별합니다.
        """
        # 1) ## 제품 유형 / ## Product Type 섹션 확인
        sections = re.split(r"(?=^##\s+)", content, flags=re.MULTILINE)
        for section in sections:
            if not section.strip():
                continue
            header_match = re.match(
                r"^##\s+(.+?)$", section.strip(), re.MULTILINE
            )
            if not header_match:
                continue
            header_name = header_match.group(1).strip().lower()
            if header_name in ("제품 유형", "product type"):
                lines = section.split("\n")
                for line in lines[1:]:
                    stripped = line.strip().lower()
                    if not stripped:
                        continue
                    if "program" in stripped or "프로그램" in stripped:
                        return "program"
                    if "app" in stripped:
                        return "app"

        # 2) 본문 키워드 스캔
        program_keywords = [
            "프로그램", "program", "데스크톱 앱", "desktop application",
            "native application", "네이티브", "ide", "에디터", "editor",
        ]
        content_lower = content.lower()
        for keyword in program_keywords:
            if keyword in content_lower:
                return "program"

        return "app"

    def _extract_design_system(self, content: str) -> DesignSystem:
        """디자인 시스템을 추출합니다."""
        design_system = DesignSystem()

        # 전체 문서에서 색상 추출 시도
        colors = self._extract_colors(content)
        if colors:
            design_system.colors = colors

        # 타이포그래피 추출
        typography = self._extract_typography(content)
        if typography:
            design_system.typography = typography

        # border_radius 추출
        radius_match = re.search(
            r"border[_-]?radius:\s*(\d+)", content, re.IGNORECASE
        )
        if radius_match:
            design_system.border_radius = int(radius_match.group(1))

        return design_system

    def _extract_colors(self, content: str) -> ColorPalette | None:
        """색상 정보를 추출합니다."""
        color_fields: dict[str, str | None] = {
            "primary": None,
            "secondary": None,
            "background": None,
            "surface": None,
            "error": None,
            "text_primary": None,
            "text_secondary": None,
        }

        for field in color_fields:
            patterns = [field, field.replace("_", "-"), field.replace("_", "")]
            for pattern in patterns:
                match = re.search(
                    rf"{pattern}:\s*(#[0-9A-Fa-f]{{6}})", content, re.IGNORECASE
                )
                if match:
                    color_fields[field] = match.group(1)
                    break

        if not color_fields["primary"] or not color_fields["secondary"]:
            return None

        return ColorPalette(
            primary=color_fields["primary"],
            secondary=color_fields["secondary"],
            background=color_fields["background"] or "#FFFFFF",
            surface=color_fields["surface"] or "#F5F5F5",
            error=color_fields["error"] or "#FF0000",
            text_primary=color_fields["text_primary"] or "#000000",
            text_secondary=color_fields["text_secondary"] or "#666666",
        )

    def _extract_typography(self, content: str) -> Typography | None:
        """타이포그래피 정보를 추출합니다."""
        typography_data: dict[str, Any] = {}

        font_match = re.search(
            r"font[_-]?family:\s*([^\n,]+)", content, re.IGNORECASE
        )
        if font_match:
            typography_data["font_family"] = font_match.group(1).strip()

        heading_match = re.search(
            r"heading[_-]?size:\s*(\d+)", content, re.IGNORECASE
        )
        if heading_match:
            typography_data["heading_size"] = int(heading_match.group(1))

        body_match = re.search(r"body[_-]?size:\s*(\d+)", content, re.IGNORECASE)
        if body_match:
            typography_data["body_size"] = int(body_match.group(1))

        return Typography(**typography_data) if typography_data else None
