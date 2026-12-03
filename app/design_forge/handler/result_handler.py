"""결과 핸들러 모듈.

Stitch MCP에서 생성된 결과를 처리하고 저장합니다.
"""

from __future__ import annotations

import base64
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from app.design_forge.models import (
    BundleMetadata,
    CodeOutput,
    DesignBundle,
    GeneratedDesign,
    GenerationMetadata,
    GenerationStatus,
    ImageData,
    StitchScreen,
)


class ResultHandler:
    """생성 결과 처리 핸들러.

    Stitch MCP에서 생성된 디자인 결과를 처리하고,
    이미지와 코드를 파일로 저장합니다.

    Example:
        >>> handler = ResultHandler(project_id="my-project")
        >>> design = handler.process_generation_result(screen)
        >>> handler.save_image(image_data, Path("./output/screen.png"))
    """

    def __init__(
        self,
        project_id: str,
        project_name: str = "",
        default_output_dir: Optional[Path] = None,
        is_external_id: bool = False,
    ) -> None:
        """ResultHandler 초기화.

        Args:
            project_id: 프로젝트 ID.
            project_name: 프로젝트 이름 (선택).
            default_output_dir: 기본 출력 디렉토리 (선택).
            is_external_id: 외부 ID 여부. True면 export 디렉토리명에 UUID 접미사 없음.
        """
        self.project_id = project_id
        self.project_name = project_name or project_id
        self.default_output_dir = default_output_dir or Path("./output")
        self.is_external_id = is_external_id
        self._start_time: Optional[datetime] = None

    def process_generation_result(
        self,
        screen: StitchScreen,
        image_data: Optional[bytes] = None,
        code: Optional[str] = None,
        generation_time_ms: int = 0,
        model_version: str = "stitch-mcp-1.0",
    ) -> GeneratedDesign:
        """화면 생성 결과를 처리합니다.

        Args:
            screen: 생성된 Stitch 화면 객체.
            image_data: 이미지 바이너리 데이터 (PNG).
            code: Flutter 소스 코드.
            generation_time_ms: 생성 소요 시간 (ms).
            model_version: 사용된 모델 버전.

        Returns:
            처리된 GeneratedDesign 객체.
        """
        now = datetime.now(timezone.utc).isoformat()

        # 이미지 데이터 처리
        processed_image: Optional[ImageData] = None
        if image_data:
            # 디바이스 타입에 따른 기본 이미지 크기
            platform = screen.design_context.platform.lower()
            if platform in ("desktop", "web"):
                default_width, default_height = 1440, 900
            elif platform == "tablet":
                default_width, default_height = 1024, 768
            else:
                default_width, default_height = 375, 812

            processed_image = ImageData(
                format="png",
                base64=base64.b64encode(image_data).decode("utf-8"),
                width=default_width,
                height=default_height,
            )

        # 코드 출력 처리
        processed_code: Optional[CodeOutput] = None
        if code:
            # 코드 유형 감지 (HTML vs Dart/Flutter)
            is_html = code.strip().startswith(("<!DOCTYPE", "<html", "<HTML"))
            if is_html:
                language = "html"
                framework = "tailwindcss"
                file_name = self._generate_file_name(screen.name, ext="html")
            else:
                language = "dart"
                framework = "flutter"
                file_name = self._generate_file_name(screen.name, ext="dart")

            imports = self._extract_imports(code)
            processed_code = CodeOutput(
                language=language,
                framework=framework,
                source=code,
                file_name=file_name,
                imports=imports,
            )

        # 메타데이터 생성
        metadata = GenerationMetadata(
            model_version=model_version,
            generation_time_ms=generation_time_ms,
            created_at=now,
            parameters={
                "platform": screen.design_context.platform,
                "theme": screen.design_context.theme,
            },
        )

        # 상태 결정
        status = GenerationStatus.COMPLETED
        if not image_data and not code:
            status = GenerationStatus.FAILED

        return GeneratedDesign(
            screen_id=screen.id,
            screen_name=screen.name,
            status=status,
            image_data=processed_image,
            code=processed_code,
            metadata=metadata,
        )

    def save_image(self, image_data: bytes, path: Path) -> Path:
        """이미지 데이터를 파일로 저장합니다.

        Args:
            image_data: 이미지 바이너리 데이터.
            path: 저장할 파일 경로.

        Returns:
            저장된 파일의 절대 경로.
        """
        path = path.resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(image_data)
        return path

    def save_code(self, code: str, path: Path) -> Path:
        """코드를 파일로 저장합니다.

        Args:
            code: 소스 코드 문자열.
            path: 저장할 파일 경로.

        Returns:
            저장된 파일의 절대 경로.
        """
        path = path.resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(code, encoding="utf-8")
        return path

    def bundle_results(
        self,
        designs: list[GeneratedDesign],
        navigation_map: Optional[dict[str, list[str]]] = None,
    ) -> DesignBundle:
        """여러 디자인을 번들로 묶습니다.

        Args:
            designs: 생성된 디자인 목록.
            navigation_map: 화면 간 네비게이션 맵 (선택).

        Returns:
            DesignBundle 객체.
        """
        now = datetime.now(timezone.utc).isoformat()

        # 완료/실패 카운트
        completed = sum(
            1 for d in designs if d.status == GenerationStatus.COMPLETED
        )
        failed = sum(
            1 for d in designs if d.status == GenerationStatus.FAILED
        )

        # 총 생성 시간 계산
        total_time = sum(d.metadata.generation_time_ms for d in designs)

        bundle_metadata = BundleMetadata(
            project_id=self.project_id,
            project_name=self.project_name,
            total_screens=len(designs),
            completed_screens=completed,
            failed_screens=failed,
            created_at=now,
            total_generation_time_ms=total_time,
        )

        return DesignBundle(
            id=str(uuid.uuid4()),
            designs=designs,
            metadata=bundle_metadata,
            navigation_map=navigation_map or {},
        )

    def export_bundle(
        self,
        bundle: DesignBundle,
        output_dir: Optional[Path] = None,
        export_id: Optional[str] = None,
    ) -> Path:
        """번들을 파일 시스템에 내보냅니다.

        Args:
            bundle: 내보낼 DesignBundle.
            output_dir: 출력 디렉토리 (선택, 기본값: default_output_dir).
            export_id: 서브디렉토리 이름에 사용할 고유 ID (선택, 기본값: bundle.id).

        Returns:
            실제 저장된 서브디렉토리 경로.
        """
        import json

        output_dir = (output_dir or self.default_output_dir).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)

        # 서브디렉토리 생성
        if self.is_external_id:
            # 외부 ID: project_id만 사용 (재생성 시 덮어쓰기)
            export_dir = output_dir / self.project_id
            # 재생성 시 기존 산출물 제거 후 새로 생성
            if export_dir.exists():
                shutil.rmtree(export_dir)
        else:
            # 기존 동작: {project_id}_{uuid} 형식 (충돌 방지)
            dir_id = export_id or bundle.id
            export_dir = output_dir / f"{self.project_id}_{dir_id}"
        export_dir.mkdir(parents=True, exist_ok=True)

        images_dir = export_dir / "images"
        code_dir = export_dir / "lib" / "screens"
        metadata_dir = export_dir / "metadata"
        images_dir.mkdir(parents=True, exist_ok=True)
        code_dir.mkdir(parents=True, exist_ok=True)
        metadata_dir.mkdir(parents=True, exist_ok=True)

        for design in bundle.designs:
            if design.status != GenerationStatus.COMPLETED:
                continue

            # 이미지 저장
            if design.image_data:
                image_bytes = base64.b64decode(design.image_data.base64)
                image_path = images_dir / f"{design.screen_id}.png"
                self.save_image(image_bytes, image_path)

            # 코드 저장
            if design.code:
                code_path = code_dir / design.code.file_name
                self.save_code(design.code.source, code_path)

        # 번들 메타데이터 JSON 저장 (export_dir 루트 — API 서버 탐색용)
        root_metadata_path = export_dir / "bundle_metadata.json"
        metadata_json = bundle.metadata.model_dump_json(indent=2)
        root_metadata_path.write_text(metadata_json, encoding="utf-8")

        # 하위호환: metadata/ 디렉토리에도 복사
        metadata_path = metadata_dir / "bundle_metadata.json"
        metadata_path.write_text(metadata_json, encoding="utf-8")

        return export_dir

    def _generate_file_name(self, screen_name: str, ext: str = "dart") -> str:
        """화면 이름에서 파일 이름을 생성합니다.

        Args:
            screen_name: 화면 이름.
            ext: 파일 확장자 (기본: dart).

        Returns:
            생성된 파일 이름.
        """
        # snake_case로 변환
        name = re.sub(r"[^a-zA-Z0-9가-힣\s]", "", screen_name)
        name = re.sub(r"\s+", "_", name.strip())
        name = re.sub(r"([a-z])([A-Z])", r"\1_\2", name)
        name = name.lower()

        if not name:
            name = "screen"

        return f"{name}_screen.{ext}"

    def _extract_imports(self, code: str) -> list[str]:
        """코드에서 import 문을 추출합니다."""
        imports = []
        for line in code.split("\n"):
            line = line.strip()
            if line.startswith("import ") and line.endswith(";"):
                imports.append(line)
        return imports
