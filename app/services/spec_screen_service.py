"""화면 단위 사양서 생성 (spec v2) — **코드가 유일한 원천**.

기존 사양서(`project_spec_service`)는 완료 티켓 텍스트를 합성해 만든다. 그 방식은 티켓에
안 걸린 화면을 못 적고, 화면 문구를 원문 그대로 전수 열거할 수 없다(티켓은 델타 기록이지
상태 기술이 아니다). QA가 화면과 대조하는 문서를 만들려면 원천이 코드여야 한다.

**설계의 핵심: 모델은 JSON을 내고, 마크다운은 코드가 만든다.**

    조사(AI) → 구조화 JSON → 게이트(결정적) → 렌더링(결정적)

모델에게 마크다운을 쓰게 하지 않는 이유가 셋이다.

1. **게이트를 필드 단위로 걸 수 있다.** 인용한 화면 문구마다 근거 파일이 붙으므로
   "그 파일에 그 문자열이 실제로 있는가"를 문구 하나하나에 검사할 수 있다. 산문으로
   받으면 이 검사가 불가능하다. 기준 샘플(spec_auth_onboarding)이 로그인 화면을 두고
   "이메일 입력란: 라벨 없음"이라고 적었지만 실제 코드에는 `<label htmlFor=...>`가 두 개
   있다 — 이런 오기재는 QA 문서에서 「미확인」보다 나쁘다. 게이트가 이걸 막는다.
2. **갱신할 때 문구가 사라지지 않는다.** 갱신은 JSON을 고치고 다시 렌더링하는 것이지
   문서를 다시 쓰게 하는 것이 아니다. 기존 증분 패치(`_patch_section`)는 섹션을 통째로
   모델에게 재작성시켜서, 전수 열거된 문구가 매 갱신마다 조금씩 유실될 수밖에 없었다.
3. **「미확인」을 셀 수 있다.** 게이트 탈락이 곧 미확인이므로 합격 기준을 숫자로 판정한다.

게이트 원칙은 검증기(`spec_code_verifier`)·화면 흐름(`spec_flow_service`)과 같다 —
**모델은 제안하고, 코드가 판정한다.** 다만 여기서는 판정에서 떨어진 항목을 버리지 않고
「미확인」으로 문서에 남긴다(작업지시서 B-8: 확인 못 한 것은 공란으로 넘기지 말 것).
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from app.services.claude_service import claude_service
from app.services.spec_code_verifier import (
    _NON_EVIDENCE_PARTS,
    _NON_EVIDENCE_SUFFIXES,
)

logger = logging.getLogger(__name__)

SURVEY_MODEL = "opus"        # 코드를 읽고 화면을 재구성하는 일 — 티어 값어치를 한다
# 화면 조사 프롬프트의 버전. **프롬프트를 의미 있게 바꾸면 올린다.** resume 재조사가 이 값으로
# "이 화면은 새 프롬프트로 이미 조사됐는가"를 판정해, 낡은 버전만 다시 조사하고 여러
# 레이트리밋 창에 걸쳐 수렴한다. 조사 결과 dict 에 `_pv` 로 찍힌다.
SURVEY_PROMPT_VERSION = 2     # v1→v2: 선택지 상수 추적 · 문구 절단 금지 · 구현용어/상태코드 금지
MAX_ELEMENTS = 60            # 화면 하나의 폭주 방지 상한
MAX_EVIDENCE_BYTES = 400_000 # 근거 파일 읽기 상한

# ※ 비고 상한. 파일럿 실측에서 화면당 9.4개(문서의 14%)가 나왔고 상당수가 화면에 그대로
# 보이는 사실의 재서술이었다. 프롬프트로 "중요한 순서로"를 요구하되, 지키는지는 코드가
# 자른다 — 모델의 준수를 믿지 않는 것이 이 모듈의 원칙이다.
MAX_NOTES = 6

# 화면 문구를 담는 필드 — 게이트가 "이 값이 근거 파일에 문자열로 실존하는가"를 검사한다.
# 접미사 규약(`_ja`)으로 관리해, 필드가 늘어도 게이트가 자동으로 따라간다.
_QUOTED_SUFFIX = "_ja"


@dataclass
class Screen:
    """조사 대상 화면 하나. 라우트뿐 아니라 모달·스텝 뷰도 각각 하나의 화면이다.

    `discriminator` = 이 화면이 나타나게 하는 코드상의 식별 문자열(예: `'verify'`,
    `step=2`, `showRegionModal`). 인벤토리 게이트가 "이 문자열이 근거 파일에 실제로
    있는가"로 화면의 실재를 판정한다 — 조사 게이트와 같은 원리다.
    """
    id: str
    name: str
    route: str
    kind: str = "page"              # page | step | modal
    component_files: List[str] = field(default_factory=list)
    area: str = ""
    discriminator: str = ""

    def label(self) -> str:
        return f"{self.name} `{self.route}`" if self.route else self.name


# --- 0. 화면 인벤토리 (결정적 부분) -----------------------------------------

_ROUTE_GROUP_RE = re.compile(r"/\([^/]+\)")     # Next.js route group `(auth)` — URL에 안 나옴


def route_from_page_path(rel_path: str) -> Optional[str]:
    """`src/app/login/page.tsx` → `/login`. 페이지 파일이 아니면 None."""
    rel = rel_path.replace("\\", "/")
    if not rel.startswith("src/app/") or not rel.endswith("/page.tsx"):
        return None
    inner = rel[len("src/app"):-len("/page.tsx")]
    inner = _ROUTE_GROUP_RE.sub("", inner)
    return inner or "/"


# 리다이렉트 전용 페이지 판정 — 결정적.
# `export default function X() { redirect('/') }` 같은 페이지는 UI가 없어 **화면이 아니다**
# (DETECT_PROMPT 도 "튕겨 나가는 것은 화면이 아니다"라고 못박는다). 그런데 detect_screens 의
# fallback 은 탐지 실패와 "화면 없음(리다이렉트)"을 구분 못 해 이런 페이지를 화면 1개로 세었다
# (실측: /care-plans·/dashboard·/interviews·/interviews/new·/residents 5건이 과대 계상,
# 게다가 각각 opus 를 30~90초씩 헛돌았다). 코드로 먼저 걸러 opus 호출 자체를 건너뛴다.
_COMMENT_RE = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)
_NEXT_NAV_REDIRECT_RE = re.compile(r"from\s+['\"]next/navigation['\"]")
# JSX 렌더 흔적: `<div ` `<Foo/>` `</main>` 등. 제너릭(`<T>`)까지 걸리지만, 그 경우 최악은
# "리다이렉트인데 opus 를 한 번 돌린다"라서 안전하다. 반대로 **실화면을 리다이렉트로 오판해
# 떨구는 일은 없다** — 실화면 페이지는 JSX 를 렌더하므로 여기서 반드시 걸린다.
_JSX_RE = re.compile(r"</[A-Za-z]|<[A-Za-z][\w.]*[\s/>]")


def _is_redirect_only_source(src: str) -> bool:
    """page.tsx 원문이 '리다이렉트만 하고 화면을 안 그리는' 페이지인지 판정한다(순수 함수)."""
    body = _COMMENT_RE.sub("", src or "")
    if "redirect(" not in body:
        return False
    if not _NEXT_NAV_REDIRECT_RE.search(body):
        return False
    if _JSX_RE.search(body):        # 무엇이든 렌더하면 실화면이다
        return False
    return True


def _page_file_for_route(clone_root: str, route: str) -> Optional[Path]:
    root = Path(clone_root)
    for p in sorted(root.glob("src/app/**/page.tsx")):
        if route_from_page_path(str(p.relative_to(root))) == route:
            return p
    return None


def is_redirect_only_route(clone_root: str, route: str) -> bool:
    """이 라우트의 page.tsx 가 리다이렉트 전용(화면 없음)인지. 결정적, opus 없음."""
    p = _page_file_for_route(clone_root, route)
    if not p:
        return False
    try:
        return _is_redirect_only_source(p.read_text(encoding="utf-8", errors="ignore"))
    except Exception:  # noqa: BLE001
        return False


def scan_routes(clone_root: str) -> List[str]:
    """저장소에서 라우트 목록을 뽑는다 — AI 없음, 결정적.

    화면 인벤토리의 뼈대다. 여기서 빠진 라우트는 조사 자체가 안 되므로,
    이 함수는 추측하지 않고 파일 존재로만 판단한다.
    """
    root = Path(clone_root)
    routes = []
    for p in sorted(root.glob("src/app/**/page.tsx")):
        r = route_from_page_path(str(p.relative_to(root)))
        if r:
            routes.append(r)
    return sorted(set(routes))


DETECT_PROMPT = """"{project}" 프로젝트의 화면 경로 **{route}** 를 조사해, 이 경로에서
이용자가 **별개의 화면으로 인식하는 것**을 전부 열거하라.

현재 작업 디렉토리의 실제 코드를 Grep/Read로 확인하라. 추측 금지.

## 무엇을 별개의 화면으로 세는가
- 한 경로 안에서 **표시 내용이 통째로 바뀌는 단계·뷰**는 각각 별개의 화면이다.
  (예: 가입 폼 → 인증코드 입력 → 완료 안내는 경로가 같아도 **3개 화면**)
- 이용자의 조작으로 열리는 **모달·전체화면 오버레이**도 별개의 화면이다.

## 무엇을 세지 않는가
- **탭은 별개의 화면이 아니다** — 같은 화면 안의 전환으로 본다.
- 로딩·스피너 같은 **일시적 표시**, 목록의 빈 상태, 오류 배너는 화면이 아니다.
- 접근 권한이 없어 튕겨 나가는 것은 화면이 아니다(이동일 뿐).

## 중요
각 화면마다 그 화면이 나타나게 하는 **코드상의 식별 문자열**을 `discriminator` 에 적어라.
상태값·쿼리값·플래그 이름 등 **코드에 그대로 있는 짧은 문자열**이어야 한다
(예: `'verify'`, `'manual'`, `showConfirmModal`). 코드에 없는 값을 적으면 그 화면은
**기계적으로 폐기된다.** 화면이 하나뿐이면 그 하나만 적어라.

## 출력 (마커 사이 JSON만)
<<<INVENTORY_JSON>>>
{{"screens": [
  {{"name":"회원가입 (form 스텝)","kind":"step","discriminator":"'form'","evidence_file":"src/app/signup/SignupClient.tsx"}},
  {{"name":"이메일 인증 (verify 스텝)","kind":"step","discriminator":"'verify'","evidence_file":"src/app/signup/SignupClient.tsx"}}
]}}
<<<END_INVENTORY_JSON>>>

`name` 은 한국어로 쓰되, 화면을 가리키는 원문 문구가 있으면 괄호로 덧붙여라
(예: `온보딩 스텝 2 — search 뷰 (事業所検索)`).
"""


async def detect_screens(project_name: str, clone: str, route: str) -> List[Screen]:
    """라우트 하나에서 내부 화면(스텝·뷰·모달)을 찾아낸다.

    라우트 스캔만으로는 `/onboarding` 이 화면 1개로 보이지만 실제로는 5개다. 인벤토리가
    틀리면 그 아래 조사가 통째로 틀리므로, 여기서 찾은 화면도 게이트를 거친다.
    실패하면 라우트 자체를 화면 1개로 간주한다(빠뜨리는 것보다 낫다).

    단, 리다이렉트 전용 페이지는 **화면이 아니므로 opus 를 돌리지 않고 빈 목록을 돌려준다**
    — 이 경우의 빈 결과는 "탐지 실패"가 아니라 "화면 없음"이라 fallback 을 만들지 않는다.
    """
    if is_redirect_only_route(clone, route):
        logger.info("[SpecScreen] 인벤토리 '%s': 리다이렉트 전용 — 화면 아님(opus 건너뜀)", route)
        return []
    fallback = [Screen(id=_slug(route), name=route, route=route, kind="page")]
    try:
        text = await claude_service._run_claude(
            DETECT_PROMPT.format(project=project_name, route=route),
            model=SURVEY_MODEL, cwd=clone,
        )
        m = re.search(r"<<<INVENTORY_JSON>>>(.*?)<<<END_INVENTORY_JSON>>>", text or "", re.S)
        if not m:
            logger.warning("[SpecScreen] 인벤토리 '%s': 응답 해석 불가", route)
            return fallback
        raw = (json.loads(m.group(1).strip()) or {}).get("screens") or []
        kept, rejected = gate_screens(raw, route, clone)
        for r in rejected:
            logger.info("[SpecScreen] 인벤토리 '%s' 폐기: %s", route, r)
        return kept or fallback
    except Exception as e:  # noqa: BLE001
        logger.warning("[SpecScreen] 인벤토리 '%s' 실패: %s", route, e)
        return fallback


def _slug(text: str) -> str:
    """식별자로 쓸 슬러그. **비ASCII를 살린다.**

    ASCII만 남기면 화면명이 대부분 한국어라 「가입 폼」·「이메일 인증」이 모두 같은 값으로
    뭉개지고, 중복 제거에서 실재하는 화면이 통째로 사라진다(테스트가 잡은 실제 버그).
    `\\w` 는 유니코드 인식이라 한글·일본어가 그대로 남는다.
    """
    return re.sub(r"[^\w]+", "_", (text or "").lower()).strip("_") or "screen"


def gate_screens(raw: List[dict], route: str, clone_root: str) -> Tuple[List[Screen], List[str]]:
    """탐지된 화면이 실재하는지 코드가 판정한다. (채택, 폐기 사유)

    판정 기준은 `discriminator` 문자열이 근거 파일에 실존하는가 하나다. 지어낸 화면은
    그 화면을 만들어내는 코드가 있을 리 없으므로 여기서 걸린다.
    """
    cache: Dict[str, Optional[str]] = {}
    kept: List[Screen] = []
    rejected: List[str] = []
    seen = set()
    for item in (raw or []):
        if not isinstance(item, dict):
            continue
        name = (item.get("name") or "").strip()
        disc = (item.get("discriminator") or "").strip()
        ev = (item.get("evidence_file") or "").strip()
        if not name:
            continue
        code = _read_evidence(clone_root, ev, cache)
        if code is None:
            rejected.append(f"{name} — 근거 파일 없음/사용 불가 ({ev or '없음'})")
            continue
        # 따옴표는 모델이 붙였다 뗐다 하므로 벗겨서 대조한다.
        needle = disc.strip("'\"`")
        if not needle or needle not in code:
            rejected.append(f"{name} — 식별 문자열 「{disc}」 코드에 없음 ({ev})")
            continue
        sid = _slug(f"{route}_{name}")
        if sid in seen:
            continue
        seen.add(sid)
        kept.append(Screen(id=sid, name=name, route=route,
                           kind=(item.get("kind") or "step"),
                           component_files=[ev], discriminator=disc))
    return kept, rejected


# --- 1. 화면 조사 (AI) -------------------------------------------------------

SURVEY_PROMPT = """"{project}" 프로젝트의 화면 **{screen}** 에 대한 사양을 작성하라.

독자는 **QA 담당자와 기획자**다. 이 문서를 들고 실제 화면을 열어 하나씩 대조한다.
따라서 **화면에 실제로 보이는 값**이 정확해야 한다.

## 절차
현재 작업 디렉토리의 **실제 코드**를 Grep/Read로 확인하라. 추측 금지.
관련 컴포넌트·API 라우트·미들웨어를 따라가며 읽어라.

## 절대 규칙
- 화면에 보이는 문구(제목·버튼·라벨·안내문·오류 메시지·플레이스홀더)는 **코드에 있는
  문자열 그대로** 적고, 그 문자열이 들어 있는 파일 경로를 `evidence_file`에 함께 적어라.
- **코드에서 확인하지 못한 것은 지어내지 말고 `unconfirmed` 배열에 적어라.** 이것은 정상적인
  답이며 감점이 아니다. 반대로 확인하지 않은 값을 적으면 문서 전체의 신뢰가 깨진다.
- `evidence_file`에 없는 문구를 적으면 그 항목은 **기계적으로 폐기되고 「미확인」으로 바뀐다.**
- 테스트 파일(`*.test.tsx`, `src/test/**`)은 근거로 쓸 수 없다.
- **선택지는 정의된 곳까지 따라가서 값을 전부 적어라.** 드롭다운·라디오의 선택지는 화면
  파일에 문자열로 없고 **상수 배열·라벨 모듈**(예: `labels.ts`)을 `map` 으로 그리는 경우가
  많다. import 를 따라가 실제 값을 읽고, `evidence_file` 에는 **그 값이 있는 파일**을 적어라.
  (실측 누락: 기간 `6ヶ月/12ヶ月/24ヶ月/36ヶ月`, 要介護度, 부담비율 `1割/2割/3割`)
- **문구를 `…` 로 줄이지 마라.** 길어도 원문 전체를 적는다. 단 원문 자체가 `…` 로 끝나면
  (`AI反映中…`) 그대로 적어라.
- 「」 안에는 **화면에 그대로 보이는 원문만** 넣어라. 한국어 설명이나 `(번호)` 같은 자리표시자를
  「」 안에 섞지 마라 — QA가 그 문자열로 화면을 검색한다.
- 구현 용어(테이블·컬럼·API 경로·환경변수·파일명)는 쓰지 마라. 단 **화면 경로**(`/login`)는 된다.
  이 금지는 `errors[].how`·`when_shown`·`proceed_condition` 같은 **설명 문장에도 똑같이** 적용된다
  (실측 누출: "저장(PUT /api/elderly/{{id}})이 400을 반환하면 …").
- **상태코드·기술적 원인을 쓰지 마라**(`401`, `400`, `role=alert` 등). 이용자에게 **보이는 결과**만
  적는다 — 예: "저장에 실패하면 입력란 아래에 오류 문구가 뜬다".
- 설명은 **한국어**, 화면 문구만 **원문(일본어) 그대로**.

## `next`(진행 선)의 `to` 는 **가리키는 화면만** 적어라
`to` 에는 아래 「같은 영역의 화면」 중 하나의 **이름**, 또는 `/elderly` 같은 **경로 하나만**
적는다. 설명·조건은 전부 `when` 에 적어라. `to` 에 서술문을 적으면 화면 전이도에서 그 이동은
**그려지지 않는다**(어느 화면인지 특정할 수 없기 때문). 화면이 바뀌지 않으면 그 항목은 빼라.

### 같은 영역의 화면
{screens}

## 범위 (이 밖은 적지 마라 — 미확인에도 적지 마라)
대상은 **화면 문구 · 입력 규칙 · 분기 · 오류 표시**다.
**디자인은 대상이 아니다** — 색상·배치·크기·여백·아이콘이나 로고의 유무·반응형/모바일
레이아웃·애니메이션·시각적 강조는 확인하지도 말고 `unconfirmed` 에도 적지 마라.
이것들을 미확인으로 나열하면 정작 QA가 봐야 할 미확인이 묻힌다.

`notes`(※ 비고)는 **QA가 화면만 봐서는 헷갈릴 규칙**만 적는다 — 예: 판정 순서, 같은 문구가
여러 원인에서 나오는 경우, 시간 제한. 화면에 그대로 보이는 사실을 다시 풀어쓰지 마라.
**중요한 순서로 최대 {max_notes}개.**

## 출력 (마커 사이 JSON만)
<<<SCREEN_JSON>>>
{{"when_shown": ["이 화면이 표시되는 경우 — 한 줄씩"],
  "elements": [{{"desc":"화면 제목","text_ja":"ログイン","evidence_file":"src/app/login/LoginClient.tsx"}},
               {{"desc":"이메일 입력란 라벨","text_ja":"メールアドレス","evidence_file":"..."}}],
  "inputs": [{{"name":"이메일","required":true,"constraint":"올바른 이메일 형식","evidence_file":"..."}}],
  "proceed_condition": "무엇을 채워야 진행 버튼이 활성화되는가",
  "next": [{{"when":"로그인 성공 + 온보딩 미완료","to":"/onboarding"}}],
  "errors": [{{"case":"비밀번호 불일치","text_ja":"ログインに失敗しました。","how":"오류 배너","evidence_file":"..."}}],
  "notes": ["이 화면에서 QA가 알아야 할 특이사항 — 한 줄씩"],
  "unconfirmed": ["코드에서 확인하지 못한 것 — 한 줄씩"]}}
<<<END_SCREEN_JSON>>>

`text_ja` 가 없는 요소(예: 아이콘, 구분선)는 `text_ja` 를 생략하고 `desc` 만 적어라.
"""


async def survey_screen(project_name: str, clone: str, screen: Screen,
                        siblings: Optional[List[Screen]] = None) -> Optional[dict]:
    """화면 하나를 조사해 구조화 JSON을 받는다. 실패하면 None.

    `siblings` = 같은 영역의 화면들. 진행 선(`next.to`)이 그 이름을 가리키게 하려고 넘긴다 —
    안 넘기면 조사가 `to` 에 서술문을 적고, 화면 전이도가 그 이동을 그리지 못한다.
    """
    others = [s for s in (siblings or []) if s.id != screen.id]
    try:
        text = await claude_service._run_claude(
            SURVEY_PROMPT.format(
                project=project_name, screen=screen.label(), max_notes=MAX_NOTES,
                screens=("\n".join(f"- {s.name} (`{s.route}`)" for s in others)
                         or "- (이 영역에는 다른 화면이 없다)"),
            ),
            model=SURVEY_MODEL, cwd=clone,
        )
        m = re.search(r"<<<SCREEN_JSON>>>(.*?)<<<END_SCREEN_JSON>>>", text or "", re.S)
        if not m:
            logger.warning("[SpecScreen] '%s': 응답을 해석할 수 없음 (head=%r)",
                           screen.id, (text or "")[:100])
            return None
        data = json.loads(m.group(1).strip())
        if not isinstance(data, dict):
            return None
        return data
    except Exception as e:  # noqa: BLE001 — 화면 하나의 실패가 전체를 죽이지 않는다
        logger.warning("[SpecScreen] '%s' 조사 실패: %s", screen.id, e)
        return None


# --- 2. 게이트 (결정적, AI 없음) ---------------------------------------------

def is_evidence_file(rel_path: str) -> bool:
    """근거로 쓸 수 있는 운영 소스인가 (테스트·문서는 불가).

    테스트 파일은 낡은 값을 그대로 단언할 수 있어 아무것도 증명하지 못한다.
    """
    p = "/" + (rel_path or "").replace("\\", "/").lstrip("/")
    if any(part in p for part in _NON_EVIDENCE_PARTS):
        return False
    return not p.endswith(_NON_EVIDENCE_SUFFIXES)


def _read_evidence(clone_root: str, rel_path: str, cache: Dict[str, Optional[str]]) -> Optional[str]:
    """근거 파일 내용을 읽어 캐시한다. 없거나 근거로 못 쓰면 None."""
    if rel_path in cache:
        return cache[rel_path]
    content = None
    if rel_path and is_evidence_file(rel_path):
        target = (Path(clone_root) / rel_path).resolve()
        root = Path(clone_root).resolve()
        # 경로 탈출 방지 — 모델이 `../../etc/passwd` 같은 값을 낼 수 있다.
        if str(target).startswith(str(root)) and target.is_file():
            try:
                content = target.read_text(encoding="utf-8", errors="replace")[:MAX_EVIDENCE_BYTES]
            except OSError:
                content = None
    cache[rel_path] = content
    return content


def _quoted_fields(item: dict) -> List[str]:
    return [k for k in item if k.endswith(_QUOTED_SUFFIX) and isinstance(item.get(k), str)]


# --- 템플릿 리터럴 -----------------------------------------------------------
#
# 화면 문구의 7%(실측: 1,877개 중 132개)는 값이 끼워넣어지는 템플릿이다.
#
#     코드      `再送（${cooldown}秒後に可能）`
#     화면      再送（60秒後に可能）
#
# 문자열 포함 검사만으로는 이 둘이 절대 만나지 않는다. 그래서 조사가 화면에서 본 값을
# 정확히 적어도 게이트가 폐기했다 — **옳게 거부한 것이 아니라 옳은 값을 거부한 것**이다
# (실측: `再送（60秒後に可能）`). 케어플랜 화면 제목처럼 QA가 반드시 볼 문구도 여기 걸린다.
#
# 그래서 `${...}` 를 와일드카드로 두고 **패턴이 코드에 실존하는지**로 판정한다. 채택하되
# 문서에는 자리표시자 형태로 적는다 — 우리가 검증한 것은 패턴이지 구체적인 숫자가 아니므로,
# `60` 이라고 단정해 적으면 검증하지 않은 값을 문서에 넣는 셈이 된다.

_BACKTICK_LITERAL = re.compile(r"`([^`\n]{1,160})`")
_TEMPLATE_EXPR = re.compile(r"\$\{[^{}]*\}")
_PLACEHOLDER = "{…}"


def display_form(raw: str) -> str:
    """코드의 템플릿 리터럴을 문서 표기로. `再送（${cooldown}秒後に可能）` → `再送（{…}秒後に可能）`"""
    return _TEMPLATE_EXPR.sub(_PLACEHOLDER, raw or "")


def template_match(value: str, code: str) -> Optional[str]:
    """`value` 가 `code` 안의 템플릿 리터럴로 설명되면 그 문서 표기를 돌려준다.

    구체값(`再送（60秒後に可能）`)과 자리표시자 표기(`再送（{…}秒後に可能）`) 둘 다 받는다.
    """
    if not value or not code:
        return None
    for raw in _BACKTICK_LITERAL.findall(code):
        if "${" not in raw or not _JP_CHAR.search(raw):
            continue
        parts = _TEMPLATE_EXPR.split(raw)
        if len(parts) < 2:
            continue
        pattern = ".+?".join(re.escape(p) for p in parts)
        try:
            if re.fullmatch(pattern, value, re.S):
                return display_form(raw)
        except re.error:
            continue
    return None


_ELLIPSIS_TAIL = re.compile(r"(?:…|\.\.\.)\s*$")


def expand_truncated(value: str, corpus: set) -> Optional[str]:
    """`「サービスエラー…」` 처럼 **줄여 적은 인용**을 원문으로 되살린다. 결정적.

    지시서 2-2는 안내문·오류 문구를 "省略しない"고 요구한다. 그런데 조사는 긴 문구를
    `…` 로 줄여 적는 일이 있고(실측 19건), QA는 그 문구로 화면을 검색하다 실패한다.
    ⚠️ **말줄임표가 원문인 경우도 많다**(`AI反映中…`, `読み込み中…`) — 그래서 일괄 치환은
    안 되고, `…` 를 뗀 앞부분으로 시작하는 실제 문구가 **딱 하나일 때만** 되살린다.
    후보가 여럿이면 어느 것인지 알 수 없으므로 손대지 않는다.
    """
    v = (value or "").strip()
    if not v or not _ELLIPSIS_TAIL.search(v):
        return None
    if v in corpus:                       # 말줄임표까지가 원문이다 — 손대지 않는다
        return None
    prefix = _ELLIPSIS_TAIL.sub("", v).strip()
    if len(prefix) < 4:                   # 너무 짧으면 아무거나 걸린다
        return None
    hits = {c for c in corpus if c.startswith(prefix) and c != prefix}
    return hits.pop() if len(hits) == 1 else None


def _screen_corpus(spec: dict, clone_root: str) -> set:
    """이 화면의 근거 파일들에서 뽑은 화면 문구 후보(인용 복원·대조용)."""
    corpus: set = set()
    files = {(it.get("evidence_file") or "").strip()
             for key in ("elements", "inputs", "errors")
             for it in (spec.get(key) or []) if isinstance(it, dict)}
    for f in files:
        if f:
            corpus |= code_literals(clone_root, f)
    return corpus


_PROSE_KEYS = ("when_shown", "notes", "unconfirmed")


def restore_prose_quotes(spec: dict, corpus: set) -> Tuple[dict, int]:
    """산문 필드(※비고·표시 조건·오류 표시방법 등)의 줄인 인용을 원문으로 되살린다.

    이 필드들은 문구 대조 게이트의 대상이 아니다(자유 서술이므로). 그래서 절단된 인용이
    그대로 문서에 실렸다 — QA가 화면에서 못 찾는 값이다. 값을 **지어내지는 않고**, 코드에
    실재하는 문구로 되살릴 수 있을 때만 바꾼다.
    """
    if not corpus:
        return spec, 0
    fixed = 0

    def fix_text(t: str) -> str:
        nonlocal fixed
        def one(m):
            nonlocal fixed
            full = expand_truncated(m.group(1), corpus)
            if full:
                fixed += 1
                return f"「{full}」"
            return m.group(0)
        return _QUOTED_RE.sub(one, t or "")

    for key in _PROSE_KEYS:
        items = spec.get(key)
        if isinstance(items, list):
            spec[key] = [fix_text(i) if isinstance(i, str) else i for i in items]
    if isinstance(spec.get("proceed_condition"), str):
        spec["proceed_condition"] = fix_text(spec["proceed_condition"])
    for n in (spec.get("next") or []):
        if isinstance(n, dict) and isinstance(n.get("when"), str):
            n["when"] = fix_text(n["when"])
    for e in (spec.get("errors") or []):
        if isinstance(e, dict) and isinstance(e.get("how"), str):
            e["how"] = fix_text(e["how"])
    return spec, fixed


def gate_screen(spec: dict, clone_root: str) -> Tuple[dict, List[str]]:
    """조사 JSON을 코드로 판정한다. (게이트 통과본, 탈락 사유 — 로그용)

    인용된 화면 문구가 근거 파일에 **문자열로 실존**해야 채택한다. 탈락한 항목은
    **버리지 않고** 문구만 지운 뒤 「미확인」으로 남긴다 — 작업지시서 B-8의 요구이자,
    조용히 사라지면 QA가 "이 화면엔 그런 게 없다"로 오해하기 때문이다.

    ⚠️ **탈락한 문구 자체는 문서에 절대 넣지 않는다.** 문서의 「미확인」에는 *무엇이*
    미확인인지만 적고, 모델이 제시했던 값과 근거는 반환값(로그)으로만 흘린다. QA는 이
    문서를 화면과 대조하므로, 확인 못 한 값이 「미확인」 딱지를 달고 인쇄되면 그 값이
    그럴듯한 후보로 세탁된다 — 기준 샘플이 저지른 오기재와 같은 종류의 사고다.
    """
    out = json.loads(json.dumps(spec))          # 원본 불변
    cache: Dict[str, Optional[str]] = {}
    demoted: List[str] = []                     # 로그용(값 포함)
    unconfirmed_doc: List[str] = []             # 문서용(값 제외)

    for list_key in ("elements", "inputs", "errors"):
        items = out.get(list_key)
        if not isinstance(items, list):
            out[list_key] = []
            continue
        kept = []
        for item in items[:MAX_ELEMENTS]:
            if not isinstance(item, dict):
                continue
            ok = True
            for fld in _quoted_fields(item):
                value = (item.get(fld) or "").strip()
                if not value:
                    continue
                code = _read_evidence(clone_root, item.get("evidence_file") or "", cache)
                verified = code is not None and value in code
                if verified and _TEMPLATE_EXPR.search(value):
                    # 코드의 템플릿 원문을 그대로 베껴 오면 문자열 검사는 통과한다. 그대로 두면
                    # QA 문서에 `${PASSWORD_MIN_LENGTH}` 가 인쇄된다 — 화면에 그런 글자는 없고,
                    # 구현 식별자를 본문에 내보내지 않는다는 규칙에도 어긋난다(실측 2건).
                    item[fld] = value = display_form(value)
                if code is not None and not verified:
                    # 값이 끼워넣어지는 문구는 문자열 포함 검사로 만날 수 없다 — 패턴으로 판정하고
                    # 문서에는 자리표시자 표기로 적는다(우리가 검증한 것은 패턴이므로).
                    shaped = template_match(value, code)
                    if shaped:
                        item[fld] = shaped
                        verified = True
                if code is not None and not verified:
                    # 「…」 로 줄여 적은 인용은 원문으로 되살린다(지시서 2-2 "省略しない").
                    full = expand_truncated(
                        value, code_literals(clone_root, item.get("evidence_file") or ""))
                    if full:
                        item[fld] = value = full
                        verified = True
                if not verified:
                    what = (item.get("desc") or item.get("case")
                            or item.get("name") or list_key)
                    reason = ("근거 파일 없음/사용 불가" if code is None else "코드에 해당 문구 없음")
                    demoted.append(                       # 로그: 값·근거까지 남긴다
                        f"{what} — 문구 「{value}」 {reason}"
                        f" (제시된 근거: {item.get('evidence_file') or '없음'})"
                    )
                    unconfirmed_doc.append(               # 문서: 값은 넣지 않는다
                        f"{what} — 화면 문구를 코드에서 확인하지 못함"
                    )
                    item.pop(fld, None)          # 문구만 제거하고 항목 자체는 살린다
                    ok = False
            kept.append(item)
        out[list_key] = kept

    notes = [n for n in (out.get("notes") or []) if isinstance(n, str)]
    out["notes"] = notes[:MAX_NOTES]            # 프롬프트가 아니라 코드가 자른다

    unconfirmed = [u for u in (out.get("unconfirmed") or []) if isinstance(u, str)]
    # 재게이트가 반복돼도 같은 사유가 쌓이지 않게 한다(캐시된 스펙을 매 생성마다 다시 판정한다).
    seen_u = set()
    out["unconfirmed"] = [u for u in (unconfirmed + unconfirmed_doc)
                          if not (u in seen_u or seen_u.add(u))]

    # 산문 필드의 줄인 인용도 되살린다 — 여긴 문구 대조 대상이 아니라 그동안 절단된 채 실렸다.
    out, _restored = restore_prose_quotes(out, _screen_corpus(out, clone_root))
    return out, demoted


# --- 2b. 커버리지 (결정적, AI 없음) ------------------------------------------
#
# 게이트는 **지어낸 값**을 막지만 **빠뜨린 값**은 못 막는다. 그리고 조사는 실행마다 결과가
# 흔들린다 — 같은 화면을 두 번 돌렸더니 `メール認証が必要です。`·`ログインに失敗しました。`
# 두 문구가 2차에서 사라졌다(1차에는 있었다). 수동 갱신 때마다 QA용 문구가 조용히 빠지는
# 셈이므로, 정확성(게이트)과 짝을 이루는 **완전성 지표**가 필요하다.
#
# 방법은 게이트를 뒤집는 것이다: 근거 파일에서 화면 문구 후보를 기계적으로 뽑아, 사양서가
# 그중 무엇을 담지 않았는지 센다. ⚠️ 여기서 나온 누락은 **자동으로 문서에 넣지 않는다** —
# 로그 문자열·주석처럼 화면에 안 보이는 것도 섞이므로, 사람이나 후속 조사가 판정할 신호다.

_JP_CHAR = re.compile(r"[ぁ-んァ-ヶ一-龯]")
_QUOTED_LITERAL = re.compile(r"""['"`]([^'"`\n]{1,80})['"`]""")
_JSX_TEXT = re.compile(r">([^<>{}\n]{1,80})<")


def code_literals(clone_root: str, rel_path: str) -> set:
    """운영 소스에서 화면에 보일 법한 문구 후보를 뽑는다(따옴표 리터럴 + JSX 텍스트)."""
    cache: Dict[str, Optional[str]] = {}
    code = _read_evidence(clone_root, rel_path, cache)
    if not code:
        return set()
    found = set()
    for pattern in (_QUOTED_LITERAL, _JSX_TEXT):
        for m in pattern.findall(code):
            s = m.strip()
            if s and _JP_CHAR.search(s):
                # 템플릿은 문서에 자리표시자 표기로 실리므로, 코드 쪽도 같은 표기로 맞춘다.
                # 안 그러면 문서에 제대로 실은 문구가 영원히 '누락'으로 집계된다.
                found.add(display_form(s))
    return found


def reported_literals(spec: dict) -> set:
    """사양서가 실제로 담은 화면 문구."""
    out = set()
    for key in ("elements", "inputs", "errors"):
        for item in (spec.get(key) or []):
            if isinstance(item, dict):
                for fld in _quoted_fields(item):
                    v = (item.get(fld) or "").strip()
                    if v:
                        out.add(v)
    return out


def coverage(spec: dict, clone_root: str, evidence_files: Optional[List[str]] = None) -> dict:
    """이 화면의 근거 파일에 있는 문구 중 사양서가 담지 못한 것을 센다.

    반환: {"available", "reported", "missing": [...], "ratio"}
    """
    files = evidence_files if evidence_files is not None else verified_evidence_files(spec)
    available = set()
    for f in files:
        available |= code_literals(clone_root, f)
    reported = reported_literals(spec)
    missing = sorted(available - reported)
    return {
        "available": len(available),
        "reported": len(available & reported),
        "missing": missing,
        "ratio": (len(available & reported) / len(available)) if available else 1.0,
    }


# --- 2c. 커버리지 보정 패스 (AI, 게이트 재적용) -------------------------------

MAX_REMEDIATE_LITERALS = 40      # 한 번에 되묻는 문구 수 상한

REMEDIATE_PROMPT = """"{project}" 프로젝트 화면 **{screen}** 의 사양서를 점검한다.

아래 문구들은 이 화면의 근거 코드에 **실제로 들어 있는데 사양서에는 빠져 있다.**
각각에 대해 판단하라.

## 판단 기준
- **화면에 보이는 것**(제목·라벨·버튼·안내문·오류 메시지·플레이스홀더·상태 표시)이면
  → `additions` 에 넣어라. 어느 항목인지(`elements`/`errors`/`inputs`)와 무엇인지 설명을 붙인다.
- **이용자에게 안 보이는 것**(서버 내부 오류 응답, 로그 문구, 개발용 문자열, 다른 화면의
  문구)이면 → `additions` 에 넣지 마라. 억지로 채우지 마라.

현재 작업 디렉토리의 실제 코드를 Grep/Read로 확인해서 판단하라. 추측 금지.
`evidence_file` 에는 그 문구가 실제로 들어 있는 파일을 적어라 — 없는 값을 적으면 폐기된다.
설명은 한국어, 문구는 원문 그대로.

## 빠진 문구
{literals}

## 출력 (마커 사이 JSON만)
<<<ADD_JSON>>>
{{"additions": [
  {{"target":"elements","desc":"재발송 버튼(쿨다운 중)","text_ja":"再送（60秒後に可能）","evidence_file":"src/..."}},
  {{"target":"errors","case":"인증 실패","text_ja":"...","how":"오류 배너","evidence_file":"src/..."}}
]}}
<<<END_ADD_JSON>>>
"""


async def remediate_screen(project_name: str, clone: str, screen: Screen,
                           spec: dict) -> Tuple[dict, dict]:
    """커버리지가 짚어낸 누락 문구를 되물어 채운다. (보정된 spec, 보정 리포트)

    **자동 삽입하지 않는다.** 기계 추출한 누락 목록에는 API 내부 오류·로그 문구처럼 화면에
    안 보이는 것이 섞여 있다. 그래서 모델이 "화면에 보이는가"를 판정하고, 그 답을 다시
    게이트에 걸어 근거 없는 값은 폐기한다 — 판정은 모델, 채택은 코드라는 원칙 그대로다.
    """
    before = coverage(spec, clone)
    report = {"before": before["ratio"], "after": before["ratio"], "added": 0,
              "missing_before": len(before["missing"])}
    if not before["missing"]:
        return spec, report
    try:
        text = await claude_service._run_claude(
            REMEDIATE_PROMPT.format(
                project=project_name, screen=screen.label(),
                literals="\n".join(f"- {m}" for m in before["missing"][:MAX_REMEDIATE_LITERALS]),
            ),
            model=SURVEY_MODEL, cwd=clone,
        )
        m = re.search(r"<<<ADD_JSON>>>(.*?)<<<END_ADD_JSON>>>", text or "", re.S)
        if not m:
            logger.warning("[SpecScreen] 보정 '%s': 응답 해석 불가", screen.id)
            return spec, report
        additions = (json.loads(m.group(1).strip()) or {}).get("additions") or []
    except Exception as e:  # noqa: BLE001 — 보정 실패가 이미 만든 사양을 망치지 않는다
        logger.warning("[SpecScreen] 보정 '%s' 실패: %s", screen.id, e)
        return spec, report

    merged = json.loads(json.dumps(spec))
    already = reported_literals(spec)
    added = 0
    for item in additions:
        if not isinstance(item, dict):
            continue
        target = item.pop("target", "elements")
        if target not in ("elements", "inputs", "errors"):
            target = "elements"
        value = next((item[f] for f in _quoted_fields(item)), "").strip()
        if not value or value in already:        # 이미 실린 문구는 중복 추가하지 않는다
            continue
        merged.setdefault(target, []).append(item)
        already.add(value)
        added += 1

    if not added:
        return spec, report
    merged, demoted = gate_screen(merged, clone)  # 보정분도 반드시 다시 판정한다
    after = coverage(merged, clone)
    report.update({"after": after["ratio"], "added": added, "rejected": len(demoted)})
    return merged, report


# --- 3a. Part A: 화면 맵 (결정적, AI 없음) ------------------------------------
#
# 전이도를 모델에게 그리게 하면 화면별 사양과 어긋날 수 있다. 각 화면 사양의 `next`
# (진행 선)가 이미 게이트를 통과한 사실이므로, 맵은 **그것을 모아 그리기만 한다.**
# 그러면 "3-2의 화살표"와 "3-4의 진행 선"이 원리적으로 불일치할 수 없다.

_MERMAID_UNSAFE = re.compile(r'["\n\r]')

# mermaid flowchart 라벨(`["..."]`) 안에서 **따옴표 안이라도** 파싱을 깨뜨리는 문자들.
# mermaid 11.x 는 이들에서 "Syntax error in text" 를 낸다: 대괄호=노드 모양,
# 중괄호=서브그래프, 백틱/샵/파이프/꺾쇠=마크다운·엣지 라벨 문법과 충돌.
# 라벨은 시각용 짧은 텍스트라 전각/제거로 바꿔도 가독성이 유지된다 —
# 원문 값(대괄호·자리표시자 등)은 **산문 화살표 스텝에 raw 로 그대로** 남는다.
# ⚠️ `_mm` 은 mermaid 라벨에서만 쓰인다(노드·엣지). 산문 렌더에는 안 쓰이므로
#    이 치환이 문서 인용문을 건드리지 않는다.
_MM_LABEL_SAFE = str.maketrans({
    "(": "［", ")": "］",   # 기존
    "[": "［", "]": "］",   # /elderly/[id] 같은 동적 라우트 세그먼트
    "{": "｛", "}": "｝",   # {…} 자리표시자
    "<": "＜", ">": "＞",
    "|": "／",             # 엣지 라벨 구분자와 충돌
    "#": "＃",             # mermaid HTML 엔티티(#nnn;) 문법과 충돌 가능
    "`": None,             # 라벨에 샌 마크다운 백틱 — 제거
})


def _mm(text: str, limit: int = 40) -> str:
    """mermaid 라벨용으로 안전하게 — 파싱을 깨뜨리는 문자를 전각/제거로 치환한다."""
    t = _MERMAID_UNSAFE.sub(" ", (text or "").strip())
    t = t.translate(_MM_LABEL_SAFE)
    return (t[:limit] + "…") if len(t) > limit else t


# 동적 세그먼트는 코드에선 `[id]`, 사양서 서술에선 `{id}`·`123` 등으로 나타난다 — 셋 다 잡는다.
_ROUTE_IN_TEXT = re.compile(r"(/[a-z0-9\-]+(?:/[a-z0-9\-\[\]{}]+)*)")
_DYN_SEG = re.compile(r"^(?:\[.+\]|\{.+\})$")


def _route_regex(route: str) -> "re.Pattern":
    """`/elderly/[id]` → `^/elderly/[^/]+$`. 동적 세그먼트를 자리표시자로 본다."""
    segs = [s for s in (route or "").strip("/").split("/") if s]
    if not segs:
        return re.compile(r"^/$")
    body = "/".join("[^/]+" if _DYN_SEG.match(s) else re.escape(s) for s in segs)
    return re.compile("^/" + body + "$")


def resolve_route_area(path: str, route_area: Dict[str, str]) -> Optional[str]:
    """경로 문자열이 어느 기능영역인지. 동적 라우트도 맞춘다.

    ⚠️ 정확 일치만 보면 **파라미터 경로가 통째로 탈락한다** — 검수 실측: 전역 화면 맵의
    이동 85개 중 79개가 「세션 만료」뿐이고 「詳細を見る → /elderly/{id}」 같은 정상 동선이
    한 건도 그려지지 않았다(사양서 본문에는 있는데 맵에만 없어 서로 모순됐다).
    """
    if not path:
        return None
    head = path.split("?")[0].rstrip("/") or "/"
    if head in route_area:
        return route_area[head]
    for route, area in route_area.items():
        if _route_regex(route).match(head):
            return area
    return None
_NO_MOVE = ("이동 없음", "머무", "그대로", "전환되지")

# 전이도에서 빼고 문장으로 한 번만 쓰는 이동. 실측(인증·온보딩 13화면): 화살표 28개 중
# 주요 진행 이동은 12개뿐이고, 되돌아가기 12개 + 세션 만료 4개가 같은 말을 반복하며
# 그림을 헤어볼로 만들었다. 이들은 화면마다 반복되는 **공통 규칙**이라 한 줄로 적는 편이
# 정확하고 읽힌다. 개별 조건은 3-4 진행 선에 그대로 남아 있으므로 정보는 사라지지 않는다.
# (형식은 작업지시서가 정하지 않았다 — "일람 + 전이도"라고만 되어 있다.)
_EDGE_BACK = ("戻る", "ログインへ", "ログイン」 링크", "돌아", "취소")
_EDGE_EXPIRED = ("세션", "인증이 만료", "로그인 상태", "401", "무효")


def edge_class(when: str) -> str:
    """이동을 그림에 그릴 것(main)과 문장으로 요약할 것(back/expired)으로 나눈다."""
    w = when or ""
    if any(k in w for k in _EDGE_EXPIRED):
        return "expired"
    if any(k in w for k in _EDGE_BACK):
        return "back"
    return "main"


def _resolve_target(to: str, by_route: Dict[str, Optional[str]],
                    by_name: Dict[str, str], ext: dict) -> Optional[str]:
    """`next[].to` 를 다이어그램 노드로 옮긴다. 특정 못 하면 None(그리지 않는다).

    조사가 `to` 에 깔끔한 경로 대신 서술문을 적어 오는 일이 잦다
    (`"/signup 의 확인 코드 입력 단계 — 화면이 그 자리에서 바뀌고…"`). 그걸 그대로
    노드로 만들면 영역 안 화면이 외부 노드로 튀어나와 전이도가 못 쓰게 된다(실측: 외부
    노드 15개). **모호하면 그리지 않는다** — 그 이동은 3-4 진행 선에 문장으로 남아 있으니
    정보가 사라지지 않고, 다이어그램에는 확실한 것만 들어간다.
    """
    if any(k in to for k in _NO_MOVE):          # 애초에 화면 이동이 아니다
        return None
    for name, node in by_name.items():          # 화면 이름을 직접 가리킨 경우
        if name and name in to:
            return node
    routes = _ROUTE_IN_TEXT.findall(to)
    if not routes:
        return None
    head = routes[0].split("?")[0]
    if head in by_route:
        return by_route[head]                   # None이면 같은 라우트에 화면이 여럿 → 모호
    if to.startswith("/"):                      # 영역 밖의 깔끔한 경로만 외부 노드로
        return ext.setdefault(head, f"X{len(ext)}")
    return None


def map_edge_stats(pairs: List[Tuple[Screen, dict]]) -> Tuple[int, int]:
    """(그릴 수 있는 이동, 전체 이동). 낮으면 전이도가 **불완전**하다는 뜻이다.

    특정 못 하는 이동을 그리지 않기로 한 순간, 전이도는 조용히 반쪽이 될 수 있다 — 실측:
    전진 이동의 `to` 가 전부 서술문이라 되돌아가는 화살표만 남아 "모든 길이 로그인으로
    간다"는 잘못된 그림이 나왔다. 빠진 그림은 틀린 그림보다 낫지만, **모르고 쓰는 것**은
    둘 다보다 나쁘다. 그래서 비율을 재서 드러낸다.
    """
    by_route: Dict[str, Optional[str]] = {}
    for sc, _ in pairs:
        key = sc.route.split("?")[0]
        by_route[key] = None if key in by_route else f"S{id(sc)}"
    by_name = {sc.name: f"S{id(sc)}" for sc, _ in pairs}
    ext: dict = {}
    resolved = total = 0
    for _, spec in pairs:
        for n in (spec.get("next") or []):
            if not isinstance(n, dict) or not (n.get("to") or "").strip():
                continue
            total += 1
            if _resolve_target(n["to"].strip(), by_route, by_name, ext) is not None:
                resolved += 1
    return resolved, total


def render_screen_map(pairs: List[Tuple[Screen, dict]],
                      title: str = "## 화면 맵", sub: str = "###") -> str:
    """화면 맵 — 등장 화면 표 + 전이도. 전부 화면 사양에서 기계적으로 만든다.

    영역별(Part B)로 호출되므로 제목·소제목 레벨을 인자로 받는다. mermaid 노드 id는
    호출마다 새로 붙으므로 영역별 다이어그램이 서로 충돌하지 않는다.
    """
    L = [title, "", f"{sub} 등장하는 화면", "",
         "| 화면 | 경로 | 종류 |", "|---|---|---|"]
    kind_ko = {"page": "페이지", "step": "단계 화면", "modal": "모달"}
    node_of = {}
    for i, (sc, _) in enumerate(pairs):
        L.append(f"| {sc.name} | `{sc.route}` | {kind_ko.get(sc.kind, sc.kind)} |")
        node_of[sc.id] = f"S{i}"

    # 라우트 → 노드. 같은 라우트에 화면이 여럿이면 어느 화면인지 특정할 수 없다(모호).
    by_route: Dict[str, Optional[str]] = {}
    for sc, _ in pairs:
        key = sc.route.split("?")[0]
        by_route[key] = None if key in by_route else node_of[sc.id]   # 2개 이상 → None(모호)
    by_name = {sc.name: node_of[sc.id] for sc, _ in pairs}

    L += ["", f"{sub} 화면 전이도", "", "```mermaid", "flowchart TD"]
    for sc, _ in pairs:
        L.append(f'  {node_of[sc.id]}["{_mm(sc.name)}"]')

    ext, edges = {}, []
    folded = {"back": 0, "expired": 0}
    for sc, spec in pairs:
        for n in (spec.get("next") or []):
            if not isinstance(n, dict):
                continue
            to = (n.get("to") or "").strip()
            when = (n.get("when") or "").strip()
            if not to:
                continue
            target = _resolve_target(to, by_route, by_name, ext)
            if target is None:
                continue          # 특정 못 하는 이동은 그리지 않는다 — 3-4 진행 선에 그대로 있다
            kind = edge_class(when)
            if kind != "main":    # 화면마다 반복되는 공통 규칙 — 아래에 문장으로 한 번만 쓴다
                folded[kind] += 1
                continue
            edges.append(f'  {node_of[sc.id]} -->|"{_mm(when, 28)}"| {target}')
    for to, nid in ext.items():
        L.append(f'  {nid}(["{_mm(to)}"])')
    L += list(dict.fromkeys(edges))             # 중복 화살표 제거, 순서 유지
    L += ["```", ""]
    if folded["back"]:
        L.append(f"- 각 화면의 「戻る」·「ログインへ戻る」 계열 버튼은 직전 화면 또는 로그인 화면으로"
                 f" 되돌아갑니다. 화면별 조건은 「화면별 사양」의 진행 선에 적혀 있습니다."
                 f" ({folded['back']}건, 위 그림에서는 생략)")
    if folded["expired"]:
        L.append(f"- 로그인이 필요한 화면에서 세션이 만료되면 로그인 화면으로 이동합니다."
                 f" ({folded['expired']}건, 위 그림에서는 생략)")
    if folded["back"] or folded["expired"]:
        L.append("")
    return "\n".join(L)


# --- 3b. Part A: 대표 플로우 (AI, 검증된 문구 집합으로 게이트) -----------------

FLOWS_PROMPT = """"{project}" 의 **{area}** 영역에 대해 이용자의 **대표 플로우**를 작성하라.

독자는 QA 담당자와 기획자다. 이 문서를 들고 화면을 열어 그대로 따라간다.

## 형식
- **정상 플로우**와 **예외·실패·재개 플로우**를 **반드시 분리**하라. 한 줄기에 섞지 마라.
- 각 플로우 = 짧은 제목(어떤 사람이 어느 길로 가는가) + **화살표 스텝 한 줄기**.
- 스텝에는 화면 경로(`/login`)와 버튼 문구를 넣어도 된다. API 경로·내부 용어는 금지.

## 절대 규칙
- 화면 문구는 **아래 「사용 가능한 화면 문구」 목록에 있는 것만** 「」로 인용하라.
  목록에 없는 문구를 쓰면 그 플로우는 **통째로 폐기된다.**
- 아래 화면 목록에 없는 화면을 지어내지 마라.

## 화면 목록
{screens}

## 사용 가능한 화면 문구
{literals}

## 출력 (마커 사이 JSON만)
<<<FLOWS_JSON>>>
{{"normal": [{{"title":"이메일 신규 가입 플로우",
              "steps":["/login","「新規登録」 클릭","/signup","이메일·비밀번호 입력"]}}],
  "exception": [{{"title":"이메일 미인증 상태로 로그인 시도 (실패)",
                 "steps":["/login","이메일·비밀번호 입력","「ログイン」 클릭","미인증 오류 표시"]}}]}}
<<<END_FLOWS_JSON>>>
"""


def _normalize_quote(q: str) -> str:
    """인용에서 딸려 나온 괄호 조각을 떼어낸다.

    화면 문구 **자체가** 「」를 품는 일이 흔하다(`まだケアマネジャーが登録されていません。
    「追加」から登録してください。`). 그걸 다시 「」로 인용하면 중첩이 되어, 단순 정규식은
    바깥 여는 괄호부터 **안쪽 닫는 괄호까지**를 한 덩어리로 집는다 — 실재하는 문구인데도
    집힌 조각은 어느 문구와도 같지 않다.
    """
    return (q or "").strip().strip("「」").strip()


def quote_verified(q: str, allowed: set) -> bool:
    """인용 문구가 **검증된 화면 문구 안에 실재하는가**.

    완전 일치만 요구하면 위 중첩 조각과, 긴 문구의 일부만 인용한 정상적인 서술이 전부
    탈락한다(실측: 영역 요약 6건 중 5건이 이 이유로 폐기됐고, 전부 코드에 있는 문구였다).
    게이트의 목적은 "지어낸 화면 문구를 막는 것"이므로, **검증된 문구의 부분 문자열**이면
    통과시킨다 — 그 글자는 어쨌든 코드에서 온 것이다. 여러 문구를 이어 붙인 것은 통과하지
    못한다(부분 문자열 판정은 문구 하나 안에서만 한다).
    """
    n = _normalize_quote(q)
    if not n:
        return True
    if n in allowed:
        return True
    return any(n in lit for lit in allowed)


def gate_flows(flows: dict, allowed: set) -> Tuple[dict, List[str]]:
    """플로우가 인용한 문구가 전부 검증된 집합 안에 있는지 본다. (채택, 폐기 사유)

    화면 사양의 문구는 이미 코드 대조를 통과했으므로, 여기서는 **그 집합 안인지**만 보면
    된다(코드를 다시 읽지 않는다). 폐기는 **플로우 단위** — 한 줄기가 틀렸다고 나머지
    멀쩡한 플로우까지 버리면 문서가 통째로 비어버린다.
    """
    out, rejected = {"normal": [], "exception": []}, []
    for bucket in ("normal", "exception"):
        for flow in (flows.get(bucket) or []):
            if not isinstance(flow, dict):
                continue
            steps = [s for s in (flow.get("steps") or []) if isinstance(s, str)]
            title = (flow.get("title") or "").strip()
            if not steps or not title:
                continue
            quoted = {q for s in steps for q in _QUOTED_RE.findall(s)}
            missing = sorted(q for q in quoted if not quote_verified(q, allowed))
            if missing:
                rejected.append(f"{title} — 검증되지 않은 문구 {missing[:3]}")
                continue
            out[bucket].append({"title": title, "steps": steps})
    return out, rejected


_QUOTED_RE = re.compile(r"「([^」]+)」")


async def build_flows(project_name: str, clone: str, area: str,
                      pairs: List[Tuple[Screen, dict]]) -> Tuple[dict, List[str]]:
    """영역의 대표 플로우를 만든다. 실패하면 빈 결과(문서는 그만큼 비지만 거짓은 없다)."""
    allowed = set()
    for _, spec in pairs:
        allowed |= reported_literals(spec)
    screens = "\n".join(f"- {sc.name} (`{sc.route}`)" for sc, _ in pairs)
    literals = "\n".join(f"- {t}" for t in sorted(allowed))
    try:
        text = await claude_service._run_claude(
            FLOWS_PROMPT.format(project=project_name, area=area,
                                screens=screens, literals=literals),
            model=SURVEY_MODEL, cwd=clone,
        )
        m = re.search(r"<<<FLOWS_JSON>>>(.*?)<<<END_FLOWS_JSON>>>", text or "", re.S)
        if not m:
            logger.warning("[SpecScreen] 플로우 '%s': 응답 해석 불가", area)
            return {"normal": [], "exception": []}, []
        return gate_flows(json.loads(m.group(1).strip()) or {}, allowed)
    except Exception as e:  # noqa: BLE001
        logger.warning("[SpecScreen] 플로우 '%s' 실패: %s", area, e)
        return {"normal": [], "exception": []}, []


def render_flows(flows: dict, title: str = "## 대표 플로우", sub: str = "###",
                 prefix: str = "") -> str:
    """대표 플로우 — 화살표 스텝 + 같은 내용의 mermaid 다이어그램 병기.

    작업지시서 2-6: 정상 플로우와 예외·실패·재개 플로우를 **반드시 분리**한다.
    `prefix` 는 mermaid 노드 id 접두사 — 한 문서에 여러 영역의 플로우가 실리므로
    영역마다 달라야 id가 충돌하지 않는다.
    """
    L = [title, ""]
    if not (flows.get("normal") or flows.get("exception")):
        return "\n".join(L + ["(대표 플로우를 작성하지 못했습니다 — 미확인)", ""])
    for bucket, heading in (("normal", f"{sub} 정상 플로우"),
                            ("exception", f"{sub} 예외·실패·재개 플로우")):
        items = flows.get(bucket) or []
        if not items:
            continue
        L += [heading, ""]
        for i, flow in enumerate(items, 1):
            L += [f"**{i}. {flow['title']}**", "", "```"]
            L += [("→ " + s) if n else s for n, s in enumerate(flow["steps"])]
            L += ["```", "", "```mermaid", "flowchart LR"]
            ids = [f"F{prefix}{bucket[0]}{i}_{j}" for j in range(len(flow["steps"]))]
            for nid, step in zip(ids, flow["steps"]):
                L.append(f'  {nid}["{_mm(step, 30)}"]')
            for a, b in zip(ids, ids[1:]):
                L.append(f"  {a} --> {b}")
            L += ["```", ""]
    return "\n".join(L)


# --- 3c. 영역 횡단 플로우 + 영역 요약 (AI, 검증된 문구 집합으로 게이트) -------
#
# 작업지시서 3-2는 **영역을 넘나드는** 대표 플로우를 Part A에 따로 요구한다(영역 안에서
# 끝나는 동선은 각 영역의 B-3에 두라고 명시). B-1(개요·입구·출구)·B-5(상태차)·B-7(영향)은
# 화면 하나만 봐서는 못 쓰는 **영역 단위의 서술**이라 영역당 한 번 모델에게 묻는다.
#
# 원칙은 이 모듈 전체와 같다 — **모델은 제안하고, 코드가 판정한다.** 여기서 판정은
# 인용 문구(「」)가 그 영역의 **이미 검증된 문구 집합** 안인지 + 구현 용어가 섞이지 않았는지다.

# 지시서 2-7: 파일명·컬럼·API 경로·환경변수 같은 구현 식별자는 본문에 내보내지 않는다.
# 화면 경로(`/login`)는 허용이므로 `/api/` 만 걸러야 한다.
_TECH_TERM_RE = re.compile(
    r"(?:/api/|\.tsx?\b|\bsrc/|process\.env|\bSELECT\b|\bINSERT\b|\bUPDATE\b\s+\w+\s+\bSET\b"
    r"|\bmysql\b|\blocalStorage\b|\bNEXT_PUBLIC_)", re.I)

GLOBAL_FLOWS_PROMPT = """"{project}" 서비스에서 **여러 기능영역을 넘나드는** 대표 플로우를 작성하라.

독자는 QA 담당자와 기획자다. 이 문서를 들고 화면을 열어 그대로 따라간다.

## 무엇을 쓰는가
- **영역을 가로지르는 동선만** 쓴다(예: 신규 가입 → 온보딩 → 첫 업무 기능까지).
- 한 영역 안에서 끝나는 세부 동선은 **여기 쓰지 마라** — 각 영역 장에 따로 실린다.

## 형식
- **정상 플로우**와 **예외·실패·재개 플로우**를 **반드시 분리**하라. 한 줄기에 섞지 마라.
- 각 플로우 = 짧은 제목(어떤 사람이 어느 길로 가는가) + **화살표 스텝 한 줄기**.
- 스텝에는 화면 경로(`/login`)와 버튼 문구를 넣어도 된다. API 경로·내부 용어는 금지.

## 절대 규칙
- 화면 문구는 **아래 「사용 가능한 화면 문구」 목록에 있는 것만** 「」로 인용하라.
  목록에 없는 문구를 쓰면 그 플로우는 **통째로 폐기된다.**
- 아래 화면 목록에 없는 화면을 지어내지 마라.

## 화면 목록 (영역별)
{screens}

## 사용 가능한 화면 문구
{literals}

## 출력 (마커 사이 JSON만)
<<<FLOWS_JSON>>>
{{"normal": [{{"title":"신규 이용자가 가입해 첫 업무를 시작하기까지",
              "steps":["/login","「新規登録」 클릭","/signup","…","/onboarding","…"]}}],
  "exception": [{{"title":"온보딩을 마치지 않은 사람이 업무 화면에 들어가려는 경우",
                 "steps":["/elderly","온보딩 미완료 확인","/onboarding 로 이동"]}}]}}
<<<END_FLOWS_JSON>>>
"""


async def build_global_flows(project_name: str, clone: str,
                             pairs: List[Tuple[Screen, dict]],
                             area_info: dict) -> Tuple[dict, List[str]]:
    """Part A 3 — 영역을 넘나드는 대표 플로우. 실패하면 빈 결과(문서는 비지만 거짓은 없다)."""
    allowed = set()
    for _, spec in pairs:
        allowed |= reported_literals(spec)
    route_area = area_info.get("route_area") or {}
    lines = []
    for a in _areas_present(pairs, area_info):
        lines.append(f"### {a}")
        lines += [f"- {sc.name} (`{sc.route}`)" for sc, _ in pairs
                  if _screen_area(sc, route_area) == a]
    try:
        text = await claude_service._run_claude(
            GLOBAL_FLOWS_PROMPT.format(project=project_name, screens="\n".join(lines),
                                       literals="\n".join(f"- {t}" for t in sorted(allowed))),
            model=SURVEY_MODEL, cwd=clone,
        )
        m = re.search(r"<<<FLOWS_JSON>>>(.*?)<<<END_FLOWS_JSON>>>", text or "", re.S)
        if not m:
            logger.warning("[SpecScreen] 전체 플로우: 응답 해석 불가")
            return {"normal": [], "exception": []}, []
        return gate_flows(json.loads(m.group(1).strip()) or {}, allowed)
    except Exception as e:  # noqa: BLE001
        logger.warning("[SpecScreen] 전체 플로우 실패: %s", e)
        return {"normal": [], "exception": []}, []


AREA_SYNTH_PROMPT = """"{project}" 서비스의 기능영역 **{area}** 를 요약하라.

독자는 QA 담당자와 기획자(비개발자)다. 아래는 이 영역 화면들의 **이미 검증된 사양**이다.
여기 적힌 사실만 사용하라 — 추측·창작 금지.

## 이 영역의 화면 사양
{digest}

## 무엇을 답하는가
1. `overview` — 이 영역에서 이용자가 무엇을 달성하는가(2~4문장, 한국어).
2. `entry` — 이 영역이 **어디서 시작되는가**(한 문장).
3. `exit` — **무엇이 끝나면 이 영역이 완료인가**(한 문장).
4. `states` — 이용자의 상태(예: 이메일 인증 전인 사람, 온보딩 미완료인 사람, 이용 정지된 사람)에
   따라 **보이는 화면·진행이 달라지는 경우**만. 상태 이름은 일상어로. 없으면 빈 배열.
5. `impacts` — 이 영역의 결과가 **서비스의 다른 기능**에서 무엇에 쓰이는가.
   ⚠️ 이건 위 화면 사양만 봐서는 알 수 없다. **현재 작업 디렉토리의 코드를 직접 확인하라** —
   이 영역이 쓰는 데이터·설정을 다른 화면이 읽는지 Grep 으로 따라가라(예: 같은 테이블을
   읽는 다른 API, 여기서 만든 값을 선택지로 쓰는 다른 폼, 탈퇴·해지처럼 다른 영역의 상태를
   바꾸는 처리). 확인되면 **일상어로** 적는다(테이블·API 이름은 쓰지 마라).
   정말 없으면 빈 배열. **확인도 안 하고 빈 배열로 두지 마라** — 실측으로 「해당 없음」이
   거짓인 경우가 있었다(운영자가 등록한 보험자가 이용자 등록 폼의 선택지로 쓰인다).

## 절대 규칙
- 화면 문구를 인용할 때는 위 사양에 나온 문구만 「」로 쓴다. 없는 문구를 쓰면 그 항목은 폐기된다.
- 파일명·테이블·컬럼·API 경로·환경변수 같은 **구현 용어를 쓰지 마라**(화면 경로 `/login` 은 허용).
- 확인되지 않은 것은 적지 마라. 빈 값이 지어낸 값보다 낫다.

## 출력 (마커 사이 JSON만)
<<<AREA_JSON>>>
{{"overview":"…","entry":"…","exit":"…",
  "states":[{{"state":"이메일 인증을 아직 마치지 않은 사람","effect":"로그인해도 진행하지 못하고 인증 안내가 표시된다"}}],
  "impacts":["여기서 입력한 소속 정보가 이후 업무 화면의 기본값으로 쓰인다"]}}
<<<END_AREA_JSON>>>
"""

MAX_DIGEST_SCREENS = 40      # 영역 하나의 요약 입력 상한(폭주 방지)
MAX_DIGEST_ITEMS = 12        # 화면당 나열 상한


def area_digest(area_pairs: List[Tuple[Screen, dict]]) -> str:
    """영역 요약 프롬프트에 넣을 압축 사양 — **게이트를 통과한 사실만** 넘긴다(코드 아님)."""
    out = []
    for sc, spec in area_pairs[:MAX_DIGEST_SCREENS]:
        out.append(f"### {sc.label()}")
        when = [w for w in (spec.get("when_shown") or []) if isinstance(w, str)]
        if when:
            out.append("- 표시 조건: " + " / ".join(when[:MAX_DIGEST_ITEMS]))
        texts = [t for t in sorted(reported_literals(spec))][:MAX_DIGEST_ITEMS]
        if texts:
            out.append("- 화면 문구: " + ", ".join(f"「{t}」" for t in texts))
        nxt = [f"{(n.get('when') or '').strip()} → {(n.get('to') or '').strip()}"
               for n in (spec.get("next") or []) if isinstance(n, dict)]
        if nxt:
            out.append("- 진행: " + " / ".join(nxt[:MAX_DIGEST_ITEMS]))
        errs = [(e.get("case") or "").strip() for e in (spec.get("errors") or [])
                if isinstance(e, dict) and (e.get("case") or "").strip()]
        if errs:
            out.append("- 오류: " + ", ".join(errs[:MAX_DIGEST_ITEMS]))
    return "\n".join(out)


def gate_area_synthesis(data: dict, allowed: set) -> Tuple[dict, List[str]]:
    """영역 요약을 코드가 판정한다. (채택본, 폐기 사유)

    두 가지만 본다 — ① 「」 인용이 **검증된 문구 집합** 안인가(gate_flows와 같은 원리)
    ② 구현 용어가 섞이지 않았는가(지시서 2-7). 탈락한 항목은 비우고, 렌더러가 「미확인」으로 적는다.
    """
    rejected: List[str] = []

    def ok(text: str) -> bool:
        missing = sorted(q for q in _QUOTED_RE.findall(text or "")
                         if not quote_verified(q, allowed))
        if missing:
            rejected.append(f"{(text or '')[:40]}… — 검증되지 않은 문구 {missing[:3]}")
            return False
        tech = _TECH_TERM_RE.search(text or "")
        if tech:
            rejected.append(f"{(text or '')[:40]}… — 구현 용어 「{tech.group(0)}」")
            return False
        return True

    out: dict = {}
    for key in ("overview", "entry", "exit"):
        v = data.get(key)
        v = v.strip() if isinstance(v, str) else ""
        out[key] = v if (v and ok(v)) else ""
    states = []
    for s in (data.get("states") or []):
        if not isinstance(s, dict):
            continue
        st, ef = (s.get("state") or "").strip(), (s.get("effect") or "").strip()
        if st and ef and ok(st) and ok(ef):
            states.append({"state": st, "effect": ef})
    out["states"] = states
    out["impacts"] = [i.strip() for i in (data.get("impacts") or [])
                      if isinstance(i, str) and i.strip() and ok(i)]
    return out, rejected


async def build_area_synthesis(project_name: str, clone: str, area: str,
                               area_pairs: List[Tuple[Screen, dict]]) -> dict:
    """B-1/B-5/B-7 을 영역당 한 번 묻는다. 실패해도 빈 dict(해당 절만 「미확인」)."""
    allowed = set()
    for _, spec in area_pairs:
        allowed |= reported_literals(spec)
    try:
        text = await claude_service._run_claude(
            AREA_SYNTH_PROMPT.format(project=project_name, area=area,
                                     digest=area_digest(area_pairs)),
            model=SURVEY_MODEL, cwd=clone,
        )
        m = re.search(r"<<<AREA_JSON>>>(.*?)<<<END_AREA_JSON>>>", text or "", re.S)
        if not m:
            logger.warning("[SpecScreen] 영역 요약 '%s': 응답 해석 불가", area)
            return {}
        gated, rejected = gate_area_synthesis(json.loads(m.group(1).strip()) or {}, allowed)
        for r in rejected:
            logger.info("[SpecScreen] 영역 요약 '%s' 폐기: %s", area, r)
        return gated
    except Exception as e:  # noqa: BLE001 — 요약 실패가 화면 사양을 망치지 않는다
        logger.warning("[SpecScreen] 영역 요약 '%s' 실패: %s", area, e)
        return {}


# --- 3. 렌더링 (결정적, AI 없음) ---------------------------------------------

def _fmt_quote(item: dict) -> str:
    """`desc`와 원문 문구를 한 줄로. 문구가 게이트에서 떨어졌으면 「미확인」."""
    desc = (item.get("desc") or item.get("case") or "").strip()
    text = next((item[f] for f in _quoted_fields(item)), "").strip()
    if not desc:
        return f"「{text}」" if text else ""
    return f"{desc}：「{text}」" if text else f"{desc}：(문구 미확인)"


def verified_evidence_files(spec: dict) -> List[str]:
    """게이트를 통과한 인용이 실제로 근거로 삼은 파일들.

    인벤토리가 적어둔 컴포넌트 목록이 아니라 **검증에 쓰인 파일**을 적는다. 문구가
    폐기된 항목의 근거 파일까지 「근거」로 올리면, 확인되지 않은 서술에 근거가 있는 것처럼
    보인다.
    """
    files = []
    for key in ("elements", "inputs", "errors"):
        for item in (spec.get(key) or []):
            if isinstance(item, dict) and _quoted_fields(item):
                f = item.get("evidence_file")
                if f and f not in files:
                    files.append(f)
    return files


def render_screen(spec: dict, screen: Screen, letter: str, heading: str = "####") -> str:
    """화면 하나를 기준 샘플과 같은 마크다운으로 렌더링한다 — 모델을 거치지 않는다.

    `heading` 은 화면 제목의 마크다운 레벨. 문서가 2층(Part A / 영역별 Part B)이 되면서
    화면은 `## N. {영역}` → `### N-4. 화면별 사양` 아래에 오므로 기본값이 `####` 다.
    """
    L = [f"{heading} 화면 {letter}. {screen.label()}"]
    # 작업지시서 2-8은 화면 섹션 옆에 **원전(기술 사양서) 대응**을 병기하라고 하고, 2-7은
    # 파일명·API 경로 같은 구현 식별자를 본문에 내보내지 말라고 한다. 예전에는 이 자리에
    # 근거 파일 경로를 적어 **두 요건을 동시에 어겼다**(검수 지적: 101/101 화면 위반).
    # 근거 파일은 `source_data.specs[*].evidence_file` 에 그대로 남으므로 추적성은 잃지 않는다.
    L.append(f"<sub>({_ORIGIN_NOTE})</sub>")
    L.append("")

    when = [w for w in (spec.get("when_shown") or []) if isinstance(w, str)]
    if when:
        L += ["**언제 표시되는가**"] + [f"- {w}" for w in when] + [""]

    elements = spec.get("elements") or []
    if elements:
        L += ["**표시되는 요소**"] + [f"- {s}" for s in map(_fmt_quote, elements) if s] + [""]

    inputs = spec.get("inputs") or []
    if inputs:
        L += ["**입력 항목**", "", "| 항목 | 필수 | 제약 |", "|---|---|---|"]
        for i in inputs:
            req = "필수" if i.get("required") else "임의"
            L.append(f"| {i.get('name', '')} | {req} | {i.get('constraint', '')} |")
        L.append("")

    if spec.get("proceed_condition"):
        L += ["**진행 조건**", f"- {spec['proceed_condition']}", ""]

    nxt = [n for n in (spec.get("next") or []) if isinstance(n, dict)]
    if nxt:
        L += ["**진행 선**"] + [f"- {n.get('when', '')} → {n.get('to', '')}" for n in nxt] + [""]

    errors = spec.get("errors") or []
    if errors:
        L += ["**이 화면에서 발생하는 오류의 표시 방법**"]
        for e in errors:
            how = f" — {e['how']}" if e.get("how") else ""
            L.append(f"- {_fmt_quote(e)}{how}")
        L.append("")

    for note in (spec.get("notes") or []):
        L += [f"※ {note}", ""]

    unconfirmed = spec.get("unconfirmed") or []
    if unconfirmed:
        L += ["**미확인**"] + [f"- {u}" for u in unconfirmed] + [""]

    return "\n".join(L).rstrip() + "\n"


def _letters():
    """A, B, … Z, AA, AB … — 화면 수가 26을 넘어도 라벨이 겹치지 않게."""
    i = 0
    while True:
        n, s = i, ""
        while True:
            s = chr(ord("A") + n % 26) + s
            n = n // 26 - 1
            if n < 0:
                break
        yield s
        i += 1


def render_screens_section(pairs: List[Tuple[Screen, dict]],
                           title: str = "## 화면별 사양 (전 화면·전 분기)",
                           heading: str = "####") -> str:
    """화면별 사양(B-4) — 영역 하나분.

    화면 라벨(A, B, …)은 **영역 안에서 다시 A부터** 시작한다. 서비스 전체를 통짜로 세면
    뒤쪽 영역이 `화면 BF.` 같은 라벨을 달게 되어 사람이 못 읽는다.
    """
    letters = _letters()
    body = "\n---\n\n".join(render_screen(spec, sc, next(letters), heading) for sc, spec in pairs)
    return f"{title}\n\n" + body


def count_unconfirmed(pairs: List[Tuple[Screen, dict]]) -> int:
    """합격 기준(E-3) 판정용 — 문서 전체의 미확인 건수."""
    return sum(len(spec.get("unconfirmed") or []) for _, spec in pairs)


# --- 5. 생성 오케스트레이터 (DB·UI 연결) ------------------------------------
#
# 위 함수들(인벤토리·조사·게이트·조립)을 하나로 엮어 ProjectSpec 행에 저장한다. 새 조사
# 로직은 없고, 파일럿(spec_screen_pilot / spec_area_pilot)이 하던 일을 서비스로 옮긴 것뿐이다.
# **수동 실행 전용** — 자동 훅·배치 없이 API 엔드포인트 호출로만 돈다(v1 사양서와 같은 모델).

GEN_CONCURRENCY = 3          # Claude CLI 레이트리밋은 티켓 실행과 공유된다 — 파일럿과 동일
SPEC_KIND_SCREEN = "screen"  # ProjectSpec.kind


def _screen_to_dict(sc: "Screen") -> dict:
    return {"id": sc.id, "name": sc.name, "route": sc.route, "kind": sc.kind,
            "area": sc.area, "discriminator": sc.discriminator,
            "component_files": list(sc.component_files or [])}


def _screen_from_dict(d: dict) -> "Screen":
    return Screen(id=d.get("id") or _slug(d.get("name") or ""),
                  name=d.get("name") or "", route=d.get("route") or "",
                  kind=d.get("kind") or "page", area=d.get("area") or "",
                  discriminator=d.get("discriminator") or "",
                  component_files=list(d.get("component_files") or []))


# --- 3-0/3-1 기능영역 + 목차 (§6.3) -----------------------------------------

AREA_PROMPT = """"{project}" 프로젝트의 화면 경로들을 **기능영역**으로 묶어라.
독자는 QA 담당자·기획자다. 영역은 사용자가 인지하는 업무 단위여야 한다
(예: 로그인·회원가입·비밀번호·온보딩 → "인증·온보딩", 이용자 목록·상세 → "이용자 관리").

## 라우트 목록
{routes}

## 출력 (마커 사이 JSON만)
<<<AREAS_JSON>>>
{{"areas": [
  {{"name":"인증·온보딩","routes":["/login","/signup","/onboarding"],"overview":"로그인·회원가입·비밀번호 재설정과 초기 온보딩"}}
]}}
<<<END_AREAS_JSON>>>

- `name` 은 한국어 기능영역명. `routes` 에는 **위 목록의 경로만** 넣고, 모든 경로가 정확히 한
  영역에 들어가게 하라. `overview` 는 그 영역이 하는 일을 한 줄(한국어)로."""


def _fallback_areas(routes: List[str]) -> dict:
    """AI 없이 라우트 상위 세그먼트로 묶는다(결정적 폴백)."""
    route_area, order, overview = {}, [], {}
    for r in routes:
        seg = (r.strip("/").split("/")[0] or "home")
        route_area[r] = seg
        if seg not in order:
            order.append(seg)
            overview[seg] = ""
    return {"order": order, "route_area": route_area, "overview": overview}


def _finalize_areas(order, route_area, overview, routes) -> dict:
    """모든 라우트가 정확히 한 영역에 들어가게 마무리(미배정 → '기타')."""
    for r in routes:
        route_area.setdefault(r, "기타")
    if any(v == "기타" for v in route_area.values()) and "기타" not in order:
        order.append("기타")
        overview.setdefault("기타", "")
    return {"order": order, "route_area": route_area, "overview": overview}


async def derive_areas(project_name: str, clone: str, screens: List["Screen"]) -> dict:
    """화면들을 기능영역으로 묶는다 — 라우트에서 초안 → opus 1콜로 한국어 영역명. 실패 시 폴백.

    반환 `{"order":[영역명...], "route_area":{route:영역명}, "overview":{영역명:한 줄}}`.
    이 결과는 source_data에 고정되어 재생성 때 재사용된다(안정·무비용).
    """
    routes = sorted({sc.route.split("?")[0] for sc in screens})
    try:
        text = await claude_service._run_claude(
            AREA_PROMPT.format(project=project_name, routes="\n".join(routes)),
            model=SURVEY_MODEL, cwd=clone,
        )
        m = re.search(r"<<<AREAS_JSON>>>(.*?)<<<END_AREAS_JSON>>>", text or "", re.S)
        if m:
            areas = (json.loads(m.group(1).strip()) or {}).get("areas") or []
            route_area, order, overview = {}, [], {}
            for a in areas:
                nm = (a.get("name") or "").strip()
                if not nm:
                    continue
                if nm not in order:
                    order.append(nm)
                    overview[nm] = (a.get("overview") or "").strip()
                for r in (a.get("routes") or []):
                    if r in routes:
                        route_area[r] = nm
            if order:
                return _finalize_areas(order, route_area, overview, routes)
    except Exception as e:  # noqa: BLE001
        logger.warning("[SpecScreen] 영역 도출 실패(폴백): %s", e)
    return _fallback_areas(routes)


def _screen_area(sc: "Screen", route_area: dict) -> str:
    return route_area.get(sc.route.split("?")[0], "기타")


def _toc_slug(title: str) -> str:
    """프론트 slugifyHeading 과 일치하는 GitHub식 슬러그(project_spec_service 재사용)."""
    from app.services.project_spec_service import _slugify_heading
    return _slugify_heading(title)


# --- Part A / Part B 조립 (작업지시서 3장) -----------------------------------
#
# 작업지시서는 문서를 **2층**으로 요구한다.
#   Part A = 서비스 전체 조망 (3-0 기능영역 일람 / 3-1 전체 화면 맵 / 3-2 영역 횡단 대표 플로우)
#   Part B = 기능영역마다 B-1~B-8 한 세트 (개요·화면맵·대표플로우·화면별사양·상태차·오류·영향·미확인)
#
# 이전 구현은 이 2층을 평면 5섹션으로 뭉개서, 영역이 여럿인 실제 서비스에서는 "화면별 사양"
# 하나에 전 화면이 쏟아지고 영역별 개요·상태차·오류정리·영향·미확인이 아예 없었다.
# 여기 있는 렌더러는 전부 **결정적**이다 — AI 산출물(조사 JSON·플로우·영역 요약)을 배치만 한다.

_ORIGIN_NOTE = "원전 없음 · 화면 읽기"    # 별도 기술 사양서가 없다 (지시서 2-8/3-0)
GLOBAL_FLOW_KEY = "__global__"            # flows 캐시에서 '영역 횡단 플로우'의 키


def _areas_present(pairs: List[Tuple["Screen", dict]], area_info: dict) -> List[str]:
    """문서에 실제로 실리는 영역을 **저장된 순서**대로. 저장에 없는 신규 영역은 뒤에 붙인다."""
    route_area = area_info.get("route_area") or {}
    order = area_info.get("order") or []
    present: List[str] = []
    for sc, _ in pairs:
        a = _screen_area(sc, route_area)
        if a not in present:
            present.append(a)
    return [a for a in order if a in present] + [a for a in present if a not in order]


def order_by_transition(area_pairs: List[Tuple["Screen", dict]]) -> List[Tuple["Screen", dict]]:
    """영역 안 화면을 **전이 순서**로 늘어놓는다 (지시서 2-1 "画面の遷移順に並べる").

    ⚠️ 종전에는 라우트 알파벳순이라 인증 영역이 `/forgot-password` → `/login` → `/onboarding`
    → `/reset-password` → `/signup` 순으로 나왔다. 같은 문서의 대표 플로우는
    `/signup` → `/login` → `/onboarding` 이라 **문서가 자기모순**이었고, QA가 플로우를 따라가며
    대조하면 장 안에서 L→C→D 로 튀어야 했다.

    진행 선(`next`)으로 그래프를 만들어, 들어오는 화살표가 없는 화면(입구)부터 너비우선으로
    훑는다. 순환·고립이 있어도 **원래 순서로 남은 것을 뒤에 붙여** 화면이 사라지지 않는다.
    """
    by_id = {sc.id: (sc, spec) for sc, spec in area_pairs}
    by_name = {sc.name: sc.id for sc, _ in area_pairs}
    route_ids: Dict[str, List[str]] = {}
    for sc, _ in area_pairs:
        route_ids.setdefault(sc.route.split("?")[0], []).append(sc.id)

    edges: Dict[str, List[str]] = {sid: [] for sid in by_id}
    indeg = {sid: 0 for sid in by_id}
    for sc, spec in area_pairs:
        for n in (spec.get("next") or []):
            if not isinstance(n, dict):
                continue
            to = (n.get("to") or "").strip()
            if not to or any(k in to for k in _NO_MOVE):
                continue
            tgt = next((sid for name, sid in by_name.items() if name and name in to), None)
            if tgt is None:
                routes = _ROUTE_IN_TEXT.findall(to)
                if routes:
                    ids = route_ids.get(routes[0].split("?")[0]) or []
                    tgt = ids[0] if len(ids) == 1 else None   # 같은 라우트에 여럿이면 모호
            if tgt and tgt != sc.id and tgt not in edges[sc.id]:
                edges[sc.id].append(tgt)
                indeg[tgt] += 1

    # 입구 후보(들어오는 화살표 없음) 중 **나가는 길이 많은 화면부터**. 종착 화면(「退会手続きが
    # 完了しました」처럼 다른 영역에서 넘어와 끝나는 곳)도 들어오는 화살표가 없어 입구로 보이는데,
    # 그걸 장의 첫 화면으로 놓으면 읽는 순서가 거꾸로 된다. 동률이면 원래 순서를 지킨다.
    origin = {sc.id: i for i, (sc, _) in enumerate(area_pairs)}
    seeds = sorted((sc.id for sc, _ in area_pairs if indeg[sc.id] == 0),
                   key=lambda s: (-len(edges[s]), origin[s]))
    order, seen = [], set()

    def walk(start: str) -> None:
        """입구 하나의 동선을 **끝까지** 따라간다. 다른 입구를 섞으면 길이 끊겨 읽을 수 없다."""
        queue = [start]
        while queue:
            sid = queue.pop(0)
            if sid in seen:
                continue
            seen.add(sid)
            order.append(sid)
            queue.extend(t for t in edges[sid] if t not in seen)

    for s in seeds:
        walk(s)
    for sc, _ in area_pairs:            # 고립·순환으로 못 닿은 화면도 반드시 남긴다
        if sc.id not in seen:
            walk(sc.id)
    return [by_id[sid] for sid in order]


def _pairs_by_area(pairs: List[Tuple["Screen", dict]], area_info: dict) -> Dict[str, list]:
    route_area = area_info.get("route_area") or {}
    out: Dict[str, list] = {}
    for sc, spec in pairs:
        out.setdefault(_screen_area(sc, route_area), []).append((sc, spec))
    return {a: order_by_transition(items) for a, items in out.items()}


def _area_number(index: int) -> int:
    """Part B 영역 장 번호 — Part A가 1~3을 쓰므로 영역은 4부터. 목차는 1부터 연속이 된다."""
    return index + 4


def _area_title(index: int, area: str) -> str:
    return f"{_area_number(index)}. {area}"


# --- Part A ------------------------------------------------------------------

def render_area_index(pairs: List[Tuple["Screen", dict]], area_info: dict) -> str:
    """1. 기능영역 일람 (지시서 3-0) — **각 영역이 Part B 어느 장인지 링크로 잇는 색인**.

    이전 판은 [영역 | 화면 수 | 대표 경로] 표라 링크도 없고 영역이 하나면 아무 정보가 없었다.
    일람의 본래 목적은 지시서 3-0이 말하는 "棚卸し + Part B 대응(목차)"이므로 링크가 핵심이다.
    """
    by_area = _pairs_by_area(pairs, area_info)
    L = ["## 1. 기능영역 일람", "",
         "이용자가 다루는 기능영역 전체입니다. 각 영역의 상세(화면·플로우·오류)는 링크된 장에 있습니다.", "",
         "| 영역 | 화면 수 | 주요 경로 | 원전 | 상세 |", "|---|---|---|---|---|"]
    for i, a in enumerate(_areas_present(pairs, area_info)):
        items = by_area.get(a, [])
        routes: List[str] = []
        for sc, _ in items:
            r = sc.route.split("?")[0]
            if r and r not in routes:
                routes.append(r)
        reps = ", ".join(f"`{r}`" for r in routes[:4]) + (" …" if len(routes) > 4 else "")
        title = _area_title(i, a)
        L.append(f"| {a} | {len(items)} | {reps} | {_ORIGIN_NOTE} | [{title}](#{_toc_slug(title)}) |")
    return "\n".join(L)


def _area_edges(pairs: List[Tuple["Screen", dict]],
                area_info: dict) -> List[Tuple[str, str, str, str]]:
    """영역을 **넘나드는** 이동만 (출발영역, 출발화면, 조건, 도착영역). 결정적.

    화면 사양의 진행 선(`next`)에서만 뽑으므로 전체 맵과 화면별 사양이 어긋날 수 없다
    (영역 내 전이도가 같은 원리를 쓰는 것과 같다).
    """
    route_area = area_info.get("route_area") or {}
    by_name_area = {sc.name: _screen_area(sc, route_area) for sc, _ in pairs}
    out: List[Tuple[str, str, str, str]] = []
    for sc, spec in pairs:
        src = _screen_area(sc, route_area)
        for n in (spec.get("next") or []):
            if not isinstance(n, dict):
                continue
            to = (n.get("to") or "").strip()
            when = (n.get("when") or "").strip()
            if not to or any(k in to for k in _NO_MOVE):
                continue
            dst = next((area for name, area in by_name_area.items() if name and name in to), None)
            if dst is None:
                routes = _ROUTE_IN_TEXT.findall(to)
                dst = resolve_route_area(routes[0], route_area) if routes else None
            if not dst or dst == src:
                continue                       # 영역 안 이동은 그 영역 장의 전이도가 그린다
            out.append((src, sc.name, when, dst))
    return out


def render_global_map(pairs: List[Tuple["Screen", dict]], area_info: dict) -> str:
    """2. 서비스 전체 화면 맵 (지시서 3-1) — 영역 단위 조망 + 영역을 넘나드는 이동 상세."""
    areas = _areas_present(pairs, area_info)
    node = {a: f"A{i}" for i, a in enumerate(areas)}
    edges = _area_edges(pairs, area_info)
    L = ["## 2. 서비스 전체 화면 맵", "",
         "이용자가 **영역과 영역 사이를 오가는 정상 동선**을 그립니다. 영역 안에서의 화면"
         " 이동은 각 영역 장의 「화면 맵」에 있습니다.", "",
         "```mermaid", "flowchart TD"]
    for a in areas:
        L.append(f'  {node[a]}["{_mm(a)}"]')
    # ⚠️ 세션 만료·되돌아가기는 **거의 모든 화면에 붙는 공통 규칙**이라 그대로 그리면 그림을
    # 통째로 덮는다(검수 실측: 이동 85개 중 79개가 「세션 만료 → 인증」이라 정상 동선이 한 줄도
    # 안 보였다). 영역 안 전이도와 같은 원칙으로 접고, 아래에 문장으로 한 번만 적는다.
    seen, folded = set(), {"back": 0, "expired": 0}
    for src, _name, when, dst in edges:
        if src not in node or dst not in node:
            continue
        kind = edge_class(when)
        if kind != "main":
            folded[kind] += 1
            continue
        if (src, dst, when) in seen:
            continue
        seen.add((src, dst, when))
        L.append(f'  {node[src]} -->|"{_mm(when, 28)}"| {node[dst]}')
    L += ["```", ""]
    if folded["expired"]:
        L.append(f"- 로그인이 필요한 화면에서 세션이 만료되면 어느 영역에서든 「인증·온보딩」의"
                 f" 로그인 화면으로 이동합니다. ({folded['expired']}건, 위 그림에서는 생략)")
    if folded["back"]:
        L.append(f"- 되돌아가기 계열 버튼은 직전 화면 또는 로그인 화면으로 돌아갑니다."
                 f" ({folded['back']}건, 위 그림에서는 생략)")
    if folded["expired"] or folded["back"]:
        L.append("")

    rows, seen_rows = [], set()
    for src, name, when, dst in edges:
        if edge_class(when) != "main" or (name, when, dst) in seen_rows:
            continue
        seen_rows.add((name, when, dst))
        rows.append(f"| {name} | {src} | {when or '-'} | {dst} |")
    if rows:
        L += ["### 영역을 넘나드는 이동", "",
              "| 출발 화면 | 출발 영역 | 조건 | 도착 영역 |", "|---|---|---|---|"] + rows + [""]
    else:
        L += ["영역을 넘나드는 정상 이동을 화면 사양에서 특정하지 못했습니다 — 미확인.", ""]
    return "\n".join(L)


# --- Part B ------------------------------------------------------------------

def render_area_overview(section: dict, title: str) -> str:
    """B-1 이 영역에서 할 수 있는 것 — 개요 + 입구/출구. 값은 영역 요약(AI+게이트)에서 온다."""
    section = section or {}
    ov = (section.get("overview") or "").strip()
    entry = (section.get("entry") or "").strip()
    exit_ = (section.get("exit") or "").strip()
    return "\n".join([title, "",
                      ov or "(개요를 작성하지 못했습니다 — 미확인)", "",
                      f"- **입구**: {entry or '미확인'}",
                      f"- **출구**: {exit_ or '미확인'}", ""])


def render_area_states(section: dict, title: str) -> str:
    """B-5 상태에 따른 견해 차이 — 지시서 2-5/B-5(표로 가능)."""
    rows = [s for s in ((section or {}).get("states") or []) if isinstance(s, dict)]
    L = [title, ""]
    if not rows:
        return "\n".join(L + ["해당 없음.", ""])
    L += ["| 이용자 상태 | 달라지는 점 |", "|---|---|"]
    for s in rows:
        L.append(f"| {(s.get('state') or '').strip()} | {(s.get('effect') or '').strip()} |")
    return "\n".join(L + [""])


def render_area_impacts(section: dict, title: str) -> str:
    """B-7 다른 기능에 미치는 영향 — 이 영역의 결과가 서비스 어디에 쓰이는가."""
    items = [i.strip() for i in ((section or {}).get("impacts") or [])
             if isinstance(i, str) and i.strip()]
    L = [title, ""]
    if not items:
        return "\n".join(L + ["해당 없음.", ""])
    return "\n".join(L + [f"- {i}" for i in items] + [""])


def render_errors_summary(area_pairs: List[Tuple["Screen", dict]], title: str) -> str:
    """B-6 오류 정리 — 화면 횡단 집계. **AI 없음**(각 화면 사양의 `errors`를 모으기만 한다).

    화면별 사양에도 오류가 있지만, QA는 "이 영역에서 걸릴 수 있는 곳"을 한 장에서 훑고 싶다.
    집계이므로 화면별 사양과 원리적으로 어긋날 수 없다.
    """
    rows = []
    for sc, spec in area_pairs:
        for e in (spec.get("errors") or []):
            if not isinstance(e, dict):
                continue
            text = next((e[f] for f in _quoted_fields(e)), "").strip()
            rows.append((sc.name, (e.get("case") or "").strip(),
                         f"「{text}」" if text else "(문구 미확인)", (e.get("how") or "").strip()))
    L = [title, ""]
    if not rows:
        return "\n".join(L + ["해당 없음.", ""])
    L += ["| 화면 | 상황 | 표시 문구 | 표시 방법 |", "|---|---|---|---|"]
    for r in rows:
        L.append("| " + " | ".join(x or "-" for x in r) + " |")
    return "\n".join(L + [""])


def render_unconfirmed_summary(area_pairs: List[Tuple["Screen", dict]], title: str) -> str:
    """B-8 미확인 — 지시서: 확인 못 한 것은 **공란으로 넘기지 말고** 남긴다."""
    items = [f"- ({sc.name}) {u.strip()}"
             for sc, spec in area_pairs
             for u in (spec.get("unconfirmed") or [])
             if isinstance(u, str) and u.strip()]
    L = [title, ""]
    if not items:
        return "\n".join(L + ["해당 없음.", ""])
    return "\n".join(L + items + [""])


def render_area_chapter(index: int, area: str, area_pairs: List[Tuple["Screen", dict]],
                        flows: dict, section: dict) -> str:
    """Part B — 영역 하나의 B-1~B-8 한 세트."""
    n = _area_number(index)
    return "\n".join([
        f"## {_area_title(index, area)}", "",
        render_area_overview(section, f"### {n}-1. 개요"),
        render_screen_map(area_pairs, title=f"### {n}-2. 화면 맵", sub="####"), "",
        render_flows(flows or {}, title=f"### {n}-3. 대표 플로우", sub="####", prefix=f"{n}_"),
        render_screens_section(area_pairs, title=f"### {n}-4. 화면별 사양 (전 화면·전 분기)",
                               heading="####"), "",
        render_area_states(section, f"### {n}-5. 상태에 따른 차이"),
        render_errors_summary(area_pairs, f"### {n}-6. 오류 정리"),
        render_area_impacts(section, f"### {n}-7. 다른 기능에 미치는 영향"),
        render_unconfirmed_summary(area_pairs, f"### {n}-8. 미확인"),
    ])


def _build_toc(pairs: List[Tuple["Screen", dict]], area_info: dict) -> str:
    """목차 — Part A 3개 + 영역마다 그 장의 8개 소절과 **모든 화면**.

    QA는 지금 테스트하는 그 화면으로 바로 뛰어야 한다. 상위 몇 줄짜리 목차로는 못 한다.
    슬러그는 프론트(`project_spec.js::slugifyHeading`)와 같은 규칙 + 같은 중복 처리(-1, -2)라
    링크가 그대로 점프한다(프론트 무변경).
    """
    entries: List[Tuple[int, str]] = [
        (0, "1. 기능영역 일람"),
        (0, "2. 서비스 전체 화면 맵"),
        (0, "3. 서비스 전체 대표 플로우"),
    ]
    by_area = _pairs_by_area(pairs, area_info)
    for i, a in enumerate(_areas_present(pairs, area_info)):
        n = _area_number(i)
        entries.append((0, _area_title(i, a)))
        entries.append((1, f"{n}-1. 개요"))
        entries.append((1, f"{n}-2. 화면 맵"))
        entries.append((1, f"{n}-3. 대표 플로우"))
        entries.append((1, f"{n}-4. 화면별 사양 (전 화면·전 분기)"))
        letters = _letters()
        for sc, _ in by_area.get(a, []):
            entries.append((2, f"화면 {next(letters)}. {sc.label()}"))
        entries.append((1, f"{n}-5. 상태에 따른 차이"))
        entries.append((1, f"{n}-6. 오류 정리"))
        entries.append((1, f"{n}-7. 다른 기능에 미치는 영향"))
        entries.append((1, f"{n}-8. 미확인"))

    seen: Dict[str, int] = {}
    lines = ["## 목차", ""]
    for indent, title in entries:
        slug = _toc_slug(title)
        if slug in seen:
            seen[slug] += 1
            slug = f"{slug}-{seen[slug]}"
        else:
            seen[slug] = 0
        lines.append(f"{'  ' * indent}- [{title}](#{slug})")
    return "\n".join(lines)


def _normalize_flows(flows: Optional[dict], areas: List[str]) -> dict:
    """`flows` 를 {영역: {...}, __global__: {...}} 형태로. 옛 단일 영역 형식도 받는다."""
    flows = flows or {}
    if "normal" in flows or "exception" in flows:      # 옛 형식(단일 영역) 호환
        return {GLOBAL_FLOW_KEY: {"normal": [], "exception": []},
                (areas[0] if areas else ""): flows}
    return flows


def assemble_screen_document(project_name: str, area_info: dict,
                             pairs: List[Tuple["Screen", dict]], flows: dict,
                             area_sections: Optional[dict] = None) -> str:
    """작업지시서 3장 구조로 문서 전체를 조립한다 — 결정적.

    Part A(1 기능영역 일람 / 2 전체 화면 맵 / 3 영역 횡단 대표 플로우) +
    Part B(영역마다 4-1~4-8, 5-1~5-8 …).

    `flows` = `{"__global__": {...}, "<영역>": {...}}`,
    `area_sections` = `{"<영역>": {overview, entry, exit, states, impacts}}`.
    """
    areas = _areas_present(pairs, area_info)
    flows = _normalize_flows(flows, areas)
    sections = area_sections or {}
    by_area = _pairs_by_area(pairs, area_info)

    doc = [
        f"# 통합 사양서: {project_name}", "",
        "> **원전**: 별도의 기술 사양서가 없어 서비스의 소스코드를 직접 읽어 작성했습니다"
        f"(각 영역 「{_ORIGIN_NOTE}」). 화면 문구는 코드에 실재하는 값만 인용했습니다.", "",
        "> **언어**: 본문은 한국어. 화면에 표시되는 문구는 원문 그대로 인용합니다.", "",
        "> **읽는 법**: 1~3장은 서비스 전체 조망입니다. 4장부터는 기능영역마다"
        " 개요·화면 맵·대표 플로우·화면별 사양·상태차·오류 정리·영향·미확인이 한 세트입니다.", "",
        "---", "",
        _build_toc(pairs, area_info), "", "---", "",
        render_area_index(pairs, area_info), "", "---", "",
        render_global_map(pairs, area_info), "---", "",
        render_flows(flows.get(GLOBAL_FLOW_KEY) or {},
                     title="## 3. 서비스 전체 대표 플로우", sub="###", prefix="G"), "---", "",
    ]
    for i, a in enumerate(areas):
        doc.append(render_area_chapter(i, a, by_area.get(a, []),
                                       flows.get(a) or {}, sections.get(a) or {}))
        doc += ["---", ""]
    return "\n".join(doc).rstrip() + "\n"


async def _inventory_all_screens(project_name: str, clone: str) -> List["Screen"]:
    """전체 라우트를 인벤토리해 화면 목록을 만든다(리다이렉트 전용은 detect_screens가 제외)."""
    routes = scan_routes(clone)
    sem = asyncio.Semaphore(GEN_CONCURRENCY)

    async def one(route: str):
        async with sem:
            return await detect_screens(project_name, clone, route)

    lists = await asyncio.gather(*(one(r) for r in routes))
    return [s for lst in lists for s in lst]


async def _survey_all(project_name: str, clone: str, screens: List["Screen"],
                      cache: Dict[str, dict],
                      fallback: Optional[Dict[str, dict]] = None) -> List[Tuple["Screen", dict]]:
    """화면별 조사 → 게이트 → 보정. `cache`(화면 id→gated)에 있으면 재조사하지 않는다.

    조사 프롬프트의 「같은 영역의 화면」은 **그 화면과 같은 영역만** 넘긴다. 서비스 전체
    (수십 화면)를 형제로 넘기면 목록이 프롬프트를 잠식하고, 진행 선(`next.to`)이 엉뚱한
    영역의 화면 이름을 가리키기 쉬워진다. 영역이 아직 안 붙었으면(구 호출) 전체를 넘긴다.

    `fallback`(화면 id→gated)이 있으면, 새 조사가 실패했을 때 그 화면을 **버리지 않고**
    이전 조사 결과로 대체한다. resume 재조사가 레이트리밋에 걸려도 문서에서 화면이 사라지지
    않게 하는 장치다(다음 창에서 다시 시도된다).
    """
    sem = asyncio.Semaphore(GEN_CONCURRENCY)
    by_area: Dict[str, List["Screen"]] = {}
    for sc in screens:
        by_area.setdefault(sc.area or "", []).append(sc)
    fallback = fallback or {}

    def _regated(src: dict, pv_default: int):
        gated, _ = gate_screen(src, clone)
        gated["_pv"] = src.get("_pv", pv_default)
        return gated

    async def one(sc: "Screen"):
        if sc.id in cache and cache[sc.id]:
            # 캐시된 조사 결과도 **매번 다시 판정한다**(결정적, 무비용). 게이트를 고치면
            # 화면 수백 개를 다시 조사하지 않고도 개선이 소급 적용된다.
            return sc, _regated(cache[sc.id], 1)
        siblings = by_area.get(sc.area or "") or screens
        async with sem:
            raw = await survey_screen(project_name, clone, sc, siblings)
            if not raw:
                logger.warning("[SpecScreen] 조사 실패: %s", sc.name)
                if sc.id in fallback and fallback[sc.id]:
                    return sc, _regated(fallback[sc.id], 1)   # 이전 조사로 대체(화면 안 사라짐)
                return sc, None
            gated, _demoted = gate_screen(raw, clone)
            gated, _rep = await remediate_screen(project_name, clone, sc, gated)
            gated["_pv"] = SURVEY_PROMPT_VERSION          # 이 프롬프트 버전으로 조사됨
            return sc, gated

    results = await asyncio.gather(*(one(sc) for sc in screens))
    return [(sc, g) for sc, g in results if g]


async def _build_area_artifacts(project_name: str, clone: str, area_info: dict,
                                pairs: List[Tuple["Screen", dict]],
                                prior_flows: dict, prior_sections: dict,
                                dirty_areas: set) -> Tuple[dict, dict]:
    """영역별 대표 플로우(B-3) + 영역 요약(B-1/5/7)을 만든다. (flows, area_sections)

    **캐시가 기본**이다 — 재조사된 화면이 있는 영역(`dirty_areas`)과 아직 산출물이 없는
    영역만 다시 만들고, 나머지는 직전 결과를 그대로 재사용한다. 매번 다시 만들면 같은
    문서가 실행마다 흔들린다(실측: 대표 플로우가 28개 → 20개로 얇아졌다).
    영역 횡단 플로우는 **영역 구성이 바뀐 경우에만** 다시 만든다.
    """
    areas = _areas_present(pairs, area_info)
    by_area = _pairs_by_area(pairs, area_info)
    flows: dict = {}
    sections: dict = {}

    async def one(area: str):
        area_pairs = by_area.get(area, [])
        prior_f = prior_flows.get(area) or {"normal": [], "exception": []}
        prior_s = prior_sections.get(area) or {}
        need_flow = area in dirty_areas or not prior_f.get("normal")
        need_sect = area in dirty_areas or not prior_s.get("overview")
        f, s = prior_f, prior_s
        if need_flow:
            nf, rejected = await build_flows(project_name, clone, area, area_pairs)
            for r in rejected:
                logger.info("[SpecScreen] 플로우 '%s' 폐기: %s", area, r)
            # ⚠️ 재생성이 레이트리밋으로 실패하면 빈 결과가 온다 — 그걸로 직전의 멀쩡한
            # 산출물을 덮으면 문서가 통째로 빈다(실측: 영역 요약 0/12, 자수 63만→44만).
            # 새로 만든 게 비고 직전에 내용이 있으면 직전을 지킨다(화면 fallback과 같은 원리).
            f = nf if (nf.get("normal") or nf.get("exception") or not prior_f.get("normal")) else prior_f
        if need_sect:
            ns = await build_area_synthesis(project_name, clone, area, area_pairs)
            s = ns if (ns.get("overview") or not prior_s.get("overview")) else prior_s
        return area, f, s

    sem = asyncio.Semaphore(GEN_CONCURRENCY)

    async def guarded(area: str):
        async with sem:
            return await one(area)

    for area, f, s in await asyncio.gather(*(guarded(a) for a in areas)):
        flows[area] = f
        sections[area] = s

    prior_global = (prior_flows.get(GLOBAL_FLOW_KEY) or {})
    prior_area_names = [k for k in prior_flows if k != GLOBAL_FLOW_KEY]
    if prior_global.get("normal") and set(prior_area_names) == set(areas):
        flows[GLOBAL_FLOW_KEY] = prior_global      # 영역 구성이 그대로면 재사용(안정)
    else:
        g, rejected = await build_global_flows(project_name, clone, pairs, area_info)
        for r in rejected:
            logger.info("[SpecScreen] 전체 플로우 폐기: %s", r)
        # 여기도 실패(빈 결과)면 직전을 지킨다.
        flows[GLOBAL_FLOW_KEY] = g if (g.get("normal") or g.get("exception")
                                       or not prior_global.get("normal")) else prior_global
    return flows, sections


def _clone_commit(clone: str) -> Optional[str]:
    import subprocess
    try:
        r = subprocess.run(["git", "-C", clone, "rev-parse", "HEAD"],
                           capture_output=True, text=True, timeout=15)
        return r.stdout.strip() or None
    except Exception:  # noqa: BLE001
        return None


# --- 증분 갱신 (§6.5): 변경 파일 → 영향 화면만 재조사 ------------------------

def _changed_files_since(clone: str, base: Optional[str]) -> Optional[set]:
    """스펙 클론에서 base..HEAD 의 변경 **프로덕션** 파일 집합.

    base 가 없거나 diff 가 실패하면 None → 호출부는 **전체 인벤토리로 폴백**한다(빠뜨리는 것보다
    낫다). 빈 집합은 정상 결과("프로덕션 변경 없음" → 재조사 0건, 재렌더만).
    얕은 클론이라 base 커밋이 없으면 unshallow 한다(code_review 와 같은 처리).
    """
    if not base:
        return None
    import subprocess
    try:
        chk = subprocess.run(["git", "-C", clone, "cat-file", "-e", base],
                             capture_output=True, timeout=15)
        if chk.returncode != 0:
            subprocess.run(["git", "-C", clone, "fetch", "--unshallow"],
                           capture_output=True, timeout=300)
        r = subprocess.run(["git", "-C", clone, "diff", "--name-only", f"{base}..HEAD"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            logger.warning("[SpecScreen] diff 실패(전체 조사로 폴백): %s", r.stderr.strip()[:200])
            return None
        from app.services.browser_test_service import _is_production_file
        return {n for n in r.stdout.split() if n and _is_production_file(n)}
    except Exception as e:  # noqa: BLE001
        logger.warning("[SpecScreen] diff 예외(전체 조사로 폴백): %s", e)
        return None


def _affected_screen_ids(source_data: dict, changed: set) -> set:
    """변경 파일을 **근거/컴포넌트로 쓰는** 기존 화면 id 집합.

    화면의 파일집합 = Screen.component_files ∪ 그 화면 gated 스펙의 검증 근거파일
    (`verified_evidence_files`). 하나라도 changed 와 겹치면 그 화면은 재조사 대상.
    """
    specs = (source_data or {}).get("specs") or {}
    affected = set()
    for sd in (source_data or {}).get("screens") or []:
        sid = sd.get("id")
        files = set(sd.get("component_files") or [])
        g = specs.get(sid)
        if g:
            files |= set(verified_evidence_files(g))
        if files & changed:
            affected.add(sid)
    return affected


def _changed_routes(changed: set) -> set:
    """변경 파일 중 라우트 페이지(`src/app/**/page.tsx`) → 그 라우트. 변경된 라우트만 재탐지한다."""
    routes = set()
    for f in (changed or set()):
        r = route_from_page_path(f)
        if r:
            routes.add(r)
    return routes


async def generate_screen_spec(spec_id: int, project, seed: Optional[dict] = None,
                               force_full: bool = False,
                               force_artifacts: bool = False,
                               resume: bool = False) -> None:
    """spec v2 백그라운드 생성. v1 generate_spec과 같은 상태 계약(generating→completed/failed).

    - `seed`(=이전 source_data 형태)를 주면 **인벤토리·조사를 건너뛰고 조립만** 한다(재렌더·검증용).
    - `force_full=True` 면 직전 결과·seed를 **전부 무시**하고 전체 인벤토리 + 전 화면 조사를 한다.
      직전 인벤토리가 불완전했을 때(예: 한 영역만 담긴 파일럿을 시드로 물려받은 경우) 그 혈통을
      끊는 유일한 방법이다 — 증분 경로는 "직전 목록 + 변경분"이라 없는 화면을 스스로 찾지 못한다.
    - `force_full=True, resume=True` 면 전체 인벤토리는 그대로 돌리되 **직전 화면 조사 결과를
      밑천으로 재사용**해 아직 조사 안 된 화면만 새로 조사한다. Claude CLI 레이트리밋이
      티켓 실행과 공유돼서 96화면짜리 조사가 한 창에 다 안 끝나면 그 창의 3시간이 통째로
      날아간다 — resume 은 리밋에 걸려 중단돼도 다음 실행이 앞서 조사한 화면을 이어받아
      **여러 창에 걸쳐 단조 수렴**하게 한다. (프롬프트를 바꿔 **전 화면**에 새로 적용하고
      싶으면 resume 없이 force_full 로 처음부터 다시 돌린다.)
    - `force_artifacts=True` 면 **화면 조사 캐시는 그대로 두고** 플로우·영역 요약만 다시 만든다.
      게이트나 프롬프트를 고쳤을 때 산문 계층만 새 기준으로 다시 판정하려는 용도다
      (force_full 로 하면 멀쩡한 화면 조사 수백 콜을 헛되이 다시 돌린다).
    - 그 외에는 직전 완료된 v2 스펙을 캐시·증분 기준으로 재사용한다(재생성이 싸다).
    """
    from app.models.database import async_session_maker
    from app.models.project_spec import ProjectSpec, ProjectSpecStatus
    from sqlalchemy import select, desc
    from app.services.spec_code_verifier import ensure_spec_clone

    async def _fail(reason: str):
        async with async_session_maker() as db:
            row = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
            if row:
                row.status = ProjectSpecStatus.FAILED.value
                row.failure_reason = reason
                await db.commit()
        logger.warning("[SpecScreen#%s] 실패: %s", spec_id, reason)

    try:
        clone = await ensure_spec_clone(project)
        if not clone:
            await _fail("저장소 클론에 실패했습니다.")
            return
        commit = _clone_commit(clone)

        reuse_areas = None          # 직전/seed의 영역맵(재사용하면 영역명이 흔들리지 않는다)
        prior_flows: dict = {}      # 영역별 대표 플로우 + 영역 횡단 플로우
        prior_sections: dict = {}   # 영역 요약(B-1/5/7)
        screens: List["Screen"] = []
        cache: Dict[str, dict] = {}

        if seed and seed.get("specs") and not force_full:
            # 조립만: seed의 화면 목록·스펙을 그대로 쓴다. 게이트를 재적용해 기준 변경에 맞춘다.
            reuse_areas = seed.get("areas")
            prior_flows = seed.get("flows") or {}
            prior_sections = seed.get("area_sections") or {}
            for sd in (seed.get("screens") or []):
                g = (seed["specs"] or {}).get(sd.get("id"))
                if not g:
                    continue
                sc = _screen_from_dict(sd)
                gated, _ = gate_screen(g, clone)
                screens.append(sc)
                cache[sc.id] = gated
        else:
            # 직전 완료 v2 스펙 = 화면별 캐시 + 증분 기준(last_surveyed_commit).
            # force_full 은 원칙적으로 직전을 무시하지만, resume 이면 밑천으로 실어 온다.
            prior = None
            if (not force_full) or resume:
                async with async_session_maker() as db:
                    prior = (await db.execute(
                        select(ProjectSpec)
                        .where(ProjectSpec.project_id == project.id)
                        .where(ProjectSpec.kind == SPEC_KIND_SCREEN)
                        .where(ProjectSpec.status == ProjectSpecStatus.COMPLETED.value)
                        .where(ProjectSpec.id != spec_id)
                        .order_by(desc(ProjectSpec.version)).limit(1)
                    )).scalar_one_or_none()
            prior_sd = (prior.source_data if prior else None) or {}
            prior_specs = prior_sd.get("specs") or {}
            prior_screens = prior_sd.get("screens") or []
            reuse_areas = prior_sd.get("areas")
            prior_flows = prior_sd.get("flows") or {}
            prior_sections = prior_sd.get("area_sections") or {}
            base = prior.last_surveyed_commit if prior else None

            # 증분은 직전 스펙 + 기준 커밋이 있을 때만 — force_full 은 (resume 이든 아니든)
            # 전체 인벤토리 경로를 탄다. resume 은 그 경로에서 캐시만 재사용한다.
            changed = (_changed_files_since(clone, base)
                       if (prior_screens and not force_full) else None)

            if changed is not None:
                # 증분 갱신: 인벤토리 전체 재실행하지 않는다(핵심 절감).
                affected = _affected_screen_ids(prior_sd, changed)
                changed_routes = _changed_routes(changed)
                # ⚠️ 직전 목록이 **불완전**할 수 있다(파일럿 시드처럼 한 영역만 담긴 경우).
                # 변경분만 보면 그 구멍이 영원히 메워지지 않으므로, 한 번도 조사되지 않은
                # 라우트를 매번 찾아 편입한다(스캔은 결정적·무비용).
                known = {(sd.get("route") or "").split("?")[0] for sd in prior_screens}
                unseen = {r for r in scan_routes(clone) if r not in known} - changed_routes
                if unseen:
                    logger.info("[SpecScreen#%s] 미조사 라우트 %d개 편입: %s",
                                spec_id, len(unseen), ", ".join(sorted(unseen)[:10]))
                redetected: List["Screen"] = []
                for r in sorted(changed_routes | unseen):
                    redetected.extend(await detect_screens(project.name, clone, r))
                redetected_ids = {s.id for s in redetected}
                # 화면 목록 = 재탐지 화면 + 직전 목록(재탐지된 id는 제외).
                screens = list(redetected)
                for sd in prior_screens:
                    if sd.get("id") not in redetected_ids:
                        screens.append(_screen_from_dict(sd))
                # 캐시 = 직전 스펙 − 영향 화면 − 재탐지 화면(이들만 다시 조사).
                cache = {sid: g for sid, g in prior_specs.items()
                         if sid not in affected and sid not in redetected_ids}
                logger.info(
                    "[SpecScreen#%s] 증분 갱신: 변경파일 %d, 영향화면 %d, 재탐지 라우트 %d, 재조사 %d/%d",
                    spec_id, len(changed), len(affected), len(changed_routes | unseen),
                    len(screens) - len(cache), len(screens),
                )
            elif resume and prior_screens:
                # 이어받기: **재인벤토리하지 않는다.** detect_screens(AI)는 실행마다 화면 수·이름이
                # 흔들려서(실측 66~101개), 다시 인벤토리하면 화면 목록·id가 바뀌어 커버리지가 줄고
                # 캐시가 어긋난다. 직전의 **완성된 화면 목록을 고정**하고, 그중 아직 새 프롬프트로
                # 조사되지 않은 화면만 다시 조사한다. 화면 목록이 고정이라 id가 안정적이고, 조사분이
                # 실행마다 누적돼(_pv 스탬프) 여러 레이트리밋 창에 걸쳐 수렴한다. 목록은 그대로이므로
                # 문서 화면 수가 **줄지 않는다**(새 프롬프트로 못 바꾼 화면은 직전 조사 그대로 실린다).
                screens = [_screen_from_dict(sd) for sd in prior_screens]
                cache = {sid: g for sid, g in prior_specs.items()
                         if (g or {}).get("_pv", 1) >= SURVEY_PROMPT_VERSION}
                todo = len(screens) - sum(1 for sc in screens if cache.get(sc.id))
                logger.info("[SpecScreen#%s] 이어받기: 화면 %d개 중 새로 조사 %d개(나머지 재사용)",
                            spec_id, len(screens), todo)
            else:
                # 첫 생성 / force_full(resume 아님) / diff 불가 → 전체 인벤토리 + 전 화면 조사.
                cache = prior_specs if not force_full else {}
                screens = await _inventory_all_screens(project.name, clone)
                logger.info("[SpecScreen#%s] 전체 인벤토리: 화면 %d개%s",
                            spec_id, len(screens), " (force_full)" if force_full else "")

        if not screens:
            await _fail("인벤토리에서 화면을 찾지 못했습니다.")
            return

        # ── 기능영역을 **조사보다 먼저** 정한다. 조사의 형제 목록·문서 조립·플로우/요약
        #    캐시가 전부 영역 단위이기 때문이다(예전에는 조사 뒤에 붙여서 영역이 조사에
        #    반영되지 않았다). 저장된 영역맵이 새 화면을 못 담으면 다시 도출한다.
        if reuse_areas:
            known_routes = set((reuse_areas.get("route_area") or {}).keys())
            if any(sc.route.split("?")[0] not in known_routes for sc in screens):
                logger.info("[SpecScreen#%s] 새 라우트가 있어 영역을 다시 도출합니다", spec_id)
                reuse_areas = None
        area_info = reuse_areas or await derive_areas(project.name, clone, screens)
        route_area = area_info.get("route_area") or {}
        for sc in screens:
            sc.area = _screen_area(sc, route_area)

        fresh_ids = {sc.id for sc in screens if not cache.get(sc.id)}
        # resume 이면 새 조사가 실패한 화면을 직전 조사로 대체해 목록에서 사라지지 않게 한다.
        fallback = prior_specs if (resume and prior_specs) else None
        pairs = await _survey_all(project.name, clone, screens, cache, fallback)
        if not pairs:
            await _fail("조사된 화면이 없습니다.")
            return

        # 새로 조사된 화면이 있는 영역만 플로우·요약을 다시 만든다(나머지는 캐시 그대로).
        dirty_areas = {sc.area for sc, _ in pairs if sc.id in fresh_ids}
        if force_artifacts:
            prior_flows, prior_sections = {}, {}      # 산문 계층만 새 기준으로 다시 만든다
            dirty_areas = set(_areas_present(pairs, area_info))
        flows, sections = await _build_area_artifacts(
            project.name, clone, area_info, pairs, prior_flows, prior_sections, dirty_areas)
        doc = assemble_screen_document(project.name, area_info, pairs, flows, sections)

        source_data = {
            "screens": [_screen_to_dict(sc) for sc, _ in pairs],
            "specs": {sc.id: g for sc, g in pairs},
            "flows": flows,
            "area_sections": sections,
            "areas": area_info,
            "commit": commit,
            "screen_count": len(pairs),
            "area_count": len(_areas_present(pairs, area_info)),
            "unconfirmed": count_unconfirmed(pairs),
        }

        async with async_session_maker() as db:
            row = (await db.execute(select(ProjectSpec).where(ProjectSpec.id == spec_id))).scalar_one_or_none()
            if not row:
                logger.error("[SpecScreen#%s] 행이 사라졌습니다", spec_id)
                return
            row.spec_markdown = doc
            row.source_data = source_data
            row.last_surveyed_commit = commit
            row.model = SURVEY_MODEL
            row.ticket_count = len(pairs)          # v2에선 '화면 수'
            # 변경 이력 = 완료 SPEC 티켓에서 결정적으로 뽑는다(AI 0콜). 사양 본문(코드 기반)과
            # 무관한 파생물이라 v2 에도 그대로 붙일 수 있다 → 오른쪽 변경이력 패널이 v2 에서도
            # 뜬다(엔진이 v1/v2 로 갈려도 사용자에겐 '사양 + 변경이력' 하나로 보이게). v1 의
            # 결정적 함수를 재사용한다. 실패해도 생성은 막지 않는다(빈 배열).
            try:
                from app.services.project_spec_service import (
                    _fetch_completed_tickets, _build_change_log)
                row.change_log = _build_change_log(await _fetch_completed_tickets(project.id))
            except Exception as e:  # noqa: BLE001
                logger.warning("[SpecScreen#%s] 변경이력 생성 실패(무시): %s", spec_id, e)
                row.change_log = []
            row.status = ProjectSpecStatus.COMPLETED.value
            row.failure_reason = None
            await db.commit()
        logger.info("[SpecScreen#%s] 완료 — 영역 %d개 · 화면 %d개, %d자",
                    spec_id, source_data["area_count"], len(pairs), len(doc))
    except Exception as e:  # noqa: BLE001
        await _fail(f"생성 중 오류: {e}")
