"""Claude CLI 기반 프롬프트 정제(Refiner) 모듈.

템플릿 기반으로 생성된 raw prompt를 Claude CLI를 통해
UI/UX 디자인 언어로 정제합니다.
"""

import logging
import os
import shutil
from dataclasses import dataclass

from app.services.claude_pty_runtime import run_claude_print_phase_sync

logger = logging.getLogger(__name__)

META_PROMPT = """\
You are a UI/UX design prompt refinement specialist.

Your task is to refine the following raw prompt for a UI design generation tool (Google Stitch).

Rules:
1. Preserve EVERY element from the original prompt. Do not add new features or screens.
2. Improve clarity and specificity using professional UI/UX design language.
3. Preserve all style values, color codes, and layout constraints exactly.
4. Maintain the original structure and ordering of sections.
5. Output ONLY the refined prompt — no explanations, no preamble, no commentary.

Raw prompt to refine:

{raw_prompt}
"""


@dataclass
class RefinerConfig:
    """프롬프트 정제 설정."""

    enabled: bool = False
    timeout: int = 120
    claude_command: str = "claude"

    @classmethod
    def from_env(cls) -> "RefinerConfig":
        """환경변수에서 설정을 로드합니다.

        환경변수:
            ENABLE_PROMPT_REFINEMENT: 정제 활성화 여부 (true/false, 기본: false)
            PROMPT_REFINEMENT_TIMEOUT: CLI 타임아웃 초 (기본: 120)
            CLAUDE_CLI_PATH: Claude CLI 경로 (기본: "claude")
        """
        enabled = os.getenv("ENABLE_PROMPT_REFINEMENT", "false").lower() in (
            "true",
            "1",
            "yes",
        )
        timeout = int(os.getenv("PROMPT_REFINEMENT_TIMEOUT", "120"))
        claude_command = os.getenv("CLAUDE_CLI_PATH", None) or shutil.which("claude") or "claude"
        return cls(enabled=enabled, timeout=timeout, claude_command=claude_command)


class PromptRefinerError(Exception):
    """프롬프트 정제 관련 오류."""


class PromptRefiner:
    """Claude CLI를 사용한 프롬프트 정제기.

    비활성화 상태이거나 CLI 호출 실패 시 원본 프롬프트를
    그대로 반환합니다 (graceful fallback).
    """

    def __init__(self, config: RefinerConfig | None = None) -> None:
        """PromptRefiner 초기화.

        Args:
            config: 정제 설정. None이면 환경변수에서 로드.
        """
        self._config = config or RefinerConfig.from_env()

    @property
    def enabled(self) -> bool:
        """정제 활성화 여부."""
        return self._config.enabled

    def refine(self, raw_prompt: str) -> str:
        """프롬프트를 정제합니다.

        비활성화 상태이거나 CLI 호출 실패 시 raw_prompt를 그대로 반환합니다.

        Args:
            raw_prompt: 정제할 원시 프롬프트.

        Returns:
            정제된 프롬프트 또는 원시 프롬프트 (fallback).
        """
        if not self._config.enabled:
            logger.debug("프롬프트 정제가 비활성화 상태입니다.")
            return raw_prompt

        try:
            refined = self._call_claude_cli(raw_prompt)
            if not refined or not refined.strip():
                logger.warning("Claude CLI가 빈 응답을 반환했습니다. 원본 프롬프트를 사용합니다.")
                return raw_prompt
            logger.info("프롬프트 정제 완료.")
            return refined.strip()
        except PromptRefinerError as e:
            logger.warning("프롬프트 정제 실패, 원본 프롬프트를 사용합니다: %s", e)
            return raw_prompt

    def _call_claude_cli(self, raw_prompt: str) -> str:
        """Claude CLI를 호출하여 프롬프트를 정제합니다.

        Args:
            raw_prompt: 정제할 원시 프롬프트.

        Returns:
            Claude CLI의 응답 텍스트.

        Raises:
            PromptRefinerError: CLI 호출 실패 시.
        """
        user_message = META_PROMPT.format(raw_prompt=raw_prompt)

        try:
            result = run_claude_print_phase_sync(
                phase_name="design_forge_prompt_refiner",
                prompt=user_message,
                # Legacy Stitch design engine (DESIGN_ENGINE=stitch, not the default) —
                # prompt-only, but left on the repo root deliberately: out of scope for the
                # cwd cleanup, and this path is kept only as a rollback.  _ALLOW_REPO_CWD
                cwd=os.getcwd(),
                timeout_seconds=self._config.timeout,
                session_key=f"prompt_refiner:{hash(raw_prompt)}",
                claude_cmd=self._config.claude_command,
                metadata={"module": "design_forge.prompt.refiner"},
            )
            if result.status != "success":
                raise PromptRefinerError(
                    f"Claude CLI 오류: {result.failure_reason or result.output_text or result.raw_output_text}"
                )
            return result.output_text
        except FileNotFoundError:
            raise PromptRefinerError(
                f"Claude CLI를 찾을 수 없습니다: '{self._config.claude_command}'. "
                "Claude CLI가 설치되어 있는지 확인하세요."
            )
        except TimeoutError:
            raise PromptRefinerError(f"Claude CLI 응답 시간 초과 ({self._config.timeout}초).")
