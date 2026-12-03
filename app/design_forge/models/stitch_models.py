"""Stitch API 관련 모델."""

from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


class FontWeight(str, Enum):
    """폰트 두께."""

    THIN = "thin"
    LIGHT = "light"
    REGULAR = "regular"
    MEDIUM = "medium"
    SEMIBOLD = "semibold"
    BOLD = "bold"
    BLACK = "black"


class FontStyle(BaseModel):
    """폰트 스타일 정의."""

    family: str = Field(default="Pretendard", description="폰트 패밀리")
    size: int = Field(..., description="폰트 크기 (px)")
    weight: FontWeight = Field(default=FontWeight.REGULAR, description="폰트 두께")
    line_height: Optional[float] = Field(None, description="줄 높이 배율")


class ColorDefinition(BaseModel):
    """색상 정의."""

    name: str = Field(..., description="색상 이름")
    hex: str = Field(..., description="16진수 색상 코드")
    opacity: float = Field(default=1.0, ge=0, le=1, description="불투명도")


class LayoutType(str, Enum):
    """레이아웃 타입."""

    STACK = "stack"
    GRID = "grid"
    LIST = "list"
    SCROLL = "scroll"
    TAB = "tab"


class LayoutDefinition(BaseModel):
    """레이아웃 정의."""

    type: LayoutType = Field(..., description="레이아웃 타입")
    direction: Optional[str] = Field(None, description="방향 (vertical/horizontal)")
    spacing: int = Field(default=16, description="요소 간 간격 (px)")
    padding: int = Field(default=16, description="내부 여백 (px)")


class DesignContext(BaseModel):
    """디자인 컨텍스트 - Stitch 화면 생성에 필요한 디자인 정보."""

    fonts: list[FontStyle] = Field(
        default_factory=list, description="사용 가능한 폰트 스타일 목록"
    )
    colors: list[ColorDefinition] = Field(
        default_factory=list, description="색상 팔레트"
    )
    layouts: list[LayoutDefinition] = Field(
        default_factory=list, description="레이아웃 옵션"
    )
    platform: str = Field(default="mobile", description="타겟 플랫폼 (mobile/web)")
    theme: str = Field(default="light", description="테마 (light/dark)")


class StitchScreen(BaseModel):
    """Stitch 화면 정보."""

    id: str = Field(..., description="화면 고유 ID")
    name: str = Field(..., description="화면 이름")
    description: str = Field(..., description="화면 설명")
    design_context: DesignContext = Field(
        default_factory=DesignContext, description="디자인 컨텍스트"
    )
    components: list[dict[str, Any]] = Field(
        default_factory=list, description="화면 내 컴포넌트 목록"
    )
    navigation: dict[str, str] = Field(
        default_factory=dict, description="네비게이션 맵핑 (action -> screen_id)"
    )
    image_url: Optional[str] = Field(None, description="생성된 화면 이미지 URL")
    code_url: Optional[str] = Field(None, description="생성된 HTML 코드 URL")


class StitchProject(BaseModel):
    """Stitch 프로젝트 정보."""

    id: str = Field(..., description="프로젝트 고유 ID")
    name: str = Field(..., description="프로젝트 이름")
    description: Optional[str] = Field(None, description="프로젝트 설명")
    screens: list[StitchScreen] = Field(
        default_factory=list, description="프로젝트 내 화면 목록"
    )
    design_context: DesignContext = Field(
        default_factory=DesignContext, description="프로젝트 전역 디자인 컨텍스트"
    )
    created_at: Optional[str] = Field(None, description="생성 시간 (ISO 8601)")
    updated_at: Optional[str] = Field(None, description="수정 시간 (ISO 8601)")


class GenerationRequest(BaseModel):
    """화면 생성 요청."""

    project_id: str = Field(..., description="프로젝트 ID")
    screen_id: str = Field(..., description="생성할 화면 ID")
    screen_description: str = Field(..., description="화면 설명/요구사항")
    design_context: DesignContext = Field(..., description="디자인 컨텍스트")
    reference_screens: list[str] = Field(
        default_factory=list, description="참조할 화면 ID 목록"
    )
    style_hints: Optional[str] = Field(None, description="스타일 힌트/추가 지침")
    output_format: str = Field(default="png", description="출력 형식 (png/svg)")
    include_code: bool = Field(default=True, description="Flutter 코드 포함 여부")
