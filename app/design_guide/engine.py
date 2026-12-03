"""디자이너 가이드(md) 기반 디자인 생성 엔진.

기존 Stitch MCP 경로(``app.design_forge.generate_design``)의 대안으로,
디자이너가 작성한 가이드 문서 3종을 Claude CLI에게 읽혀 화면 HTML을 생성한다.

⚠️ 이 모듈은 ``app.design_forge`` **밖에** 있어야 한다. 그 패키지의
``__init__``이 ``mcp`` 패키지(Python 3.10+)를 모듈 레벨에서 끌어오므로,
안에 두면 제거하려던 의존성이 그대로 따라붙는다.

가이드의 파이프라인 구조를 그대로 따른다:

    1-CONCEPT.md  → Phase 1: 컨셉 확정 → STYLEBOOK.md + plan.json
    2-DETAIL.md   → Phase 2: STYLEBOOK을 HTML/CSS로 구현
    3-PRINCIPLES.md → 두 단계 모두에 상시 적용되는 가드레일

산출물은 가이드가 전제하는 형태 — 바닐라 HTML + 공유 ``shared.css`` (CSS 커스텀
프로퍼티 토큰) — 로 ``{output_dir}/{project_id}/`` 아래에 **평면** 배치된다.
Stitch 경로처럼 ``lib/screens/``로 중첩하지 않는 이유는, 중첩 시
``spec_gen._run_design_forge``의 평탄화 복사가 HTML만 루트로 올려
``shared.css``의 상대 경로가 깨지기 때문이다.

Example:
    >>> result = await generate_design_from_guide(
    ...     spec_content=open("spec_summary.md").read(),
    ...     project_id="designs",
    ...     output_dir=Path("./spec_outputs/foo"),
    ... )
    >>> result["status"]  # "completed"
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from app.services.claude_pty_runtime import run_claude_print_phase_sync

logger = logging.getLogger(__name__)

_GUIDES_DIR = Path(__file__).resolve().parent.parent / "prompt_templates" / "design_guides"
_GUIDE_FILES = ("1-CONCEPT.md", "2-DETAIL.md", "3-PRINCIPLES.md", "DESIGN_LESSONS.md")

# 정량 상한("AI 티 제거")의 **단일 소스**. 예전엔 이 파일 안 `_PHASE2_PROMPT` 문자열에
# 박혀 있었는데, 같은 규칙을 티켓 실행 경로도 써야 해서 md로 옮겼다
# (`app/services/design_rules_service.py`가 같은 파일을 읽는다). 규칙 추가·수정은 그 md
# 하나만 고치면 양쪽에 반영된다 — 여기 다시 복사해 두지 말 것.
# `_GUIDE_FILES`에는 넣지 않는다: 작업 디렉토리로 복사해 Claude가 Read 하게 두는 게 아니라
# 아래에서 프롬프트 본문에 **직접 끼워 넣기** 때문이다(예전과 동일하게 항상 읽히도록).
_CODE_RULES_FILE = "DESIGN_CODE_RULES.md"
_CODE_RULES_PLACEHOLDER = "<<DESIGN_CODE_RULES>>"

_CONCEPT_TIMEOUT = int(os.getenv("DESIGN_GUIDE_CONCEPT_TIMEOUT", "900"))
_DETAIL_TIMEOUT = int(os.getenv("DESIGN_GUIDE_DETAIL_TIMEOUT", "2700"))
_MODEL = os.getenv("DESIGN_GUIDE_MODEL", "opus")
_CLAUDE_CMD = os.getenv("CLAUDE_CLI_PATH", None) or shutil.which("claude") or "claude"

ProgressCallback = Callable[[str, Any, int, int], Any]

_TOTAL_PHASES = 2

# 작업 디렉토리를 들여다보는 주기. Claude CLI는 --print 모드라 끝나기 전엔 아무것도
# 뱉지 않으므로(runtime이 process.communicate()로 통째로 받는다), 진행 상황을 알 수
# 있는 유일한 실시간 신호는 Claude가 실제로 써 놓은 파일이다.
_PROGRESS_POLL_SECONDS = float(os.getenv("DESIGN_GUIDE_PROGRESS_POLL", "3"))

_PHASE_LABELS = {
    "concept": "1/2 · 컨셉과 스타일북 잡는 중",
    "detail": "2/2 · 화면 만드는 중",
}


class GuideDesignError(Exception):
    """가이드 기반 디자인 생성 오류."""


# --------------------------------------------------------------------------
# 자동화 오버라이드 — 가이드 원문과 무인 실행 사이의 간극을 메우는 유일한 지점
# --------------------------------------------------------------------------

_AUTOMATION_NOTES = """\
# 자동 실행 오버라이드 (가이드보다 우선)

이 작업은 **사람이 개입하지 않는 자동 실행**이다. `guides/` 안의 디자이너 가이드를
따르되, 아래 항목은 가이드 본문의 지시를 **덮어쓴다**.

## 1. 승인 게이트 자동 통과

가이드 1-CONCEPT.md는 "STYLEBOOK 사용자 승인 없이 2단계 진입 금지",
"승인 전까지 HTML/CSS 한 줄도 작성하지 않는다"고 규정한다.
**이 실행에서는 승인을 기다리지 않는다.** STYLEBOOK.md를 작성한 직후 곧바로 다음
단계로 진행한다. 사람에게 질문하거나 확인을 요청하지 말 것 — 대답할 사람이 없다.

판단이 갈리는 지점에서는 가이드 3-PRINCIPLES.md의 "AI는 주관적 판단에서 보수적
선택"을 따라 스스로 결정하고, 그 근거를 STYLEBOOK.md에 적어 사람이 사후에 검토할
수 있게 한다.

## 2. 산출물 저장 위치

가이드는 STYLEBOOK을 `new/[프로젝트]/v1/STYLEBOOK.md`에 저장하라고 하지만,
**이 작업에서는 작업 디렉토리 루트(`./STYLEBOOK.md`)에 저장한다.** v1/v2 폴더를
만들지 않는다.

## 3. 없는 참조 파일

가이드는 `research/01`~`research/11`과 `CLAUDE.md`를 참조하지만,
**이 환경에는 그 파일들이 존재하지 않는다.** 찾지 말 것.
가이드 본문에 인라인으로 요약된 내용만으로 판단한다.

특히 2-DETAIL.md의 "`research/11-graphic-trends-2026.md`를 의무적으로 읽고
카테고리별 후보 좁히기"는, 같은 문단에 나열된 **7개 카테고리 인라인 요약**
(①텍스처/패턴 ②사진 ③아이콘 ④2D 손그림 ⑤2D 그래픽 ⑥3D ⑦타이포)으로 대체한다.

## 4. 이미지 자산 — 기술 워크플로우

가이드 2-DETAIL.md는 이미지의 **판단 기준과 프롬프트 내용**만 다루고, 호출·저장
방법은 `CLAUDE.md`의 "이미지 자산" 섹션으로 넘긴다. 그 문서가 이 환경에 없으므로
(§3 참조) **여기서 그 부분만 보충한다. 무엇을 만들지는 가이드가 정한다.**

무엇을 어떤 수단으로 만들지는 **가이드 2-DETAIL.md의 4문 분기를 그대로 따른다** —
아이콘·패턴·추상 그래픽·차트·기하 일러스트는 CSS·SVG 또는 아이콘 라이브러리
(Material Symbols·Lucide·Tabler)로, gpt-image는 **사진풍·인물/장면·복잡 일러스트**
(수채·페인팅·동화)에만 쓴다.

### 이것은 실제 서비스가 아니라 **디자인 시안(목업)** 이다 — gpt-image는 최대 3~4장

이 산출물의 목적은 **디자인(레이아웃·타이포·컬러·컴포넌트 트리트먼트)을 보여주는
것**이지, 실제 콘텐츠를 채우는 게 아니다. 따라서 gpt-image 생성은 **디자인 전체에서
최대 3~4장**으로 제한한다 — 리스트·그리드·갤러리·컬렉션처럼 **같은 성격의 이미지가
여러 개 반복되는 자리는, 항목마다 새로 굽지 말고 그 3~4장을 돌려쓴다**(같은 파일명을
여러 항목에서 참조). 항목 12개짜리 컬렉션이라고 사진 12장을 만들지 않는다.

- 히어로·대표 비주얼 등 **서로 다른 장면이 꼭 필요한 소수**에만 개별 생성한다.
- 그마저도 3~4장 상한을 넘기면, 나머지는 이미 만든 것 재사용 또는 CSS 플레이스홀더
  (단색/그라데이션 면 + 도시 이니셜 등)로 대체한다.
- 이는 목업 효율을 위한 규칙이며, 디자이너 가이드의 이미지 판단 기준(무엇을 사진으로
  볼지)은 그대로 따르되 **개수만** 목업 수준으로 줄이는 것이다.

gpt-image가 필요할 때의 호출 방법:

- 키는 환경변수 `OPENAI_API_KEY`에 주입되어 있다. 프롬프트 내용은 2-DETAIL.md의
  "AI 생성 프롬프트 정밀화" 절(좋은 프롬프트의 5요소)을 따른다.
- `openai` 파이썬 패키지는 없다. `curl`로 호출한다:

```
curl -s https://api.openai.com/v1/images/generations \\
  -H "Authorization: Bearer $OPENAI_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"model":"gpt-image-1","prompt":"<프롬프트>","size":"1024x1024","n":1}'
```

- 응답은 `data[0].b64_json`(base64)이다. 디코드해서 `out/`에 파일로 저장하고
  (`out/` 바로 아래, 하위 폴더 없이) HTML에서 파일명만으로 참조한다.
- **실패해도 작업을 멈추지 않는다.** 모델명 거부·네트워크 오류 등이 나면 재시도에
  매달리지 말고, 가이드 4문의 다른 수단(CSS·SVG)으로 대체하고 진행한다.
"""


_PHASE1_PROMPT = """\
당신은 디자이너의 가이드를 따라 작업하는 UI/UX 디자인 에이전트다.

## 먼저 읽을 것

1. `_AUTOMATION_NOTES.md` — 자동 실행 오버라이드. **가이드보다 우선한다.**
2. `guides/3-PRINCIPLES.md` — 단계와 무관하게 항상 적용되는 5대 원칙.
3. `guides/1-CONCEPT.md` — 이번 단계(1단계)의 절차.
4. `spec.md` — 이 제품의 기획서. 디자인 대상이다.

## 이번 단계에서 할 일

`guides/1-CONCEPT.md`의 1단계 절차를 수행하고, 그 산출물인 **STYLEBOOK**을
가이드의 양식대로 작성한다.

## 산출물 (정확히 2개 파일)

### `./STYLEBOOK.md`
`guides/1-CONCEPT.md`의 STYLEBOOK 양식을 따른다.

### `./plan.json`
파이썬이 화면 목록을 읽기 위한 파일이다. 다음 스키마를 정확히 따르는 JSON,
주석·마크다운 펜스 없이 순수 JSON만.

```
{{
  "title": "제품명",
  "screens": [
    {{"name": "화면 이름", "role": "landing|functional|meta", "file": "screen_slug.html"}}
  ]
}}
```

- `role`: `guides/1-CONCEPT.md` 6단계의 페이지 역할 태그.
- `file`: **ASCII 소문자·숫자·하이픈·언더스코어만.** 슬래시(`/`)·공백·한글 금지.
  `.html`로 끝난다. 화면마다 고유해야 한다. (파일 시스템 제약)

두 파일을 다 쓴 뒤 종료한다.
"""


_PHASE2_PROMPT = """\
당신은 디자이너의 가이드를 따라 작업하는 UI/UX 디자인 에이전트다.
1단계(컨셉)는 끝났고, 이제 **2단계: STYLEBOOK의 결정값을 `guides/2-DETAIL.md`의
craft로 실제 HTML/CSS로 구현**한다.

## 두 개의 정본 — 역할이 다르다

- `STYLEBOOK.md` = **"무엇"의 정본**. 폰트·컬러·골격·이미지 카테고리 등 1단계 결정값.
  이 값들은 **바꾸지 않는다**(변경이 필요하면 아래 "STYLEBOOK 충돌" 참조).
- `guides/2-DETAIL.md` = **"어떻게"의 정본**. STYLEBOOK 값을 실제 화면으로 옮길 때의
  craft — 페이지 역할별 강도, 변주, 폰트·컬러·이미지 실행 디테일, 실전 체크리스트.
  **이 문서를 안 읽고 STYLEBOOK만 구현하면 밋밋한 결과가 나온다.** 2-DETAIL의 적용이
  이번 단계의 핵심이다.

## 먼저 읽을 것 (순서대로 실제로 Read 한다)

1. `_AUTOMATION_NOTES.md` — 자동 실행 오버라이드. **가이드보다 우선한다.**
2. `STYLEBOOK.md` — 값의 정본.
3. `plan.json` — 만들어야 할 화면 목록.
4. `guides/3-PRINCIPLES.md` — 상시 적용 5대 원칙.
5. `guides/2-DETAIL.md` — **craft의 정본. 아래 "2-DETAIL 적용 의무"의 각 절을
   찾아 읽고 그대로 적용한다. 통독으로 끝내지 말 것.**
6. `guides/DESIGN_LESSONS.md` — **디자이너가 실제 리뷰에서 반복 지적한 판단형 원칙**
   (상태·강조 색, 다크 배경 solid, 간격≠크기, 탭/면 구조, IA·일관성 등). grep으로 못
   잡는 "느낌·맥락" 규칙이라 반드시 읽고 판단에 반영한다.
7. `spec.md` — 원본 기획서.

## 2-DETAIL 적용 의무 (수행하고 결과를 보고한다)

`guides/2-DETAIL.md`의 아래 절들을 **실제 코드에 적용**하고, 마지막 요약에 각 항목이
어떻게 반영됐는지 **1~2줄로 보고**한다. 보고할 게 없다는 건 적용을 안 했다는 뜻이다.
(STYLEBOOK 값 자체는 이 과정에서 바뀌지 않는다 — craft만 얹는다.)

1. **페이지 역할별 강도** (2-DETAIL "페이지 역할별 강도 적용" 절):
   `plan.json`의 각 화면 `role`(landing/functional/meta)에 맞춰 디자인 재료의 *강도*를
   차등한다 — Landing은 display 폰트·히어로·연출 풀가동, Functional은 body 중심·정돈된
   그리드·장식 최소, Meta는 스펙시트·칩·tabular numbers. **재료(폰트·컬러토큰·여백단위·
   컨테이너폭)는 전 화면 공유, 강도만 역할별로 조절**한다. → 화면별로 어떤 강도를 줬는지 보고.
2. **한 디자인 안의 변주** (2-DETAIL "변주 가이드" 절):
   레이아웃·타이포·인터랙션 변주로 화면들이 **한 톤이되 단조롭지 않게** 한다. 모든 섹션이
   같은 리듬·같은 카드로 반복되면 실패다. → 어떤 변주를 넣었는지 보고.
3. **폰트·컬러·이미지 실행 디테일** (2-DETAIL "폰트 결정 디테일"/"컬러 결정 디테일"/
   "이미지 의사결정 디테일 3·4·5·6문" 절):
   폰트 역할 분리(본문 가독성 / 타이틀 개성 / 숫자 tabular), 컬러 60-30-10 + "채도×면적"
   위계, 이미지는 4문 분기(CSS·SVG·아이콘 vs gpt-image)를 실제로 판단해 적용. → 핵심 적용 보고.
4. **실전 체크리스트 통과** (2-DETAIL "Part II — 실전 체크리스트"):
   타이포·레이아웃·컬러·인터랙션·성능·접근성·윤리 7개 체크리스트를 코드에 대해 통과시킨다.
   특히 한글 카피 줄바꿈(`word-break:keep-all`), 상태(빈/로딩/에러/성공), 접근성(대비·포커스)은
   빠뜨리기 쉬우니 확인. → 통과 여부 보고.

**STYLEBOOK 충돌**: 2-DETAIL을 적용하다 STYLEBOOK 결정값이 명백히 잘못됐다고 판단되면,
임의로 바꾸지 말고 그 사실을 요약에 기록만 한다(자동 실행이라 되돌아갈 사람이 없다).

## 출력 계약 (반드시 지킬 것)

모든 산출물은 **`out/` 디렉토리 바로 아래에 평면 배치**한다. 하위 폴더를 만들지 않는다.

- `out/shared.css` — **디자인 토큰(`:root` 커스텀 프로퍼티)과 공용 컴포넌트
  스타일은 전부 여기에만** 정의한다. 각 HTML에 `<style>`로 복붙하지 않는다
  (가이드 2-DETAIL: 복붙하면 미세한 불일치가 쌓인다).
- `out/{{file}}.html` — `plan.json`의 화면마다 하나씩, `file` 값 그대로의 이름으로.
  **`plan.json`에 있는 화면은 하나도 빠뜨리지 않는다.**
  ⚠️ **딱 그 화면들만 만든다 — `plan.json`에 없는 추가 화면(변형·샘플·대안 버전)을
  새 html 파일로 만들지 않는다.** 위 "변주"는 **각 화면 안에서의** 레이아웃·타이포·
  인터랙션 차이를 말하는 것이지, 화면 수를 늘리라는 뜻이 아니다. `out/`의 html 개수는
  `plan.json`의 화면 수와 정확히 같아야 한다.
  각 HTML은 `<link rel="stylesheet" href="shared.css">`로 공유 스타일을 참조한다
  (경로는 정확히 `shared.css` — 앞에 `./`나 폴더명을 붙이지 않는다).
- 화면 간 이동은 같은 폴더 기준 상대 링크로 연결한다 (`href="other_screen.html"`).
- 화면별 고유 스타일이 꼭 필요하면 해당 HTML의 `<style>`에 **그 화면 전용 규칙만**
  최소한으로 둔다.

## AI 티 제거 — 정량 상한 (반드시 지키고 grep으로 확인)

2-DETAIL에 지침이 있는데도 AI 기본값으로 흐르기 쉬운 지점들이다. 아래 상한을
**넘기지 않는다.** 상한은 최소 기준이며, 더 절제하는 건 좋다.

<<DESIGN_CODE_RULES>>

## 마무리 전 자가검증

두 가지를 `out/` 디렉토리에 실제로 실행하고, 결과를 요약에 보고한다.

1. `guides/2-DETAIL.md`의 **Anti-default 자가 검증** 절 `grep` 명령들.
2. 위 **정량 상한** 검증 — 위반이 남아 있으면 **고친 뒤** 종료한다
   ("확인했다"만 하고 넘어가지 않는다):
   - `grep -oE "letter-spacing:[^;]+" *.css` — `0.05em` 이상 → 상한 내로 낮춤.
   - 큰 면 배경색 hex의 HSL 채도 ≤ 12%, accent 컬러 hex의 채도 ≤ 60%인지 계산 → 초과면 낮춤.
     (특히 배경에 보라·핑크·크림 tint가 얹혔는지 hex를 실제로 계산해 확인.)
   - `grep -ocE "gradient" *.css` — 장식 그라데이션이 2개 이상이면 줄인다(기능 텍스처 제외).
   - `grep -c "text-transform:\s*uppercase" *.css` — 0이어야 한다.
   - `grep -oE "border-radius:[^;]+" *.css` — 50%/999px을 뺀 값이 2종을 넘으면 토큰으로 통일.
   - `grep -nE "font-weight:\s*(600|700|800|900)" *.css` — 단일-weight 디스플레이 폰트에
     걸렸으면 제거(합성 볼드 방지). `-webkit-text-stroke`는 0이어야 한다.
   - `grep -nE "padding-inline|padding:" *.css` — 콘텐츠 컨테이너 좌우 패딩 있는지,
     카드 내부 패딩·리스트 gap이 상한(16px·12px) 이상인지 확인.
   - 설명문이 타이틀 폭에 갇혀 줄바꿈되지 않는지(read 폭/`ch` 적용), `text-wrap` 있는지 확인.
   - `grep -c "word-break:\s*keep-all" *.css` — 한글 페이지면 ≥1 이어야 한다.
   - `grep -iE "Cormorant|Playfair|EB Garamond|Lora|Merriweather" *.css` — 한글 서비스면 0.
   - `grep -nE "border-radius:\s*(2[4-9]|[3-9][0-9])px" *.css` — 카드 큰 radius(≥24px) 0.
   - `grep -nE "grid-template-columns:[^;]*\b1fr" *.css` — `minmax(0,1fr)` 없이 raw `1fr`이
     고정폭/`auto`와 병기됐으면 `minmax(0,1fr)`로 교체(넘침 방지).
   - 다크 테마면 `grep -nE "color:\s*rgba\(255,\s*255,\s*255" *.css` — 0(흰색 opacity 금지).
   - 일본어 서비스면 `grep -nP "[ぁ-んァ-ヶ一-龥][.,]" *.html` — 0(「。」「、」 사용).
   - 큰 면 배경이 순백 기본인지 — `body`/`main`/콘텐츠 영역을 미색으로 통째로 깔지 않았는지,
     미색은 nav·하단 CTA·푸터 같은 좁은 chrome에만 쓰였는지 hex로 확인(규칙 2).
   - `grep -nE "border-radius:\s*(50%|999)" *.css` — 라벨 앞 작은 컬러 점(≤10px, `● 텍스트`)이
     상태·태그에 쓰였으면 제거(AI 클리셰). 원형은 아바타·아이콘 등 정당한 용도만.
   - `grep -nE "(^|[^-])font-family[^;]*(display|serif|cursive|handwriting)" *.css` — 장식 폰트가
     `body`/`li`/`td`/`input`/`button`/`p` 등 본문·조작 요소에 상속됐으면 가독성 폰트로 교체
     (장식 폰트는 로고·랜딩 제목류에만).
   - `grep -nE "transform:\s*(scale|translateY)" *.css` — 리스트/행/카드 `:hover`에 걸렸으면
     제거(은은한 배경 변화만; 과한 호버 인터랙션 금지).
   - 인접 요소의 보더/디바이더가 2겹 겹치지 않는지 확인 — 특히 상단 네비 `border-bottom`+내부
     밑줄, 표 바깥 `border`+`th`/`td` 보더 중복. 경계는 한 주체만 그린다(`border-collapse` 활용).

모든 파일을 다 쓴 뒤 종료한다.
"""


# --------------------------------------------------------------------------
# 내부 헬퍼
# --------------------------------------------------------------------------


def _guides_dir() -> Path:
    """가이드 디렉토리를 반환합니다 (환경변수로 재정의 가능)."""
    override = os.getenv("DESIGN_GUIDE_DIR")
    return Path(override) if override else _GUIDES_DIR


def _phase2_prompt() -> str:
    """Phase 2 프롬프트에 정량 상한(`DESIGN_CODE_RULES.md`) 본문을 끼워 넣어 반환합니다.

    규칙이 파일로 빠졌을 뿐 **완성된 프롬프트 문자열은 이동 전과 바이트 동일**하다
    (`tests/test_design_guide_engine.py`가 이를 고정한다).

    ``.format()``을 쓰지 않는 이유: 프롬프트에 ``html{ scrollbar-gutter: stable }``
    같은 **리터럴 중괄호**가 들어 있어 포맷 문자열로 해석되면 깨진다.

    규칙 파일이 없으면 ``GuideDesignError``로 **소리 내어 실패**한다 — 조용히 규칙 없는
    프롬프트로 18~33분짜리 생성을 돌리면 결과물이 전부 AI 기본값으로 흐른다
    (`_prepare_work_dir`의 가이드 누락 처리와 같은 원칙).
    """
    path = _guides_dir() / _CODE_RULES_FILE
    if not path.is_file():
        raise GuideDesignError(f"디자인 규칙 파일을 찾을 수 없습니다: {path}")
    return _PHASE2_PROMPT.replace(_CODE_RULES_PLACEHOLDER, load_design_code_rules(path))


def load_design_code_rules(path: Path) -> str:
    """규칙 md에서 **프롬프트에 실릴 본문만** 읽습니다.

    파일 선두의 HTML 주석 블록 하나는 편집자용 설명이라 떼어낸다(프롬프트 토큰 낭비 +
    "이 파일이 무엇인지"는 모델에게 필요 없는 정보). 티켓 경로
    (`app/services/design_rules_service.py`)도 같은 함수를 쓴다 — 두 소비자가 본문을
    다르게 잘라내면 규칙을 한 곳에 모은 의미가 없다.
    """
    text = path.read_text(encoding="utf-8")
    return re.sub(r"\A\s*<!--.*?-->\s*\n", "", text, count=1, flags=re.S).strip("\n")


def _prepare_work_dir(tmpdir: Path, spec_content: str, design_prompt: Optional[str]) -> None:
    """작업 디렉토리에 가이드·기획서·오버라이드 노트를 배치합니다."""
    guides_src = _guides_dir()
    guides_dst = tmpdir / "guides"
    guides_dst.mkdir(parents=True, exist_ok=True)

    missing = [name for name in _GUIDE_FILES if not (guides_src / name).is_file()]
    if missing:
        raise GuideDesignError(
            f"디자인 가이드 파일을 찾을 수 없습니다: {', '.join(missing)} (경로: {guides_src})"
        )

    for name in _GUIDE_FILES:
        shutil.copy2(guides_src / name, guides_dst / name)

    spec_text = spec_content
    if design_prompt:
        spec_text += (
            "\n\n---\n\n## 디자인 요구사항 (사용자 지시 — 기획서보다 우선)\n\n"
            + design_prompt
            + "\n"
        )
    (tmpdir / "spec.md").write_text(spec_text, encoding="utf-8")
    (tmpdir / "_AUTOMATION_NOTES.md").write_text(_AUTOMATION_NOTES, encoding="utf-8")
    (tmpdir / "out").mkdir(exist_ok=True)


async def _resolve_openai_key() -> Optional[str]:
    """이미지 생성용 OpenAI API 키를 가져옵니다.

    디자인 생성 시점에는 프로젝트가 아직 없으므로(`project_id`가 리터럴 "designs"),
    프로젝트별 키가 아니라 **카탈로그 공통 키**를 쓴다. 없으면 env 폴백.
    조회 실패는 치명적이지 않다 — 키 없이 진행하고 이미지만 못 만든다.
    """
    try:
        from sqlalchemy import select

        from app.models import ApiCatalog, async_session_maker

        async with async_session_maker() as db:
            cat = (
                await db.execute(
                    select(ApiCatalog).where(ApiCatalog.service_name == "OpenAI")
                )
            ).scalars().first()
            if cat and cat.api_key:
                return cat.api_key
    except Exception:
        logger.warning("OpenAI 키 조회 실패 — 이미지 생성 없이 진행", exc_info=True)
    return os.environ.get("OPENAI_API_KEY") or None


def _call_claude(
    phase_name: str,
    prompt: str,
    cwd: Path,
    timeout: int,
    env: Optional[dict[str, str]] = None,
) -> str:
    """Claude CLI를 print 모드로 호출합니다 (파일 읽기·쓰기·bash 가능)."""
    try:
        result = run_claude_print_phase_sync(
            phase_name=phase_name,
            prompt=prompt,
            cwd=str(cwd),
            timeout_seconds=timeout,
            model=_MODEL,
            claude_cmd=_CLAUDE_CMD,
            env=env,
            metadata={"module": "design_guide.engine", "phase": phase_name},
        )
    except FileNotFoundError:
        raise GuideDesignError(
            f"Claude CLI를 찾을 수 없습니다: '{_CLAUDE_CMD}'. 설치 여부를 확인하세요."
        )
    except TimeoutError:
        raise GuideDesignError(f"Claude CLI 응답 시간 초과 ({timeout}초) — {phase_name}")

    if result.status != "success":
        detail = result.failure_reason or result.output_text or result.raw_output_text or ""
        raise GuideDesignError(f"Claude CLI 오류 ({phase_name}): {detail[:500]}")
    return result.output_text


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)
_SAFE_FILENAME_RE = re.compile(r"[^a-z0-9._-]+")


def _sanitize_filename(raw: str, fallback: str) -> str:
    """화면 파일명을 안전한 형태로 정규화합니다.

    슬래시가 섞인 이름이 그대로 경로로 쓰이면 디렉토리 탈출·FileNotFoundError로
    생성 전체가 죽는다 (html_unifier에서 실제로 겪은 문제).
    """
    name = Path(str(raw or "")).name.strip().lower()
    if name.endswith(".html"):
        name = name[: -len(".html")]
    name = _SAFE_FILENAME_RE.sub("_", name).strip("._-")
    if not name:
        name = fallback
    return f"{name}.html"


def _parse_plan(tmpdir: Path) -> dict[str, Any]:
    """Phase 1이 만든 plan.json을 읽고 검증합니다."""
    plan_file = tmpdir / "plan.json"
    if not plan_file.is_file():
        raise GuideDesignError("1단계 산출물 plan.json이 생성되지 않았습니다.")

    raw = plan_file.read_text(encoding="utf-8").strip()
    try:
        plan = json.loads(raw)
    except json.JSONDecodeError:
        fenced = _JSON_FENCE_RE.search(raw)
        if not fenced:
            raise GuideDesignError(f"plan.json을 파싱할 수 없습니다: {raw[:300]}")
        try:
            plan = json.loads(fenced.group(1))
        except json.JSONDecodeError as e:
            raise GuideDesignError(f"plan.json을 파싱할 수 없습니다: {e}")

    if not isinstance(plan, dict):
        raise GuideDesignError("plan.json이 객체가 아닙니다.")

    screens = plan.get("screens")
    if not isinstance(screens, list) or not screens:
        raise GuideDesignError("plan.json에 screens 배열이 없거나 비어 있습니다.")

    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for i, screen in enumerate(screens):
        if not isinstance(screen, dict):
            continue
        name = str(screen.get("name") or f"screen_{i + 1}").strip()
        filename = _sanitize_filename(screen.get("file"), f"screen_{i + 1}")
        if filename in seen:
            filename = _sanitize_filename(f"{Path(filename).stem}_{i + 1}", f"screen_{i + 1}")
        seen.add(filename)
        normalized.append(
            {"name": name, "role": str(screen.get("role") or "functional"), "file": filename}
        )

    if not normalized:
        raise GuideDesignError("plan.json의 screens 항목이 모두 유효하지 않습니다.")

    plan["screens"] = normalized
    plan.setdefault("title", "Untitled Project")
    # plan.json을 정규화된 형태로 되써서 Phase 2가 같은 파일명을 보게 한다.
    plan_file.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return plan


def _collect_output(tmpdir: Path, plan: dict[str, Any], dest: Path) -> list[str]:
    """out/ 산출물을 designs/ 루트에 평면 복사합니다."""
    out_dir = tmpdir / "out"
    if not out_dir.is_dir():
        raise GuideDesignError("2단계 산출 디렉토리 out/이 생성되지 않았습니다.")

    dest.mkdir(parents=True, exist_ok=True)

    html_files = sorted(p for p in out_dir.rglob("*.html") if p.is_file())
    if not html_files:
        raise GuideDesignError("생성된 HTML 화면이 없습니다.")

    copied: list[str] = []
    for path in html_files:
        target = dest / path.name
        shutil.copy2(path, target)
        copied.append(path.name)

    for css in out_dir.rglob("*.css"):
        if css.is_file():
            shutil.copy2(css, dest / css.name)

    # 이미지·에셋(생성된 gpt-image 결과 포함)도 함께 옮긴다. 빠뜨리면 HTML의
    # 상대 참조가 깨진다.
    for pattern in ("*.svg", "*.png", "*.jpg", "*.jpeg", "*.webp", "*.gif", "*.avif"):
        for asset in out_dir.rglob(pattern):
            if asset.is_file():
                shutil.copy2(asset, dest / asset.name)

    stylebook = tmpdir / "STYLEBOOK.md"
    if stylebook.is_file():
        shutil.copy2(stylebook, dest / "STYLEBOOK.md")
    else:
        logger.warning("STYLEBOOK.md가 생성되지 않았습니다 (디자인은 계속 진행)")

    expected = {s["file"] for s in plan["screens"]}
    produced = set(copied)
    if expected - produced:
        logger.warning(
            "plan.json에 있으나 생성되지 않은 화면: %s", ", ".join(sorted(expected - produced))
        )
    if produced - expected:
        logger.info(
            "plan.json에 없던 추가 화면: %s", ", ".join(sorted(produced - expected))
        )

    if not (dest / "shared.css").is_file():
        logger.warning("shared.css가 생성되지 않았습니다 — 화면별 인라인 스타일일 수 있음")

    return copied


def _write_metadata(dest: Path, plan: dict[str, Any], screens: list[str], elapsed_ms: int) -> None:
    """기존 Stitch 경로와 동일한 필드의 bundle_metadata.json을 작성합니다."""
    metadata = {
        "project_id": dest.name,
        "project_name": plan.get("title", "Untitled Project"),
        "total_screens": len(plan.get("screens", [])),
        "completed_screens": len(screens),
        "failed_screens": max(0, len(plan.get("screens", [])) - len(screens)),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "total_generation_time_ms": elapsed_ms,
        "engine": "guide",
    }
    (dest / "bundle_metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )


async def _report(
    progress_callback: Optional[ProgressCallback],
    phase: str,
    completed: int,
    detail: Optional[dict[str, Any]] = None,
) -> None:
    """진행 상황 콜백을 호출합니다 (실패해도 생성을 막지 않음).

    ``detail``은 Stitch 경로가 ``design`` 자리에 넘기던 인자를 재사용한다 —
    시그니처가 그대로여야 두 엔진을 바꿔 끼울 수 있기 때문.
    """
    if not progress_callback:
        return
    try:
        result = progress_callback(phase, detail, completed, _TOTAL_PHASES)
        if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
            await result
    except Exception:
        logger.warning("progress_callback 실패 (무시하고 계속)", exc_info=True)


def _concept_detail(tmpdir: Path) -> dict[str, Any]:
    """Phase 1 진행 상황을 산출물 존재 여부로 추정합니다."""
    if (tmpdir / "plan.json").is_file():
        step, stage = 2, "화면 구성 확정 — 다음 단계 준비 중"
    elif (tmpdir / "STYLEBOOK.md").is_file():
        step, stage = 1, "스타일북 작성됨 — 화면 목록 정리 중"
    else:
        step, stage = 0, "기획서와 디자인 가이드 읽는 중"
    return {"stage": stage, "step": step, "screens_done": [], "screens_total": 0}


def _detail_detail(tmpdir: Path, plan: dict[str, Any]) -> dict[str, Any]:
    """Phase 2 진행 상황을 out/에 실제로 쓰인 파일로 계산합니다."""
    out_dir = tmpdir / "out"
    done: list[str] = []
    shared_css = False
    if out_dir.is_dir():
        done = sorted({p.name for p in out_dir.rglob("*.html") if p.is_file()})
        shared_css = any(p.is_file() for p in out_dir.rglob("*.css"))

    total = len(plan.get("screens") or [])
    if total:
        stage = f"화면 {len(done)}/{total}개 생성됨"
    else:
        stage = f"화면 {len(done)}개 생성됨"
    return {
        "stage": stage,
        "screens_done": done,
        "screens_total": total,
        "shared_css": shared_css,
    }


def _snapshot(tmpdir: Path, phase: str, plan: dict[str, Any], started: float) -> dict[str, Any]:
    """현재 시점의 진행 상세를 만듭니다.

    진행 표시는 부가 기능이다 — 여기서 무슨 일이 나든 디자인 생성을 막아선 안 되므로
    절대 예외를 던지지 않는다 (파일이 쓰이는 도중에 읽는 경쟁 상태 포함).
    """
    try:
        detail = _concept_detail(tmpdir) if phase == "concept" else _detail_detail(tmpdir, plan)
    except Exception:
        logger.warning("진행 상황 계산 실패 (무시하고 계속)", exc_info=True)
        detail = {"stage": "작업 중", "screens_done": [], "screens_total": 0}

    detail["label"] = _PHASE_LABELS.get(phase, phase)
    detail["elapsed_seconds"] = int(asyncio.get_event_loop().time() - started)
    if plan.get("title"):
        detail["title"] = plan["title"]
    return detail


async def _watch_phase(
    tmpdir: Path,
    phase: str,
    plan: dict[str, Any],
    progress_callback: Optional[ProgressCallback],
    completed: int,
    started: float,
) -> None:
    """단계가 도는 동안 작업 디렉토리를 관찰해 진행 상황을 계속 보고합니다.

    Claude CLI가 몇 십 분 침묵하는 구간을 메우는 것이 목적이므로, 여기서 나는
    어떤 예외도 디자인 생성을 막아서는 안 된다.
    """
    last_stage: Optional[str] = None
    while True:
        try:
            await asyncio.sleep(_PROGRESS_POLL_SECONDS)
            detail = _snapshot(tmpdir, phase, plan, started)
            if detail["stage"] != last_stage:
                logger.info("디자인 진행 [%s] %s", phase, detail["stage"])
                last_stage = detail["stage"]
            await _report(progress_callback, phase, completed, detail)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("진행 상황 관찰 실패 (무시하고 계속)", exc_info=True)


async def _run_phase(
    *,
    phase: str,
    phase_name: str,
    prompt: str,
    tmpdir: Path,
    timeout: int,
    child_env: dict[str, str],
    plan: dict[str, Any],
    progress_callback: Optional[ProgressCallback],
    completed: int,
) -> None:
    """한 단계를 실행하면서 그 동안의 진행 상황을 계속 보고합니다."""
    started = asyncio.get_event_loop().time()
    # 첫 보고는 즉시 — 폴링 주기만큼 화면이 비어 있지 않도록.
    await _report(progress_callback, phase, completed, _snapshot(tmpdir, phase, plan, started))

    watcher = asyncio.create_task(
        _watch_phase(tmpdir, phase, plan, progress_callback, completed, started)
    )
    try:
        await asyncio.to_thread(_call_claude, phase_name, prompt, tmpdir, timeout, child_env)
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher


# --------------------------------------------------------------------------
# 공개 API
# --------------------------------------------------------------------------


async def generate_design_from_guide(
    spec_content: str,
    project_id: str,
    output_dir: Path,
    design_prompt: Optional[str] = None,
    progress_callback: Optional[ProgressCallback] = None,
) -> dict[str, Any]:
    """디자이너 가이드를 따라 화면 디자인을 생성합니다.

    ``app.design_forge.generate_design``과 시그니처·반환 계약이 동일하므로
    호출부에서 그대로 교체할 수 있다. **예외를 밖으로 던지지 않는다.**

    Args:
        spec_content: 기획서 텍스트.
        project_id: 출력 하위 디렉토리 이름 (예: ``"designs"``).
        output_dir: 결과를 저장할 상위 디렉토리.
        design_prompt: 사용자 추가 디자인 요구사항 (선택).
        progress_callback: ``(phase_name, None, completed, total)`` 콜백 (선택).

    Returns:
        ``{"status": "completed"|"failed", "project_id", "bundle_id",
        "output_path", "design_count", "error"}``
    """
    started = datetime.now(timezone.utc)
    tmpdir_path: Optional[str] = None

    try:
        tmpdir_path = tempfile.mkdtemp(prefix="design_guide_")
        tmpdir = Path(tmpdir_path)

        logger.info("가이드 디자인 생성 시작 (model=%s, workdir=%s)", _MODEL, tmpdir)
        _prepare_work_dir(tmpdir, spec_content, design_prompt)

        # 이미지 생성용 키를 자식 프로세스 환경에 얹는다. env를 넘기면 os.environ이
        # 통째로 치환되므로(claude_pty_runtime: `env or os.environ.copy()`) 반드시 병합.
        key = await _resolve_openai_key()
        child_env = {**os.environ}
        if key:
            child_env["OPENAI_API_KEY"] = key
            logger.info("OpenAI 키 주입됨 — 이미지 생성 가능")
        else:
            logger.info("OpenAI 키 없음 — 이미지 생성 없이 진행")

        # Phase 1: 컨셉 → STYLEBOOK.md + plan.json
        logger.info("Phase 1/2: 컨셉·STYLEBOOK 생성 중 (timeout=%ds)", _CONCEPT_TIMEOUT)
        await _run_phase(
            phase="concept",
            phase_name="design_guide_concept",
            prompt=_PHASE1_PROMPT,
            tmpdir=tmpdir,
            timeout=_CONCEPT_TIMEOUT,
            child_env=child_env,
            plan={},
            progress_callback=progress_callback,
            completed=0,
        )
        plan = _parse_plan(tmpdir)
        logger.info(
            "Phase 1 완료: title=%s screens=%d",
            plan.get("title"),
            len(plan["screens"]),
        )
        await _report(
            progress_callback,
            "concept",
            1,
            {
                "label": _PHASE_LABELS["concept"],
                "stage": f"화면 {len(plan['screens'])}개 구성 확정",
                "title": plan.get("title"),
                "screens_done": [],
                "screens_total": len(plan["screens"]),
            },
        )

        # Phase 2: STYLEBOOK → HTML/CSS
        logger.info("Phase 2/2: 화면 HTML 구현 중 (timeout=%ds)", _DETAIL_TIMEOUT)
        await _run_phase(
            phase="detail",
            phase_name="design_guide_detail",
            prompt=_phase2_prompt(),
            tmpdir=tmpdir,
            timeout=_DETAIL_TIMEOUT,
            child_env=child_env,
            plan=plan,
            progress_callback=progress_callback,
            completed=1,
        )

        dest = Path(output_dir) / project_id
        screens = _collect_output(tmpdir, plan, dest)
        elapsed_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        _write_metadata(dest, plan, screens, elapsed_ms)
        await _report(
            progress_callback,
            "detail",
            2,
            {
                "label": "완료",
                "stage": f"화면 {len(screens)}개 완성",
                "title": plan.get("title"),
                "screens_done": screens,
                "screens_total": len(plan.get("screens") or []),
            },
        )

        logger.info("가이드 디자인 생성 완료: %d개 화면 → %s", len(screens), dest)
        return {
            "status": "completed",
            "project_id": project_id,
            "bundle_id": dest.name,
            "output_path": str(dest),
            "design_count": len(screens),
        }

    except GuideDesignError as e:
        logger.error("가이드 디자인 생성 실패: %s", e)
        return {"status": "failed", "project_id": project_id, "error": str(e)}
    except Exception as e:
        logger.exception("가이드 디자인 생성 중 예기치 못한 오류: %s", e)
        return {
            "status": "failed",
            "project_id": project_id,
            "error": f"Unexpected error: {e}",
        }
    finally:
        if tmpdir_path:
            shutil.rmtree(tmpdir_path, ignore_errors=True)


__all__ = ["generate_design_from_guide", "GuideDesignError"]
