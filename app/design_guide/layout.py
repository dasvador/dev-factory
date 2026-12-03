"""생성된 디자인이 CSS에 선언한 레이아웃 폭을 읽어냅니다.

planner 미리보기가 iframe 폭을 정할 때 쓴다. 예전에는 HTML에 `<aside>`나
`sidebar` 문자열이 있는지 훑어 모바일/데스크탑을 **추측**했는데, 가이드 산출물은
사이드바 대신 상단 띠 + 전체폭 테이블 구조를 자주 골라서 데스크탑 디자인이
모바일로 오판되고 400px 창에 갇혔다. 추측 대신 **산출물이 스스로 선언한 값**을 읽는다.

AI를 호출하지 않는 순수 함수다 — 무엇을 만들지는 디자이너 가이드가 정하고,
여기서는 이미 만들어진 결과물의 폭을 계산만 한다.
"""

import re
from typing import Optional

# `:root { ... }` 블록 (중첩 없음 전제 — CSS 커스텀 프로퍼티 선언부)
_ROOT_BLOCK_RE = re.compile(r":root\s*\{([^}]*)\}", re.IGNORECASE)
_VAR_DECL_RE = re.compile(r"(--[\w-]+)\s*:\s*(\d+(?:\.\d+)?)px")

# `@media (max-width: 720px)` 같은 **조건**을 선언으로 오인하면 안 된다.
# 실측: 케어브릿지 산출물의 리터럴 max-width는 {560px, 720px}뿐이고 720은 미디어쿼리
# 조건이다. 안 걸러내면 실제 컨테이너 폭(1120px)이 아니라 720px가 나온다.
_AT_RULE_PRELUDE_RE = re.compile(r"@[\w-]+[^{;]*")

_MAX_WIDTH_LITERAL_RE = re.compile(r"max-width\s*:\s*(\d+(?:\.\d+)?)px")
_MAX_WIDTH_VAR_RE = re.compile(r"max-width\s*:\s*var\(\s*(--[\w-]+)\s*\)")


def intended_width_px(css_text: str) -> Optional[int]:
    """CSS가 선언한 레이아웃 최대 폭(px)을 반환합니다.

    최상위 컨테이너는 보통 `max-width: var(--container)` 또는 `max-width: 1120px`
    형태로 폭을 선언한다. 변수 이름은 실행마다 다르므로(`--container` / `--wrap`
    등 실측 확인) 이름을 찾지 않고 `:root` 변수를 해석한다.

    여러 후보 중 **최댓값**을 쓴다 — `.form-narrow { max-width: 560px }` 같은
    부분 요소보다 페이지 컨테이너가 넓기 때문.

    Args:
        css_text: `shared.css` 내용.

    Returns:
        폭(px). 판단 근거가 없으면 ``None`` (호출부가 폴백을 쓰도록).
    """
    if not css_text:
        return None

    try:
        # 1. :root 커스텀 프로퍼티 수집
        variables: dict[str, float] = {}
        for block in _ROOT_BLOCK_RE.findall(css_text):
            for name, value in _VAR_DECL_RE.findall(block):
                variables[name] = float(value)

        # 2. at-rule 프렐류드(@media 조건 등) 제거 — 블록 본문은 남긴다
        body = _AT_RULE_PRELUDE_RE.sub(" ", css_text)

        # 3. 선언부의 max-width 후보 수집 (px만; 62ch·100% 등은 폭 근거가 아니다)
        candidates = [float(v) for v in _MAX_WIDTH_LITERAL_RE.findall(body)]
        candidates.extend(
            variables[name]
            for name in _MAX_WIDTH_VAR_RE.findall(body)
            if name in variables
        )

        if not candidates:
            return None
        return int(max(candidates))
    except Exception:
        # 미리보기 편의 기능이다 — 어떤 이유로도 호출부를 깨뜨리지 않는다.
        return None


__all__ = ["intended_width_px"]
