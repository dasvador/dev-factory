"""Claude CLI 기반 HTML 통합 모듈.

여러 화면의 HTML에서 공통 컴포넌트(바텀 네비, 헤더, 탭바 등)를 식별하고
가장 완성도 높은 버전으로 통일합니다. 스펙에 없는 기능도 제거합니다.
"""

import logging
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from app.services.claude_pty_runtime import run_claude_print_phase_sync

logger = logging.getLogger(__name__)

_TIMEOUT = int(os.getenv("HTML_UNIFIER_TIMEOUT", "900"))
_ENABLED = os.getenv("ENABLE_HTML_UNIFIER", "true").lower() in ("true", "1", "yes")
_CLAUDE_CMD = os.getenv("CLAUDE_CLI_PATH", None) or shutil.which("claude") or "claude"

_SCREEN_SEPARATOR = "===SCREEN:"

_PROMPT = """\
You are an HTML post-processor that unifies shared UI components across \
multiple screens of the same app.

Read all files in this directory:
- spec.txt: The original product specification.
- screens/*.html: Each file is one screen of the app (filename = screen name).

Your tasks:
1. **Identify shared components** across screens: bottom navigation bars, \
headers/app bars, tab bars, sidebars, footers, and any other repeated UI elements.
2. **Pick the best version** of each shared component — the one with the highest \
visual quality, most consistent styling, and best structure.
3. **Replace** the corresponding component in all other screens with the chosen \
best version. Preserve screen-specific state (e.g., active tab, selected nav item, \
page title in header) while making the component structure and styling identical.
4. **Remove elements not in the spec**: if a screen contains features, buttons, \
sections, or UI elements that are NOT described in the specification, remove them.
5. **Unify Tailwind config**: if screens use different color palettes, font settings, \
or spacing scales in their Tailwind/style configuration, pick the most complete and \
consistent version and apply it to all screens.
6. **Mobile UX quality enforcement** (MOBILE screens only):
   a. Touch targets: 모든 인터랙티브 요소(button, a, input, select 등)의 높이가 44px 미만이면 \
min-h-[44px]로 수정. 특히 h-9(36px), h-8(32px) 같은 클래스를 찾아서 min-h-[44px] 추가.
   b. Font sizes: text-[10px], text-[11px] 사용을 text-xs(12px)로 교체.
   c. Viewport: body 태그에 h-screen overflow-hidden이 있으면 \
min-h-[100dvh] overflow-y-auto로 교체.
   d. Safe area: fixed bottom-0인 네비게이션 바에 safe-area-inset-bottom 패딩이 없으면 \
추가 (pb-[env(safe-area-inset-bottom)] 또는 인라인 style).
   f. Z-index 표준화: 화면 내 z-index 값을 표준 스케일로 통일 \
(header: z-30, bottom-nav: z-40, FAB: z-30, overlay: z-50).
7. **Remove ad placeholders**: Remove ALL ad placeholder elements, ad banners, \
ad slots, and any ad-related HTML from all screens. The design should not contain any ads.

Rules:
- Output ALL screens, even if unchanged.
- Use the exact same ===SCREEN:screen_name=== separator format in output.
- Do NOT add any commentary, explanation, or markdown fencing.
- Do NOT change functionality or layout beyond unification and spec compliance.
- Each screen's HTML must be complete and self-contained (full <!DOCTYPE html> to </html>).
- CRITICAL: Output ONLY the unified HTML screens with separators. No other text."""


class HtmlUnifierError(Exception):
    """HTML 통합 관련 오류."""


@dataclass
class UnifiedScreens:
    """통합된 HTML 화면 결과."""

    screens: dict[str, str] = field(default_factory=dict)


def unify_html_screens(
    screen_htmls: dict[str, str],
    spec_text: str,
    design_prompt: str | None = None,
) -> UnifiedScreens:
    """여러 화면의 HTML을 통합합니다.

    HTML 파일들을 임시 디렉토리에 저장하고 Claude CLI에 디렉토리 경로를 전달합니다.

    Args:
        screen_htmls: 화면이름 -> HTML 매핑.
        spec_text: 원본 기획서 텍스트.
        design_prompt: 사용자 디자인 요구사항 (선택).

    Returns:
        통합된 HTML 화면들.

    Raises:
        HtmlUnifierError: 통합 실패 시.
    """
    if not _ENABLED:
        logger.info("HTML 통합이 비활성화됨 (ENABLE_HTML_UNIFIER=false)")
        return UnifiedScreens(screens=dict(screen_htmls))

    if len(screen_htmls) < 2:
        logger.info("화면이 %d개이므로 통합 스킵", len(screen_htmls))
        return UnifiedScreens(screens=dict(screen_htmls))

    tmpdir = tempfile.mkdtemp(prefix="html_unifier_")
    try:
        _write_work_dir(tmpdir, screen_htmls, spec_text, design_prompt)
        raw = _call_claude(_PROMPT, cwd=tmpdir).strip()
        return _parse_response(raw, set(screen_htmls.keys()))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _write_work_dir(
    tmpdir: str,
    screen_htmls: dict[str, str],
    spec_text: str,
    design_prompt: str | None,
) -> None:
    """임시 디렉토리에 스펙과 HTML 파일들을 저장합니다."""
    spec_content = spec_text
    if design_prompt:
        spec_content += (
            "\n\nDesign Prompt (user's modification instructions):\n"
            + design_prompt
        )
    Path(tmpdir, "spec.txt").write_text(spec_content, encoding="utf-8")

    screens_dir = Path(tmpdir, "screens")
    screens_dir.mkdir()
    for name, html in screen_htmls.items():
        safe_name = name.replace("/", "_")
        (screens_dir / f"{safe_name}.html").write_text(html, encoding="utf-8")


def _parse_response(
    raw: str, expected_screens: set[str]
) -> UnifiedScreens:
    """Claude 응답을 파싱하여 화면별 HTML로 분리합니다."""
    screens: dict[str, str] = {}

    parts = raw.split(_SCREEN_SEPARATOR)
    for part in parts:
        if not part.strip():
            continue
        # "화면이름===\nHTML내용..." 형태
        sep_idx = part.find("===")
        if sep_idx == -1:
            continue
        name = part[:sep_idx].strip()
        html = part[sep_idx + 3:].strip()
        if name and html:
            screens[name] = html

    missing = expected_screens - set(screens.keys())
    if missing:
        raise HtmlUnifierError(
            f"Claude 응답에서 누락된 화면: {', '.join(sorted(missing))}"
        )

    logger.info("HTML 통합 완료: %d개 화면", len(screens))
    return UnifiedScreens(screens=screens)


def _call_claude(prompt: str, *, cwd: str | None = None) -> str:
    """Claude CLI를 호출하여 원시 텍스트 응답을 반환합니다.

    Args:
        prompt: 프롬프트 텍스트 (stdin으로 전달).
        cwd: Claude CLI 작업 디렉토리. 설정 시 해당 디렉토리의
             파일들을 컨텍스트로 활용합니다.
    """
    try:
        result = run_claude_print_phase_sync(
            phase_name="design_forge_html_unifier",
            prompt=prompt,
            # Legacy Stitch design engine (DESIGN_ENGINE=stitch, not the default).
            # Callers pass an explicit cwd (this module documents it as the file
            # context); only the fallback lands on the repo root.  _ALLOW_REPO_CWD
            cwd=cwd or os.getcwd(),
            timeout_seconds=_TIMEOUT,
            session_key=f"html_unifier:{hash((cwd or '') + prompt[:200])}",
            claude_cmd=_CLAUDE_CMD,
            metadata={"module": "design_forge.prompt.html_unifier"},
        )
        if result.status != "success":
            raise HtmlUnifierError(
                f"Claude CLI 오류: "
                f"{result.failure_reason or result.output_text or result.raw_output_text}"
            )
        return result.output_text
    except FileNotFoundError:
        raise HtmlUnifierError(
            f"Claude CLI를 찾을 수 없습니다: '{_CLAUDE_CMD}'. "
            "Claude CLI가 설치되어 있는지 확인하세요."
        )
    except TimeoutError:
        raise HtmlUnifierError(f"Claude CLI 응답 시간 초과 ({_TIMEOUT}초).")
