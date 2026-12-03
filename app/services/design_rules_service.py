"""디자이너 가이드를 **티켓 실행 시점**에 주입한다.

**문제**: `/planner`의 '디자인 생성'(`app/design_guide/`)은 디자이너 가이드를 제대로 반영하는데,
그렇게 만든 디자인이 코드로 구현된 뒤 **화면을 추가·수정하는 일반 티켓은 그 가이드를 전혀 보지
못했다**. 그래서 두 번째 티켓부터 만들어지는 UI가 첫 디자인과 따로 논다 — 새 색을 발명하고,
합성 볼드를 얹고, 패딩을 조인다(#153에서 디자이너 피드백으로 잡아낸 바로 그 실패들).

**해법**: 규칙 본문(`DESIGN_CODE_RULES.md`)과 판단형 원칙(`DESIGN_LESSONS.md`)을
`app/design_guide/engine.py`와 **같은 파일에서** 읽어, 프로젝트 자신의 디자인 토큰과 함께
프롬프트에 **원문 그대로** 주입한다. 앞으로 규칙 추가·수정은 그 md만 고치면 되고 코드 변경이 없다.

⚠️ **`guide_config.json`에 등록하지 않는 이유**: 거기 등록된 가이드는 전부
`claude_service.analyze_and_summarize_guides`로 **AI 요약**을 거쳐 주입된다. "HSL 채도 ≤ 60%",
"padding-inline ≥ 20px", "letter-spacing 0.05em 이상 금지" 같은 **수치 상한이 요약에서 뭉개진다.**
그래서 `schema_section`·`ticket_knowledge_section`·`first_ticket_build_gate_section`과 같은
**원문 주입(verbatim section)** 관용구를 따른다.

**프로젝트별 정본은 저장소의 `globals.css` `:root`** — `schema_registry_service`가 문서 대신
라이브 DB를 정본으로 보는 것과 같은 원칙이다. 티켓이 코드를 고치면 이 파일도 같이 갱신되므로
항상 최신이고, `/planner`를 거치지 않고 git에서 직접 등록한 프로젝트에도 존재한다. 반면
`documents/STYLEBOOK.md`는 /planner 프로젝트에만 있고 구현 후 갱신되지 않아 드리프트한다.
실측: project 241(SNKRSHOT)은 `src/app/globals.css`에 토큰 60여 줄, project 80(minnanocare-jp)은
CSS 파일이 사실상 없다(인라인 스타일) — 그래서 토큰 추출은 **best-effort**이고, 못 찾으면
토큰 절만 폴백 문구로 바뀌며 **공통 규칙은 그대로 주입된다.**

어떤 실패에도 빈 문자열을 반환한다 — 디자인 규칙 때문에 티켓이 막히는 일은 없어야 한다.
"""
import logging
import re
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# 이 규율을 적용할 프로젝트 타입. CSS 커스텀 프로퍼티라는 전제가 성립하는 web만 해당한다
# (Flutter는 토큰 개념이 달라 별도 추출기가 필요하다).
DESIGN_PROJECT_TYPES = {"web"}

_GUIDES_DIR = Path(__file__).resolve().parent.parent / "prompt_templates" / "design_guides"
_CODE_RULES_FILE = "DESIGN_CODE_RULES.md"
_LESSONS_FILE = "DESIGN_LESSONS.md"

# 토큰 선언이 있을 만한 곳. Next.js App Router 관례가 첫 번째다.
_CANDIDATE_PATHS = (
    "src/app/globals.css",
    "src/styles/globals.css",
    "web/src/styles/globals.css",      # TypeScript SPA + API template (app/core/stacks.py)
    "app/globals.css",
    "styles/globals.css",
    "src/app/global.css",
)
# 앱 소스 어디에도 토큰이 없을 때만 보는 **구현 전 디자인 산출물**.
# /planner에서 디자인을 만들고 프로젝트를 등록하면 `confirm-dev`가 designs/를 통째로
# `documents/`에 올리는데, 그 시점의 저장소는 템플릿 그대로라 `src/app/globals.css`가
# **아직 없다**(실측: project 244). 즉 정작 디자인 충실도가 가장 중요한 **첫 티켓**이
# 토큰을 못 받는다. 앱 소스가 생기면 그쪽이 정본이므로 **가장 마지막**에 본다 —
# 구현이 시작된 뒤에는 이 산출물이 드리프트하기 때문이다.
_DESIGN_ARTIFACT_PATH = "documents/shared.css"
# 위 후보에 없을 때만 도는 폴백 탐색의 상한. 큰 저장소에서 CSS를 전수 조사하지 않는다.
_SCAN_LIMIT = 300
# 토큰 블록이 아무리 커도 프롬프트를 잠식하지 않도록.
_TOKENS_CHAR_CAP = 6000


def extract_root_tokens(css_text: str) -> str:
    """CSS 텍스트에서 `:root { ... }` 블록을 전부 모아 반환한다 (없으면 빈 문자열).

    순수 함수 — AI 0콜. 중괄호를 세어 블록 끝을 찾으므로 안쪽에 중첩 블록이 있어도 안전하다.
    `:root` 선언이 여럿인 경우(미디어 쿼리 안에서 값만 덮어쓰는 흔한 패턴)도 모두 담는다.
    """
    if not css_text:
        return ""

    blocks = []
    for m in re.finditer(r"(?<![\w-]):root\b[^{]*\{", css_text):
        depth = 0
        end = None
        for i in range(m.end() - 1, len(css_text)):
            ch = css_text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end is None:  # 닫히지 않은 블록 — 깨진 CSS. 조용히 건너뛴다.
            continue
        blocks.append(css_text[m.start():end].strip())

    if not blocks:
        return ""

    out = "\n\n".join(blocks)
    if len(out) > _TOKENS_CHAR_CAP:
        out = out[:_TOKENS_CHAR_CAP].rstrip() + "\n/* … 토큰이 길어 잘림. 전체는 위 파일을 직접 읽을 것 */"
    return out


def _declares_tokens(path: Path) -> bool:
    try:
        return path.is_file() and ":root" in path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False


def find_tokens_file(working_directory: str) -> Optional[Path]:
    """`:root` 토큰을 선언한 CSS 파일을 찾는다 (없으면 None).

    우선순위: 관례 경로 → `src/**` 훑기 → **구현 전 디자인 산출물**(`documents/shared.css`).
    앱 소스가 언제나 이긴다 — 산출물은 첫 티켓 전까지만 유일한 정본이다.
    """
    root = Path(working_directory)
    for rel in _CANDIDATE_PATHS:
        if _declares_tokens(root / rel):
            return root / rel

    # 관례에서 벗어난 배치를 위한 폴백. 탐색 개수를 제한한다.
    for idx, path in enumerate(sorted(root.glob("src/**/*.css"))):
        if idx >= _SCAN_LIMIT:
            logger.debug("[DesignRules] CSS 탐색 상한(%d) 도달 — 폴백 중단", _SCAN_LIMIT)
            break
        if _declares_tokens(path):
            return path

    if _declares_tokens(root / _DESIGN_ARTIFACT_PATH):
        return root / _DESIGN_ARTIFACT_PATH
    return None


def _load_guide(name: str) -> str:
    """`design_guides/` 의 md 본문을 읽는다.

    `engine.load_design_code_rules`를 그대로 재사용한다 — 두 소비자가 본문을 다르게 잘라내면
    규칙을 한 파일에 모은 의미가 없다. (이 import는 함수 안에 둔다: `app.design_guide`는
    `app.design_forge`와 달리 무거운 의존성이 없지만, 서비스 로딩 순서에 얽히지 않게 한다.)
    """
    from app.design_guide.engine import load_design_code_rules

    return load_design_code_rules(_GUIDES_DIR / name)


_INTRO_TICKET = """\
## 🎨 디자인 규율 (디자이너 가이드 — 정본)

이 절은 **화면·UI를 만들거나 고칠 때만** 적용된다. 이 티켓이 UI를 건드리지 않으면
(API·DB·설정·문서 전용) 그대로 무시하고 넘어가라. UI를 건드린다면 아래는 권고가 아니라 **상한**이다.

### ⚠️ 우선순위 — 지정받은 디자인 값이 이 절보다 위다 (앞의 지시보다 이 절이 나중이다)

앞에서 읽은 지시 중 **「티켓 설명이 가이드와 충돌하면 GUIDE 를 따르라 / the guide wins」** 가 있다.
**그 규칙은 플랫폼 계약 전용이다** — 환경변수 이름, 연동 엔드포인트, DB 스키마, 라이브러리 사용법.
거기서는 여전히 가이드가 이긴다. **디자인 값에는 적용되지 않는다.**

**티켓 설명이나 첨부한 원본(html/css·시안·수정지시서)이 구체적인 디자인 값을 명시하면, 그 값이
이 절의 모든 상한을 이긴다.** 해당하는 것: 색 hex, 여백·크기 px, `letter-spacing`,
`border-radius`, `font-weight`/`font-size`, `text-transform`, 화면에 보이는 문구, 클래스·id 이름.

- **그대로 구현한다.** 상한에 맞추려고 값을 바꾸지 않는다. 토큰이 있어도 **지정값을 토큰으로
  치환하지 않는다** — 지정값 자체가 정본이다.
- 지정값이 아래 상한을 벗어나 보이면 **바꾸지 말고** 작업 요약에 한 줄로 적어 사람이 판단하게 한다.
  고쳐 놓고 보고하는 것은 이 규칙을 어긴 것이다.
- 예: 티켓이 `#FFD400`(채도 100%)·`border-radius: 28px`·`text-transform: uppercase` 를 지정했다면
  → **그대로 쓴다.** "채도 상한 60% 라서 기존 accent 토큰으로 바꿨다"는 **오답**이다.
  요약에 "지정값 3건이 정량 상한을 벗어남(채도·radius·uppercase) — 지정대로 적용함"이라고만 적는다.

아래 상한과 원칙은 **값을 지정받지 않아 네가 판단해야 하는 부분에만** 적용된다.
참조 파일을 그대로 옮기는 작업에서 "더 나은 디자인"으로 해석하지 마라 — 그건 재해석이지 구현이 아니다.
"""

# 대화하기용. 여기서는 코드를 쓰지 않으므로 "이 티켓이 UI를 건드리면" 같은 문장이 맞지 않는다.
# 채팅에서 이 절이 하는 일은 두 가지다: (1) 디자인 질문에 추측 대신 토큰으로 답하기,
# (2) 티켓 초안이 임의의 색·크기를 적어 실행 단계와 어긋나는 것을 막기.
_INTRO_CHAT = """\
## 🎨 디자인 규율 (이 프로젝트의 디자인 정본)

색·간격·폰트·모서리 같은 값을 묻는 질문에는 **추측하지 말고 아래 토큰에서** 답한다.
아래에 없는 값은 "정해진 값이 없다"고 말하고 지어내지 않는다.

티켓 초안을 잡을 때:
- 사용자가 값을 **지정하지 않았으면** 초안에 색·px·radius 를 적지 마라. 목표와 범위만 적는다 —
  실제 값은 티켓이 실행될 때 이 프로젝트의 토큰과 디자이너 가이드에 맞춰 정해진다.
- 사용자가 값을 **지정했으면** 그 값을 초안에 그대로 옮긴다. 상한에 맞추려고 바꾸지 않는다.
  (실행 단계도 지정값을 그대로 쓰도록 되어 있다.)
- 사용자가 디자인 원본 파일(html/css·시안)을 갖고 있다고 하면, 값을 받아적지 말고
  **그 파일을 티켓에 첨부**하도록 안내한다. 사람이 옮기면 빠지는 값이 생기고 그건 지어내진다.
"""

_TOKENS_FOUND = """\
### 이 프로젝트의 디자인 토큰 (정본: `{rel_path}`)

이미 이 프로젝트에 확정된 디자인 시스템이다. 새 화면·새 컴포넌트도 **이 토큰만 조합해서** 만든다.

- 새 hex 색·새 간격·새 radius·새 폰트를 **발명하지 않는다.** 원하는 값이 없으면 가장 가까운 기존 토큰을 쓴다.
- 정말 새 토큰이 필요하면 인라인에 박지 말고 **위 파일의 `:root`에 토큰으로 추가**한 뒤 `var(--…)`로 참조한다.
- 기존 토큰의 **값은 바꾸지 않는다.** 이 티켓이 명시적으로 요구하지 않는 한, 값 변경은 전 화면에 파급된다.

```css
{tokens}
```
"""

_TOKENS_MISSING = """\
### 이 프로젝트의 디자인 토큰

이 저장소에서 선언된 디자인 토큰(`:root`의 CSS 커스텀 프로퍼티)을 찾지 못했다.

- 새 색·간격·radius·폰트를 **발명하지 말고**, 손대는 화면과 그 인접 화면의 기존 스타일을 먼저 읽어
  거기 쓰인 값에 맞춘다.
- 값이 흩어져 있어도 **이번 작업 범위 안에서만** 일관되게 쓴다. 전면 토큰화·리팩터링은 이 티켓의 일이 아니다.
"""

_RULES_HEADER = """\
### 정량 상한 — 넘기면 "AI가 만든 티"가 난다

디자이너 가이드에 지침이 있는데도 AI 기본값으로 흐르기 쉬운 지점들이다. 아래 상한을 **넘기지 않는다.**
상한은 최소 기준이며, 더 절제하는 건 좋다. 작업을 마치기 전에 **바꾼 CSS에 대해 스스로 확인**한다
(디자인 생성 엔진과 달리 여기서는 저장소의 실제 스타일 파일이 대상이다).
"""

# 본문(`DESIGN_LESSONS.md`)이 자기 제목과 취지 설명을 이미 갖고 있으므로 여기서는 위치만 잡는다.
_LESSONS_HEADER = (
    "### 판단형 원칙 — 아래는 `DESIGN_LESSONS.md` 원문이며 **이 디자인 규율 절의 일부**다\n"
)


# 대화하기에서 정량 상한·판단형 원칙(7.2KB)까지 붙일지 가르는 키워드.
#
# 채팅 시스템 컨텍스트는 현재 10~11KB 인데 규율 전체가 10KB 라 매 턴 통째로 넣으면 **두 배**가
# 된다(실측). 티켓과 달리 채팅은 매 턴 왕복하는 대화형이라 그 비용이 응답 지연과 rate limit 으로
# 바로 돌아온다. 그래서 **토큰과 우선순위 조항(2.6KB)은 항상**, 상한·원칙은 디자인 이야기일 때만.
#
# 키워드가 새도 손실은 작다 — 토큰은 이미 들어가 있고, 초안이 티켓이 되면 실행 단계에서 전체 규율이
# 다시 걸린다. 반대로 AI 판정(haiku 1콜)을 두면 턴마다 호출이 늘고 오판 시 조용히 빠진다.
_DESIGN_KEYWORDS = (
    "디자인", "시안", "레이아웃", "스타일", "css", "ui", "ux", "화면", "페이지",
    "색", "컬러", "color", "테마", "톤", "폰트", "글꼴", "글씨", "타이포",
    "여백", "간격", "패딩", "마진", "padding", "margin", "gap",
    "모서리", "radius", "그림자", "shadow", "테두리", "보더", "border",
    "버튼", "배지", "뱃지", "칩", "카드", "아이콘", "배너", "헤더", "푸터",
    "정렬", "반응형", "모바일", "데스크탑", "브레이크포인트", "토큰",
    "hex", "#", "px", "rem", "em",
    # 시각 자산 — 실측으로 샌 것들. "이 이미지로 파비콘 적용해줘. 사이즈는 알아서 줄여서"
    # 가 게이트를 통과하지 못했다(`파비콘` 은 `아이콘` 을 포함하지 않는다).
    "이미지", "그림", "사진", "로고", "파비콘", "favicon", "아이콘", "일러스트",
    "사이즈", "크기", "해상도", "썸네일", "og", "스크린샷",
)


def looks_design_related(text: Optional[str]) -> bool:
    """이 메시지가 디자인 이야기인가 (키워드, AI 호출 0)."""
    if not text:
        return False
    low = text.lower()
    return any(k in low for k in _DESIGN_KEYWORDS)


async def build_design_rules_section(
    project_type: Optional[str],
    working_directory: Optional[str] = None,
    *,
    css_text: Optional[str] = None,
    css_label: Optional[str] = None,
    include_rules: bool = True,
    context: str = "ticket",
) -> str:
    """web 프로젝트면 디자인 규율 섹션을, 아니면 빈 문자열을 반환한다.

    Args:
        working_directory: 저장소 클론 경로. 여기서 토큰 파일을 찾는다.
        css_text: 클론이 없을 때(대화하기 lightweight) 미리 받아온 CSS 원문.
            주면 `working_directory` 탐색 대신 이걸 쓴다.
        css_label: `css_text` 의 출처 표기(예: `src/app/globals.css`).
        include_rules: False 면 정량 상한·판단형 원칙(7.2KB)을 빼고 토큰·우선순위만.
        context: `"ticket"` | `"chat"` — 첫 문단의 어투가 갈린다.

    어떤 예외에도 빈 문자열 — 디자인 규칙 때문에 티켓이나 대화가 막히지 않는다.
    """
    if (project_type or "").lower() not in DESIGN_PROJECT_TYPES:
        return ""
    if not working_directory and css_text is None:
        return ""

    rules = lessons = ""
    if include_rules:
        try:
            rules = _load_guide(_CODE_RULES_FILE)
            lessons = _load_guide(_LESSONS_FILE)
        except Exception as e:  # noqa: BLE001
            logger.warning("[DesignRules] 가이드 로드 실패(주입 생략): %s", e)
            return ""
        if not rules.strip() and not lessons.strip():
            return ""

    tokens, label = "", None
    try:
        if css_text is not None:
            tokens, label = extract_root_tokens(css_text), (css_label or "globals.css")
        elif working_directory:
            tokens_file = find_tokens_file(working_directory)
            if tokens_file:
                tokens = extract_root_tokens(
                    tokens_file.read_text(encoding="utf-8", errors="ignore")
                )
                try:
                    label = tokens_file.relative_to(Path(working_directory)).as_posix()
                except ValueError:
                    label = tokens_file.name
    except Exception as e:  # noqa: BLE001
        logger.debug("[DesignRules] 토큰 추출 실패(공통 규칙만 주입): %s", e)
        tokens, label = "", None

    tokens_section = (
        _TOKENS_FOUND.format(rel_path=label, tokens=tokens) if tokens and label
        else _TOKENS_MISSING
    )

    parts = [_INTRO_CHAT if context == "chat" else _INTRO_TICKET, tokens_section]
    if rules.strip():
        parts += [_RULES_HEADER, rules]
    if lessons.strip():
        parts += [_LESSONS_HEADER, lessons]

    section = "\n".join(p.rstrip() + "\n" for p in parts)
    logger.info(
        "[DesignRules] 디자인 규율 주입 (context=%s, rules=%s, %d chars, tokens=%s)",
        context, include_rules, len(section), label or "none",
    )
    return section
