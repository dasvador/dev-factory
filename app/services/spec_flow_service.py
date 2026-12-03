"""화면 흐름(Screen flow) 블록 생성 — 사양서 섹션에 mermaid 다이어그램 + 요약을 덧붙인다.

**왜 필요한가**: QA·기획자에게 기준 문서는 원래 Figma(화면 기획서)였다. AI 에이전트가 코드를
먼저 만들어 버리는 지금은 그 기준이 없고, 사양서가 그 자리를 대신해야 한다. 그런데 화면 흐름을
산문으로 풀어쓰면 길어지고 읽기 어렵다 — 그래서 흐름은 그림으로 넣는다:

    ### 화면 흐름
    ```mermaid
    flowchart TD ...
    ```
    - **진입** / **단계** / **저장 후** / **예외**

mermaid **소스**를 그대로 문서에 넣는다(이미지로 굽지 않는다). 사양서 화면이 렌더링하고,
GitHub/Notion으로 내보내도 그려지며, 무엇보다 **텍스트라서 검증할 수 있다**.

**신뢰**: 검증기(spec_code_verifier)와 같은 원칙 — 모델은 제안하고, 코드가 판정한다. 블록 안에
`「…」` 로 인용된 화면 문구가 **전부** 운영 소스에 문자열로 존재해야 채택한다. 하나라도 없으면
블록을 통째로 버린다(지어낸 흐름이 들어갈 여지를 없앤다).
"""

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

from app.models import Project
from app.services.claude_service import claude_service
from app.services.spec_code_verifier import ensure_spec_clone

logger = logging.getLogger(__name__)

FLOW_MODEL = "opus"                 # 코드를 읽고 흐름을 재구성하는 일 — 티어 값어치를 한다
FLOW_HEADING = "### 화면 흐름"
MIN_SECTION_CHARS = 900             # 이보다 짧은 섹션은 '복잡한 기능'이 아니다 → 흐름 불필요
MAX_SECTIONS_PER_RUN = 8            # 한 번에 보강할 섹션 수 상한
MAX_QUOTED_LABELS = 40

_QUOTED_RE = re.compile(r"「([^」]+)」")
_FLOW_RE = re.compile(r"\n###\s*화면 흐름\b.*?(?=\n##\s|\Z)", re.S)

_PROMPT = """"{project}" 기능 사양서의 한 섹션이다. 이 기능의 **화면 사용 흐름**을 작성하라.

독자는 **QA 담당자와 기획자**다. 예전에는 Figma 화면 기획서가 그 역할을 했다 — 지금은 이 문서가 그 기준이다. 그들은 이 문서를 들고 화면을 열어 그대로 따라간다.

## 절차
현재 작업 디렉토리의 **실제 코드**를 Grep/Read로 확인하라. 추측 금지 — 코드에서 확인한 것만 쓴다.

## 출력 (마커 사이 JSON만)
<<<FLOW_JSON>>>
{{"mermaid":"<`flowchart TD` 로 시작하는 mermaid 소스>",
  "entry":"<어느 화면의 어느 버튼으로 진입하는가 — 한 줄>",
  "steps":"<주요 단계를 화살표로 이은 한 줄 요약 — 예: 등록 종류 선택 → 입력 방식 선택 → 기본정보 입력(성·명 필수) → 「登録する」>",
  "after_save":"<저장/완료 후 무슨 일이 일어나는가 — 한 줄>",
  "exceptions":["<이 기능에서 가장 대표적인 실패 상황과 그때의 동작 — 한 줄>", "…"]}}
<<<END_FLOW_JSON>>>

## 규칙
- **모든 설명은 한국어로 쓴다.** 노드 라벨·진입·저장 후·예외 전부. 문서 본문이 한국어인데 다이어그램만 외국어면 읽히지 않는다.
- 단, **화면에 실제로 보이는 문구·버튼·오류 메시지는 「」로 감싸 코드에 있는 그대로**(원문 언어 그대로) 인용하라 — QA가 그 값으로 화면과 대조한다. 예: `이용자 목록에서 「+ 新規登録」 클릭`.
- 코드에 없는 문구를 「」로 인용하면 **블록 전체가 버려진다**.
- mermaid: 노드 8~14개. 분기는 `{{"질문"}}`, 시작/끝은 `(["…"])`, 라벨은 큰따옴표로 감싼다. 라벨 안에 괄호·따옴표를 쓰지 마라(파싱이 깨진다).
- 다이어그램은 **정상 경로 중심**으로. 오류 분기는 넣지 말고, 화면을 가르는 분기(예: 등록 종류에 따라 단계가 달라짐)만 담아라.
- `exceptions` 는 **최대 2개, 각 한 줄**. 그 기능에서 QA가 가장 먼저 확인할 대표적인 실패만 적는다. 오류 문구를 나열하지 마라(섹션 본문이 이미 다룬다).
  좋은 예: `이미지 분석에 실패하면 입력값을 유지한 채 「画像の解析に失敗しました」 안내가 표시된다.`
- 구현 용어(API 경로·테이블·컴포넌트명) 금지 — 사용자에게 보이는 것만.

## 섹션
{section}
"""


def split_flow(section_text: str) -> Tuple[str, str]:
    """섹션을 (본문, 화면 흐름 블록)으로 나눈다. 흐름이 없으면 ('본문', '').

    증분 패치가 섹션을 다시 쓸 때 흐름 블록을 모델에게 넘기면 다이어그램을 뭉갠다.
    그래서 패치 전에 떼어내고, 패치 후에 다시 붙인다.
    """
    m = _FLOW_RE.search(section_text or "")
    if not m:
        return (section_text or ""), ""
    return (section_text[:m.start()].rstrip() + "\n"), section_text[m.start():].strip()


def has_flow(section_text: str) -> bool:
    return bool(_FLOW_RE.search(section_text or ""))


def _production_sources(clone_root: Path) -> str:
    """운영 소스 전체를 한 덩어리 문자열로 (테스트·문서는 근거로 쓰지 않는다)."""
    listed = subprocess.run(["git", "ls-files", "src"], cwd=clone_root,
                            capture_output=True, text=True, timeout=60).stdout.split()
    chunks = []
    for rel in listed:
        if not rel.endswith((".ts", ".tsx", ".js", ".jsx")):
            continue
        if "/test/" in rel or "/tests/" in rel or ".test." in rel or ".spec." in rel:
            continue
        try:
            chunks.append((clone_root / rel).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    return "\n".join(chunks)


def render_block(flow: dict) -> str:
    mermaid = (flow.get("mermaid") or "").strip()
    lines = [FLOW_HEADING, "", "```mermaid", mermaid, "```", ""]
    if flow.get("entry"):
        lines.append(f"- **진입**: {flow['entry']}")
    if flow.get("steps"):
        lines.append(f"- **단계**: {flow['steps']}")
    if flow.get("after_save"):
        lines.append(f"- **저장 후**: {flow['after_save']}")
    exceptions = [e for e in (flow.get("exceptions") or []) if e][:2]   # QA 요청 수준: 대표 실패만
    for e in exceptions:
        lines.append(f"- **예외**: {e}")
    return "\n".join(lines)


def gate_flow(block: str, code: str) -> Tuple[bool, List[str]]:
    """블록을 채택할지 코드가 판정한다. (통과여부, 코드에 없는 인용문구들)"""
    mermaid = block.split("```mermaid", 1)[-1].split("```", 1)[0] if "```mermaid" in block else ""
    if not mermaid.strip().startswith("flowchart"):
        return False, ["(mermaid 다이어그램이 flowchart 로 시작하지 않음)"]
    quoted = list(dict.fromkeys(_QUOTED_RE.findall(block)))[:MAX_QUOTED_LABELS]
    if not quoted:
        return False, ["(코드에서 확인 가능한 화면 문구 인용이 하나도 없음)"]
    missing = [q for q in quoted if q not in code]
    return (not missing), missing


async def build_flow_block(project_name: str, section_text: str, clone: str) -> Optional[str]:
    """한 섹션의 화면 흐름 블록을 만든다. 게이트를 통과하지 못하면 None."""
    try:
        text = await claude_service._run_claude(
            _PROMPT.format(project=project_name, section=section_text), model=FLOW_MODEL, cwd=clone)
        m = re.search(r"<<<FLOW_JSON>>>(.*?)<<<END_FLOW_JSON>>>", text or "", re.S)
        if not m:
            logger.warning("[SpecFlow] 응답을 해석할 수 없음 (head=%r)", (text or "")[:80])
            return None
        block = render_block(json.loads(m.group(1).strip()))
        ok, missing = gate_flow(block, _production_sources(Path(clone)))
        if not ok:
            logger.warning("[SpecFlow] 블록 폐기 — 코드에 없는 인용/형식 오류: %s", missing[:5])
            return None
        return block
    except Exception as e:  # noqa: BLE001 — 흐름 보강 실패가 사양서를 망가뜨리지 않는다
        logger.warning("[SpecFlow] 블록 생성 실패: %s", e)
        return None


def target_sections(sections: List[dict], only_titles: Optional[List[str]] = None) -> List[dict]:
    """흐름을 넣을 섹션 고르기 — 복잡한 기능에만(짧은 섹션엔 흐름이 필요 없다)."""
    picked = []
    for s in sections:
        title, text = s["title"], s["text"]
        if "목차" in title or has_flow(text):
            continue
        if only_titles is not None:
            if title in only_titles:
                picked.append(s)
            continue
        if len(text) >= MIN_SECTION_CHARS:
            picked.append(s)
    picked.sort(key=lambda s: len(s["text"]), reverse=True)
    return picked[:MAX_SECTIONS_PER_RUN]


async def enrich_spec_markdown(project: Project, spec_md: str,
                               only_titles: Optional[List[str]] = None) -> Tuple[str, int]:
    """사양서에 화면 흐름 블록을 채워 넣는다. (갱신된 마크다운, 추가된 블록 수)."""
    from app.services import project_spec_service as svc  # 순환 import 회피

    try:
        clone = await ensure_spec_clone(project)
        if not clone:
            logger.info("[SpecFlow] project %s: 클론 없음 — skip", project.id)
            return spec_md, 0

        _, sections = svc._split_spec_sections(spec_md)
        targets = target_sections(sections, only_titles)
        if not targets:
            return spec_md, 0

        out, added = spec_md, 0
        for sec in targets:
            block = await build_flow_block(project.name, sec["text"], clone)
            if not block:
                continue
            new_text = sec["text"].rstrip() + "\n\n" + block + "\n"
            out = out.replace(sec["text"].rstrip(), new_text.rstrip(), 1)
            added += 1
            logger.info("[SpecFlow] project %s: '%s' 화면 흐름 추가", project.id, sec["title"])
        return out, added
    except Exception as e:  # noqa: BLE001
        logger.warning("[SpecFlow] project %s 실패: %s", getattr(project, "id", "?"), e)
        return spec_md, 0
