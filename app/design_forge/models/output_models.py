"""출력 모델."""

from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


class GenerationStatus(str, Enum):
    """생성 상태."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


class ImageData(BaseModel):
    """이미지 데이터."""

    format: str = Field(..., description="이미지 형식 (png/svg/webp)")
    base64: str = Field(..., description="Base64 인코딩된 이미지 데이터")
    width: int = Field(..., description="이미지 너비 (px)")
    height: int = Field(..., description="이미지 높이 (px)")
    url: Optional[str] = Field(None, description="이미지 URL (저장된 경우)")


class CodeOutput(BaseModel):
    """코드 출력."""

    language: str = Field(default="dart", description="프로그래밍 언어")
    framework: str = Field(default="flutter", description="프레임워크")
    source: str = Field(..., description="생성된 소스 코드")
    file_name: str = Field(..., description="파일 이름")
    imports: list[str] = Field(default_factory=list, description="필요한 import 문")


class GenerationMetadata(BaseModel):
    """생성 메타데이터."""

    model_version: str = Field(..., description="사용된 모델 버전")
    generation_time_ms: int = Field(..., description="생성 소요 시간 (ms)")
    prompt_tokens: Optional[int] = Field(None, description="프롬프트 토큰 수")
    completion_tokens: Optional[int] = Field(None, description="완료 토큰 수")
    created_at: str = Field(..., description="생성 시간 (ISO 8601)")
    parameters: dict[str, Any] = Field(
        default_factory=dict, description="사용된 생성 파라미터"
    )


class GeneratedDesign(BaseModel):
    """생성된 디자인 결과."""

    screen_id: str = Field(..., description="화면 ID")
    screen_name: str = Field(..., description="화면 이름")
    status: GenerationStatus = Field(..., description="생성 상태")
    image_data: Optional[ImageData] = Field(None, description="생성된 이미지 데이터")
    code: Optional[CodeOutput] = Field(None, description="생성된 Flutter 코드")
    metadata: GenerationMetadata = Field(..., description="생성 메타데이터")
    error_message: Optional[str] = Field(None, description="오류 메시지 (실패 시)")
    revision: int = Field(default=1, description="리비전 번호")


class BundleMetadata(BaseModel):
    """번들 메타데이터."""

    project_id: str = Field(..., description="프로젝트 ID")
    project_name: str = Field(..., description="프로젝트 이름")
    total_screens: int = Field(..., description="전체 화면 수")
    completed_screens: int = Field(..., description="완료된 화면 수")
    failed_screens: int = Field(default=0, description="실패한 화면 수")
    created_at: str = Field(..., description="번들 생성 시간 (ISO 8601)")
    total_generation_time_ms: int = Field(..., description="총 생성 소요 시간 (ms)")


class DesignBundle(BaseModel):
    """여러 화면 디자인 묶음."""

    id: str = Field(..., description="번들 고유 ID")
    designs: list[GeneratedDesign] = Field(..., description="생성된 디자인 목록")
    metadata: BundleMetadata = Field(..., description="번들 메타데이터")
    navigation_map: dict[str, list[str]] = Field(
        default_factory=dict,
        description="화면 간 네비게이션 맵 (screen_id -> [target_screen_ids])",
    )
    shared_assets: list[str] = Field(
        default_factory=list, description="공유 에셋 경로 목록"
    )
