"""Stitch MCP 클라이언트."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
import tempfile
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, AsyncIterator

_NPX_CMD = shutil.which("npx") or "npx"
_MCP_INIT_TIMEOUT_SECONDS = int(os.environ.get("STITCH_MCP_INIT_TIMEOUT", "20"))
_MCP_CALL_TIMEOUT_SECONDS = int(os.environ.get("STITCH_MCP_CALL_TIMEOUT", "300"))
_MCP_ERRLOG_DIR = Path(__file__).resolve().parents[3] / "ai_outputs" / "stitch_mcp"
_MCP_ERRLOG_DIR.mkdir(parents=True, exist_ok=True)

logger = logging.getLogger(__name__)


def _build_mcp_env() -> dict:
    """Build environment for stitch-mcp subprocess.

    Inherits full parent env (needed for PATH on Windows)
    and ensures GOOGLE_CLOUD_PROJECT is set.
    """
    env = os.environ.copy()
    if not env.get("GOOGLE_CLOUD_PROJECT"):
        try:
            from app.design_forge.client.auth import get_project_id
            env["GOOGLE_CLOUD_PROJECT"] = get_project_id()
        except Exception:
            pass
    return env

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from app.design_forge.client.auth import AuthError, validate_credentials
from app.design_forge.models.stitch_models import (
    DesignContext,
    StitchProject,
    StitchScreen,
)

# 프로세스-wide 세마포어: npx stitch-mcp 동시 실행 수 제한
_MCP_MAX_SUBPROCESSES = int(os.environ.get("MCP_MAX_SUBPROCESSES", "2"))
_subprocess_semaphore: asyncio.Semaphore | None = None


def _get_semaphore() -> asyncio.Semaphore:
    """현재 이벤트 루프에 바인딩된 세마포어를 반환.

    asyncio.Semaphore는 생성 시점의 이벤트 루프에 바인딩되므로,
    lazy 초기화하여 실제 사용 시점의 루프에 바인딩합니다.
    """
    global _subprocess_semaphore
    if _subprocess_semaphore is None:
        _subprocess_semaphore = asyncio.Semaphore(_MCP_MAX_SUBPROCESSES)
    return _subprocess_semaphore


def _reset_semaphore() -> None:
    """세마포어 초기화 (테스트용)."""
    global _subprocess_semaphore
    _subprocess_semaphore = None


class StitchMCPError(Exception):
    """Stitch MCP 관련 오류."""


class StitchMCPClient:
    """Stitch MCP 클라이언트.

    npx stitch-mcp를 subprocess로 실행하여 MCP 프로토콜로 통신합니다.

    사용 예시:
        # 단일 호출 (하위 호환성)
        client = StitchMCPClient()
        projects = await client.list_projects()

        # 다중 호출 (권장)
        async with StitchMCPClient() as client:
            projects = await client.list_projects()
            screens = await client.generate_screens(project_id, prompt)
    """

    def __init__(self, auto_auth: bool = True) -> None:
        """클라이언트 초기화.

        Args:
            auto_auth: True면 초기화 시 Google Cloud 인증 확인.

        Raises:
            AuthError: auto_auth=True이고 인증 실패 시.
        """
        self._session: ClientSession | None = None
        self._credentials: dict[str, str] | None = None

        # 세션 상태 관리 필드
        self._stdio_cm: Any | None = None
        self._session_cm: Any | None = None
        self._semaphore_acquired: bool = False
        self._errlog_handle: Any | None = None
        self._errlog_path: Path | None = None

        if auto_auth:
            self._credentials = validate_credentials()

    def _open_errlog(self) -> Any:
        fd, path = tempfile.mkstemp(prefix="stitch_mcp_", suffix=".log", dir=_MCP_ERRLOG_DIR)
        os.close(fd)
        self._errlog_path = Path(path)
        self._errlog_handle = self._errlog_path.open("w+", encoding="utf-8")
        return self._errlog_handle

    def _read_errlog(self) -> str:
        if not self._errlog_path or not self._errlog_path.exists():
            return ""
        try:
            return self._errlog_path.read_text(encoding="utf-8", errors="replace").strip()
        except Exception:
            return ""

    def _close_errlog(self) -> None:
        if self._errlog_handle is not None:
            try:
                self._errlog_handle.close()
            except Exception:
                pass
            self._errlog_handle = None

    @property
    def is_authenticated(self) -> bool:
        """인증 상태 확인."""
        return self._credentials is not None

    @property
    def is_connected(self) -> bool:
        """세션 연결 상태 확인."""
        return self._session is not None

    async def connect(self) -> None:
        """MCP 세션에 연결.

        이미 연결되어 있으면 아무 것도 하지 않습니다.
        프로세스-wide 세마포어를 획득하여 동시 서브프로세스 수를 제한합니다.

        Raises:
            StitchMCPError: 연결 실패 시.
        """
        if self._session is not None:
            return

        semaphore = _get_semaphore()
        await semaphore.acquire()
        self._semaphore_acquired = True

        server_params = StdioServerParameters(
            command=_NPX_CMD,
            args=["--yes", "stitch-mcp"],
            env=_build_mcp_env(),
        )

        try:
            errlog = self._open_errlog()
            self._stdio_cm = stdio_client(server_params, errlog=errlog)
            read, write = await self._stdio_cm.__aenter__()
            self._session_cm = ClientSession(
                read,
                write,
                read_timeout_seconds=timedelta(seconds=_MCP_CALL_TIMEOUT_SECONDS),
            )
            self._session = await self._session_cm.__aenter__()
            await asyncio.wait_for(
                self._session.initialize(),
                timeout=_MCP_INIT_TIMEOUT_SECONDS,
            )
        except FileNotFoundError:
            await self.disconnect()
            raise StitchMCPError(
                "npx를 찾을 수 없습니다. Node.js가 설치되어 있는지 확인하세요."
            )
        except asyncio.TimeoutError:
            errlog_text = self._read_errlog()
            logger.error(
                "[StitchMCP] initialize timeout after %ss (errlog=%s): %s",
                _MCP_INIT_TIMEOUT_SECONDS,
                self._errlog_path,
                errlog_text[:2000],
            )
            await self.disconnect()
            raise StitchMCPError(
                f"MCP 세션 연결 시간 초과 ({_MCP_INIT_TIMEOUT_SECONDS}초). "
                f"errlog={self._errlog_path}"
            )
        except Exception as e:
            errlog_text = self._read_errlog()
            logger.error(
                "[StitchMCP] initialize failed (errlog=%s): %s",
                self._errlog_path,
                errlog_text[:2000],
            )
            await self.disconnect()
            raise StitchMCPError(
                "MCP 세션 연결 실패: "
                f"{e}. npx stitch-mcp 초기화 실패일 수 있습니다. "
                f"errlog={self._errlog_path}"
            )

    async def disconnect(self) -> None:
        """MCP 세션 연결 해제.

        이미 연결 해제되어 있으면 아무 것도 하지 않습니다.
        세마포어가 획득된 상태면 반드시 해제합니다.
        """
        try:
            if self._session_cm is not None:
                try:
                    await self._session_cm.__aexit__(None, None, None)
                except Exception:
                    pass
                self._session_cm = None

            if self._stdio_cm is not None:
                try:
                    await self._stdio_cm.__aexit__(None, None, None)
                except Exception:
                    pass
                self._stdio_cm = None

            self._session = None
        finally:
            self._close_errlog()
            if self._semaphore_acquired:
                _get_semaphore().release()
                self._semaphore_acquired = False

    async def __aenter__(self) -> "StitchMCPClient":
        """async context manager 진입."""
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        """async context manager 종료."""
        await self.disconnect()

    @asynccontextmanager
    async def _get_session(self) -> AsyncIterator[ClientSession]:
        """MCP 세션 컨텍스트 매니저.

        프로세스-wide 세마포어를 획득하여 동시 서브프로세스 수를 제한합니다.

        Yields:
            활성화된 ClientSession.

        Raises:
            StitchMCPError: 세션 생성 실패 시.
        """
        server_params = StdioServerParameters(
            command=_NPX_CMD,
            args=["--yes", "stitch-mcp"],
            env=_build_mcp_env(),
        )

        semaphore = _get_semaphore()
        await semaphore.acquire()
        try:
            errlog = self._open_errlog()
            async with stdio_client(server_params, errlog=errlog) as (read, write):
                async with ClientSession(
                    read,
                    write,
                    read_timeout_seconds=timedelta(seconds=_MCP_CALL_TIMEOUT_SECONDS),
                ) as session:
                    await asyncio.wait_for(
                        session.initialize(),
                        timeout=_MCP_INIT_TIMEOUT_SECONDS,
                    )
                    yield session
        except FileNotFoundError:
            raise StitchMCPError(
                "npx를 찾을 수 없습니다. Node.js가 설치되어 있는지 확인하세요."
            )
        except asyncio.TimeoutError:
            errlog_text = self._read_errlog()
            logger.error(
                "[StitchMCP] session init timeout after %ss (errlog=%s): %s",
                _MCP_INIT_TIMEOUT_SECONDS,
                self._errlog_path,
                errlog_text[:2000],
            )
            raise StitchMCPError(
                f"MCP 세션 생성 시간 초과 ({_MCP_INIT_TIMEOUT_SECONDS}초). "
                f"errlog={self._errlog_path}"
            )
        except Exception as e:
            errlog_text = self._read_errlog()
            logger.error(
                "[StitchMCP] session init failed (errlog=%s): %s",
                self._errlog_path,
                errlog_text[:2000],
            )
            raise StitchMCPError(
                "MCP 세션 생성 실패: "
                f"{e}. npx stitch-mcp 초기화 실패일 수 있습니다. "
                f"errlog={self._errlog_path}"
            )
        finally:
            self._close_errlog()
            semaphore.release()

    async def _call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        """MCP 도구 호출.

        기존 세션이 있으면 재사용하고, 없으면 단일 호출용 임시 세션을 사용합니다.

        Args:
            name: 도구 이름.
            arguments: 도구 인자.

        Returns:
            도구 실행 결과.

        Raises:
            StitchMCPError: 도구 호출 실패 시.
        """
        # 기존 세션이 있으면 재사용
        if self._session is not None:
            return await self._execute_tool(self._session, name, arguments)

        # 없으면 임시 세션 생성 (하위 호환성)
        async with self._get_session() as session:
            return await self._execute_tool(session, name, arguments)

    async def _execute_tool(
        self, session: ClientSession, name: str, arguments: dict[str, Any]
    ) -> Any:
        """세션에서 도구 실행.

        Args:
            session: 활성화된 ClientSession.
            name: 도구 이름.
            arguments: 도구 인자.

        Returns:
            도구 실행 결과.

        Raises:
            StitchMCPError: 도구 호출 실패 시.
        """
        result = await session.call_tool(name, arguments)

        if result.isError:
            error_content = result.content[0] if result.content else None
            error_msg = (
                error_content.text if hasattr(error_content, "text") else str(error_content)
            )
            raise StitchMCPError(f"도구 '{name}' 실행 실패: {error_msg}")

        # 결과 파싱
        if result.content:
            content = result.content[0]
            if hasattr(content, "text"):
                try:
                    return json.loads(content.text)
                except json.JSONDecodeError:
                    return content.text
            elif hasattr(content, "data"):
                return content.data
        return None

    async def create_project(self, name: str, description: str | None = None) -> StitchProject:
        """새 Stitch 프로젝트 생성.

        Args:
            name: 프로젝트 이름.
            description: 프로젝트 설명 (선택, 현재 Stitch MCP에서 미지원).

        Returns:
            생성된 StitchProject 객체.

        Raises:
            StitchMCPError: 프로젝트 생성 실패 시.
        """
        # 참고: Stitch MCP create_project는 'title' 파라미터만 지원
        # 'description'은 현재 API에서 지원하지 않음
        arguments = {"title": name}

        result = await self._call_tool("create_project", arguments)

        # API는 "name" 필드에 "projects/{id}" 형식으로 반환
        # 실제 프로젝트 ID만 추출
        name_field = result.get("name", "")
        project_id = name_field.split("/")[-1] if "/" in name_field else name_field

        return StitchProject(
            id=project_id,
            name=result.get("title", name),  # API는 title 필드 사용
            description=result.get("description", description),
            screens=[],
            created_at=result.get("createTime"),
            updated_at=result.get("updateTime"),
        )

    async def list_projects(self) -> list[StitchProject]:
        """프로젝트 목록 조회.

        Returns:
            StitchProject 객체 리스트.

        Raises:
            StitchMCPError: 조회 실패 시.
        """
        result = await self._call_tool("list_projects", {})

        projects = []
        for proj_data in result if isinstance(result, list) else []:
            projects.append(
                StitchProject(
                    id=proj_data.get("id", ""),
                    name=proj_data.get("name", ""),
                    description=proj_data.get("description"),
                    screens=[],
                    created_at=proj_data.get("created_at"),
                    updated_at=proj_data.get("updated_at"),
                )
            )
        return projects

    async def generate_screens(
        self,
        project_id: str,
        prompt: str,
        model_id: str = "GEMINI_3_PRO",
        device_type: str = "MOBILE",
    ) -> list[StitchScreen]:
        """텍스트 프롬프트로 화면 생성 (최대 5개).

        Args:
            project_id: 프로젝트 ID.
            prompt: 화면 생성 프롬프트.
            model_id: 사용할 모델 (GEMINI_3_PRO 또는 GEMINI_3_FLASH).
            device_type: 디바이스 타입 (MOBILE, DESKTOP, TABLET).

        Returns:
            생성된 StitchScreen 객체 리스트.

        Raises:
            StitchMCPError: 화면 생성 실패 시.
        """
        result = await self._call_tool(
            "generate_screen_from_text",
            {
                "projectId": project_id,
                "prompt": prompt,
                "modelId": model_id,
                "deviceType": device_type,
            },
        )

        # API 응답 구조: outputComponents[].design.screens[]
        output_components = result.get("outputComponents", [])
        if not output_components:
            raise StitchMCPError("API 응답에 outputComponents가 없습니다.")

        design_component = None
        for comp in output_components:
            if "design" in comp:
                design_component = comp["design"]
                break

        if not design_component:
            raise StitchMCPError("API 응답에 design 컴포넌트가 없습니다.")

        screens_data = design_component.get("screens", [])
        if not screens_data:
            raise StitchMCPError("API 응답에 생성된 화면이 없습니다.")

        stitch_screens: list[StitchScreen] = []
        for screen_data in screens_data:
            theme_data = screen_data.get("theme", {})
            design_context = DesignContext(
                platform=screen_data.get("deviceType", "MOBILE").lower(),
                theme=theme_data.get("colorMode", "LIGHT").lower(),
            )
            screenshot_url = screen_data.get("screenshot", {}).get("downloadUrl", "")
            code_url = screen_data.get("htmlCode", {}).get("downloadUrl", "")

            stitch_screens.append(
                StitchScreen(
                    id=screen_data.get("id", ""),
                    name=screen_data.get("title", "Generated Screen"),
                    description=screen_data.get("prompt", prompt),
                    design_context=design_context,
                    components=[],
                    navigation={},
                    image_url=screenshot_url,
                    code_url=code_url,
                )
            )

        return stitch_screens

    async def extract_design_context(self, screen_id: str) -> DesignContext:
        """화면에서 디자인 컨텍스트 추출.

        Args:
            screen_id: 화면 ID.

        Returns:
            추출된 DesignContext 객체.

        Raises:
            StitchMCPError: 추출 실패 시.
        """
        result = await self._call_tool(
            "extract_design_context",
            {"screen_id": screen_id},
        )

        return DesignContext(
            fonts=result.get("fonts", []),
            colors=result.get("colors", []),
            layouts=result.get("layouts", []),
            platform=result.get("platform", "mobile"),
            theme=result.get("theme", "light"),
        )

    async def fetch_screen_image(self, screen_id: str) -> bytes:
        """화면 이미지 가져오기.

        Args:
            screen_id: 화면 ID.

        Returns:
            이미지 바이너리 데이터 (PNG).

        Raises:
            StitchMCPError: 이미지 가져오기 실패 시.
        """
        result = await self._call_tool(
            "fetch_screen_image",
            {"screen_id": screen_id},
        )

        # Base64 인코딩된 이미지 디코딩
        if isinstance(result, str):
            return base64.b64decode(result)
        elif isinstance(result, dict) and "data" in result:
            return base64.b64decode(result["data"])
        elif isinstance(result, bytes):
            return result
        else:
            raise StitchMCPError("예상치 못한 이미지 데이터 형식입니다.")

    async def fetch_screen_code(self, screen_id: str) -> str:
        """화면 Flutter 코드 가져오기.

        Args:
            screen_id: 화면 ID.

        Returns:
            Flutter 코드 문자열.

        Raises:
            StitchMCPError: 코드 가져오기 실패 시.
        """
        result = await self._call_tool(
            "fetch_screen_code",
            {"screen_id": screen_id},
        )

        if isinstance(result, str):
            return result
        elif isinstance(result, dict) and "code" in result:
            return result["code"]
        else:
            raise StitchMCPError("예상치 못한 코드 데이터 형식입니다.")


# 동기 래퍼 함수들
def _run_async(coro: Any) -> Any:
    """코루틴을 동기적으로 실행.

    기존 이벤트 루프가 있으면 nest_asyncio를 사용하려 시도하고,
    없으면 새 루프를 생성합니다.
    """
    try:
        loop = asyncio.get_running_loop()
        # 이벤트 루프가 실행 중인 경우 - 직접 실행 불가
        raise RuntimeError(
            "동기 래퍼 함수는 실행 중인 이벤트 루프 내에서 호출할 수 없습니다. "
            "대신 await를 사용하세요."
        )
    except RuntimeError:
        # 이벤트 루프가 없음 - 새로 생성
        return asyncio.run(coro)


def create_project_sync(
    client: StitchMCPClient, name: str, description: str | None = None
) -> StitchProject:
    """create_project의 동기 버전."""
    return _run_async(client.create_project(name, description))


def list_projects_sync(client: StitchMCPClient) -> list[StitchProject]:
    """list_projects의 동기 버전."""
    return _run_async(client.list_projects())


def generate_screens_sync(
    client: StitchMCPClient, project_id: str, prompt: str
) -> list[StitchScreen]:
    """generate_screens의 동기 버전."""
    return _run_async(client.generate_screens(project_id, prompt))


def extract_design_context_sync(client: StitchMCPClient, screen_id: str) -> DesignContext:
    """extract_design_context의 동기 버전."""
    return _run_async(client.extract_design_context(screen_id))


def fetch_screen_image_sync(client: StitchMCPClient, screen_id: str) -> bytes:
    """fetch_screen_image의 동기 버전."""
    return _run_async(client.fetch_screen_image(screen_id))


def fetch_screen_code_sync(client: StitchMCPClient, screen_id: str) -> str:
    """fetch_screen_code의 동기 버전."""
    return _run_async(client.fetch_screen_code(screen_id))


def run_with_session(func: Any) -> Any:
    """세션 컨텍스트 내에서 여러 비동기 작업을 동기적으로 실행.

    사용 예시:
        def my_workflow(client):
            projects = await client.list_projects()
            screens = await client.generate_screens(projects[0].id, "login")
            return screen

        result = run_with_session(my_workflow)
    """
    async def wrapper() -> Any:
        async with StitchMCPClient() as client:
            return await func(client)

    return _run_async(wrapper())
