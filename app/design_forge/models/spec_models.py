"""기획서/설계서 입력 모델."""

from typing import Any, Optional

from pydantic import BaseModel, Field


class ComponentSpec(BaseModel):
    """UI 컴포넌트 스펙."""

    type: str = Field(..., description="컴포넌트 타입 (예: button, input, card)")
    props: dict[str, Any] = Field(default_factory=dict, description="컴포넌트 속성")
    children: list["ComponentSpec"] = Field(
        default_factory=list, description="자식 컴포넌트 목록"
    )


class UserFlow(BaseModel):
    """사용자 흐름 정의."""

    action: str = Field(..., description="사용자 액션 (예: tap, swipe)")
    target: str = Field(..., description="대상 컴포넌트 또는 요소")
    next_screen: Optional[str] = Field(None, description="이동할 다음 화면 이름")
    description: Optional[str] = Field(None, description="흐름 설명")


class ScreenSpec(BaseModel):
    """개별 화면 스펙."""

    name: str = Field(..., description="화면 이름 (고유 식별자)")
    description: str = Field(..., description="화면 설명")
    components: list[ComponentSpec] = Field(
        default_factory=list, description="화면 내 UI 컴포넌트 목록"
    )
    user_flows: list[UserFlow] = Field(
        default_factory=list, description="사용자 흐름 목록"
    )
    vibe: Optional[str] = Field(
        None,
        description="화면 분위기/느낌 (예: vibrant, minimalist, warm, elegant)",
    )
    image_style: Optional[str] = Field(
        None, description="이미지 스타일 지침 (예: natural photos, illustrations)"
    )
    def get_screen_type(self) -> str:
        """화면 특성에 따른 화면 유형 반환.

        Returns:
            화면 유형 (list, feed, detail, form, dashboard, default)
        """
        component_types = [c.type.lower() for c in self.components]
        description_lower = self.description.lower()
        name_lower = self.name.lower()

        # 리스트/피드 화면 감지
        if any(t in component_types for t in ["list", "grid", "carousel", "swiper"]):
            return "list"
        if any(
            kw in description_lower or kw in name_lower
            for kw in ["feed", "timeline", "피드", "타임라인", "목록"]
        ):
            return "feed"

        # 상세 화면 감지
        if any(
            kw in description_lower or kw in name_lower
            for kw in ["detail", "상세", "view", "profile", "프로필"]
        ):
            return "detail"

        # 폼 화면 감지
        if any(t in component_types for t in ["input", "form", "text_input"]):
            return "form"

        # 대시보드 감지
        if any(
            kw in description_lower or kw in name_lower
            for kw in ["dashboard", "대시보드", "home", "홈", "main", "메인"]
        ):
            return "dashboard"

        return "default"

class ColorPalette(BaseModel):
    """색상 팔레트."""

    primary: str = Field(..., description="주요 색상 (hex)")
    secondary: str = Field(..., description="보조 색상 (hex)")
    background: str = Field(default="#FFFFFF", description="배경 색상")
    surface: str = Field(default="#F5F5F5", description="서피스 색상")
    error: str = Field(default="#FF0000", description="에러 색상")
    text_primary: str = Field(default="#000000", description="주요 텍스트 색상")
    text_secondary: str = Field(default="#666666", description="보조 텍스트 색상")


class Typography(BaseModel):
    """타이포그래피 설정."""

    font_family: str = Field(default="Pretendard", description="기본 폰트 패밀리")
    heading_size: int = Field(default=24, description="제목 폰트 크기 (px)")
    body_size: int = Field(default=16, description="본문 폰트 크기 (px)")
    caption_size: int = Field(default=12, description="캡션 폰트 크기 (px)")


class Spacing(BaseModel):
    """간격 설정."""

    xs: int = Field(default=4, description="초소형 간격 (px)")
    sm: int = Field(default=8, description="소형 간격 (px)")
    md: int = Field(default=16, description="중형 간격 (px)")
    lg: int = Field(default=24, description="대형 간격 (px)")
    xl: int = Field(default=32, description="초대형 간격 (px)")


class DesignSystem(BaseModel):
    """디자인 시스템 정의."""

    colors: ColorPalette = Field(
        default_factory=lambda: ColorPalette(primary="#007AFF", secondary="#5856D6"),
        description="색상 팔레트",
    )
    typography: Typography = Field(
        default_factory=Typography, description="타이포그래피 설정"
    )
    spacing: Spacing = Field(default_factory=Spacing, description="간격 설정")
    border_radius: int = Field(default=8, description="기본 테두리 둥글기 (px)")
    mood: Optional[str] = Field(
        None,
        description="전체 앱 분위기 (예: professional, playful, luxurious, friendly)",
    )
    button_style: Optional[str] = Field(
        None, description="버튼 스타일 (예: rounded, sharp, pill)"
    )
    font_style: Optional[str] = Field(
        None, description="폰트 스타일 (예: modern sans-serif, classic serif)"
    )


class SpecDocument(BaseModel):
    """전체 기획서 문서."""

    title: str = Field(..., description="프로젝트/앱 제목")
    description: Optional[str] = Field(None, description="프로젝트 설명")
    product_type: str = Field(
        default="app",
        description="제품 유형 (app: 앱/웹앱, program: 데스크톱 프로그램/네이티브 앱)",
    )
    design_prompt: Optional[str] = Field(
        None,
        description="사용자의 디자인 수정/보정 지시 (플레인 텍스트). "
        "기획서 내용을 덮어쓸 수 있음: 화면 제거, 스타일 변경, 기능 삭제 등.",
    )
    screens: list[ScreenSpec] = Field(..., description="화면 목록")
    design_system: DesignSystem = Field(
        default_factory=DesignSystem, description="디자인 시스템"
    )
    version: str = Field(default="1.0.0", description="기획서 버전")
