"""Spawn Design Forge - 기획서 파서 및 Stitch MCP 클라이언트.

기획서(Markdown/JSON/YAML)를 파싱하고 Stitch MCP를 통해
디자인과 Flutter 코드를 자동 생성합니다.

Example:
    >>> from app.design_forge import DesignForge
    >>>
    >>> forge = DesignForge.from_spec(spec_markdown)
    >>> bundle = forge.generate_all()
    >>> bundle.export("./output")
"""

import asyncio
import inspect
import logging
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

logger = logging.getLogger(__name__)

from app.design_forge.client import StitchMCPClient, StitchMCPError
from app.design_forge.handler.result_handler import ResultHandler
from app.design_forge.models import (
    DesignBundle,
    GeneratedDesign,
    GenerationMetadata,
    GenerationStatus,
    StitchProject,
    StitchScreen,
)
from app.design_forge.prompt import analyze_spec
from app.design_forge.prompt.html_unifier import HtmlUnifierError, unify_html_screens
from app.design_forge.prompt.spec_analyzer import (
    AnalyzedSpec,
    SpecAnalyzerError,
)

__version__ = "0.1.0"

ProgressCallback = Callable[[str, GeneratedDesign, int, int], Any]
"""화면 생성 진행 콜백 타입.

Args:
    screen_name: 완료된 화면 이름.
    design: 생성된 GeneratedDesign 객체.
    completed: 완료된 화면 수.
    total: 전체 화면 수.

Returns:
    None 또는 Awaitable[None] (비동기 콜백 지원).
"""


class DesignForgeError(Exception):
    """DesignForge 관련 오류."""


class DesignForge:
    """디자인 생성 파사드 클래스.

    기획서를 파싱하고, Stitch MCP를 통해 디자인을 생성하며,
    결과를 파일로 내보내는 전체 워크플로우를 관리합니다.

    Example:
        >>> forge = DesignForge.from_spec(spec_markdown)
        >>> bundle = forge.generate_all()
        >>> forge.export(Path("./output"))
    """

    def __init__(
        self,
        analyzed_spec: AnalyzedSpec,
        client: Optional[StitchMCPClient] = None,
        auto_auth: bool = True,
        project_id: Optional[str] = None,
    ) -> None:
        """DesignForge 초기화.

        Args:
            analyzed_spec: Claude CLI로 분석된 기획서.
            client: Stitch MCP 클라이언트 (선택, 기본값: 새로 생성).
            auto_auth: 자동 인증 여부.
            project_id: 외부 프로젝트 ID (선택). 제공 시 해당 ID로 디렉토리 생성.
        """
        self._analyzed_spec = analyzed_spec
        self._client = client or StitchMCPClient(auto_auth=auto_auth)
        self._device_type = analyzed_spec.device_type
        self._product_type = analyzed_spec.product_type
        if project_id:
            self._handler = ResultHandler(
                project_id=project_id,
                project_name=analyzed_spec.title or "Unnamed Project",
                is_external_id=True,
            )
        else:
            self._handler = ResultHandler(
                project_id=analyzed_spec.title or str(uuid.uuid4()),
                project_name=analyzed_spec.title or "Unnamed Project",
            )
        self._project: Optional[StitchProject] = None
        self._generated_designs: dict[str, GeneratedDesign] = {}
        self._screens: dict[str, StitchScreen] = {}

    @classmethod
    def from_spec(
        cls,
        spec_content: str,
        auto_auth: bool = True,
        project_id: Optional[str] = None,
        design_prompt: Optional[str] = None,
    ) -> "DesignForge":
        """기획서 문자열로부터 DesignForge를 생성합니다.

        Claude CLI로 기획서를 분석하여 Stitch 프롬프트를 생성합니다.
        디바이스 타입은 기획서/디자인 프롬프트에서 자동 감지됩니다.

        Args:
            spec_content: 기획서 텍스트 (Markdown/JSON/YAML).
            auto_auth: 자동 인증 여부.
            project_id: 외부 프로젝트 ID (선택).
            design_prompt: 사용자가 원하는 추가 디자인 요구사항 (플레인 텍스트).

        Returns:
            초기화된 DesignForge 인스턴스.

        Raises:
            DesignForgeError: 기획서 분석 실패 시.
        """
        try:
            analyzed = analyze_spec(spec_content, design_prompt=design_prompt)
            return cls(
                analyzed_spec=analyzed,
                auto_auth=auto_auth,
                project_id=project_id,
            )
        except SpecAnalyzerError as e:
            raise DesignForgeError(f"기획서 분석 실패: {e}") from e
        except Exception as e:
            raise DesignForgeError(f"기획서 처리 실패: {e}") from e

    @classmethod
    def from_file(
        cls,
        file_path: Path,
        auto_auth: bool = True,
    ) -> "DesignForge":
        """기획서 파일로부터 DesignForge를 생성합니다.

        Args:
            file_path: 기획서 파일 경로.
            auto_auth: 자동 인증 여부.

        Returns:
            초기화된 DesignForge 인스턴스.

        Raises:
            DesignForgeError: 파일 읽기 또는 분석 실패 시.
        """
        try:
            content = Path(file_path).read_text(encoding="utf-8")
            return cls.from_spec(content, auto_auth=auto_auth)
        except FileNotFoundError:
            raise DesignForgeError(f"파일을 찾을 수 없습니다: {file_path}")
        except DesignForgeError:
            raise
        except Exception as e:
            raise DesignForgeError(f"파일 처리 실패: {e}") from e

    def generate_all(self) -> DesignBundle:
        """기획서의 모든 화면을 생성합니다.

        Returns:
            생성된 모든 디자인을 포함하는 DesignBundle.

        Raises:
            DesignForgeError: 생성 중 오류 발생 시.
        """
        return asyncio.run(self.generate_all_async())

    async def generate_all_async(
        self,
        progress_callback: Optional["ProgressCallback"] = None,
    ) -> DesignBundle:
        """Stitch에 프롬프트를 전송하여 모든 화면을 생성합니다.

        Claude가 생성한 단일 프롬프트를 Stitch에 전달하고,
        각 프롬프트당 최대 5개 화면을 생성하고, 에셋을 다운로드합니다.
        프롬프트가 여러 개이면 순차적으로 Stitch를 호출합니다.

        Args:
            progress_callback: 화면 처리 완료 시 호출되는 콜백.

        Returns:
            생성된 모든 디자인을 포함하는 DesignBundle.

        Raises:
            DesignForgeError: 프로젝트 생성 또는 화면 생성 실패 시.
        """
        logger.info("Connecting to Stitch MCP...")
        await self._client.connect()
        try:
            await self._ensure_project()
            logger.info("Project created: %s", self._project.id if self._project else "N/A")

            # 프롬프트별로 Stitch 호출 (각 프롬프트당 최대 5개 화면)
            all_screens: list[StitchScreen] = []
            for pi, prompt in enumerate(self._analyzed_spec.prompts):
                logger.info("Generating screens for prompt %d/%d...", pi + 1, len(self._analyzed_spec.prompts))
                start_time = time.time()
                try:
                    screens = await self._client.generate_screens(
                        project_id=self._project.id,
                        prompt=prompt,
                        device_type=self._device_type,
                    )
                except StitchMCPError as e:
                    raise DesignForgeError(f"화면 생성 실패: {e}") from e
                logger.info("Got %d screens from prompt %d", len(screens), pi + 1)
                all_screens.extend(screens)

            total = len(all_screens)
            logger.info("Total %d screens generated, downloading assets...", total)

            # 각 화면의 에셋 다운로드 및 결과 처리
            designs: list[GeneratedDesign] = []
            start_time = time.time()
            async with httpx.AsyncClient(timeout=30.0) as http_client:
                for i, screen in enumerate(all_screens):
                    try:
                        image_data, code = await self._download_assets(
                            screen, http_client
                        )
                        generation_time = int((time.time() - start_time) * 1000)

                        design = self._handler.process_generation_result(
                            screen=screen,
                            image_data=image_data,
                            code=code,
                            generation_time_ms=generation_time,
                        )
                    except Exception as e:
                        logger.warning("Failed to download assets for screen %s: %s", screen.name, e)
                        design = self._make_failed_design(screen.name, e)

                    designs.append(design)
                    self._generated_designs[screen.name] = design
                    self._screens[screen.name] = screen

                    if progress_callback:
                        result = progress_callback(
                            screen.name, design, i + 1, total
                        )
                        if inspect.isawaitable(result):
                            await result
        finally:
            await self._client.disconnect()
            logger.info("Stitch MCP disconnected")

        # HTML 후처리: 공유 컴포넌트 통일
        logger.info("Starting HTML post-processing (unification)...")
        designs = await asyncio.to_thread(self._postprocess_html, designs)
        logger.info("HTML post-processing done")

        navigation_map = self._build_navigation_map()
        return self._handler.bundle_results(designs, navigation_map)

    async def _download_assets(
        self,
        screen: StitchScreen,
        http_client: httpx.AsyncClient,
    ) -> tuple[Optional[bytes], Optional[str]]:
        """이미지와 코드를 병렬로 다운로드합니다."""

        async def _download_image() -> Optional[bytes]:
            if not screen.image_url:
                return None
            try:
                resp = await http_client.get(screen.image_url)
                if resp.status_code == 200:
                    return resp.content
            except Exception:
                pass
            return None

        async def _download_code() -> Optional[str]:
            if not screen.code_url:
                return None
            try:
                resp = await http_client.get(screen.code_url)
                if resp.status_code == 200:
                    return resp.text
            except Exception:
                pass
            return None

        image_data, code = await asyncio.gather(
            _download_image(), _download_code()
        )
        return image_data, code

    def _make_failed_design(
        self, screen_name: str, error: BaseException
    ) -> GeneratedDesign:
        """실패한 화면의 GeneratedDesign을 생성합니다."""
        return GeneratedDesign(
            screen_id=screen_name,
            screen_name=screen_name,
            status=GenerationStatus.FAILED,
            metadata=GenerationMetadata(
                model_version="stitch-mcp-1.0",
                generation_time_ms=0,
                created_at=datetime.now(timezone.utc).isoformat(),
            ),
            error_message=str(error),
        )

    async def _ensure_project(self) -> None:
        """Stitch 프로젝트가 있는지 확인하고 없으면 생성합니다."""
        if self._project:
            return

        try:
            self._project = await self._client.create_project(
                name=self._analyzed_spec.title or "Design Forge Project",
                description=self._analyzed_spec.description,
            )
        except StitchMCPError as e:
            raise DesignForgeError(f"프로젝트 생성 실패: {e}") from e

    def _postprocess_html(
        self, designs: list[GeneratedDesign]
    ) -> list[GeneratedDesign]:
        """HTML 후처리: 공유 컴포넌트 통일 및 스펙 외 기능 제거.

        HTML이 있는 COMPLETED 디자인이 2개 이상일 때만 실행합니다.
        실패 시 원본을 그대로 반환합니다 (graceful fallback).
        """
        screen_htmls: dict[str, str] = {}
        html_design_indices: dict[str, int] = {}

        for i, design in enumerate(designs):
            if (
                design.status == GenerationStatus.COMPLETED
                and design.code
                and design.code.source
            ):
                screen_htmls[design.screen_name] = design.code.source
                html_design_indices[design.screen_name] = i

        if len(screen_htmls) < 2:
            return designs

        try:
            unified = unify_html_screens(
                screen_htmls=screen_htmls,
                spec_text=self._analyzed_spec.spec_text,
                design_prompt=self._analyzed_spec.design_prompt,
            )
        except Exception:
            logger.warning(
                "HTML 통합 실패 — 원본 유지", exc_info=True
            )
            return designs

        for name, html in unified.screens.items():
            idx = html_design_indices.get(name)
            if idx is not None and designs[idx].code:
                designs[idx].code.source = html

        return designs

    def _build_navigation_map(self) -> dict[str, list[str]]:
        """화면 간 네비게이션 맵을 구성합니다."""
        nav_map: dict[str, list[str]] = {}
        for screen in self._screens.values():
            if screen.navigation:
                nav_map[screen.id] = list(screen.navigation.values())
        return nav_map

    def export(self, output_dir: Path) -> Path:
        """생성된 결과를 파일로 내보냅니다.

        Args:
            output_dir: 출력 디렉토리 경로.

        Returns:
            출력 디렉토리 절대 경로.

        Raises:
            DesignForgeError: 내보내기 실패 또는 생성된 디자인이 없을 때.
        """
        if not self._generated_designs:
            raise DesignForgeError(
                "내보낼 디자인이 없습니다. 먼저 generate_all()을 호출하세요."
            )

        designs = list(self._generated_designs.values())
        navigation_map = self._build_navigation_map()
        bundle = self._handler.bundle_results(designs, navigation_map)

        return self._handler.export_bundle(bundle, Path(output_dir))

    @property
    def screen_names(self) -> list[str]:
        """생성된 화면 이름 목록을 반환합니다."""
        return list(self._generated_designs.keys())

    @property
    def generated_screens(self) -> list[str]:
        """생성 완료된 화면 이름 목록을 반환합니다."""
        return [
            name
            for name, design in self._generated_designs.items()
            if design.status == GenerationStatus.COMPLETED
        ]

    def get_design(self, screen_name: str) -> Optional[GeneratedDesign]:
        """특정 화면의 생성된 디자인을 반환합니다."""
        return self._generated_designs.get(screen_name)

    @property
    def product_type(self) -> str:
        return self._product_type


async def generate_design(
    spec_content: str,
    project_id: str,
    output_dir: Path,
    design_prompt: Optional[str] = None,
    progress_callback: Optional[ProgressCallback] = None,
) -> dict[str, Any]:
    """직접 호출 가능한 디자인 생성 함수.

    기획서를 받아서 디자인을 생성하고 결과를 파일로 저장합니다.
    HTTP 서버를 거치지 않고 Python 패키지에서 직접 호출 가능합니다.

    Args:
        spec_content: 기획서 텍스트 (Markdown/JSON/YAML)
        project_id: 외부 프로젝트 ID (디렉토리 이름으로 사용)
        output_dir: 생성 결과를 저장할 디렉토리 경로
        design_prompt: 사용자가 원하는 추가 디자인 요구사항 (선택)
        progress_callback: 화면 생성 진행 상황 콜백 함수 (선택)

    Returns:
        생성 결과 정보를 담은 딕셔너리:
        {
            "status": "completed" | "failed",
            "project_id": str,
            "bundle_id": str,  # status=completed일 때만
            "output_path": str,  # status=completed일 때만
            "design_count": int,  # 생성된 디자인 수
            "error": str,  # status=failed일 때만
        }

    Raises:
        DesignForgeError: 기획서 분석 또는 생성 실패 시

    Example:
        >>> result = await generate_design(
        ...     spec_content=open("spec.md").read(),
        ...     project_id="my_project_123",
        ...     output_dir=Path("./output")
        ... )
        >>> print(result["status"])  # "completed"
        >>> print(result["output_path"])  # "./output/my_project_123"
    """
    try:
        # 1. DesignForge 초기화
        logger.info("Step 1: Analyzing spec with Claude CLI...")
        forge = DesignForge.from_spec(
            spec_content=spec_content,
            project_id=project_id,
            design_prompt=design_prompt,
        )
        logger.info("Step 1 done: spec analyzed, %d prompts", len(forge._analyzed_spec.prompts))

        # 2. 디자인 생성 (비동기)
        logger.info("Step 2: Generating designs via Stitch MCP...")
        bundle = await forge.generate_all_async(progress_callback=progress_callback)
        logger.info("Step 2 done: %d designs generated", len(bundle.designs))

        # 3. 결과 내보내기
        logger.info("Step 3: Exporting bundle to %s", output_dir)
        output_dir_path = Path(output_dir)
        output_dir_path.mkdir(parents=True, exist_ok=True)

        export_path = forge._handler.export_bundle(bundle, output_dir=output_dir_path)
        logger.info("Step 3 done: exported to %s", export_path)

        # 4. 성공 결과 반환
        return {
            "status": "completed",
            "project_id": project_id,
            "bundle_id": export_path.name,
            "output_path": str(export_path),
            "design_count": len(forge.generated_screens),
        }

    except DesignForgeError as e:
        logger.error(f"Design generation failed: {e}")
        return {
            "status": "failed",
            "project_id": project_id,
            "error": str(e),
        }
    except Exception as e:
        logger.exception(f"Unexpected error during design generation: {e}")
        return {
            "status": "failed",
            "project_id": project_id,
            "error": f"Unexpected error: {str(e)}",
        }


__all__ = [
    "DesignForge",
    "DesignForgeError",
    "ProgressCallback",
    "generate_design",
    "__version__",
]
