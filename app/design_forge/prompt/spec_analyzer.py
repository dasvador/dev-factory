"""Claude CLI 기반 기획서 분석 모듈.

기획서를 Claude CLI로 1회 호출하여 Stitch 프롬프트를 생성합니다.
Claude 출력을 가공 없이 그대로 Stitch에 전달합니다.
"""

import logging
import os
import shutil
from dataclasses import dataclass, field

from app.services.claude_pty_runtime import run_claude_print_phase_sync

logger = logging.getLogger(__name__)

_TIMEOUT = int(os.getenv("PROMPT_REFINEMENT_TIMEOUT", "120"))
_CLAUDE_CMD = os.getenv("CLAUDE_CLI_PATH", None) or shutil.which("claude") or "claude"

_PROMPT = """\
You are a UI/UX design prompt writer for Google Stitch \
(an AI tool that takes a natural language prompt and generates screen designs, \
up to 5 screens per prompt).

Read the product specification below and output:
- Line 1: Product title
- Line 2: One-sentence product description
- Line 3: Product type — output exactly one of: APP, PROGRAM. \
Determine from the spec context: if the spec describes a desktop application with \
native window chrome, menu bars, toolbars, file system access, or system-level features \
(IDE, editor, image processor, database client, etc.), or the spec explicitly mentions \
프로그램/program/desktop application/native application, output PROGRAM. Otherwise output APP.
- Line 4: Target device type — output exactly one of: MOBILE, DESKTOP, TABLET. \
If product type is PROGRAM, device type MUST be DESKTOP. \
Otherwise determine this from the spec and Design Prompt context: \
if the spec describes a web app, admin panel, dashboard, CMS, backoffice, \
or the Design Prompt mentions desktop/웹/데스크톱/PC/wide screen, output DESKTOP. \
If the spec describes a tablet app or the Design Prompt mentions tablet/태블릿/iPad, output TABLET. \
Otherwise (mobile app, 모바일 앱, or unspecified), output MOBILE. \
The Design Prompt's device instructions override the spec.
- Line 5 onwards: Stitch design prompt(s).

If the spec describes 5 or fewer screens, write ONE prompt covering all screens.
If the spec describes more than 5 screens, split them into multiple prompts \
(each covering at most 5 screens) separated by a line containing only ===PROMPT===.

Rules for each Stitch prompt:
- Match the design to the detected device type:
  * If MOBILE: use mobile patterns — bottom navigation, single-column layouts, \
floating action buttons, bottom sheets, swipe gestures. \
Use UI keywords: "card layout", "floating action button", "bottom sheet", etc. \
MOBILE UX QUALITY CONSTRAINTS (mandatory for every mobile screen): \
1) Touch targets: Every tappable element (buttons, links, tabs, filter chips, icons, etc.) \
MUST have min-h-[44px] min-w-[44px]. NEVER use h-9 (36px) or smaller for touch targets. \
2) Minimum font size: NEVER use text-[10px]. The minimum allowed is text-xs (12px). \
Bottom navigation labels MUST use text-xs, NOT text-[10px]. \
3) Viewport height: NEVER use h-screen overflow-hidden on the body or root container. \
Instead use min-h-[100dvh] overflow-y-auto to prevent content clipping on mobile browsers. \
4) Safe area padding: Fixed bottom-0 bottom navigation MUST include \
pb-[env(safe-area-inset-bottom)] (or Tailwind pb-safe) to avoid overlap with home indicator. \
5) FAB/banner positioning: NEVER hard-code a fixed bottom pixel value. \
Position FABs and banners relative to the bottom nav using \
bottom-[calc(nav-height+env(safe-area-inset-bottom))] pattern. \
6) Z-index standardization: header=z-30, sticky elements=z-20, bottom nav=z-40, \
FAB=z-30, overlay/modal=z-50. Apply these consistently across all mobile screens.
  * If DESKTOP: use desktop patterns — sidebar navigation, top nav bars, \
multi-column grids, data tables, breadcrumbs, wide content areas (1440px width). \
NEVER use mobile patterns like bottom navigation or single-column narrow layouts. \
Use UI keywords: "sidebar navigation", "data table", "dashboard grid", \
"top navigation bar", "breadcrumb", "multi-column layout", etc. \
When product_type is PROGRAM: use native desktop program patterns — \
window title bar with close/minimize/maximize buttons, menu bar (File/Edit/View/Help), \
toolbar with icon buttons, status bar at bottom, resizable panels, tree views, \
tab-based document interface, context menus, keyboard shortcut hints. \
NEVER use web-app patterns like sidebar navigation or breadcrumbs.
  * If TABLET: use tablet patterns — split views, master-detail, \
two-column layouts, wider cards (1024px width). \
Use UI keywords: "split view", "master-detail", "card grid", "tab bar", etc.
- Be specific: layout, components, colors, typography, spacing, visual style.
- Set the vibe with adjectives: "minimalist and focused", "warm and inviting", etc.
- NEVER include keyboard, system UI, or status bar.
- ONLY include elements explicitly described in the spec. Do NOT invent features.
- If the spec has hex colors, font names, or spacing values, use them verbatim.
- No markdown fencing, no preamble before line 1.
- If a "Design Prompt" section is provided below the specification, treat it as \
the user's modification and correction instructions for the design. \
The Design Prompt has HIGHEST PRIORITY and overrides ANYTHING in the spec, including: \
removing screens/features ("설정 화면 빼줘"), changing colors/styles ("색상 파란색으로"), \
altering layout ("카드 대신 리스트로"), removing elements ("채팅 기능 없애줘"), \
changing device type ("데스크톱으로 해줘", "모바일로 변경"), \
or any other modification. Apply every instruction from the Design Prompt faithfully, \
even if it contradicts the spec. If the Design Prompt says to remove a screen, \
do NOT include that screen. If it says to change a color, use the new color \
instead of the spec's color.
- When the Design Prompt contains visual/style requirements (colors, fonts, spacing, \
layout style, visual tone), apply them CONSISTENTLY to ALL screens, not just one. \
Only screen-specific removal instructions (e.g., "설정 화면 빼줘") are limited to that screen; \
all other style/color/layout instructions are GLOBAL and affect every screen.
- When splitting into multiple prompts with ===PROMPT===, REPEAT the Design Prompt's \
visual/style instructions (colors, layout style, typography, visual tone) in EVERY \
split prompt so that each prompt independently carries the full design intent.
- CRITICAL: Output ONLY the requested format. Do NOT output any thinking, \
reasoning, planning, or commentary. Line 1 must be the product title, nothing else.

{design_prompt_section}
Specification:

{spec_text}
{design_prompt_section}"""

_VALID_DEVICE_TYPES = {"MOBILE", "DESKTOP", "TABLET"}
_VALID_PRODUCT_TYPES = {"APP", "PROGRAM"}


class SpecAnalyzerError(Exception):
    """기획서 분석 관련 오류."""


@dataclass
class AnalyzedSpec:
    """분석된 기획서 결과."""

    title: str
    description: str
    prompts: list[str]
    device_type: str = field(default="MOBILE")
    product_type: str = field(default="app")  # app | program
    spec_text: str = field(default="")
    design_prompt: str | None = field(default=None)


def analyze_spec(
    spec_text: str,
    design_prompt: str | None = None,
) -> AnalyzedSpec:
    """기획서를 Claude CLI로 분석하여 Stitch 프롬프트를 생성합니다.

    Claude를 1회 호출하여 앱 제목, 설명, 디바이스 타입, Stitch 프롬프트를 생성합니다.
    디바이스 타입은 기획서와 디자인 프롬프트 내용에서 자동 감지됩니다.
    프롬프트는 가공 없이 그대로 Stitch에 전달됩니다.

    Args:
        spec_text: 기획서 원문 텍스트.
        design_prompt: 사용자가 원하는 추가 디자인 요구사항 (플레인 텍스트).
    """
    if design_prompt:
        design_prompt_section = (
            "\n\nDesign Prompt (HIGHEST PRIORITY — user's modification/correction "
            "instructions that override the spec above):\n\n" + design_prompt
        )
    else:
        design_prompt_section = ""

    raw = _call_claude(
        _PROMPT.format(
            spec_text=spec_text,
            design_prompt_section=design_prompt_section,
        )
    ).strip()
    lines = raw.splitlines()

    if len(lines) < 5:
        raise SpecAnalyzerError(
            f"응답이 너무 짧습니다. Claude 응답:\n{raw[:300]}"
        )

    title = lines[0].strip()[:80]
    description = lines[1].strip()

    # Line 3: 제품 타입 (APP / PROGRAM)
    product_type_raw = lines[2].strip().upper()
    if product_type_raw in _VALID_PRODUCT_TYPES:
        product_type = product_type_raw.lower()
    else:
        product_type = "app"
        logger.warning(
            "Claude 응답에서 유효하지 않은 product_type '%s' — app으로 폴백",
            lines[2].strip(),
        )

    # Line 4: 디바이스 타입 (MOBILE / DESKTOP / TABLET)
    device_type_raw = lines[3].strip().upper()
    if device_type_raw in _VALID_DEVICE_TYPES:
        device_type = device_type_raw
    else:
        device_type = "MOBILE"
        logger.warning(
            "Claude 응답에서 유효하지 않은 device_type '%s' — MOBILE로 폴백",
            lines[3].strip(),
        )

    # PROGRAM이면 device_type은 반드시 DESKTOP
    if product_type == "program" and device_type != "DESKTOP":
        logger.warning(
            "product_type이 PROGRAM이지만 device_type이 '%s' — DESKTOP으로 강제 변환",
            device_type,
        )
        device_type = "DESKTOP"

    body = "\n".join(lines[4:]).strip()

    # ===PROMPT=== 구분자로 분할 (5개 초과 화면 시 Claude가 자동 분할)
    prompts = [p.strip() for p in body.split("===PROMPT===") if p.strip()]

    if not prompts:
        raise SpecAnalyzerError(
            f"프롬프트가 비어 있습니다. Claude 응답:\n{raw[:300]}"
        )

    logger.info(
        "분석 완료: title=%s, product_type=%s, device_type=%s, prompts=%d개",
        title, product_type, device_type, len(prompts),
    )

    return AnalyzedSpec(
        title=title,
        description=description,
        prompts=prompts,
        device_type=device_type,
        product_type=product_type,
        spec_text=spec_text,
        design_prompt=design_prompt,
    )


def _call_claude(prompt: str) -> str:
    """Claude CLI를 print 모드(비-TUI)로 호출하여 원시 텍스트 응답을 반환합니다."""
    try:
        result = run_claude_print_phase_sync(
            phase_name="design_forge_spec_analyzer",
            prompt=prompt,
            # Legacy Stitch design engine (DESIGN_ENGINE=stitch, not the default) —
            # prompt-only, but left on the repo root deliberately: out of scope for the
            # cwd cleanup, and this path is kept only as a rollback.  _ALLOW_REPO_CWD
            cwd=os.getcwd(),
            timeout_seconds=_TIMEOUT,
            session_key=f"spec_analyzer:{hash(prompt)}",
            claude_cmd=_CLAUDE_CMD,
            metadata={"module": "design_forge.prompt.spec_analyzer"},
        )
        if result.status != "success":
            raise SpecAnalyzerError(
                f"Claude CLI 오류: "
                f"{result.failure_reason or result.output_text or result.raw_output_text}"
            )
        return result.output_text
    except FileNotFoundError:
        raise SpecAnalyzerError(
            f"Claude CLI를 찾을 수 없습니다: '{_CLAUDE_CMD}'. "
            "Claude CLI가 설치되어 있는지 확인하세요."
        )
    except TimeoutError:
        raise SpecAnalyzerError(f"Claude CLI 응답 시간 초과 ({_TIMEOUT}초).")
