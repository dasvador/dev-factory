# 사양서 v2 (코드 기반 화면 단위) — 핸드오프

> 다른 PC/세션에서 이어받기 위한 문서. **이 문서만 읽고 작업을 재개할 수 있게** 썼다.
> 브랜치 `worktree-spec-v2-screen-based`, 커밋 `9f367e1` → `7c840ca` (2026-07-21 기준).

---

## 0. 먼저 — 이 저장소로 안 따라오는 것들 ⚠️

git으로 옮겨지지 **않는데** 작업에 필요한 것들이다. 새 PC에서 이것부터 챙겨야 한다.

| 항목 | 왜 없나 | 어떻게 |
|---|---|---|
| `.env.local` | gitignore | **기존 PC에서 복사.** 없으면 로컬 RAG가 prod RDS/S3로 붙는다 |
| `db_config.json` | gitignore | **기존 PC에서 복사.** 없으면 DB 접속 불가 → 파일럿 스크립트가 전부 실패 |
| `ai_outputs/spec_screen_pilot_218/` | gitignore | 파일럿 산출물. 필요하면 재생성(아래 3장) 또는 기존 PC에서 복사 |
| `isolated_workspaces/spec_verify_218/` | gitignore | 저장소 클론 캐시. 자동 재생성되므로 신경 안 써도 된다 |
| 작업지시서 · 기준 샘플 (아래) | 저장소 밖 | **반드시 옮길 것** — 없으면 비교 기준이 사라진다 |

**참조 문서 2개** (현재 이 PC에만 있음):
- `~/Downloads/작업지시서_서비스전체_통합사양조사.md` (16.7KB) — 발주 원문
- `~/Downloads/Telegram Desktop/spec_auth_onboarding (1).md` (30KB) — **기준 샘플**. 인증·온보딩 1영역의 기대 산출물이며, 모든 성능 비교의 기준선이다

> **저장소에 넣지 않기로 했다** (사내 문서라 git 히스토리에 남기지 않는다). 대신 담당자가
> **이메일로 직접 전달**한다. 새 PC에서 이 두 파일이 안 보이면 저장소를 뒤지지 말고 메일함을
> 확인할 것. 경로는 아무 데나 두어도 되고, 스크립트가 참조하지 않는다(사람이 비교용으로 읽는다).

또한 이 저장소의 **메모리(`~/.claude/projects/.../memory/`)도 PC 로컬**이다. 그래서 이 문서를
자기완결적으로 썼다.

### 새 PC 복원 절차

`<REPO>` = 저장소 루트(예: `~/project/jang2su/dev-factory`). **워크트리일 필요는 없다** —
새 PC에서는 그냥 clone 후 브랜치를 체크아웃하면 된다.

```bash
# 1) 코드
git clone git@github.com:WooDangTT/dev-factory.git <REPO>
cd <REPO>
git checkout worktree-spec-v2-screen-based

# 2) 파이썬 환경 (기존 PC의 venv는 옮기지 말 것 — 경로가 박혀 있다)
python3 -m venv venv && source venv/bin/activate && pip install -r requirements.txt

# 3) 자격증명 — git에 없다. 기존 PC에서 안전한 경로로 가져온다(메일 평문 전송은 피할 것)
#    <REPO>/.env.local
#    <REPO>/db_config.json

# 4) 파일럿 산출물 — 메일로 받은 spec_v2_pilot_218.zip
mkdir -p <REPO>/ai_outputs/spec_screen_pilot_218
unzip spec_v2_pilot_218.zip -d <REPO>/ai_outputs/spec_screen_pilot_218/
#    → area_document.md + 화면별 JSON 13개 (총 14파일)

# 5) 확인
cd <REPO>
./venv/bin/python -m pytest tests/test_spec_screen_service.py -q   # 53 passed
ls ai_outputs/spec_screen_pilot_218/*.json | wc -l                 # 13
./venv/bin/python scripts/spec_area_pilot.py 218                   # 재조립되면 복원 성공
```

⚠️ **스크립트는 반드시 저장소 루트에서 실행해야 한다.** `ai_outputs/`·`isolated_workspaces/`
경로를 **현재 디렉토리 기준**으로 잡기 때문에, 다른 곳에서 실행하면 산출물을 못 찾고 조사부터
다시 하게 된다(opus 26콜 ≈ 20분 낭비).

⚠️ `isolated_workspaces/spec_verify_218/`(저장소 클론 캐시)는 **옮길 필요 없다.** 5번의
`spec_area_pilot.py`가 자동으로 새로 클론한다(첫 실행만 1~2분).

**zip에 없는 것**: `3-4_screens.md`는 `area_document.md`의 부분집합이라 뺐다. 필요하면
`spec_screen_pilot.py`가 다시 만들지만, 그건 전체 재조사라 굳이 만들 이유가 없다.

---

## 1. 무엇을, 왜 만드는가

**목표**: 프로젝트 #80(minnanocare)의 사양서를 **코드를 원천으로, 화면 단위로** 다시 만든다.
독자는 QA·기획자이며, 문서를 들고 화면을 열어 하나씩 대조한다.

**왜 기존 것으로 안 되나**: 기존 사양서(`project_spec_service.py`, PR #105~128)는 **완료 티켓
텍스트**를 합성한다. 티켓은 델타 기록이지 상태 기술이 아니라서 (a) 티켓에 안 걸린 화면을 못 적고
(b) 화면 문구를 원문 그대로 전수 열거할 수 없다.

### 발주측 회신으로 확정된 사항 (되묻지 말 것)

| | 결정 |
|---|---|
| 용도 | **QA 테스트 케이스 도출의 기준 문서** |
| 범위 | 프로젝트 #80 이용자용만 (어드민 제외) |
| 기존 사양서 | **대체** (공존 아님) |
| 원전(技術仕様書) | **없음** → 전 영역 「原典なし・画面読み取り」, 원전 절번호 병기(2-8) **삭제** |
| 화면 정의 | 라우트 + **모달·스텝·탭 포함** (≈70화면) |
| 문언 범위 | **눈에 보이는 문구만** (접근성 라벨·내부 문구 제외) |
| 문서 | **1본** (분책 안 함) |
| 대표 플로우 | mermaid + 화살표 스텝 **병기** |
| 화면 경로 표기 | `/login` **허용**, API 경로 금지 |
| 「未確認」 | **문서에 남긴다** (조용히 버리지 않음) |
| 갱신 | **수동** (티켓 완료 자동 훅 없음) |
| 합격 기준 | 대표 화면 N개를 QA가 화면과 대조 → 불일치 0건 |

### 제외 확정 (다시 논의 불필요)
2-8 원전 절번호 병기 / 4장 분책 / 영역 횡단 화면맵(다중 저장소) / 문언 전수(접근성 라벨까지).

---

## 2. 설계 — 왜 이런 구조인가

```
인벤토리(AI+게이트) → 조사(AI) → 게이트(결정적) → 커버리지(결정적)
                                  → 보정(AI+게이트) → 렌더링(결정적)
```

**핵심: 모델은 JSON을 내고, 마크다운은 코드가 만든다.** 이유 셋:

1. **게이트를 필드 단위로 걸 수 있다.** 화면 문구마다 `evidence_file`이 붙고, 그 파일에 그
   문자열이 실존하는지 문구 하나하나 검사한다. 산문으로 받으면 불가능하다.
2. **갱신해도 문구가 유실되지 않는다.** 갱신 = JSON 갱신 + 재렌더. 기존 증분 패치
   (`_patch_section`)처럼 섹션을 통째로 모델에게 재작성시키지 않는다.
3. **「미확인」을 셀 수 있다** → 합격 기준을 숫자로 판정.

**게이트 원칙**: *모델은 제안하고, 코드가 판정한다.* 기존 `spec_code_verifier`·
`spec_flow_service`와 같은 철학이며, 다만 여기서는 탈락분을 **버리지 않고 「미확인」으로 남긴다**.

### 반드시 지켜야 할 불변식 (깨면 문서가 거짓말을 한다)

- **폐기된 문구는 로그에만.** 문서의 「미확인」에는 *무엇이* 미확인인지만 적는다. 값이
  인쇄되면 QA에게 '확인 못 한 후보값'으로 읽혀 세탁된다.
  → `test_rejected_literal_goes_to_the_log_never_to_the_document`
- **구현 식별자(`${...}`)는 문서에 절대 안 나간다.** 검증을 통과했더라도 `{…}`로 치환.
  → `test_gate_never_prints_implementation_identifiers`
- **전이도는 AI로 그리지 않는다.** 화면 사양의 `next`에서 결정적으로 생성 → 3-2와 3-4가
  원리적으로 어긋날 수 없다.
- **접거나 생략하면 건수를 밝힌다.** 조용히 빼면 "사양에 없다"로 오해된다.

---

## 3. 현재 상태

### 있는 것
| 파일 | 줄 | 내용 |
|---|---|---|
| `app/services/spec_screen_service.py` | 952 | 인벤토리·조사·게이트·커버리지·보정·Part A·렌더링 |
| `tests/test_spec_screen_service.py` | 618 | **53개 전부 통과** (전체 스위트 1126 passed) |
| `scripts/spec_screen_pilot.py` | 130 | 화면 조사 파일럿 |
| `scripts/spec_inventory_pilot.py` | 92 | 인벤토리 탐지 검증 |
| `scripts/spec_area_pilot.py` | 105 | Part A 조립 (저장된 JSON 재사용) |

### 없는 것 (다음 작업)
- **3-0 기능영역 일람 / 3-1 영역 개요** — 미구현
- **전체 라우트 인벤토리 실행** — 인증 6개 라우트만 검증했다. 나머지 25개 미실행
- **DB·UI 연결** — `ProjectSpec.source_data`(JSON) + `last_surveyed_commit` 컬럼 추가,
  생성 버튼, `/spec` 렌더링 전부 미착수. **지금은 CLI로만 돌아간다**
- **갱신 경로** — 커밋 diff → 변경 파일 → 화면 역인덱스 → 영향 화면만 재조사. 설계만 있고 미구현
- **CLAUDE.md 반영** — 일부러 안 했다(미연결 상태라 "동작하는 기능"으로 오독될 위험)

### 실행 방법
```bash
# 워크트리 기준. venv는 본체 것을 쓴다(워크트리에 venv 없음).
cd <repo>/.claude/worktrees/spec-v2-screen-based
PY=<repo>/venv/bin/python

$PY -m pytest tests/test_spec_screen_service.py -q     # 53 passed

$PY scripts/spec_screen_pilot.py 218                    # 인증·온보딩 13화면 (~20분, opus 26콜)
$PY scripts/spec_screen_pilot.py 218 "로그인=/login"     # 화면 지정 (배관 확인용, ~2분)
$PY scripts/spec_inventory_pilot.py 218                 # 인벤토리 탐지 (6라우트, ~5분)
$PY scripts/spec_area_pilot.py 218                      # Part A 조립 (플로우 1콜)
```
⚠️ 출력을 `| tail -N`으로 파이프하면 **중간 로그가 버퍼에 갇힌다.** 진행을 보려면 파이프하지 말 것.
⚠️ Claude CLI 레이트리밋은 **티켓 실행과 공유**된다. `CONCURRENCY=3` 이상 올리지 말 것.

---

## 4. 실측 기준선 (재현되어야 할 숫자)

프로젝트 **218**(`care-dev2` = `minnanocare-jp @ dev2`), 인증·온보딩 13화면.
dev2는 dev와 동기화되어 있다(2026-07-21 사용자가 sync+push).

| 지표 | 기준 샘플 | 현재 |
|---|---|---|
| 고유 화면 문구 | 29 | **186** |
| 대표 플로우 | 14 | **28** (정상 6 / 예외 22) |
| mermaid | 0 | 29 |
| 문구 커버리지 | — | **91%** (128/141, 근거 파일 단위) |
| 게이트 탈락(지어낸 값) | — | **0건** / 요소 167개 |
| 전이도 연결률 | — | 28/38 (74%) |
| 미확인 | 46 | 39 |
| 문서 크기 | 16,456자 | 52,796자 |

> **커버리지는 반드시 「근거 파일 단위」로 재라.** 화면 단위로 재면 `OnboardingFlow.tsx` 한
> 파일에 6화면이 들어 있어 옆 화면 문구가 '누락'으로 잡히고 91%가 45%로 보인다.

### 기준 샘플에서 코드로 확정한 오류 3종 (이 작업의 정당성)
1. 「이메일 입력란: 라벨 없음」 → 실제 `LoginClient.tsx:158`에 `<label>` 존재
2. 인라인 링크 「こちら」 → 코드에 없음. 실제는 「認証コードを入力／再送する」
3. 「온보딩 완료 → `/dashboard`」 **16회** → 실제는 완료 화면(「登録が完了しました」)을 거쳐
   `/elderly`. **그 완료 화면은 샘플에 아예 없다** (인벤토리 탐지가 찾아냄)

---

## 5. 알려진 한계 / 함정

1. **실행 간 변동이 실재한다.** 같은 화면을 두 번 조사했더니 `メール認証が必要です。` 등 2건이
   사라졌다. 게이트는 "지어낸 값"만 막고 "빠뜨린 값"은 못 막는다 → **커버리지 지표가 이걸
   잡는 유일한 장치**다. 갱신할 때마다 확인할 것.
2. **커버리지 100%는 목표가 아니다.** 누락 목록에는 `リクエストボディが不正です` 같은 API 내부
   오류가 섞인다. 보정 패스가 "화면에 보이는가"를 판정해 거른다(자동 삽입 금지).
3. **`edge_class`는 키워드 휴리스틱**(「戻る」·"세션" 등). 표시 계층이므로 오분류돼도 문서가
   틀리진 않지만 완전하지 않다.
4. **플로우 게이트가 `{…}` 자리표시자를 의역하면 폐기한다.** 실측 1건 손실
   (모델이 `{메일주소}`로 씀). 플로우 프롬프트에 "`{…}`는 그대로 베껴라" 추가하면 해결.
5. **`AUTH_SCREENS`/`ORDER`/`NAMES`는 손으로 적은 목록**(`spec_screen_pilot.py`,
   `spec_area_pilot.py`). 전체 확대 시 인벤토리 탐지 결과로 대체해야 한다.
6. **인벤토리 정답지가 틀렸던 전례**가 있다 — `spec_inventory_pilot.py`의 `GROUND_TRUTH`에서
   `/onboarding`은 5가 아니라 **6**이 맞다(샘플이 완료 화면을 빠뜨림). 현재 코드는 5로 되어 있으니
   고쳐야 한다.
7. **한국어 슬러그 회귀 주의.** `_slug`가 ASCII만 남기면 한국어 화면명이 전부 같은 id로 뭉개져
   중복 제거에 사라진다(실제로 겪음). `test_gate_screens_dedupes_and_skips_nameless` 참조.

---

## 6. 다음 작업 (권장 순서)

1. **산출물 리뷰** — `area_document.md`를 발주측/QA에 보여 포맷·상세도 확정.
   70화면으로 넓힌 뒤 갈아엎는 것보다 훨씬 싸다. *(사용자는 2026-07-21 시점에 "다 괜찮다,
   3-2만 복잡하다"고 확인 → 3-2는 이미 수정 완료)*
2. **인벤토리 전체 실행** — 31개 라우트 → 화면 수·소요시간·비용 실측. UI 설계(진행 표시·야간
   배치 여부)의 근거가 된다. `GROUND_TRUTH` 수정(5→6)도 같이.
3. **3-0 / 3-1 구현** — 기능영역 일람(라우트 트리에서 초안 → 사람 확인 1회로 고정) + 영역 개요.
4. **DB·UI 연결** — `ProjectSpec.source_data`(JSON, 렌더 입력 스냅샷) + `last_surveyed_commit`
   컬럼. 기존 `/spec` 화면·버전·export 재사용.
5. **갱신 경로** — `last_surveyed_commit`~HEAD diff → 변경 파일 → `screens.json` 역인덱스로
   영향 화면만 재조사 → 전체 재렌더. `code_review_service`의 `last_reviewed_commit` 패턴 재사용.
6. **기존 파이프라인 정리** — 새 문서가 합격한 **뒤에** 티켓 기반 자동 갱신 훅을 끈다.
   지금 끄면 교체 전까지 기존 문서가 낡는다.

---

## 7. 참고

- 관련 PR (기존 사양서 기능, 배경 이해용): #105 #106 #124 #125 #126 #127 #128
- 재사용 중인 것: `spec_code_verifier.ensure_spec_clone()` (클론, 10분 TTL),
  `claude_service._run_claude(prompt, model=, cwd=)`
- 프로젝트 218 = `minnanocare-jp @ dev2`. **프로젝트 80은 alpha 서버에 있고 브랜치는 `dev`**
  (로컬 DB에는 80이 없다). 로컬 테스트는 218로.
- 설계 근거는 **코드 주석과 커밋 메시지에 상세히 남겼다.** 특히
  `spec_screen_service.py`의 모듈 docstring과 각 게이트 함수 주석을 먼저 읽을 것.
