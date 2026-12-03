"""프롬프트 생성기.

기획서를 Stitch에 적합한 프롬프트로 변환합니다.
"""

from __future__ import annotations

from app.design_forge.models.spec_models import (
    DesignSystem,
    ScreenSpec,
    SpecDocument,
)

from .templates import (
    PROJECT_OVERVIEW_TEMPLATE,
    get_color_name,
)


class PromptGenerator:
    """프롬프트 생성기.

    기획서의 화면 설명을 Stitch 프롬프트로 변환합니다.
    """

    def __init__(self, default_platform: str = "mobile", default_theme: str = "light"):
        self.default_platform = default_platform
        self.default_theme = default_theme

    def _design_system_to_context(
        self, design_system: DesignSystem | None
    ) -> DesignSystem | None:
        return design_system

    def generate_screen_prompt(
        self,
        screen_spec: ScreenSpec,
        design_system: DesignSystem | None = None,
        include_project_context: bool = False,
        project_description: str | None = None,
        product_type: str = "app",
    ) -> str:
        """화면 프롬프트 생성.

        기획서의 화면 설명을 기반으로 Stitch 프롬프트를 생성합니다.
        """
        parts = []

        # 프로젝트 컨텍스트
        if include_project_context and project_description:
            context = PROJECT_OVERVIEW_TEMPLATE.format(
                product_type=product_type,
                mood_text="",
                description=project_description,
            ).strip()
            parts.append(context)

        # 화면 이름과 설명 (기획서 원문 기반)
        parts.append(f"{screen_spec.name}.")
        parts.append(screen_spec.description)

        # 디자인 시스템 (색상, 폰트)
        style_section = self._build_style_section(design_system)
        if style_section:
            parts.append(style_section)

        return " ".join(part.strip() for part in parts if part.strip())

    def generate_project_prompt(self, spec: SpecDocument) -> list[str]:
        """프로젝트 전체 프롬프트 목록 생성."""
        prompts: list[str] = []
        project_context = spec.description or spec.title
        product_type = getattr(spec, "product_type", "app") or "app"

        for screen in spec.screens:
            screen_prompt = self.generate_screen_prompt(
                screen,
                design_system=spec.design_system,
                include_project_context=True,
                project_description=project_context,
                product_type=product_type,
            )
            prompts.append(screen_prompt)

        return prompts

    def _build_style_section(self, design_system: DesignSystem | None) -> str:
        """스타일 섹션 생성."""
        if not design_system:
            return ""

        parts = []

        # 색상
        primary = get_color_name(design_system.colors.primary)
        secondary = get_color_name(design_system.colors.secondary)
        parts.append(f"Use {primary} as primary color and {secondary} as secondary.")

        # 폰트
        if design_system.typography.font_family:
            parts.append(f"Use {design_system.typography.font_family} font.")

        return " ".join(parts)

