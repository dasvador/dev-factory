"""Code Review Service — E2E 검수를 통과한 dev 배포 코드에 대해
보안/인프라 크리티컬 이슈를 자동 리뷰하고 [CODE REVIEW] 티켓으로 등록한다.

TO-BE 파이프라인: 개발완료 → dev 배포 → E2E(브라우저 테스트) 통과
  → (진행중 티켓 없음 = 검수 게이트가 이미 보장) → 코드 리뷰 → [CODE REVIEW] 티켓.

원칙:
- diff 위주: 마지막 검수 커밋(base) 이후 변경된 프로덕션 파일의 실제 코드 diff만 리뷰.
- 커밋당 1회: project.last_reviewed_commit == head 면 스킵, 리뷰 후 head로 기록(이슈 0개여도).
- 별도 상태 표시 없음: [CODE REVIEW] prefix 티켓만 등록(category=BUG, REGISTERED).
- 무한루프 방지: 커밋당 1회 + 열린/완료 [CODE REVIEW] 티켓 dedup + 체인 방지(자기가 만든 티켓 재리뷰는 커밋당 1회 가드로 차단).
- 실패는 로깅만 — 검수/파이프라인을 절대 막지 않는다.
"""
import asyncio
import json
import logging
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import List, NamedTuple, Optional

from app.services.claude_service import ClaudePromptTooLongError, warn_on_long_titles

logger = logging.getLogger(__name__)

# 리뷰어에게 넘기는 diff 의 상한. 넘으면 **앞부분만** 가고 뒤는 영영 리뷰되지 않는다
# (`_record_reviewed` 가 포인터를 전진시키므로 다음 밤에 다시 오지 않는다).
#
# ⚠️ 60,000 이었을 때 실측: 08-02~08-11 보유 로그에서 절단 3건 — #70 132,979 · #71 87,761 ·
# #91 157,903. 마지막 것은 **38%만 보고 0건을 냈다.** 같은 기간 `SCOPE_OVERSIZED`(커밋 수
# 게이트)는 0건이라, 커밋 수로는 안 걸리면서 바이트로 잘리는 이 축이 실제 유실 경로였다.
# 200,000 은 관측 최대(157,903) 대비 27% 여유이고, 프롬프트 전체로도 opus 창의 1/4 수준이다.
#
# ⚠️ **쪼개서 여러 번 리뷰하지 않는다** — 비용이 파일 수에 비례해 폭증한다(CLAUDE.md 의 기존
# 결정). 상한을 넘으면 여전히 잘리고, 그 사실을 프롬프트·티켓 본문·경고 로그 세 곳에 남긴다.
#
# ⚠️ **그런데 200,000 도 첫날 밤에 넘었다** — 2026-08-14 00:01 #70 `43611004..23c3eed9`
# 260,586자. 그리고 잘린 자리가 문제였다: `git diff` 는 **경로 알파벳순**으로 출력되므로
# 무엇이 잘릴지가 위험도와 **무관하다.** 그날 리뷰어가 못 본 18파일에 `src/lib/auth/
# validation.ts` · `signup/SignupClient.tsx` · `reset-password/ResetPasswordClient.tsx` ·
# `mypage/PasswordChangeModal.tsx` · `lib/db.ts` 가 들어 있었고, 그 밤의 티켓이 #3329(소셜
# 로그인 추가 + 패스워드 최소길이 변경)·#3330·#3331 이라 **비밀번호 정책을 바꾼 diff 를
# 보안 리뷰가 한 줄도 안 읽은 채 prod 로 나갔다**(08-14 09:36 릴리즈). 사람이 손으로 재리뷰해
# 0건을 확인했지만, 그 재구성을 매번 사람이 할 수는 없다.
#
# 그래서 상한을 올리는 대신 **넘친 몫을 다시 리뷰한다**(`_MAX_REVIEW_PASSES`). 위의 "쪼개서
# 여러 번 리뷰하지 않는다" 와 충돌하지 않는다 — 그 금지는 **파일 수에 비례하는 N분할**이고,
# 이건 **바이트에 비례**한다(아래 종료 보장 참조. 실측 2026-08-14 수동 재현: 넘친 몫
# 18파일 60,694자 = 165초, 본 몫 214,229자 = 257초, 워치독 1800s 의 1/11 · 1/7).
_MAX_DIFF_CHARS = 200000

# 한 리뷰 범위에 허용하는 리뷰 호출 횟수. 1차가 상한에 걸려 잘리면 **잘린 파일들만** 모아
# 다음 패스를 돈다. 마지막 패스도 넘치면 그 잔여분은 리뷰되지 않으며, 그 사실을
# `OVERFLOW_UNREVIEWED` 로 남긴다(이 계약은 값과 무관하게 유지된다 — 값은 경계를 옮길 뿐이다).
#
# ⚠️ **2 였을 때 3밤 연속으로 새어 나갔다**(2026-08-28·29·30, 보유 로그 기준):
#     08-28 #71  564,300자 / 73파일 / 25커밋 → 1차 200K → 2차 377,588 → 200K → **20개 유실**
#     08-29 #70  439,579자 / 77파일 / 35커밋 → 1차 200K → 2차 234,132 → 200K → **7개 유실**
#     08-30 #70  360,769자 /131파일 / 40커밋 → 1차 200K → 2차 167,024(상한 미달) → 전량 커버
# 커밋 수는 25·35·40 으로 `OVERSIZED_COMMIT_COUNT`(150) 한참 아래다 — **커밋 수 게이트로는
# 안 걸리면서 바이트로 새는 축**이고, 그래서 그 임계를 만져서는 못 고친다.
#
# 유실이 실제 결함을 통과시켰다는 직접 증거가 있다: 08-28 에 안 읽힌 20개를 사람이 리뷰해
# 저장형 XSS 를 찾았다(티켓 #3779). 싱크(`CrmTemplatesClient.tsx`)는 1차에서 읽혔고
# 소스(`crmTemplateInput.ts`)·렌더러(`crmTemplate.ts`)가 안 읽힌 쪽에 있었다 —
# **사슬의 반쪽만 보면 보이지 않는다.**
#
# 🔴 **종료는 희망이 아니라 파생값이다.** 파일당 상한(`_MAX_FILE_DIFF_CHARS`)이 전역 상한보다
# 작다는 관계가 테스트로 강제돼 있으므로(`test_the_per_file_cap_stays_below_the_global_cap`),
# 넘침이 있는 패스는 **최소 `_MAX_DIFF_CHARS - _MAX_FILE_DIFF_CHARS` = 160,000자를 반드시
# 소비한다.** 따라서 필요한 패스 수는 `ceil(전체 / 160,000)` 로 위에서 막힌다. 그 관계가
# 깨지면(파일당 상한 ≥ 전역 상한) 진행이 0 인 패스가 생겨 이 상수만이 종료를 보장하게 된다.
#
# 값 4 의 근거:
#   - 관측 최대 범위 564,300자가 **3 패스**로 완주한다(200K → 200K → 177,588). 08-29 도 3.
#   - 파생 상한상 4 패스 ≈ 640,000자까지 덮는다(관측 최대의 1.13배).
#   - 벽시계: 관측 최대 패스 535s × 4 ≈ 36분 < 밤 창 180분. 20분 틱 기준 최대 2틱.
#     (`code_review` 잡은 APScheduler `max_instances` 기본 1 이라 겹치면 **중복 실행이 아니라
#      스킵**이다 — 대가는 그 밤에 리뷰하는 프로젝트 수가 주는 것이지 이중 리뷰가 아니다.)
#   - 비용: 큰 범위인 밤에만 발동한다(보유 9밤 중 2밤). opus 호출 2 → 최대 4.
#
# ⚠️ **`RANGE_PASSES` 가 4 에 반복해서 닿으면 이 숫자를 올리지 말 것.** 그건 범위가 구조적으로
# 커졌다는 신호이므로 `SCOPE_OVERSIZED` 임계나 배포 빈도를 보는 것이 맞다.
#
# 🔴 **이 값과 티어 정렬(`order_files_by_risk`)은 분리할 수 없다 — 정렬은 유실 개수를 줄이지
# 않는다.** 비용 때문에 값을 되돌리려는 사람이 변이 테스트가 왜 깨지는지 알 수 있도록 두 밤을
# 2×2 로 재생한 값을 적어 둔다(미리뷰 파일 수, 08-28 #71 / 08-29 #70):
#
#                  2패스        4패스
#     정렬 OFF     20 / 7       0 / 0
#     정렬 ON      22 / 9       0 / 0      ← 2패스에서는 정렬이 **더 많이** 잃는다
#
# ⚠️ 방향을 착각하기 쉽다(초안에서 실제로 반대로 적었다). 정렬이 하는 일은 잃는 **개수**를 줄이는
# 것이 아니라 잃는 **것의 위험도**를 낮추는 것이다 — 작은 경계 파일들을 앞으로 당기면 예산이
# 다르게 쪼개져 경계에 걸치는 파일이 오히려 늘 수 있다. 그러므로 **패스 수를 되돌리면 정렬이
# 그 손해를 메워 주기는커녕 개수로는 악화된다.** 유실을 0 으로 만드는 것은 패스 수뿐이고,
# 정렬은 「그래도 넘칠 때 무엇을 잃을지」를 고르는 장치다. 둘은 함께여야 한다.
_MAX_REVIEW_PASSES = 4

# 한 파일이 전체 예산을 통째로 먹지 못하게 하는 **파일당** 상한. 전역 상한(`_MAX_DIFF_CHARS`)
# 을 넘는 diff 에서만 적용한다 — 정상 범위(대부분)는 지금과 바이트 단위로 동일하게 흐른다.
#
# 왜 필요한가(2026-08-15·16 #70, 이틀 밤 전멸): `git diff` 는 **경로 알파벳순**으로 출력하므로
# `public/data/facility_data.js` 가 `src/` 보다 앞선다. 그 두 생성 데이터 파일이 **삭제**되면서
# git 이 본문 전체를 `-` 줄로 찍어 diff 가 62MB 가 됐고, 200,000자 예산을 그 지워진 데이터가
# 통째로 먹었다.
#
# ⚠️ **죽은 자리는 "프롬프트 거절"이 아니다**(초안의 서술은 틀렸고, PR #220 리뷰가 CLI
# 트랜스크립트로 잡아냈다). 초기 프롬프트 203,000자 = **185,433 토큰이 정상 수락**됐고
# (창의 **93%**), 리뷰어는 Bash 로 `ls`·`git log`·`wc -l` 까지 실제로 돌렸다. 죽은 것은
# **두 번째 요청**이다 — 남은 7% 로는 툴 결과를 담은 다음 턴이 들어가지 않는다. 즉 실패의
# 성질은 "입력이 커서 거절"이 아니라 **"입력이 창을 거의 다 먹어 툴 사용 여유가 없다"** 이고,
# 처방이 파일당 상한인 이유도 그것이다(실측: 같은 범위가 파일당 상한 뒤 129,427자 =
# **118,969 토큰 = 창의 59%**(생성 193,344 bytes) → 툴 여유가 생긴다. 기준점 — 08-14 정상 완주가 143,064
# 토큰(72%), 08-15 사망이 185,433 토큰(93%)이다).
# CJK 밀도 자체는 사실이다 — 같은 203,000자에서 **0.91 vs 0.70 tok/char**(약 30% 차이).
#
# 포인터가 전진하지 않아 20분마다 같은 실패를 9회/밤 반복했고, 이틀 뒤 커밋이 50개로 불어
# `SCOPE_OVERSIZED` 에 걸려 포인터만 전진했다 — 그 범위(50커밋·운영 82파일)는 사람이 수동으로
# 리뷰해서 메웠다(지적 2건 확보).
#
# ⚠️ `files_exceeding_cap_alone` 이 그 두 파일을 정확히 짚었지만, 그 목록은 **2차 입력에서만**
# 쓰였다. 1차는 여전히 그 파일들을 데려갔다. 그래서 전역 상한을 올리는 것으로는 못 고친다 —
# 필요한 것은 "한 파일이 예산을 독식하지 못하게" 하는 쪽이다.
#
# 값의 근거(2026-08-18 실측, #70 `23c3eed9..4fdc714b` 운영 79파일의 파일별 diff 크기):
#     중앙 2,466 · p90 11,663 · 정상 소스 최대 27,938(`ElderlyTabs.tsx`)
#     20,000 초과는 4개뿐이고 그중 2개가 위 생성 데이터(41.9MB · 20.2MB)
#
# ⚠️ **"40,000 이 정상 최대의 1.4배라 부수 피해가 0" 은 틀린 근거다**(초안의 주장이고, PR
# #220 리뷰가 4개 저장소 619범위 독립 측정으로 반증했다). 40,000 을 넘는 **정상 소스가 실재**
# 한다 — `AssessmentSection.tsx` 201,177 · `db.ts` 122,212 · `page.tsx` 93,721 등 13개(main
# file-diff 의 1.1%). 위 분포는 표본이 범위 하나뿐이었다.
#
# 부수 피해가 없는 진짜 이유는 **값이 아니라 조건**이다 — 이 상한은 `_MAX_DIFF_CHARS` 를 넘는
# diff 에서만 적용되고, 619범위 중 그런 경우는 3건뿐이며 그중 큰 소스와 실제로 겹친 것은 1건
# (대형 머지, `SCOPE_OVERSIZED` 가 먼저 잡는다)이다.
# ⚠️ 그러므로 **이 상한을 무조건 적용으로 바꾸지 말 것.** 조건을 떼는 순간 위 13개처럼 정상
# 리뷰가 잘리기 시작하고, 그 유실은 `PER_FILE_CAPPED` 한 줄로만 보인다.
_MAX_FILE_DIFF_CHARS = 40000

# 파일당 상한에서 자를 때 **줄 경계까지 되감는 최대 거리**. 이보다 멀면 되감지 않고 상한에서
# 그대로 자른다 — 되감기가 무제한이면 한 줄이 수만 자인 파일(생성 데이터·압축 번들)에서
# 본문이 통째로 사라진다.
#
# 실측(PR #220 재리뷰, 4개 저장소 619범위 운영 diff 의 `+`/`-` 줄 길이 전수):
#     정상 소스 230,090줄 — median 32 · p99.9 407 · **max 1,517** · 2,000 초과 **0건**
#     2,000 을 넘는 7줄은 전부 SVG(2,087~2,843)와 `facility_data.js`
#
# ⚠️ **값의 정밀도는 중요하지 않다 — 오차의 방향이 비대칭이기 때문이다.** 너무 작으면 반쪽
# 줄 하나가 남을 뿐이고, 없으면(무제한 되감기) 본문 **전체**가 사라진다. 500~5,000 어디를
# 골라도 동작한다. 이 상수를 조정하려는 사람은 그 비대칭을 먼저 볼 것.
_MAX_CUT_REWIND = 2000
_ISSUE_START = "<<<ISSUES_JSON>>>"
_ISSUE_END = "<<<END_ISSUES_JSON>>>"

# **리뷰 자체를 이 오프피크 KST 창에서** 수행한다(run_scheduled_review). 검수 통과 시엔 티켓을
# 만들지 않고 `last_reviewed_commit != last_tested_commit`(=아직 리뷰 안 한 검수완료 커밋)만
# "리뷰 대기" 신호로 남긴다. 밤 창에서 전용 잡이 그 프로젝트의 **현재 diff**를 리뷰→REGISTERED
# 티켓 생성(즉시 처리). 리뷰와 수정이 둘 다 현재 코드 기준이라 **생성↔수정 gap/ stale finding 없음**.
# 여유 슬롯만큼만(드립) 프로젝트를 리뷰해 낮 피크에 3슬롯을 다투지 않게 한다.
# (alpha p80 6월 실측 최저 부하 구간 = 00~03시 KST). See CLAUDE.md.
PROMOTE_WINDOW_START_HOUR = 0   # 00:00 KST inclusive
PROMOTE_WINDOW_END_HOUR = 3     # 03:00 KST exclusive

# ── 생성 데이터 파일: 리뷰 diff 에서 제외 ─────────────────────────
#
# **`_is_production_file` 에 넣지 않는 것이 요점이다.** 그 함수는 diff 범위뿐 아니라
# 게이트의 **근거 판정**(`gate_issues`: 이 파일을 근거로 인정하는가)과 부재 검증
# 스캔에도 쓰인다. 거기서 빼면 그 파일을 인용한 **정당한 지적이 조용히 기각된다** —
# `_NON_PRODUCTION_DIR_SEGMENTS` 가 부분문자열 매칭을 버린 것과 같은 이유다.
# 여기서 답하는 질문은 "운영 코드인가"가 아니라 **"리뷰 예산을 쓸 값어치가 있는가"** 다.
#
# ── 왜 필요한가 ────────────────────────────────────────────
# 파일당 상한(`_MAX_FILE_DIFF_CHARS`)은 **한 파일의 독식**만 막는다. 생성 데이터가
# **여러 개** 걸리면 각각 상한까지 먹어 전역 예산(`_MAX_DIFF_CHARS`)을 통째로 소진한다.
# 실측 #70: `public/data/` = **50파일 136,499,839바이트**가 전부 생성된 시설 데이터이고,
# 그중 둘(`facility_data.js`·`facility_data_lite.js`)이 삭제되면서 만든 62MB diff 가
# 2026-08-15·16 이틀 밤 코드리뷰를 통째로 죽였다(`Prompt is too long` 18회).
#
# ── 왜 `public/` 전체가 아닌가 ──────────────────────────────
# `public/` 나머지는 PNG(assets/)와 **실제로 리뷰 가치가 있는 HTML** 이다 —
# `public/assessment_tool.html` 은 리뷰가 직접 인용한 적이 있고(#3299 가 `:1006` 을 짚었다),
# `public/terms.html`·`privacy.html` 은 티켓이 계속 고치는 대상이다. `public/` 을 통째로
# 빼면 그것들이 같이 사라진다.
#
# ⚠️ 이 목록은 **측정한 것만** 넣는다. 현재 #70 에만 `public/data/` 가 있고
# (#71·jang2su-prototype = 0개), 나머지 프로젝트에서는 무동작이다. 늘릴 사람은
# 그 경로가 정말 생성물인지 저장소에서 확인하고 근거를 여기 적을 것.
_GENERATED_DATA_PATH_PREFIXES = ("public/data/",)


def split_generated_data(paths):
    """`(리뷰할 파일, 제외한 생성 데이터 파일)` — 순수 함수, AI 0콜.

    제외분을 **버리지 않고 돌려주는** 이유는 호출부가 로그에 이름을 남기기 위해서다.
    조용히 빼면 "리뷰했다"와 "안 보고 지나갔다"가 로그에서 구분되지 않는다 — 이 서비스가
    반복해서 치른 실패다(`SCOPE_OVERSIZED`·`DIFF_TRUNCATED`·`PER_FILE_CAPPED` 가 전부
    같은 교훈의 산물이다).
    """
    keep, dropped = [], []
    for raw in paths or []:
        rel = str(raw).replace("\\", "/")
        (dropped if rel.startswith(_GENERATED_DATA_PATH_PREFIXES) else keep).append(raw)
    return keep, dropped


# ── 위험도 순서 ──────────────────────────────────────────────────────────────
#
# `git diff` 는 파일을 **경로 알파벳순**으로 출력한다. 그래서 상한에 걸려 잘릴 때
# **무엇이 잘릴지가 위험도와 아무 상관이 없다.** 이 파일은 그 사실을 세 곳(전역 상한·
# 파일당 상한·2차 패스 주석)에서 문제로 적어 놓고도 한 번도 고친 적이 없다.
#
# 실측으로 대가를 치렀다:
#   2026-08-14 #70  못 본 18파일에 `src/lib/auth/validation.ts`·`signup/SignupClient.tsx`·
#                   `reset-password/ResetPasswordClient.tsx`·`mypage/PasswordChangeModal.tsx`·
#                   `lib/db.ts` — 비밀번호 정책을 바꾼 diff 를 보안 리뷰가 못 읽고 prod 로 갔다
#   2026-08-28 #71  누락 20개에 `src/middleware.ts`·`src/lib/crmWebhook.ts`·`src/lib/db.ts`
#   2026-08-29 #70  누락 7개에 `src/lib/weeklyServicePlanAuth.ts`(권한 판정)
# 셋 다 `src/lib/a…`·`src/lib/c…`·`src/lib/w…`·`src/middleware.ts` 라 알파벳순에서 뒤로 밀린
# 것뿐이고, 08-28 의 세 파일은 합쳐도 25KB 남짓이다 — 순서만 달랐으면 1차에 들어갔다.
#
# ⚠️ **이 목록이 틀려도 파일이 빠지지 않는다 — 순서만 바뀐다.** 그 성질이 손으로 관리하는
# 목록을 여기서 허용하는 이유다(`DEPLOY_KEY_MAP` 이 stale UUID 로 배포를 죽인 것과 다르다).
# 오분류의 대가는 "위험한 파일이 2차로 밀린다" 이고, 그건 지금 상태(무작위)보다 나쁠 수 없다.
#
# ⚠️ **`_is_production_file` 로 옮기지 말 것.** 그 함수는 게이트의 **근거 판정**
# (`gate_issues`)과 부재 검증 스캔에도 쓰여서, 거기서 순서·포함을 손대면 그 파일을 인용한
# **정당한 지적이 조용히 기각된다**(PR #225 리뷰가 짚은 자리). 여기서 답하는 질문은
# "운영 코드인가"가 아니라 **"먼저 읽어야 하는가"** 다.
# ⚠️ **`/api/` 는 티어 0 이 아니다 — 티어 0 을 통째로 무력화한다.** 초안은 `/api/` 를 경계로
# 묶었는데, 실측하면 티어 0 바이트의 **72~75% 가 API 라우트**였다(08-28 #71 64,244/88,984 ·
# 08-29 #70 71,357/95,321). 티어 안은 안정 정렬이라 `src/app/api/…` 가 `src/lib/…`·
# `src/middleware.ts` 보다 앞서고, 실제로 `src/middleware.ts` 는 티어 0 내부 30/30,
# `src/lib/auth/rbac.ts` 27/30, `weeklyServicePlanAuth.ts` 30/30 이었다 — **티어 0 총량이
# 200,000 을 넘는 순간 이 절이 고친 실패가 티어 0 안에서 그대로 재현된다.**
# 갈라 놓으면 티어 0 이 08-28 `5개/24,740자` · 08-29 `6개/23,964자` 로 떨어지고, 그 두 밤에
# 실제로 유실됐던 `crmWebhook.ts`·`db.ts`·`middleware.ts`·`weeklyServicePlanAuth.ts` 가 전부
# 거기 들어간다. API 라우트는 여전히 두 번째로 읽히므로 잃는 것이 없다.
_RISK_TIER_0_EXACT = ("src/middleware.ts", "middleware.ts")
_RISK_TIER_0_SEGMENTS = ("/auth/",)
_RISK_TIER_0_NAME_HINTS = (
    "auth", "session", "csrf", "rbac", "permission", "webhook", "token",
    "password", "login", "guard", "db.ts",
)
_RISK_TIER_1_SEGMENTS = ("/api/",)
# TypeScript SPA + API / API only (app/core/stacks.py): the API is the `api/` workspace at the root,
# so its routes are `api/src/routes/…` — no leading `/api/` segment to match above
_RISK_TIER_1_PREFIXES = ("api/src/routes/",)
# ⚠️ 여기에 `src/app/api/` 를 넣지 말 것 — `/api/` 가 티어 1 에서 먼저 잡으므로 **도달 불가능한
# 죽은 코드**가 된다(초안에 실제로 그렇게 들어가 있었다).
_RISK_TIER_2_PREFIXES = ("src/lib/", "lib/", "api/src/lib/", "web/src/lib/")


def _risk_tier(rel: str) -> int:
    """0(먼저) ~ 3(나중). 경계·인증 → API 라우트 → 라이브러리 → 나머지."""
    low = rel.lower()
    name = low.rsplit("/", 1)[-1]
    if low in _RISK_TIER_0_EXACT:
        return 0
    if any(seg in low for seg in _RISK_TIER_0_SEGMENTS):
        return 0
    if any(h in name for h in _RISK_TIER_0_NAME_HINTS):
        return 0
    if any(seg in low for seg in _RISK_TIER_1_SEGMENTS) or low.startswith(_RISK_TIER_1_PREFIXES):
        return 1
    if low.startswith(_RISK_TIER_2_PREFIXES):
        return 2
    return 3


_RISK_TIER_COUNT = 4


def order_files_by_risk(paths):
    """위험도 순으로 재배열한다 — 순수 함수, AI 0콜.

    같은 티어 안에서는 **원래 순서를 유지**한다(안정 정렬). git 이 주던 알파벳순이 티어
    안에서 그대로 보존되므로, 잘리는 자리 말고는 오늘과 읽는 순서가 같다.

    ⚠️ **입력과 출력의 집합이 항상 같다.** 이 함수는 무엇도 버리지 않는다 — 버리는 판단은
    `split_generated_data` 하나뿐이고, 그 함수는 제외분을 돌려줘 호출부가 이름을 남긴다.
    """
    items = list(paths or [])
    return sorted(items, key=lambda p: _risk_tier(str(p).replace("\\", "/")))


# 문자 → 토큰 추정 비율. **실측 두 점**을 CJK 비중으로 선형 보간한다 — 같은 203,000자
# 프롬프트가 CJK 밀도에 따라 0.91 / 0.70 tok/char 로 갈렸다(2026-08-15 #70 CLI 트랜스크립트,
# CLAUDE.md 코드리뷰 절에 기록).
#
# ⚠️ **이 값은 게이트가 아니라 눈금이다.** 상한(`_MAX_DIFF_CHARS`)은 여전히 **문자** 기준이고
# 이 PR 에서 바꾸지 않는다. 재는 이유는 따로 있다 — 200,000자 CJK ≈ 182,000토큰 = 창의 91%
# 인데, 프롬프트는 리뷰어에게 "Grep/Read 로 실제 코드를 확인하라"고 **요구**한다. 그 여유가
# 실제로 있는지 아무도 재본 적이 없고(08-15 사망이 정확히 그 자리였다: 93% 에서 두 번째
# 요청이 못 들어갔다), 재지 않으면 다음 조정도 또 감으로 하게 된다.
_TOK_PER_CHAR_ASCII = 0.70
_TOK_PER_CHAR_CJK = 0.91


def estimate_tokens(text: str) -> int:
    """대략적인 토큰 수. 정확할 필요가 없다 — 창의 몇 % 인지 자릿수만 맞으면 된다."""
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 0x7F)
    cjk_ratio = non_ascii / len(text)
    per_char = _TOK_PER_CHAR_ASCII + (_TOK_PER_CHAR_CJK - _TOK_PER_CHAR_ASCII) * cjk_ratio
    return int(len(text) * per_char)


# 부재 주장을 검증할 때 훑을 소스 파일 상한. 저장소 전체를 훑되 비정상적으로 큰
# 저장소에서 게이트가 리뷰보다 오래 걸리지 않게 막는다.
_ABSENCE_SCAN_MAX_FILES = 3000
_ABSENCE_SCAN_MAX_BYTES = 400_000

# ── 리뷰 범위 규모 게이트 ─────────────────────────────────────────────────────
# 리뷰 범위는 `last_reviewed_commit..last_tested_commit` 이고 규모 상한이 없었다. 그래서
# **기준점이 코드베이스 혈통과 어긋나면 범위가 무한정 커진다** — 2026-08-06 #70 에 #80 dev
# 를 머지한 뒤, 그날 밤 창에서 **1,310커밋 / 운영파일 429개**를 한 번에 리뷰할 상태가 됐다.
# 자격조건 4종이 전부 충족돼 있었고, 사람이 우연히 발견해 `last_reviewed_commit` 을 손으로
# 전진시켜 막았다. 같은 날 Auto-Bug 오분류(test_baselines 기준점)와 같은 병이고, 이건 그
# 반대쪽 기준점이다.
#
# 규모가 크면 **리뷰하지 않고 알린다.** 쪼개서 여러 번 부르지 않는다 — opus 비용이 파일 수에
# 비례해 폭증하고, CLI rate limit 은 티켓 실행·사양서·브라우저테스트와 공유되므로 실제 작업
# 용량을 잠식한다.
#
# ── 임계값 근거 (2026-08-19 재측정. ⚠️ 2026-08-06 의 최초 근거는 단위가 틀렸다) ──────────
# **최초 근거(n=589)는 리뷰 범위를 잰 것이 아니었다.** 그때는 "연속한 두 파이프라인 커밋
# 사이"(= 티켓 1건당 커밋 간격)를 재고 그 분포로 선을 그었는데, 실제 리뷰 범위는
# `last_reviewed_commit..last_tested_commit` = **직전 리뷰 이후 밤새 쌓인 전부**라 티켓 수십
# 건이 한 범위에 들어간다. 약 5배 작게 잡혔고, 그래서 "정상 최대 7 과 사고 1,310 사이가 통째로
# 비어 있다"는 문장이 성립하지 않는다 — 정상 범위가 30 바로 양옆에 붙어 있다.
#
# 재측정은 **리뷰 로그에서 실제 범위를 그대로 읽어** 했다(`DIFF_SIZE` 의 commit 수 +
# `SCOPE_OVERSIZED` 의 commits=, 로그 보유 이전 구간은 리뷰 로그 시각으로 base/head 를
# 재구성한 뒤 `git rev-list --count`). n=23, 프로젝트 #70·#90·#91:
#
#   1 2 2 5 5 5 5 6 6 7 7 11 12 22 23 24 26 27 28 33 33 42 50   |   사고 1,310
#   median 7 · p90 33 · **정상 최대 50** · 정상 최대와 사고 사이가 26배
#
# **30 이 실제로 무엇을 잘랐는가** (7일 실측 3건, 전부 #70. ⚠️ **"전부 오탐" 이 아니다** — 아래 참조):
#   2026-08-13  0b907893..43611004  33커밋/운영 55파일 → 사람이 수동 리뷰(지적 0건)
#   2026-08-17  23c3eed9..4fdc714b  50커밋/운영 82파일 → 사람이 수동 리뷰(지적 2건 = #3418·#3419)
#   2026-08-19  54792ea8..cfdce639  42커밋/운영 43파일 → 그날 사람이 수동 리뷰(지적 1건, high)
# 세 범위 모두 사고 규모가 아니라 **#70 의 이틀치 정상 볼륨**이고, 셋 다 사람이 손으로 메워야
# 했다. 08-17·08-19 에서 나온 지적 3건(PDF 렌더 자원 고갈 #3418, 로그인 오픈리다이렉트 #3419,
# 그 #3419 수정의 후속 구멍인 `safeRedirect` 백슬래시·탭 우회)이 그 대가의 실측치다.
#
# ⚠️ **다만 08-17 은 오탐인 동시에 무한루프의 탈출구였다. 이 사실을 지우면 안 된다.**
#   08-15 00:00  23c3eed9..31fc81f9  62,191,147자 → 절단 → `Prompt is too long` → 20분마다 9회
#   08-16 00:00  23c3eed9..1d7fac44  62,287,252자 → 동일, 9회
#   08-17 00:01  23c3eed9..4fdc714b  50커밋 → SCOPE_OVERSIZED → **포인터 전진 = 루프 탈출**
#   08-17 02:40  4fdc714b..54792ea8   2커밋 51,788자 → 정상 리뷰(202초)
# base 가 `23c3eed9` 에 이틀 못 박혀 18회 연속 실패했고, 그것을 뽑아낸 것이 이 게이트다.
# 62MB 의 정체는 삭제된 `public/data/facility_data.js`·`_lite.js` 이고, 임계값이 150 이었다면
# 50커밋은 통과해 같은 실패가 이어졌을 것이다. 즉 **30 은 부수적으로 `Prompt is too long` 의
# 서킷 브레이커로 동작하고 있었고, 150 은 그 브레이커를 없앤다.**
#
# 그 자리를 메우는 것은 PR #220 의 **파일당 상한**(`_MAX_FILE_DIFF_CHARS`)이다 — 한 파일이
# 예산을 독식하지 못하므로 62MB 삭제 diff 는 40,000자로 묶인다. ⚠️ **그러나 이것은 아직
# 스케줄 경로에서 검증되지 않았고(서버 로그 `PER_FILE_CAPPED` 0건), 원리적으로 완전하지도
# 않다** — `_MAX_DIFF_CHARS` 는 **문자** 상한이지 토큰 상한이 아니다. #220 실측으로 CJK 는
# 0.91 tok/char 라 200,000자 ≈ 185,000토큰(창의 93%)이고, 그 프롬프트는 수락되지만 **툴 결과를
# 담을 다음 턴이 안 들어가서** 죽는다. CJK 파일이 여러 개면 파일당 상한을 지키면서도 전역
# 200,000자를 CJK 로 채울 수 있다. 남은 처방 후보는 (a) 생성 데이터 파일을 운영 파일에서 제외,
# (b) `Prompt is too long` 을 결정적 실패로 취급해 같은 범위 재시도를 막기, (c) 상한을 추정
# 토큰으로. **셋 중 무엇도 아직 들어가 있지 않다** — 이 상수를 다시 볼 사람은 그것부터 확인할 것.
#
# 부작용이 하나 더 있다. 이 게이트에 걸리면 `_extract_diff` 가 **호출되지 않으므로**, 그 아래
# 층의 방어(PR #220 의 파일당 상한 `_MAX_FILE_DIFF_CHARS`, 2차 패스)가 실전에서 한 번도
# 발동하지 못한다. 게이트가 낮으면 게이트만 관측되고 나머지는 미검증으로 남는다.
#
# **주 신호는 여전히 커밋 수다.** 파일 수는 게이트로 쓰지 않는다 — 정상 범위가 82개까지
# 올라가고(위 08-17), 대규모 리팩터링 한 건으로도 커지므로 규모의 신호가 아니다. 다만 로그에는
# 함께 적는다.
#
# 값은 **정상 최대(50)의 3배**로 둔다. 51~1,309 어디든 실측 부수 피해가 0 이고 사고(1,310)
# 대비 8.7배 여유가 남는다. ⚠️ 이 상수를 다시 만질 사람에게: **분포를 다시 재고 나서 정하라.**
# 근거로 쓸 수 있는 것은 `DIFF_SIZE`·`SCOPE_OVERSIZED` 가 남기는 **실제 리뷰 범위**뿐이고,
# 티켓당 커밋 간격 같은 대리 지표로 재면 2026-08-06 의 실수를 그대로 반복한다.
OVERSIZED_COMMIT_COUNT = 150

# ── 리뷰 한 판의 결말과 포인터 ────────────────────────────────────────────
# 리뷰가 끝난 뒤 물어야 할 것은 하나뿐이다: **다시 하면 결과가 달라질 수 있나?**
#   달라질 수 있다  → 포인터를 두고 다음 실행에서 재시도
#   달라질 수 없다  → 포인터를 전진(그 범위는 안 읽힌 채로 지나간다. 로그가 남긴다)
#
# 예전에는 이 판정이 `review_and_register` 안 **9곳에** 흩어져 있었고 각자 다르게
# 답했다. 그래서 2026-08-15·16 에 `Prompt is too long` 이 "재시도 가능" 쪽으로 잘못
# 떨어져 같은 실패를 이틀간 18회 반복했고, 포인터가 막힌 동안 #70 의 새 커밋이 전부
# 미리뷰로 쌓였다. 판정이 한 곳이면 새 실패의 분류가 **한 줄로 보인다**(강제는 아래
# `_KNOWN_OUTCOMES` + 완전성 테스트가 한다 — 이 집합만으로는 빠뜨려도 조용히 지나간다).
_RETRYABLE_OUTCOMES = frozenset({"clone_failed", "no_answer", "error"})
_DETERMINISTIC_OUTCOMES = frozenset({"reviewed", "oversized", "prompt_too_long"})
# `_run_review` 가 낼 수 있는 결말 전부. ⚠️ **이 집합이 분류를 강제하는 장치다** —
# `_RETRYABLE_OUTCOMES` 는 블랙리스트라, 새 결말을 추가하며 분류를 빠뜨려도 그냥 전진
# 쪽으로 조용히 떨어진다(= 이 리팩터가 없애려던 바로 그 실패 모양). 그래서
# `test_every_outcome_literal_is_classified` 가 소스의 `return "…"` 리터럴을 훑어
# 이 집합과 대조한다. 결말을 늘리는 사람은 여기에도 이름을 적어야 한다.
_KNOWN_OUTCOMES = _RETRYABLE_OUTCOMES | _DETERMINISTIC_OUTCOMES | {"nothing"}


def advances_pointer(outcome: str, created: int) -> bool:
    """이 결말에서 `last_reviewed_commit` 을 전진시키는가.

    `created > 0` 예외: 티켓이 이미 등록됐다면 멈추는 쪽이 더 나쁘다 — 다음 실행에서
    같은 범위를 다시 리뷰해 같은 지적을 또 만든다(dedup 은 제목 유사도라 보장이 아니다).
    """
    if outcome == "nothing":
        return False
    return outcome not in _RETRYABLE_OUTCOMES or created > 0


# 결말별로 생성 로그 끝에 붙이는 꼬리표. 없으면 정상 완주다.
# ⚠️ 접미사가 없으면 **정상 완주와 구분되지 않는다.** 중단된 판이 만든 티켓은 그 범위를
# 다 읽고 만든 것이 아니므로, 로그만 보고 같은 것으로 읽으면 안 된다.
_OUTCOME_SUFFIX = {
    "prompt_too_long": " — 2차가 프롬프트 상한에 걸려 중단됨",
    "error": " — 예외로 중단됨",
}


class _ReviewPassResult(NamedTuple):
    """리뷰 1회분의 결과. `overflow` 가 비어 있지 않으면 그 파일들은 아직 안 읽혔다.

    ⚠️ `truncated=True` 인데 `overflow` 가 비어 있는 조합이 존재한다 — 잘리긴 했는데
    **무엇이 잘렸는지 알아내지 못한** 경우다(공백/비ASCII 경로, 부분 파싱). 그때 2차를
    돌릴 수는 없지만 **조용히 넘어가서도 안 된다**. 호출부가 이 조합을 따로 경고한다.

    `unreadable` 은 `overflow` 중 **자기 혼자 상한을 넘는** 파일이다. 다음 패스에
    데려가면 안 된다(2차가 1차와 같은 자리에서 잘린다).
    """
    created: int
    rejected: int
    overflow: List[str]
    unreadable: List[str]
    empty: bool
    truncated: bool


_FILE_LOG_MAX = 20


def _fmt_files(files: List[str]) -> str:
    """로그 한 줄에 실을 파일 목록. 길면 잘라 쓰되 **몇 개를 생략했는지 밝힌다.**"""
    if not files:
        return "(목록 확인 불가)"
    head = ", ".join(files[:_FILE_LOG_MAX])
    if len(files) > _FILE_LOG_MAX:
        head += " … (외 {}개)".format(len(files) - _FILE_LOG_MAX)
    return head


_DIFF_HEADER_RE = re.compile(r"^diff --git a/(\S+) b/(\S+)$", re.MULTILINE)
# 경로를 못 읽는 헤더(공백/인용된 비ASCII)까지 포함해 **헤더의 실제 개수**만 센다.
_DIFF_HEADER_ANY_RE = re.compile(r"^diff --git ", re.MULTILINE)


def files_beyond_cap(diff_text: str, cap: int) -> List[str]:
    """`git diff` 출력에서 `cap` 자 상한에 걸려 **리뷰어에게 안 보이는** 파일 목록.

    앞부분만 넘기는 절단은 파일 경계를 지키지 않는다. 그래서 두 종류가 안 보인다 —
    상한 뒤에서 시작하는 파일(통째로), 그리고 **상한을 걸치는 파일**(뒷부분). 둘 다
    포함한다. 걸치는 파일을 빼면 그 파일의 잘린 뒷부분이 어느 패스에서도 안 읽힌다.

    이 함수가 필요한 이유는 절단 자체가 아니라 **절단이 임의적**이라는 데 있다.
    `git diff` 는 경로 알파벳순으로 출력하므로, 무엇이 잘리는지가 위험도와 무관하다
    (2026-08-14 #70: 하필 `lib/auth/validation.ts`·`signup`·`reset-password`·
    `PasswordChangeModal`·`db.ts` 가 잘렸다).

    ⚠️ **이름을 확실히 가를 수 없으면 목록을 통째로 포기한다**(`[]`). 두 경우가 있다 —
    경로에 공백이 있으면 git 이 인용하지 않으므로(`a/x y.ts b/x y.ts`) 어디서 끊을지
    알 수 없고, 비ASCII 경로는 거꾸로 **인용해서** 내보낸다
    (`diff --git "a/\\355\\225\\234..." "b/..."`). 둘 다 이 정규식으로는 못 읽는다.
    minnanocare-jp 에 실제로 후자가 있다(`public/みんなのケア_사양설명서.docx`).

    일부만 읽히면 **읽힌 것만 돌려주는 게 더 위험하다** — 못 읽은 파일이 어느 로그에도
    안 남는다. 그래서 헤더 실제 개수와 파싱 개수가 다르면 `[]` 를 돌려 호출부가
    `OVERFLOW_UNKNOWN` 을 울게 한다. "추측하지 않는다"는 그대로 두고 **추측할 수 없다는
    사실만** 드러낸다.

    반환 순서는 diff 출력 순서(= 경로 정렬)이고 중복은 제거한다.
    """
    marks = _parse_diff_marks(diff_text)
    if not marks or cap < 0:
        return []
    out, seen = [], set()
    for i, (start, path) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else len(diff_text)
        if end > cap and path not in seen:
            seen.add(path)
            out.append(path)
    return out


def files_exceeding_cap_alone(diff_text: str, cap: int) -> List[str]:
    """자기 혼자 `cap` 을 넘는 파일 — **어느 패스로도 읽을 수 없다.**

    2차를 도입하면서 생긴 새 실패 모양이다. 이런 파일을 2차 입력에 그대로 데려가면
    2차가 **1차와 같은 자리에서** 잘려, 함께 넘어온 (읽을 수 있었던) 파일들까지 또
    밀려난다. opus 를 2회 쓰고 새로 읽은 줄이 0 이 된다.

    실측(minnanocare-jp `94a25b4d`, Ticket #1542 PWA) — 운영파일 9개:

        1차 diff 409,438자 → 절단, 8개 안 읽힘
        2차 입력 408,976자 = 1차의 **99.9%** → 같은 자리에서 또 절단 → 같은 8개
        범인: package-lock.json 혼자 401,263자
        그 파일만 빼면 나머지 8개 = 8,191자 → 1회로 완주

    ⚠️ `set(overflow) == set(입력)` 같은 **집합 동일성 가드로는 못 잡는다** — 위
    케이스에서 `next.config.ts`(462자)가 1차에 소비돼 집합이 달라지므로 `False` 다.
    필요한 건 동일성이 아니라 **진행 여부**이고, 진행을 막는 것은 이 함수가 짚는
    "혼자 상한을 넘는 파일" 이다.
    """
    marks = _parse_diff_marks(diff_text)
    if not marks or cap < 0:
        return []
    out, seen = [], set()
    for i, (start, path) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else len(diff_text)
        if (end - start) > cap and path not in seen:
            seen.add(path)
            out.append(path)
    return out


def cap_each_file(diff_text: str, cap: int):
    """파일별 diff 를 `cap` 자로 자른다. `(text, capped_paths)` 반환.

    전역 절단(앞부분만 남기기)과 목적이 다르다. 전역 절단은 **어느 파일이 잘릴지가
    위험도와 무관**하다 — `git diff` 가 경로 알파벳순이라 생성 데이터 하나가 앞자리에
    있으면 인증 코드가 통째로 밀려난다. 이 함수는 그 독식을 막아 **모든 파일이 최소한
    앞부분은 리뷰어에게 도달**하게 한다.

    잘린 자리에는 눈에 보이는 표시를 남긴다. 리뷰어가 "이 파일은 여기까지만 봤다"를
    알아야 잘린 뒤를 "변경 없음"으로 읽지 않는다 — 이 저장소가 전역 절단에서 이미 한 번
    치른 실패다(그때는 표시가 없어 리뷰어도 사람도 전체를 본 줄 알았다).

    ⚠️ 헤더를 전부 못 읽으면(경로에 공백, 비ASCII 인용) **아무것도 하지 않고 원문을
    돌려준다** — `_parse_diff_marks` 의 계약 그대로다. 반쯤 자르면 어느 파일이 온전한지
    아무도 모르게 된다.

    ⚠️ **후속으로 "삭제 파일 본문 제외"를 넣을 사람에게** — 범위를 먼저 좁혀야 한다.
    "삭제 파일 본문은 리뷰 가치가 0" 은 **생성 데이터에만 참**이다. 삭제된 *소스*의 본문은
    리뷰 대상이다(auth 파일이 지워졌다면 무엇이 사라졌는지가 리뷰의 일이다). 실측(PR #220
    재리뷰, 619범위): 삭제된 운영 파일 76건 = tsx 38 · ts 24 · css 9 · js 2 · sh/xml/sql
    각 1이고, 그중 40,000자를 넘는 것은 **2건뿐이며 둘 다 그 생성 데이터**다. 그러므로
    **"파일당 상한을 넘는 삭제 파일만"** 으로 좁히면 정확히 그 2건만 걸리고 소스 62건은
    온전히 남는다. **"모든 삭제 파일"로 하면 그 62건의 본문이 사라진다 — 그렇게 하지 말 것.**

    ⚠️ 잘린 뒷부분은 **2차 패스로 넘기지 않는다.** 2차는 "통째로 못 본 파일"을 위한
    것이고, 여기서 잘린 파일은 앞부분을 이미 봤다. 오프셋을 추적해 이어 붙이면 패스 수가
    다시 파일 수에 비례해 늘어난다. 잔여분이 리뷰되지 않는다는 사실은 위 표시와
    `PER_FILE_CAPPED` 로그로 드러낸다.
    """
    marks = _parse_diff_marks(diff_text)
    if not marks or cap <= 0:
        return diff_text, []
    parts, capped, seen = [], [], set()
    head = diff_text[:marks[0][0]]
    if head:
        parts.append(head)
    for i, (start, path) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else len(diff_text)
        section = diff_text[start:end]
        if len(section) <= cap:
            parts.append(section)
            continue
        # 자르는 자리는 **cap 이전의 마지막 개행**이다. 그냥 `[:cap]` 하면 diff 의
        # 마지막 줄이 반쪽으로 남아, 리뷰어가 없는 코드를 읽는다(`+  if (user.role ===`).
        #
        # ⚠️ **되감기는 유계여야 한다.** hunk 경계로 자르면 200KB 짜리 단일 hunk 가 통째로
        # 0자가 되는데, **줄 경계에도 같은 함정이 한 단계 아래에 있다** — 생성 데이터·
        # 압축 번들처럼 한 줄이 수만 자인 파일에서는 cap 직전의 개행이 헤더 끝일 수 있고,
        # 그러면 예산을 다 쓸 수 있었는데도 본문이 0자가 된다(테스트로 재현했다).
        # 그래서 되감기가 `_MAX_CUT_REWIND` 를 넘으면 그냥 cap 에서 자른다. 반쪽 줄이
        # 남지만 마커가 그 사실을 말하고, 아무것도 안 보여주는 것보다 낫다.
        nl = section.rfind("\n", 0, cap)
        cut = nl + 1 if nl >= 0 and (cap - nl) <= _MAX_CUT_REWIND else cap
        parts.append(section[:cut])
        parts.append(
            "\n... (이 파일의 diff 는 {:,}자에서 잘렸습니다 — 나머지 {:,}자는 리뷰되지 "
            "않습니다. 잘린 뒤를 '변경 없음'으로 읽지 마세요)\n\n".format(
                cut, len(section) - cut)
        )
        if path not in seen:
            seen.add(path)
            capped.append(path)
    return "".join(parts), capped


def _parse_diff_marks(diff_text: str):
    """`[(오프셋, 경로)]` — 헤더를 **전부** 읽었을 때만. 하나라도 못 읽으면 `[]`.

    부분 파싱은 조용한 유실을 만든다(위 `files_beyond_cap` 독스트링 참조).

    ⚠️ 기대 개수는 **줄머리에 고정해서** 센다. `diff_text.count("diff --git ")` 로 세면
    diff **본문**에 그 문자열이 있는 파일(문서·테스트 픽스처가 diff 출력을 인용하는 경우)
    까지 세어, 멀쩡한 diff 가 "부분 파싱"으로 오판된다. 그러면 목록을 통째로 포기하고
    (`OVERFLOW_UNKNOWN`) 2차가 아예 안 돌면서 포인터는 전진한다 — 이 함수가 막으려던
    유실을 이 함수가 만드는 셈이다. 본문 줄은 항상 `+`/`-`/공백으로 시작하므로 줄머리
    앵커면 실제 헤더만 세어진다.
    """
    if not diff_text:
        return []
    marks = [(m.start(), m.group(2)) for m in _DIFF_HEADER_RE.finditer(diff_text)]
    if len(marks) != len(_DIFF_HEADER_ANY_RE.findall(diff_text)):
        return []
    return marks


def classify_review_scope(commit_count: int, file_count: int) -> str:
    """리뷰 범위가 정상 규모인가. `"normal"` | `"oversized"` — AI 를 쓰지 않는 결정적 판정.

    `file_count` 는 **판정에 쓰지 않는다.** 신호가 아니라서가 아니라 갈리지 않아서다(위
    분포 참고: 정상 범위가 31파일까지 올라가고 사고는 429파일이라, 사고를 잡을 만큼 낮추면
    정상 리뷰를 죽인다). 그래도 인자로 받는 이유는 호출부가 로그에 함께 남기기 때문이고,
    "파일 수를 안 본다"가 빠뜨린 게 아니라 **측정해서 내린 결론**임을 여기 남기기 위해서다.
    """
    if commit_count > OVERSIZED_COMMIT_COUNT:
        return "oversized"
    return "normal"

# 부재 주장에서 근거로 인정하지 않는 패턴 길이. `if`, `id` 같은 토큰은 어느 파일에나
# 있어서 "없다"를 증명할 수도, 반증할 수도 없다.
#
# 6자였다가 4자로 낮췄다 — `csrf`(4자) 같은 정당한 짧은 심볼이 통째로 기각됐다. 짧은
# 패턴의 위험은 과대평가돼 있다: 너무 흔한 토큰이면 저장소 어딘가에서 반드시 발견되고,
# 그러면 어차피 지적이 기각된다(= 안전한 방향). 이 상한이 실제로 막는 것은 "검증 수단을
# 아예 안 준 부재 주장"뿐이다.
_MIN_ABSENCE_PATTERN_CHARS = 4

# 훑지 않을 디렉토리. venv/site-packages 를 빼먹으면 팩토리 저장소 기준 1회 워크가
# 35초까지 갔다(실측) — 리뷰 대상 클론에는 보통 없지만, 상한은 얇게 잡는다.
_SCAN_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".next", "dist", "build", "out", "coverage",
    "__pycache__", "venv", ".venv", "env", "site-packages", ".mypy_cache",
    ".pytest_cache", "vendor", ".turbo", ".cache",
})
_SCAN_SOURCE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py")


def _issue_file_path(raw: str) -> str:
    """`"src/lib/auth.ts:48-50"` → `"src/lib/auth.ts"`."""
    path = (raw or "").strip().replace("\\", "/").lstrip("/")
    # 뒤쪽의 `:12` / `:12-30` 만 잘라낸다(윈도우 드라이브 문자는 여기 올 일이 없다).
    while ":" in path:
        head, _, tail = path.rpartition(":")
        if tail and all(c.isdigit() or c == "-" for c in tail):
            path = head
        else:
            break
    return path


def _resolve_in_repo(repo_dir, rel_path: str):
    """저장소 안의 실제 파일 경로. 밖으로 나가면 None."""
    import os

    cleaned = _issue_file_path(rel_path)
    if not cleaned:
        return None
    root = os.path.realpath(str(repo_dir))
    candidate = os.path.realpath(os.path.join(root, cleaned))
    if not (candidate == root or candidate.startswith(root + os.sep)):
        return None
    return candidate if os.path.isfile(candidate) else None


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _contains(haystack: str, needle: str) -> bool:
    """리터럴 우선, 실패 시 공백을 접어 한 번 더 — 모델이 들여쓰기를 재정렬해 인용한다."""
    if not needle:
        return False
    if needle in haystack:
        return True
    collapsed = " ".join(needle.split())
    return bool(collapsed) and collapsed in " ".join(haystack.split())


def _production_sources(repo_dir):
    """저장소의 운영 소스 파일 목록. `(paths, truncated)`.

    `truncated=True` 면 상한에 걸려 전수를 못 봤다는 뜻 — 그때는 "없다"고 단정할 수
    없으므로 부재 주장을 기각하는 쪽(= 티켓을 안 만드는 쪽)으로 기운다.

    ⚠️ 한 번만 훑는다. 부재 주장마다 새로 훑으면 지적 5건에 워크 5회다(실측: 큰
    트리에서 1회 35초).
    """
    import os

    from app.services.browser_test_service import _is_production_file

    root = str(repo_dir)
    paths = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SCAN_SKIP_DIRS]
        for name in filenames:
            if not name.endswith(_SCAN_SOURCE_SUFFIXES):
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace("\\", "/")
            if not _is_production_file(rel):
                continue
            if len(paths) >= _ABSENCE_SCAN_MAX_FILES:
                return paths, True
            paths.append(full)
    return paths, False


def _pattern_exists(sources, truncated: bool, pattern: str, cache=None) -> bool:
    """운영 소스 어딘가에 이 패턴이 문자열로 존재하는가.

    `cache` 를 주면 파일 내용을 재사용한다 — 부재 주장이 N건이면 전 파일을 N번 읽던 것이
    1번이 된다(walk 는 이미 1회로 줄였지만 read 가 남아 있었다).
    """
    import os

    if truncated:
        return True
    for full in sources:
        if cache is not None and full in cache:
            content = cache[full]
        else:
            try:
                if os.path.getsize(full) > _ABSENCE_SCAN_MAX_BYTES:
                    content = ""
                else:
                    content = _read_text(full)
            except OSError:
                content = ""
            if cache is not None:
                cache[full] = content
        if content and _contains(content, pattern):
            return True
    return False


def _pattern_exists_in_repo(repo_dir, pattern: str) -> bool:
    """단발 조회용 편의 함수(테스트/단건 확인). 여러 건이면 `_production_sources` 재사용."""
    sources, truncated = _production_sources(repo_dir)
    return _pattern_exists(sources, truncated, pattern)


# 리뷰는 **diff 안 함수만** 본다. 그래서 같은 규약에서 나온 결함이 자매 함수에 남아
# 있으면 다음 커밋에 새 티켓으로 다시 발견된다 — 실측 p91: `[CODE REVIEW]` 18건 중
# 13건이 "`nurse_group` 이 비어 있으면 = 병동 전체 권한" 이라는 fail-open 규약 하나에서
# 나왔고, #3199(`deleteWard` 트랜잭션 없음)는 사흘 전 #3100(`deleteNurse` 트랜잭션 없음)의
# 복제본이었다(#3199 본문이 #3100 을 스스로 인용한다). 고치는 쪽이 자매 함수를 안 봤다.
#
# ⚠️ **범위를 무제한으로 열지 않는다.** "저장소에서 같은 패턴 다 고쳐라"는 티켓 #2005
# (결제 전면 파손)의 자리로 되돌아가는 길이다. 그래서 **같은 결함 클래스 + 동일 패턴
# 적용으로 끝나는 경우**로 묶고, 애매하면 고치지 말고 보고하게 한다. 이 지시는
# `[CODE REVIEW]` 티켓 전용이다 — 여기는 게이트를 통과한 `evidence` 가 붙어 있어
# "같은 결함인가" 를 대조할 기준이 본문에 이미 있는 자리다(일반 티켓에는 없다).
#
# 사람이 쓴 티켓은 이미 이렇게 쓴다 — 같은 날 p91 #3181 = "동일 UI 패턴 적용된 모든
# 화면 일괄 반영".
_SIBLING_SWEEP = (
    "\n## 같은 결함이 다른 곳에도 있는지 확인 (필수)\n"
    "수정 전에 위 「검증된 근거」와 **같은 패턴**을 저장소에서 Grep 하세요 "
    "(같은 파일의 자매 함수 → 같은 디렉토리 → 같은 계열 모듈 순).\n\n"
    "- **함께 고칠 것**: 같은 결함 클래스이고, 이 티켓과 **동일한 수정을 그대로 적용하면 "
    "끝나는** 위치. 예: 한 삭제 함수에 트랜잭션이 없으면 같은 테이블군을 지우는 자매 "
    "삭제 함수들도 같이.\n"
    "- **고치지 말고 보고만 할 것**: 같은 패턴처럼 보이지만 조건·계약이 달라 판단이 "
    "필요한 위치. 무엇이 다른지 한 줄로 적으세요.\n"
    "- **작업 요약에 반드시 명시**: 원래 지적 외에 **어떤 파일·함수를 함께 고쳤는지**, "
    "그리고 **보고만 한 위치 목록**. 함께 고친 게 없으면 \"같은 패턴 없음\" 이라고 "
    "적으세요(안 찾아본 것과 구분됩니다).\n"
    "- 범위를 넓히는 것이 목적이 아닙니다. 같은 결함인지 확신이 없으면 **고치지 말고 "
    "보고**하세요."
)


_TRUNCATED_NOTICE = (
    "\n---\n"
    "⚠️ **이 지적은 잘린 diff 를 보고 만들어졌습니다.** 리뷰어에게는 변경분 전체가 아니라 "
    "앞부분만 제공됐습니다(상한 초과). 따라서 **여기 없는 문제가 없다는 뜻이 아닙니다** — "
    "이 티켓이 그 범위 전체를 검토한 결과라고 읽지 마세요."
)


def _learned_section() -> str:
    """Rules the nightly review retrospective proposed and a human merged. Never breaks a review."""
    try:
        from app.services.review_retro_service import review_prompt_section

        return review_prompt_section()
    except Exception as e:  # noqa: BLE001
        logger.warning("[CodeReview] learned rules unavailable (%s) — reviewing without them", e)
        return ""


def compose_issue_description(issue: dict, diff_truncated: bool = False) -> str:
    """게이트를 통과한 지적 → 티켓 본문.

    `diff_truncated=True` 면 잘린 diff 로 만들어졌다는 사실을 본문 끝에 명시한다. 기본값은
    False 이고 그때 출력은 종전과 **바이트 동일**하다. 이걸 안 적으면 사람이 티켓을 보고
    "그 범위 전체를 봤다"로 읽는다 — 조용한 절단이 정확히 그 착각을 만들었다.

    **검증된 것과 검증 안 된 것을 갈라서 넘긴다.** `evidence` 는 이 파이프라인에서
    유일하게 코드로 확인된 값이다 — 게이트가 "이 인용이 이 파일에 실존한다"를 이미
    대조했다. 그걸 버리고 산문 `description` 만 넘기면, 수정자는 검증 안 된 분석만
    받게 된다.

    이건 브라우저 테스트가 19건을 태우고 배운 것과 같은 자리다
    (`browser_test_service._compose_bug_description`): 신고에서 검증된 관측과 추측을
    가르지 않으면, 수정자는 검증 가능한 쪽(추측)만 확인하고 그게 틀리면 신고 전체를
    기각한다.
    """
    sev = str(issue.get("severity") or "").strip()
    file = str(issue.get("file") or "").strip()
    evidence = str(issue.get("evidence") or "").strip()
    desc = str(issue.get("description") or "").strip()
    claim = str(issue.get("claim_type") or "").strip().lower()
    absent = str(issue.get("absent_pattern") or "").strip()

    parts = ["[severity: {}] [file: {}]".format(sev, file)]

    if evidence:
        parts.append(
            "\n## 🔎 검증된 근거 (코드와 대조 완료)\n"
            "`{}` 에 아래 코드가 실제로 존재함을 확인했습니다.\n\n```\n{}\n```".format(file, evidence)
        )
    if claim == "absent" and absent:
        parts.append(
            "\n**저장소 전체 검색 결과 `{}` 는 어디에도 없습니다.** "
            "(운영 소스 전수 검색, 테스트·문서 제외)".format(absent)
        )

    if desc:
        parts.append("\n## 분석 및 수정 방향 (미검증)\n{}".format(desc))

    parts.append(_SIBLING_SWEEP)

    parts.append(
        "\n---\n"
        "위 「검증된 근거」는 코드 대조를 통과한 사실입니다. 「분석」은 리뷰어의 판단이며 "
        "검증되지 않았습니다 — 분석이 틀렸다고 판단되면 근거를 다시 확인하고, 고칠 것이 "
        "없다면 그 사유를 파일·행 인용과 함께 보고하세요."
    )
    if diff_truncated:
        parts.append(_TRUNCATED_NOTICE)
    return "\n".join(parts)


# 티켓 본문에서 「검증된 근거」를 되읽기 위한 앵커. `compose_issue_description` 이 쓰는
# 문구와 **한 쌍**이다 — 한쪽만 고치면 아래 dedup 이 조용히 무력화되므로, 테스트가
# 왕복(compose → parse)을 고정한다.
_EVIDENCE_BLOCK_RE = re.compile(
    r"##\s*🔎\s*검증된 근거[^\n]*\n.*?\n```\n(.*?)\n```",
    re.DOTALL,
)
_FILE_HEADER_RE = re.compile(r"\[file:\s*([^\]]+)\]")
# 부재 주장의 진짜 변별자. `compose_issue_description` 이 항상 싣는 문장과 한 쌍이다.
#
# ⚠️ **절 순서에 의존한다.** `search` 는 **첫 매치**를 쓰는데, 지금 그게 맞는 이유는
# `compose_issue_description` 이 부재 문장을 **분석 절보다 먼저** 쓰기 때문이다. 절 순서를
# 바꾸면 리뷰어의 산문(분석)이 우연히 같은 문장을 담았을 때 그쪽을 변별자로 읽는다.
# 그 순서 의존을 `test_the_absent_discriminator_comes_from_the_verified_line_not_the_prose`
# 가 잠근다. (백틱 자체는 안전하다 — 비탐욕 + 백트래킹이라 `cfg[\`role\`]` 같은 패턴도
# 정확히 삼킨다. 2차 리뷰에서 확인됨.)
_ABSENT_LINE_RE = re.compile(r"저장소 전체 검색 결과 `(.+?)` 는 어디에도 없습니다")

# 인용이 이보다 짧으면 키로 쓰지 않는다(`}` 하나 같은 것). `browser_test_service.
# _normalize_error` 가 콘솔 서명에 두는 하한과 **같은 값·같은 이유** — 변별력 없는 키는
# 서로 다른 지적을 하나로 묶는다.
#
# ⚠️ **선례는 실재하지만 모집단이 다르다 — 이건 오늘 한 번도 발화하지 않는 미래 대비
# 가드다.** 저쪽 모집단은 콘솔 오류 한 줄이고 여기는 코드 인용이다. 실측(등록된
# `[CODE REVIEW]` 근거 블록 21건): **최단 83자 · 중앙 271자 · 최장 967자**. 즉 현재
# 리뷰어가 내는 인용은 이 하한 근처에 오지 않는다. 지우지 않는 이유는 프롬프트가
# `evidence` 의 길이를 강제하지 않아 한 줄짜리 인용이 언제든 가능하기 때문이고,
# 값을 올릴 근거는 아직 없다(83자를 근거로 올리면 그 분포가 곧 상한이 된다).
_MIN_EVIDENCE_CHARS = 12


def evidence_dedup_key(file: str, evidence: str) -> str:
    """`(파일, 인용 코드)` → **결정적** 중복 키. 만들 수 없으면 `""`. 순수 함수.

    제목 유사도(`_title_matches`, 공백 토큰 60% 겹침)를 **대체하지 않고 보완한다.**
    산문 제목은 매 리뷰마다 새로 쓰이지만, 게이트를 통과한 `evidence` 는 그 파일에
    실존함이 이미 코드로 대조된 **원문 인용**이라 같은 결함이면 바이트 단위로 같다.

    실측(2026-08-31, p71 `11dd3f60..60e3274d`): 같은 결함을 두 티켓이 신고했는데
    제목 겹침이 **0.40**(임계 0.6)이라 안 걸렸다. 반면 두 티켓의 파일·인용은 완전히
    같았다 — `src/app/leads/InquiriesClient.tsx:545` 의
    `dangerouslySetInnerHTML={{ __html: m.body_text || ... }}`.

    ⚠️ **제목 임계값을 낮추는 것과 다르다.** 그건 실측으로 금지된 방향이다(157쌍 검사에서
    「같은 페이지의 다른 버그」가 뭉개졌고, `/nurse` 의 **위조 쿠키로 타 간호사 PHI 노출**
    신고가 일반 버그의 중복으로 삼켜질 뻔했다 — `_title_matches` 주석). 여기서 묻는 것은
    유사도가 아니라 **같은 파일의 같은 코드 한 줄인가**이다.

    ⚠️ **「서로 다른 결함이 같은 줄을 같은 문자열로 인용할 수는 없다」는 `present` 주장에서만
    성립한다.** 부재(`absent`) 주장의 인용은 결함 그 자체가 아니라 **결함이 있어야 할 위치**다
    (게이트가 부재 주장에도 evidence 를 필수로 요구하므로 — `_reject_reason`). 같은 핸들러에
    대한 「권한 검사 없음」과 「CSRF 검사 없음」은 같은 줄을 인용하면서 서로 다른 결함이고,
    그 변별자는 `absent_pattern` 이다. 그래서 부재 주장의 키에는 그 값이 함께 들어간다
    (`issue_dedup_key`). 실측상 부재 주장은 126건 중 1건뿐이라 아직 충돌한 적은 없지만,
    이 축에서 잘못 묶이면 **보안 지적이 조용히 삼켜지는** 방향이라 미리 갈라 둔다.

    - 행 번호는 뗀다(`_issue_file_path`). 같은 줄을 `:545` 와 `:542-548` 로 달리 적는
      것은 흔하고, 인용이 같으면 어차피 같은 코드다.
    - 공백은 접는다. 모델이 들여쓰기를 재정렬해 인용한다(`_contains` 와 같은 관용구).
    - ⚠️ 인용 안에 코드펜스(```)가 들어가면 본문에서 되읽을 때 블록이 거기서 끊겨 키가
      달라진다. **방향은 안전하다**(키가 안 맞으면 중복 티켓이 하나 더 생길 뿐, 지적이
      삼켜지지는 않는다). 실측 21건에 그런 인용은 없어 지금은 고치지 않는다.
    """
    path = _issue_file_path(str(file or ""))
    quote = " ".join(str(evidence or "").split())
    if not path or len(quote) < _MIN_EVIDENCE_CHARS:
        return ""
    return "{}\n{}".format(path, quote)


def _absent_suffix(pattern: str) -> str:
    """부재 주장의 변별자를 키에 붙일 꼴로. 양쪽(dict/본문)이 이 함수만 쓴다."""
    return "\n#absent:" + " ".join(str(pattern or "").split())


def issue_dedup_key(issue: dict) -> str:
    """리뷰어가 낸 지적(dict) → 중복 키. 키를 못 만들면 `""` = 제목 규칙에만 맡긴다.

    ⚠️ **이 경로에서 키가 비는 일은 실질적으로 없다.** 게이트가 `evidence` 없는 지적을
    100% 기각하므로(`_reject_reason`) 여기 도달한 지적은 전부 인용을 갖는다. 키가 없는
    쪽은 **이미 등록된 티켓**이다 — `description_dedup_key` 주석 참조.
    """
    try:
        key = evidence_dedup_key(issue.get("file"), issue.get("evidence"))
        if key and str(issue.get("claim_type") or "").strip().lower() == "absent":
            key += _absent_suffix(issue.get("absent_pattern"))
        return key
    except Exception:  # noqa: BLE001 — 판정 보조가 등록을 깨면 안 된다
        return ""


def description_dedup_key(description: str) -> str:
    """이미 등록된 티켓 본문 → 중복 키. `compose_issue_description` 의 역방향.

    ⚠️ 키가 없는 티켓이 정상적으로 존재한다 — 사람이 손으로 쓴 `[CODE REVIEW]` 티켓,
    `[Browser Test]` 티켓, 그리고 게이트·근거 블록이 생기기 전(~2026-08-03)의 옛 티켓.
    실측: `[CODE REVIEW]` 126건 중 근거 블록이 있는 것은 21건이다.

    ⚠️ **그 「126 중 21」을 이 기능의 적용률로 읽지 말 것.** 그것은 **비교 대상**(이미
    등록된 티켓) 쪽 숫자이고, **새로 들어오는 지적** 쪽은 게이트가 인용을 필수로 요구해
    100% 키를 갖는다(`issue_dedup_key`). 즉 키가 비는 것은 "오래된 상대와 대조할 때"
    뿐이고, 그때는 **제목 규칙으로 되돌아갈 뿐** 아무것도 막지 않는다. 근거 블록을 쓰기
    시작한 2026-08-04 이후 등록분끼리는 양쪽 다 키가 있다.

    ⚠️ **이 되읽기는 `compose_issue_description` 의 문구와 한 쌍이다.** 한쪽만 고치면
    왕복 테스트가 잡지만, **양쪽을 함께** 고치면 스위트는 초록인 채 이미 DB 에 있는
    본문의 키가 전부 사라진다(재현 확인: 실제 등록본 4건 중 4건 상실). 그래서 실제
    등록본을 `tests/fixtures/code_review_bodies/` 에 **원문 그대로 동결**해 두고 그것들이
    여전히 키를 내는지 본다 — 문구 변경은 허용하되(정규식이 옛 형식도 받으면 초록),
    조용히 죽는 경로만 막는다.
    """
    try:
        text = str(description or "")
        mf = _FILE_HEADER_RE.search(text)
        mb = _EVIDENCE_BLOCK_RE.search(text)
        if not (mf and mb):
            return ""
        key = evidence_dedup_key(mf.group(1), mb.group(1))
        ma = _ABSENT_LINE_RE.search(text)
        if key and ma:
            key += _absent_suffix(ma.group(1))
        return key
    except Exception:  # noqa: BLE001
        return ""


def gate_issues(repo_dir, issues: List[dict]):
    """리뷰어가 낸 지적을 **코드로** 판정한다. `(accepted, rejected)` 반환. AI 호출 없음.

    이 저장소의 관용구 그대로다 — 모델은 제안하고, 코드가 판정한다
    (`spec_code_verifier.gate_corrections`, `spec_flow_service.gate_flow`).

    왜 필요한가(실측 #3133): 리뷰어에게 diff 텍스트만 주면서 프롬프트는 "권한 검사
    **누락**"을 찾으라고 요구했다. **부재는 diff 로 판정할 수 없다** — 방어 코드가 그
    diff 밖(또는 같은 diff 의 다른 hunk)에 있으면 없는 것처럼 보인다. #3133 은
    "guardian 이 nurse 로 오인된다"고 신고했지만 `assertNurseRole`(src/lib/auth.ts:48)이
    이미 전 라우트에 적용돼 있었고, 수정 티켓은 고칠 것이 없어 실패로 끝났다.
    같은 원인의 2번째 사고였다(2026-07-28 p90 카카오 allowlist).

    판정:
      1. `file` 이 저장소에 실재하는 운영 소스인가 (테스트/문서는 근거 불가)
      2. `evidence` 가 그 파일에 문자열로 실존하는가
      3. 부재 주장(`claim_type == "absent"`)이면 `absent_pattern` 이 저장소 어디에도
         **없어야** 한다. 있으면 방어가 이미 존재하는 것이므로 기각.
    """
    accepted, rejected = [], []
    scan = None   # 부재 주장이 하나라도 있을 때만 저장소를 훑는다(지연 계산, 1회)
    cache = {}    # 파일 내용 캐시 — 부재 주장 N건이 전 파일을 N번 읽지 않게
    for issue in issues or []:
        if scan is None and isinstance(issue, dict) and \
                str(issue.get("claim_type") or "").strip().lower() == "absent":
            scan = _production_sources(repo_dir)
        reason = _reject_reason(repo_dir, issue, scan, cache)
        if reason:
            rejected.append((issue, reason))
        else:
            accepted.append(issue)
    return accepted, rejected


def _reject_reason(repo_dir, issue: dict, scan=None, cache=None) -> Optional[str]:
    from app.services.browser_test_service import _is_production_file

    if not isinstance(issue, dict):
        return "형식 오류"

    raw_file = str(issue.get("file") or "").strip()
    if not raw_file:
        return "근거 파일 없음"

    rel = _issue_file_path(raw_file)
    if not _is_production_file(rel):
        return "운영 소스가 아님(테스트/문서는 근거 불가)"

    resolved = _resolve_in_repo(repo_dir, raw_file)
    if not resolved:
        return "저장소에 없는 파일: {}".format(rel)

    evidence = str(issue.get("evidence") or "").strip()
    if not evidence:
        return "코드 인용(evidence) 없음"
    if not _contains(_read_text(resolved), evidence):
        return "인용한 코드가 {} 에 없음".format(rel)

    if str(issue.get("claim_type") or "").strip().lower() == "absent":
        pattern = str(issue.get("absent_pattern") or "").strip()
        if len(pattern) < _MIN_ABSENCE_PATTERN_CHARS:
            return "부재 주장인데 검증 가능한 absent_pattern 이 없음"
        sources, truncated = scan if scan is not None else _production_sources(repo_dir)
        if _pattern_exists(sources, truncated, pattern, cache):
            return "없다고 한 `{}` 가 저장소에 이미 존재함".format(pattern[:60])

    return None


class CodeReviewService:

    async def review_and_register(
        self,
        project_id: int,
        project_name: str,
        repo_url: str,
        repo_branch: str,
        base_commit: str,
        head_commit: str,
        production_files: List[str],
    ) -> int:
        """E2E 통과 직후 변경분 코드 리뷰 → [CODE REVIEW] 티켓 등록. 생성 개수 반환.

        ⚠️ **리뷰 결과로 포인터를 옮기는 곳은 여기 한 곳이다.** 무슨 일을 겪었는지는
        `_run_review` 가 결말 이름으로 돌려주고, 전진 여부는 `advances_pointer` 가 정한다.
        (비운영 파일만 바뀐 범위는 리뷰를 아예 안 하고 `run_scheduled_review` 에서 바로
        전진시킨다 — 읽을 것이 없으므로 결말이랄 게 없다.)
        """
        outcome, created, rejected = await self._run_review(
            project_id, project_name, repo_url, repo_branch,
            base_commit, head_commit, production_files,
        )
        if advances_pointer(outcome, created):
            await self._record_reviewed(project_id, head_commit)
        if outcome == "reviewed" or created:
            logger.info("[CodeReview] Project #%d: %d critical issue ticket(s) created "
                        "(%d rejected by gate)%s", project_id, created, rejected,
                        _OUTCOME_SUFFIX.get(outcome, ""))
        return created

    async def _run_review(
        self,
        project_id: int,
        project_name: str,
        repo_url: str,
        repo_branch: str,
        base_commit: str,
        head_commit: str,
        production_files: List[str],
    ):
        """리뷰를 실행하고 `(결말, 생성 수, 기각 수)` 를 돌려준다. **포인터는 건드리지 않는다.**"""
        # ⚠️ `try` **밖**에서 초기화한다. `_review_pass` 는 패스 안에서 티켓을 등록하므로,
        # 1차가 N건을 만든 뒤 2차가 죽어도 그 N건은 이미 DB 에 있다. 예외 경로가 0 을
        # 돌려주고 생성 로그도 건너뛰면 **운영자가 그 티켓의 출처를 못 찾는다.**
        # 핸들러가 이 값을 읽으므로, 어느 지점에서 예외가 나든 정의돼 있어야 한다.
        created = 0
        rejected_count = 0
        try:
            if not (repo_url and repo_branch and head_commit) or not production_files:
                return "nothing", 0, 0

            # 커밋당 1회
            if await self._already_reviewed(project_id, head_commit):
                logger.info("[CodeReview] Project #%d already reviewed %s — skip",
                            project_id, head_commit[:8])
                return "nothing", 0, 0

            # ⚠️ 클론을 리뷰가 끝날 때까지 살려 둔다. 예전에는 `_extract_diff` 안에서
            # 만들고 바로 지워서, 리뷰어가 **diff 텍스트만** 보고 판단했다. 그러면
            # "권한 검사 누락" 같은 **부재**를 판정할 수 없다 — 방어 코드가 diff 밖에
            # 있으면 없는 것처럼 보인다(#3133). 이제 같은 클론을 (a) 리뷰어의 cwd 로
            # 넘겨 Grep/Read 로 실제 코드를 보게 하고 (b) 게이트가 인용을 대조하는 데 쓴다.
            tmp_dir, repo_dir = await self._clone_repo(
                project_id, repo_url, repo_branch, base_commit, head_commit
            )
            if repo_dir is None:
                return "clone_failed", 0, 0
            try:
                # 규모 게이트 — opus 를 부르기 전에. 범위가 크면 리뷰하지 않고 알린다.
                commit_count = await self._count_commits(
                    repo_dir, project_id, base_commit, head_commit
                )
                if commit_count is not None and classify_review_scope(
                    commit_count, len(production_files)
                ) == "oversized":
                    logger.warning(
                        "[CodeReview] SCOPE_OVERSIZED project=#%d %s..%s commits=%d "
                        "files=%d limit=%d — review skipped, pointer advanced. "
                        "This range will NOT be code-reviewed.",
                        project_id, (base_commit or "")[:8], head_commit[:8],
                        commit_count, len(production_files), OVERSIZED_COMMIT_COUNT,
                    )
                    return "oversized", 0, 0

                # 1차는 변경된 운영 파일 전부. 상한에 걸려 잘리면 **잘린 파일들만** 모아
                # 다음 패스를 돈다(`_MAX_REVIEW_PASSES` 까지). 패스마다 최소 160,000자를
                # 소비하므로 필요한 패스 수는 바이트에 비례해 위에서 막힌다 — 위 상수 주석 참조.
                files_for_pass = list(production_files)

                # ⚠️ **누적이다. 절대 `=` 로 덮어쓰지 말 것.** 1차에서 "어느 패스로도 못
                # 읽는다"고 판정한 파일(진행 가드가 걸러낸 것)과, 뒤쪽 종료 지점에서 남는
                # 잔여는 **둘 다** 최종 보고에 들어가야 한다. 덮어쓰면 하필 방금 못 읽는다고
                # 판정한 그 파일이 사라져, 이 절이 세운 「유실을 이름으로 남긴다」가 가장
                # 필요한 자리에서 무너진다(리뷰 #216 2차에서 실제로 잡힌 회귀다).
                unreviewed: List[str] = []

                def note_unreviewed(paths):
                    for f in paths:
                        if f not in unreviewed:
                            unreviewed.append(f)

                # 이 범위에서 이미 티켓이 된 지적의 근거 키. **패스들이 공유한다** —
                # 패스는 diff 를 나눠 갖지만 리뷰어의 발견 범위는 저장소 전체다.
                seen_keys: set = set()

                passes_run = 0
                for pass_no in range(1, _MAX_REVIEW_PASSES + 1):
                    passes_run = pass_no
                    outcome = await self._review_pass(
                        repo_dir, project_id, project_name, base_commit, head_commit,
                        files_for_pass,
                        commit_count=commit_count if pass_no == 1 else None,
                        pass_no=pass_no,
                        seen_keys=seen_keys,
                    )
                    if outcome is None:
                        # diff 를 못 떴거나 답을 못 받았다 — "지적 없음"이 아니다.
                        if pass_no == 1:
                            return "no_answer", created, rejected_count
                        # ⚠️ **2차 실패에서 전진 여부는 1차가 무엇을 남겼는가로 갈린다.**
                        # 티켓이 이미 등록됐다면 멈추는 쪽이 더 나쁘다 — 다음 밤에 1차가
                        # 통째로 다시 돌아 같은 지적을 다시 만든다(dedup 은 제목 유사도라
                        # 보장이 아니다). 반대로 **1차가 0건이면 멈춰서 잃을 게 없고**,
                        # 전진하면 범위 전체가 「리뷰됨」으로 기록되고 영영 안 돌아온다.
                        # 코드리뷰는 0건이 정상값이라(이 PR 을 낳은 08-14 밤 리뷰 자체가
                        # 0건이었다) 드문 경우가 아니다. 1차 무응답에 이미 같은 계약
                        # (전진 금지 + 재시도)이 있어 두 경로의 규칙이 일치한다.
                        # ⚠️ 재시도에 자동 종료가 붙는 것은 **커밋이 계속 들어올 때뿐**이다 —
                        # 그때는 범위가 자라다 `SCOPE_OVERSIZED` 가 받아내고 거기서 전진한다.
                        # 유휴 프로젝트는 범위가 안 자라서 그 상한에 영영 안 닿으므로, 같은
                        # `base..head` 로 `OVERFLOW_RETRY` 가 반복되면 사람이 봐야 한다
                        # (1차 무응답의 무한 재시도와 같은 성질이고, 감시 항목도 같다).
                        if created == 0:
                            logger.warning(
                                "[CodeReview] OVERFLOW_RETRY project=#%d %s..%s — 2차가 "
                                "실패했고 1차 지적도 0건이라 포인터를 전진시키지 않는다"
                                "(다음 실행에서 재시도). 안 읽힌 %d개: %s",
                                project_id, (base_commit or "")[:8], head_commit[:8],
                                len(files_for_pass), _fmt_files(files_for_pass),
                            )
                            return "no_answer", created, rejected_count
                        note_unreviewed(files_for_pass)
                        break

                    created += outcome.created
                    rejected_count += outcome.rejected
                    if outcome.empty:
                        # ⚠️ 2차의 파일 목록은 git 이 준 게 아니라 우리가 파싱한 것이라,
                        # `git diff -- <path>` 가 그 경로를 안 받아들이면 diff 가 빈다.
                        # 그대로 break 하면 **넘친 파일이 읽힌 것으로 기록된다** — 다른
                        # 유실 경로엔 전부 이름이 붙어 있는데 여기만 뚫려 있었다.
                        # 전진은 시킨다: 같은 pathspec 은 내일도 똑같이 비므로 재시도가
                        # 결과를 바꾸지 못한다(무응답과 달리 결정적 실패다).
                        if pass_no > 1:
                            note_unreviewed(files_for_pass)
                        break
                    if not outcome.overflow:
                        if outcome.truncated:
                            # 잘렸는데 무엇이 잘렸는지 못 구했다 — 2차를 돌릴 수는 없어도
                            # 조용히 넘어가면 이 PR 이전 상태(유실이 안 보임)로 되돌아간다.
                            logger.warning(
                                "[CodeReview] OVERFLOW_UNKNOWN project=#%d %s..%s (pass %d) "
                                "— diff 가 잘렸는데 안 읽힌 파일 목록을 구하지 못했다. "
                                "그 범위는 리뷰되지 않으며 포인터는 전진한다.",
                                project_id, (base_commit or "")[:8], head_commit[:8],
                                pass_no,
                            )
                        break
                    if pass_no == _MAX_REVIEW_PASSES:
                        # 넘침의 넘침. 여기서 더 쫓으면 다시 N분할이 된다.
                        note_unreviewed(outcome.overflow)
                        break

                    # ⚠️ **이 분기는 파일당 상한(`_MAX_FILE_DIFF_CHARS`)이 생긴 뒤로
                    # 사실상 도달하지 않는다** — 파일당 상한이 전역 상한보다 작으므로
                    # "혼자 전역 상한을 넘는 파일"이 애초에 만들어지지 않는다. 지우지 않고
                    # 남기는 이유는 두 상한의 대소 관계가 코드로 강제돼 있지 않기 때문이고
                    # (`test_per_file_cap_clears_every_measured_legitimate_source_diff` 가
                    # 그 관계를 지킨다), 살아 있는 방어로 읽히지 않도록 이 문단을 남긴다.
                    # **종료(termination)는 이 가드가 아니라 두 상한의 대소 관계가 보장한다**
                    # — 파일당 상한 < 전역 상한이므로 넘침이 있는 패스는 최소
                    # `_MAX_DIFF_CHARS - _MAX_FILE_DIFF_CHARS` 만큼 반드시 진행한다.
                    # `_MAX_REVIEW_PASSES` 는 그 관계가 깨졌을 때의 백스톱이다.
                    # 아래 서술은 파일당 상한 이전의 실패 모양을 기록한 것이다.
                    #
                    # (이전 서술) 혼자 상한을 넘는 파일은 어느 패스로도 못 읽는다.
                    # 2차에 데려가면 2차가 1차와 같은 자리에서 잘려, 함께 넘어온(읽을 수
                    # 있었던) 파일까지 또 밀린다. 실측(minnanocare-jp `94a25b4d`): 2차 입력이
                    # 1차의 99.9% 라 같은 8개가 또 안 읽히고, opus 2회에 새로 읽은 줄이 0 이며,
                    # 그 티켓의 실제 기능 코드(`PwaInstallBanner.tsx`·`layout.tsx`)가 두 패스
                    # 어디에서도 안 읽힌다. 범인은 혼자 401,263자인 `package-lock.json` 이고,
                    # 그것만 빼면 나머지 8개는 8,191자로 **1회에 완주**한다.
                    # ⚠️ `set(overflow) == set(입력)` 같은 집합 동일성 가드로는 못 잡는다 —
                    # 위 케이스에서 `next.config.ts` 가 1차에 소비돼 `False` 다. 재는 것은
                    # 동일성이 아니라 **진행 여부**여야 한다.
                    unreadable = set(outcome.unreadable)
                    blocked = [f for f in outcome.overflow if f in unreadable]
                    next_files = [f for f in outcome.overflow if f not in unreadable]
                    if blocked:
                        note_unreviewed(blocked)
                    if not next_files:
                        break
                    files_for_pass = next_files
                    logger.info(
                        "[CodeReview] OVERFLOW_PASS project=#%d %s..%s — 1차에서 안 읽힌 "
                        "%d개 파일만 2차로 리뷰한다: %s",
                        project_id, (base_commit or "")[:8], head_commit[:8],
                        len(files_for_pass), _fmt_files(files_for_pass),
                    )

                if unreviewed:
                    logger.warning(
                        "[CodeReview] OVERFLOW_UNREVIEWED project=#%d %s..%s — %d개 파일이 "
                        "끝내 리뷰되지 않았다(포인터는 전진하므로 다시 오지 않는다): %s",
                        project_id, (base_commit or "")[:8], head_commit[:8],
                        len(unreviewed), _fmt_files(unreviewed),
                    )

                # 범위 하나가 몇 판에 걸쳐 끝났는지 **한 줄로** 남긴다. 지금까지는 `DIFF_SIZE`
                # 의 `pass N` 을 이어 붙여야만 알 수 있었고, 그래서 "2패스로 모자란 밤이
                # 얼마나 되는가"를 아무도 세본 적이 없다(그 답이 이 PR 의 근거였다).
                # ⚠️ `limit` 에 반복해서 닿으면 이 숫자를 올릴 게 아니라 범위가 왜 커졌는지를
                # 봐야 한다 — `_MAX_REVIEW_PASSES` 주석 참조.
                logger.info(
                    "[CodeReview] RANGE_PASSES project=#%d %s..%s passes=%d/%d "
                    "files=%d unreviewed=%d",
                    project_id, (base_commit or "")[:8], head_commit[:8],
                    passes_run, _MAX_REVIEW_PASSES, len(production_files), len(unreviewed),
                )
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

            return "reviewed", created, rejected_count
        except ClaudePromptTooLongError as e:
            # 재시도가 성공할 수 없는 실패다 — 프롬프트가 창을 넘었다는 것은 이 `base..head`
            # 의 **바이트**가 그렇다는 뜻이고, 다음 실행의 범위는 head 만 붙어 더 커진다.
            # 실측 2026-08-15·16 #70: 전진하지 않아 같은 실패를 이틀간 18회 반복했고, 그동안
            # 포인터가 막혀 새 커밋이 전부 미리뷰로 쌓였다(1회 12초라 비용이 아니라 정체가
            # 손해다). ⚠️ 전진의 대가는 `SCOPE_OVERSIZED` 와 같다 — 이 범위는 영영 안 읽히고,
            # 나중에 팩토리 쪽 수정이 들어와도 되돌아오지 않는다(#220 이 실제로 그 62MB
            # 범위를 리뷰 가능하게 만들었다). 그래서 확률을 낮추는 처방(생성 데이터 제외 /
            # 토큰 기준 상한)을 대체하지 않는다.
            logger.warning(
                "[CodeReview] REVIEW_PROMPT_TOO_LONG project=#%d %s..%s — 프롬프트가 창을 "
                "넘었다. 같은 범위 재시도는 정의상 성공할 수 없으므로 포인터를 전진시킨다"
                "(이 범위는 리뷰되지 않는다). 사유: %s",
                project_id, (base_commit or "")[:8], head_commit[:8], e,
            )
            return "prompt_too_long", created, rejected_count
        except Exception as e:
            logger.error("[CodeReview] Project #%d review failed: %s", project_id, e)
            return "error", created, rejected_count

    async def _review_pass(
        self, repo_dir, project_id, project_name, base_commit, head_commit,
        files, commit_count=None, pass_no=1, seen_keys=None,
    ):
        """리뷰 1회분: diff → opus → 게이트 → 티켓 등록. `_ReviewPassResult` 또는 `None`.

        `None` 은 **답을 못 받았다**는 뜻이고 "지적 없음"과 다르다 — 호출부가 그 둘을
        섞으면 유실이 조용해진다. 아래 `REVIEW_NO_ANSWER` 주석 참조.

        `seen_keys` 는 이 범위의 앞선 패스들이 이미 등록한 근거 키 — `_register_tickets`
        주석 참조. 패스는 **diff 를 나눠 갖지만 리뷰어는 저장소 전체를 Grep/Read 할 수
        있어서**(그렇게 만든 이유는 `_build_prompt` 의 「가장 중요」절 — 부재 지적을
        diff 만으로 판정할 수 없다) 자기 파일 목록 밖의 같은 결함을 다시 신고할 수 있다.
        """
        diff_text, truncated, overflow, unreadable = await self._extract_diff(
            repo_dir, project_id, base_commit, head_commit, files,
            commit_count=commit_count, pass_no=pass_no,
        )
        if diff_text is None:
            return None
        if not diff_text.strip():
            return _ReviewPassResult(
                created=0, rejected=0, overflow=[], unreadable=[], empty=True,
                truncated=False,
            )

        # ⚠️ **목록도 diff 와 같은 순서여야 한다.** `_build_prompt` 는 `_FILE_LIST_MAX = 50`
        # 에서 목록을 자르는데, 정렬 전 목록을 넘기면 131파일 범위에서 **알파벳순 앞 50개**만
        # 보여준다 — 그건 리뷰어가 실제로 읽는 순서도, 위험한 순서도 아니다.
        prompt = self._build_prompt(
            project_name, order_files_by_risk(files), diff_text, truncated=truncated
        )

        from app.services.claude_service import claude_service
        started = time.monotonic()
        result = await claude_service._run_claude(
            prompt, model="opus", cwd=str(repo_dir)
        )
        elapsed = time.monotonic() - started

        # ⚠️ **답을 못 받은 것과 "지적 없음"은 다르다.** `_run_claude` 는 워치독
        # 타임아웃(`settings.ai_timeout`, 기본 1800s)·idle(600s)·예외를 전부 `""` 로
        # 돌려주는데, `_parse_issues("")` 는 `[]` 를 내므로 **깨끗한 리뷰와 바이트
        # 단위로 구분되지 않는다.** 그대로 흘리면 `_record_reviewed` 가 포인터를
        # 전진시켜 그 범위는 영영 리뷰되지 않는다 — 이 파일이 diff 절단에서 막으려는
        # 것과 **같은 유실**이고, 이쪽은 경고 한 줄도 안 남았다.
        #
        # 입력 쪽에는 이미 같은 계약이 있다(클론 실패·diff 실패 → 전진 금지).
        # 출력 쪽만 뚫려 있었다. `Prompt is too long` 은 `ClaudeCLIPersistentError`
        # 로 올라가 바깥 except 에 잡히므로 여기 오지 않는다.
        if not (result or "").strip():
            logger.warning(
                "[CodeReview] REVIEW_NO_ANSWER project=#%d %s..%s after %.0fs "
                "(%d chars of diff, pass %d) — will not be reviewed in this pass",
                project_id, (base_commit or "")[:8], head_commit[:8],
                elapsed, len(diff_text), pass_no,
            )
            return None

        logger.info(
            "[CodeReview] REVIEW_DONE project=#%d %s..%s %.0fs (response %d chars, pass %d)",
            project_id, (base_commit or "")[:8], head_commit[:8],
            elapsed, len(result), pass_no,
        )

        issues = self._parse_issues(result)
        issues, rejected = gate_issues(repo_dir, issues)
        for bad, why in rejected:
            logger.info("[CodeReview] Project #%d issue rejected by gate (%s): %s",
                        project_id, why, str(bad.get("title"))[:80])
        created = await self._register_tickets(
            project_id, issues, diff_truncated=truncated, seen_keys=seen_keys
        )
        return _ReviewPassResult(
            created=created, rejected=len(rejected), overflow=overflow,
            unreadable=unreadable, empty=False, truncated=truncated,
        )

    async def _already_reviewed(self, project_id: int, head_commit: str) -> bool:
        from app.models import async_session_maker, Project
        from sqlalchemy import select
        async with async_session_maker() as db:
            r = await db.execute(select(Project).where(Project.id == project_id))
            p = r.scalar_one_or_none()
            return bool(p and p.last_reviewed_commit and p.last_reviewed_commit == head_commit)

    async def _record_reviewed(self, project_id: int, head_commit: str):
        from app.models import async_session_maker, Project
        from sqlalchemy import select
        async with async_session_maker() as db:
            r = await db.execute(select(Project).where(Project.id == project_id))
            p = r.scalar_one_or_none()
            if p:
                p.last_reviewed_commit = head_commit
                await db.commit()

    async def _clone_repo(self, project_id, repo_url, repo_branch, base_commit,
                          head_commit=None):
        """shallow clone + 리뷰 대상 커밋 체크아웃. `(tmp_dir, repo_dir)` — 실패 시 `(tmp_dir, None)`.

        호출부가 클론 수명을 소유한다(리뷰 + 게이트가 끝난 뒤 정리).

        ⚠️ `head_commit` 을 반드시 체크아웃한다. 그러지 않으면 클론은 **브랜치 tip** 인데
        diff 와 게이트 대조 대상은 `base..head` 라, 셋이 갈릴 수 있다. 정상 경로에서는
        같다 — 새 커밋이 나면 `is_verified` 가 리셋되고 `_eligible_for_review` 가
        `is_verified == True` 를 요구하므로 tip 이 앞서면 애초에 대상이 아니다. 하지만
        그건 **암묵적 불변식**이고, 파이프라인을 안 타는 푸시(사람이 직접, 외부 도구)가
        하나만 끼면 깨진다. 그때 증상이 조용한 게 문제다 — 정당한 지적의 인용이 tip 에서
        안 맞아 기각되거나, 리뷰어가 diff 에 없는 코드를 보고 판단한다.
        """
        tmp_dir = Path(tempfile.mkdtemp(prefix="crdiff_{}_".format(project_id)))
        repo_dir = tmp_dir / "repo"
        try:
            clone = await asyncio.create_subprocess_exec(
                "git", "clone", "--quiet", "--branch", repo_branch, "--depth", "50",
                repo_url, str(repo_dir),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _, err = await asyncio.wait_for(clone.communicate(), timeout=120)
            if clone.returncode != 0:
                logger.warning("[CodeReview] Project #%d clone failed: %s",
                               project_id, err.decode(errors="replace")[:200])
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return tmp_dir, None

            # base 커밋이 얕은 클론에 없으면 unshallow
            if base_commit:
                chk = await asyncio.create_subprocess_exec(
                    "git", "cat-file", "-e", base_commit, cwd=str(repo_dir),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                await chk.communicate()
                if chk.returncode != 0:
                    un = await asyncio.create_subprocess_exec(
                        "git", "fetch", "--unshallow", cwd=str(repo_dir),
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    )
                    await asyncio.wait_for(un.communicate(), timeout=120)

            # 리뷰 대상 커밋으로 맞춘다 — 리뷰어가 보는 코드 = 게이트가 대조하는 코드
            # = diff 의 head. 실패하면 tip 으로 리뷰하는 것이 아니라 **리뷰를 건너뛴다**
            # (조용히 어긋난 상태로 판단하느니 다음 사이클에 다시 하는 게 낫다).
            if head_commit:
                co = await asyncio.create_subprocess_exec(
                    "git", "checkout", "--quiet", head_commit, cwd=str(repo_dir),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                _, cerr = await asyncio.wait_for(co.communicate(), timeout=60)
                if co.returncode != 0:
                    logger.warning("[CodeReview] Project #%d checkout %s failed: %s",
                                   project_id, head_commit[:8],
                                   cerr.decode(errors="replace")[:200])
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    return tmp_dir, None
            return tmp_dir, repo_dir
        except Exception as e:
            logger.warning("[CodeReview] Project #%d clone error: %s", project_id, e)
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return tmp_dir, None

    async def _count_commits(
        self, repo_dir, project_id, base_commit, head_commit
    ) -> Optional[int]:
        """`base..head` 의 커밋 수. 셀 수 없으면 None.

        ⚠️ 조상 집합을 세야 한다(`rev-list --count`). 로그의 선형 슬라이스로 세면 **머지가
        데려온 커밋을 통째로 놓친다** — 실측으로 같은 사고 범위가 선형 5 vs 실제 1,310 이었다.
        게이트가 재는 값이 그 5 였다면 게이트는 아무것도 막지 못했을 것이다.

        None(=셀 수 없음)이면 호출부는 **리뷰를 진행한다**. 여기서 건너뛰면 포인터를 전진시켜
        정상 범위를 조용히 버리게 되는데, 그건 이 PR 이 없애려는 바로 그 손실이다. 잘린 diff
        표시(`_extract_diff`)가 그 경우의 방어로 남는다.

        ⚠️ **얕은 클론에서는 적게 셀 수 있다.** `_clone_repo` 는 `--depth 50` 이고 base 가
        없을 때만 unshallow 하므로, base 는 깊이 안에 있는데 머지가 깊이 **밖** 커밋을
        데려온 경우 그 조상들이 클론에 없어 카운트가 낮게 나온다. 고치지 않은 이유는 실패
        방향이 안전하기 때문이다 — 적게 세면 `normal` 이 되어 리뷰가 진행되므로 이 게이트가
        생기기 전과 같고, 새로 붙은 절단 표시가 방어로 남는다. 반대로 막아야 하는 모양(기준점이
        오래돼 base 가 깊이 밖)은 unshallow 를 타므로 정확히 센다(실측 1,310). 즉 **막아야 할
        것은 정확히 재고, 못 재는 것은 종전대로 흘린다.**
        """
        if not base_commit:
            return None
        try:
            p = await asyncio.create_subprocess_exec(
                "git", "rev-list", "--count", "{}..{}".format(base_commit, head_commit),
                cwd=str(repo_dir),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(p.communicate(), timeout=60)
            if p.returncode != 0:
                logger.warning("[CodeReview] Project #%d rev-list failed: %s",
                               project_id, err.decode(errors="replace")[:200])
                return None
            return int(out.decode(errors="replace").strip())
        except (asyncio.TimeoutError, ValueError) as e:
            logger.warning("[CodeReview] Project #%d commit count unavailable: %s",
                           project_id, e)
            return None
        except Exception as e:  # noqa: BLE001 — 규모 판정 실패가 리뷰를 막으면 안 된다
            logger.warning("[CodeReview] Project #%d commit count error: %s", project_id, e)
            return None

    async def _extract_diff(
        self, repo_dir, project_id, base_commit, head_commit, production_files,
        commit_count=None, pass_no=1,
    ):
        """준비된 클론에서 base..head 의 프로덕션 파일 diff.

        `(text, truncated, overflow, unreadable)` 를 돌려준다. 실패 시 `(None, False, [], [])`.

        `truncated=True` 면 상한에 걸려 **앞부분만** 넘긴 것이다 — 그 사실은 프롬프트와
        생성 티켓 본문 양쪽에 실려야 한다. 예전에는 조용히 잘라서, 리뷰어도 사람도 전체를
        본 것으로 착각했다.

        `overflow` 는 그때 **안 보인 파일 목록**이다(`files_beyond_cap`). 호출부가 이걸로
        2차 리뷰를 돌린다. 예전에는 "잘렸다"만 알고 **무엇이** 잘렸는지는 사람이 로그와
        저장소로 손수 재구성해야 했다(2026-08-14 실제로 그렇게 했다).

        `unreadable` 은 그중 **자기 혼자 상한을 넘어 어느 패스로도 못 읽는** 파일들이다
        (`files_exceeding_cap_alone`). 호출부가 2차 입력에서 빼야 한다 — 안 빼면 2차가
        1차와 같은 자리에서 잘린다. 두 목록을 여기서 미리 빼지 않고 따로 돌려주는 이유는,
        각 이름이 뜻하는 바("안 보였다" vs "영영 못 읽는다")를 흐리지 않고 **거르는 결정을
        호출부의 한 자리에서 보이게** 하기 위해서다.
        """
        try:
            diff_range = "{}..{}".format(base_commit, head_commit) if base_commit else head_commit
            # ⚠️ **티어별로 나눠 떠서 위험한 쪽을 앞에 놓는다.** `git diff` 는 pathspec 을
            # 줘도 **경로 알파벳순**으로 출력하므로, 한 번에 뜨면 순서를 정할 방법이 없다
            # (`order_files_by_risk` 주석의 실측 3건 참조). 티어당 1회 = 최대 3회 호출이고,
            # 파일 수에 비례하지 않는다.
            # 🔴 **빈 티어는 건너뛴다.** `git diff <range> --` 를 경로 없이 부르면 pathspec 이
            # 사라져 **저장소 전체**가 diff 된다 — 리뷰 범위가 조용히 통째로 바뀐다.
            ordered = order_files_by_risk(production_files)
            groups: List[List[str]] = [[] for _ in range(_RISK_TIER_COUNT)]
            for f in ordered:
                groups[_risk_tier(str(f).replace("\\", "/"))].append(f)
            chunks: List[str] = []
            for group in groups:
                if not group:
                    continue
                dp = await asyncio.create_subprocess_exec(
                    *(["git", "diff", diff_range, "--"] + list(group)), cwd=str(repo_dir),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                out, derr = await asyncio.wait_for(dp.communicate(), timeout=60)
                if dp.returncode != 0:
                    # 한 티어라도 실패하면 전체를 실패로 돌린다 — 일부만 들고 진행하면
                    # 나머지가 "변경 없음"으로 읽히고, 그건 이 파일이 막으려는 유실 그 자체다.
                    logger.warning("[CodeReview] Project #%d git diff failed: %s",
                                   project_id, derr.decode(errors="replace")[:200])
                    return None, False, [], []
                chunks.append(out.decode(errors="replace"))
            text = "".join(chunks)
            raw_len = len(text)
            # ⚠️ **전역 절단보다 먼저 파일당 상한을 건다.** 전역 절단만 있으면 경로
            # 알파벳순으로 앞선 파일 하나가 예산을 독식할 수 있고, 무엇이 잘릴지가
            # 위험도와 무관해진다(2026-08-15·16 #70 이틀 전멸 — `_MAX_FILE_DIFF_CHARS`
            # 주석 참조). 전역 상한을 넘을 때만 적용하므로 정상 범위의 동작은 불변이다.
            per_file_capped: List[str] = []
            if raw_len > _MAX_DIFF_CHARS:
                text, per_file_capped = cap_each_file(text, _MAX_FILE_DIFF_CHARS)
                if per_file_capped:
                    logger.warning(
                        "[CodeReview] PER_FILE_CAPPED project=#%d %s..%s %d chars -> %d "
                        "(pass %d, 파일당 상한 %d) — 한 파일이 예산을 독식하지 못하게 "
                        "%d개 파일을 잘랐다. 잘린 뒷부분은 어느 패스에서도 리뷰되지 "
                        "않는다: %s",
                        project_id, (base_commit or "")[:8], head_commit[:8],
                        raw_len, len(text), pass_no, _MAX_FILE_DIFF_CHARS,
                        len(per_file_capped), _fmt_files(per_file_capped),
                    )
            # 절단 여부와 무관하게 **매 리뷰의 diff 크기를 남긴다.** 지금까지는 상한을 넘은
            # 것만 보여서, 정상 범위가 상한에 얼마나 가까운지 모른 채 임계값을 골라 왔다
            # (실제로 60,000 은 그렇게 정해졌고 뒤늦게 3건이 잘린 걸 발견했다). 다음 조정의
            # 근거를 만드는 것이 목적이다.
            # 커밋 수도 같이 남긴다 — 그 축 역시 `SCOPE_OVERSIZED` 로그에만 존재해서,
            # 게이트에 **걸릴 때만** 보이는 똑같은 사각지대다(그래서 30 이 잘못된 단위로
            # 보정된 것을 한참 뒤에야 알았다).
            # ⚠️ **파일당 상한 적용 전의 원본 크기(`raw_len`)를 남긴다.** 여기 찍히는
            # 숫자가 다음 임계값 조정의 유일한 근거인데, 잘린 뒤 크기만 남기면 분포가
            # 상한 아래로 눌려 보여 "여유가 있다"고 오독하게 된다.
            # 추정 토큰을 병기한다 — 상한은 여전히 문자 기준이지만, 다음 조정을 감이 아니라
            # 분포로 하려면 이 축이 로그에 있어야 한다(`estimate_tokens` 주석 참조).
            # 리뷰어에게 실제로 넘어가는 몫을 재야 하므로 **절단 후** 텍스트로 센다.
            sent = text if len(text) <= _MAX_DIFF_CHARS else text[:_MAX_DIFF_CHARS]
            logger.info(
                "[CodeReview] DIFF_SIZE project=#%d %s..%s %d chars%s (%d production file(s), "
                "%s commit(s), cap %d, pass %d, ~%d tok sent)",
                project_id, (base_commit or "")[:8], head_commit[:8],
                raw_len,
                "" if len(text) == raw_len else " -> {} after per-file cap".format(len(text)),
                len(production_files),
                "?" if commit_count is None else commit_count, _MAX_DIFF_CHARS, pass_no,
                estimate_tokens(sent),
            )
            truncated = len(text) > _MAX_DIFF_CHARS
            overflow: List[str] = []
            unreadable: List[str] = []
            if truncated:
                overflow = files_beyond_cap(text, _MAX_DIFF_CHARS)
                unreadable = files_exceeding_cap_alone(text, _MAX_DIFF_CHARS)
                # ⚠️ **무엇이 잘렸는지를 남긴다.** "잘렸다"만 알면 사람은 그 목록을 손으로
                # 재구성해야 하고(2026-08-14 에 실제로 그렇게 했다), 재구성하기 전까지는
                # 인증 코드가 통째로 안 읽힌 것과 CSS 가 안 읽힌 것이 같은 한 줄로 보인다.
                logger.warning(
                    "[CodeReview] DIFF_TRUNCATED project=#%d %s..%s %d chars -> %d "
                    "(%d production file(s), pass %d) — reviewer sees only the head of the "
                    "diff; NOT seen (%d): %s%s",
                    project_id, (base_commit or "")[:8], head_commit[:8],
                    len(text), _MAX_DIFF_CHARS, len(production_files), pass_no,
                    len(overflow), _fmt_files(overflow),
                    "" if not unreadable else
                    " | 혼자 상한을 넘어 어느 패스로도 못 읽음: {}".format(_fmt_files(unreadable)),
                )
                text = text[:_MAX_DIFF_CHARS] + "\n\n... (diff truncated)"
            return text, truncated, overflow, unreadable
        except asyncio.TimeoutError:
            logger.warning("[CodeReview] Project #%d diff extract timeout", project_id)
            return None, False, [], []
        except Exception as e:
            logger.warning("[CodeReview] Project #%d diff extract error: %s", project_id, e)
            return None, False, [], []

    def _build_prompt(self, project_name, production_files, diff_text,
                      truncated: bool = False) -> str:
        # ⚠️ 목록도 50개에서 잘린다. 잘렸다는 표시가 없으면 리뷰어는 이게 전부인 줄 안다 —
        # 절단 안내문은 `len(production_files)`(전체 수)를 말하므로 목록과 어긋나기까지 한다.
        # 실측 3건이 34·39·51파일이라, 상한을 올린 뒤엔 50 초과가 예외가 아니라 기본값이다.
        _FILE_LIST_MAX = 50
        files = "\n".join("- {}".format(f) for f in production_files[:_FILE_LIST_MAX])
        if len(production_files) > _FILE_LIST_MAX:
            files += "\n- … (외 {}개 — 이 목록은 {}개까지만 표시됩니다. 나머지도 변경됐으니 " \
                     "필요하면 작업 디렉토리에서 직접 확인하세요)".format(
                         len(production_files) - _FILE_LIST_MAX, _FILE_LIST_MAX)
        if truncated:
            diff_text = (
                "⚠️ **아래 diff 는 전체가 아니라 앞부분만입니다** (상한 {:,}자). 변경된 운영 "
                "파일은 {}개이고, 그중 뒤쪽 변경은 여기 실려 있지 않습니다. 잘린 범위를 "
                "'변경 없음'으로 읽지 마세요 — 필요하면 작업 디렉토리에서 Grep/Read 로 직접 "
                "확인하고, 확인하지 못한 부분에 대해서는 지적하지 마세요.\n\n{}"
            ).format(_MAX_DIFF_CHARS, len(production_files), diff_text)
        return """다음은 '{project_name}' 프로젝트가 dev에 배포되어 E2E 검수를 통과한 변경분(diff)입니다.
**보안 및 인프라 안정성 관점의 크리티컬한 이슈만** 골라내는 코드 리뷰를 수행하세요.

## ⚠️ 가장 중요 — diff 만 보고 판단하지 마세요

**현재 작업 디렉토리가 이 프로젝트의 실제 저장소입니다.** Grep/Read 로 전체 코드를
확인할 수 있습니다. diff 는 "무엇이 바뀌었나"만 알려줄 뿐, "지금 코드가 안전한가"는
알려주지 않습니다.

특히 **"~가 없다 / 누락됐다"는 지적은 반드시 저장소 전체를 검색한 뒤에만** 하세요.
방어 코드가 diff 밖에 있거나 같은 diff 의 다른 위치에 있으면 없는 것처럼 보입니다.

실제 사고(#3133): "guardian 역할이 신설됐는데 권한 검사가 admin/nurse 이분법이라
우회된다"고 신고했으나, `assertNurseRole`(src/lib/auth.ts)이 이미 모든 라우트에
적용돼 있었습니다. 수정할 것이 없어 티켓은 실패했고 배포가 막혔습니다.

집중 대상(크리티컬):
- 보안: 인증/인가 우회, SQL/명령 인젝션, 비밀정보 노출/하드코딩, SSRF/경로조작, 안전하지 않은 역직렬화, 권한 검사 누락
- 인프라 장애 유발: 무한 루프/재귀, 커넥션/리소스 누수, 차단성(blocking) 호출, N+1·무제한 쿼리, 마이그레이션/스키마 파괴, OOM 유발, 외부호출 타임아웃·재시도 폭주

제외(보고하지 말 것): 단순 스타일, 네이밍, 사소한 리팩토링, 테스트 부재, 성능 미세 최적화 등 크리티컬하지 않은 모든 것.

**제품 정책은 결함이 아닙니다.** "누구나 가입할 수 있다", "승인 절차가 없다" 같은 것은
사람이 정할 문제이지 보안 결함이 아닙니다. 코드가 스스로 모순되는 경우만 지적하세요.
{learned}
변경된 프로덕션 파일:
{files}

```diff
{diff_text}
```

## 출력 형식

발견된 크리티컬 이슈만 아래 마커 사이에 JSON 배열로. 없으면 빈 배열 `[]`.

```
{{
  "title": "한 줄 요약",
  "severity": "critical|high",
  "file": "src/app/api/foo/route.ts:42",
  "evidence": "그 파일에 실제로 있는 코드를 **원문 그대로** 인용(문제를 보여주는 부분)",
  "claim_type": "present | absent",
  "absent_pattern": "claim_type=absent 일 때만. 코드가 안전하다면 존재했을 문자열(함수명·호출 등). 저장소 어디에도 없어야 지적이 성립합니다.",
  "description": "문제 설명 + 수정 방향(구체적으로)"
}}
```

- `evidence` 는 **그 파일을 실제로 읽고** 원문을 인용해야 합니다. 기억이나 추측으로 쓰지 마세요.
- `claim_type` — 문제가 되는 코드가 **있다**면 `present`, 있어야 할 보호장치가 **없다**면 `absent`.
- `absent_pattern` 은 저장소 전체 검색으로 검증됩니다. 하나라도 나오면 그 지적은 버려집니다.

**인용이 실제 파일과 대조되지 않으면 그 지적은 자동으로 폐기됩니다.** 확신이 없으면
보고하지 마세요 — 틀린 지적은 고칠 것이 없는 티켓이 되어 배포를 막습니다.

{start}
[...]
{end}
""".format(
            project_name=project_name,
            files=files,
            diff_text=diff_text,
            # 야간 리뷰 회고가 PR 로 제안하고 사람이 머지한 규칙(review_retro_service). 없으면 "".
            learned=_learned_section(),
            start=_ISSUE_START,
            end=_ISSUE_END,
        )

    @staticmethod
    def _parse_issues(result: str) -> List[dict]:
        s = result.find(_ISSUE_START)
        e = result.find(_ISSUE_END)
        raw = None
        if s != -1 and e != -1:
            raw = result[s + len(_ISSUE_START):e].strip()
        if raw is None:
            # fallback: 첫 [ ~ 마지막 ]
            a, b = result.find("["), result.rfind("]") + 1
            if a != -1 and b > a:
                raw = result[a:b]
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("[CodeReview] issues JSON parse failed")
            return []
        out = []
        for it in data if isinstance(data, list) else []:
            if not isinstance(it, dict):
                continue
            sev = str(it.get("severity", "")).lower()
            if sev in ("critical", "high") and it.get("title"):
                out.append(it)
        return out

    async def _register_tickets(self, project_id: int, issues: List[dict],
                                diff_truncated: bool = False,
                                seen_keys: Optional[set] = None) -> int:
        """게이트를 통과한 지적 → 티켓. 이미 있는 지적은 만들지 않는다.

        **중복 판정은 두 축이다.** 제목 유사도(`_title_matches`)는 산문을 보므로 같은
        결함도 표현이 달라지면 놓치고(실측 0.40 < 0.6), 근거 키(`evidence_dedup_key`)는
        파일·인용이 완전히 같을 때만 걸리므로 근거 없는 지적을 못 본다. 둘은 서로의
        구멍을 메우는 관계라 **어느 하나로 대체할 수 없다**.

        `seen_keys` 는 **한 범위(base..head) 안에서 패스들이 공유하는 집합**이다. DB
        조회만으로도 대개 잡히지만(앞 패스가 커밋을 끝내고 다음 패스가 시작한다), 그
        조회는 `REGISTERED/PROCESSING/COMPLETED` 만 보므로 앞 패스의 티켓이 그 사이에
        실패·취소되면 **목록에서 사라진다**. 실측 사고에서 두 티켓의 간격은 5분 20초,
        앞 티켓이 COMPLETED 로 넘어간 시각과 뒤 티켓 등록 시각의 간격은 **3초**였다 —
        상태 변화에 기대는 판정은 이 폭에서 신뢰할 수 없다. 이 집합은 상태와 무관하게
        같은 범위 안에서의 재신고를 구조적으로 막는다.
        """
        if not issues:
            return 0
        from app.models import async_session_maker, Ticket
        from app.models.ticket import TicketCategory, TicketStatus
        from app.services.browser_test_service import BrowserTestService
        from sqlalchemy import select, or_
        run_keys = seen_keys if seen_keys is not None else set()
        async with async_session_maker() as db:
            # Dedup against both prior [CODE REVIEW] tickets AND [Browser Test]
            # tickets: an issue E2E already filed as a bug must not be re-filed by
            # the code reviewer (cross-layer duplicate prevention).
            r = await db.execute(
                select(Ticket.id, Ticket.title, Ticket.description).where(
                    Ticket.project_id == project_id,
                    or_(
                        Ticket.title.like("[CODE REVIEW]%"),
                        Ticket.title.like("[Browser Test]%"),
                    ),
                    Ticket.status.in_([
                        TicketStatus.REGISTERED, TicketStatus.PROCESSING, TicketStatus.COMPLETED,
                    ]),
                ).order_by(Ticket.id)
            )
            rows = r.all()
            existing = [row[1] for row in rows]
            # 키 → 그 키를 이미 가진 티켓 번호. **집합이 아니라 사전인 이유는 로그다** —
            # 억제된 지적을 나중에 되살리려면 "무엇에 걸렸는지"를 알아야 하는데, 키만으로는
            # 사람이 그 티켓을 찾아갈 수 없다. 판정 로직은 집합일 때와 동일하다.
            #
            # ⚠️ `setdefault` + 쿼리의 `order_by(Ticket.id)` 가 **한 쌍**이다. 같은 키를 가진
            # 티켓이 여럿이면 **가장 오래된 것**을 가리켜야 사람이 원래 신고를 찾아간다.
            # 정렬이 없으면 그 선택이 DB 가 돌려주는 순서에 맡겨져, 의도가 코드 어디에도
            # 안 남는다(`setdefault` 를 `=` 로 바꿔도 아무 테스트가 안 깨졌다).
            existing_keys = {}
            for row in rows:
                k = description_dedup_key(row[2])
                if k:
                    existing_keys.setdefault(k, row[0])
            created = 0
            # 이 호출(= 리뷰 응답 1개) 안에서 만든 키. `run_keys` 는 범위 전체를 덮으므로
            # 이것만으로는 "같은 응답 안의 중복"과 "앞 패스가 이미 낸 것"이 구분되지 않는다.
            # 원인이 다르면 후속도 다르다 — 전자는 리뷰어가 한 응답에 같은 말을 두 번 쓴
            # 것이고, 후자는 패스 분할이 결함을 나누지 못한다는 이 PR 의 본래 현상이다.
            call_keys = set()
            for it in issues:
                title = "[CODE REVIEW] {}".format(it.get("title"))[:200]
                key = issue_dedup_key(it)
                if key and (key in existing_keys or key in run_keys):
                    # ⚠️ 조용히 넘기면 "리뷰가 아무것도 못 찾았다"와 구분되지 않는다.
                    # 이 줄이 이 키가 실제로 발화하는지를 재는 유일한 계측기다.
                    #
                    # ⚠️ **라벨은 「어느 자료구조에서 먼저 찾았나」가 아니라 「어느 경로가
                    # 만든 중복인가」다.** 이 둘은 다르고, 전자로 적으면 이 절이 다루는
                    # 현상의 빈도가 **0 에 가깝게 읽힌다** — `_register_tickets` 는 호출마다
                    # DB 를 다시 읽으므로, 앞 패스가 방금 등록한 티켓은 다음 패스의 조회에
                    # **이미 들어 있다**. 그래서 `existing_keys` 를 먼저 보면 다중 패스
                    # 재신고가 전부 "티켓 #N"(= 이전 등록분)으로 찍히고, "같은 범위 앞 패스"는
                    # 그 티켓이 그 사이 FAILED/CANCELED 로 목록에서 빠진 경우에만 나온다.
                    # 실측 사고(#3807 → #3808)가 정확히 전자의 모양이다.
                    #
                    #   같은 응답 내 중복 — 리뷰어가 한 응답에 같은 말을 두 번 썼다(프롬프트 쪽 문제)
                    #   같은 범위 앞 패스 — 오늘 밤 앞 패스가 낸 것. **이 절의 본래 현상**
                    #   이전 등록분      — 이 범위 밖에서 이미 등록돼 있던 것
                    #
                    # 티켓 번호는 라벨을 대체하지 않고 **부가로** 붙는다 — 둘 다 남아야
                    # "무엇이 막혔나"(빈도)와 "어디로 가면 되나"(추적)를 함께 답한다.
                    hit = existing_keys.get(key)
                    if key in call_keys:
                        source = "같은 응답 내 중복"
                    elif key in run_keys:
                        source = "같은 범위 앞 패스"
                    else:
                        source = "이전 등록분"
                    if hit:
                        source += " (티켓 #{})".format(hit)
                    logger.info(
                        "[CodeReview] DEDUP_EVIDENCE project=#%d %s — 같은 파일·같은 근거의 "
                        "지적이 이미 있어 티켓을 만들지 않았다(출처: %s). 억제된 제목: %s",
                        project_id, key.split("\n", 1)[0], source, title[:80],
                    )
                    continue
                if await BrowserTestService._is_duplicate_bug(db, project_id, title, existing):
                    continue
                # 제목 길이 계측(경고만, 티켓은 그대로) — 실측 2026-08-20~09-01 에서 이 계열의
                # 70자 초과율은 **94%**(중앙값 97자)로 전 계열 중 가장 높다. 프롬프트는 이
                # 서비스의 몫이라 여기서 고치지 않지만, 계측까지 빼면 `TICKET_TITLE_*` 를 다시
                # 고를 때 가장 심한 모집단이 빠진 분포를 보게 된다.
                #
                # ⚠️ **dedup 을 지난 뒤에 잰다.** 위 두 `continue` 앞에서 재면 같은 범위의
                # 패스마다(실측 `RANGE_PASSES` = 1·1·2·3, 상한 4) 같은 제목이 다시 계상된다 —
                # 리뷰어에게는 클론 전체가 주어져 diff 슬라이스 밖 결함도 신고하므로 앞 패스가
                # 낸 것을 뒤 패스가 다시 낸다(#3807 → #3808). 브라우저 테스트에서 skip/suppress
                # 를 뺀 것과 같은 이유다: **실제로 만든 티켓만 분포에 넣는다.**
                # ⚠️ 위 `[:200]` 은 DB 컬럼 상한이라 **이미 조용히 자르고 있다** — 이 줄이 그
                # 사실을 처음으로 기록한다.
                warn_on_long_titles([{"title": title}], project_id)
                body = compose_issue_description(it, diff_truncated=diff_truncated)
                # REGISTERED: the review itself runs in the off-peak window
                # (run_scheduled_review) on CURRENT code, so the fix runs right after
                # — no create→fix gap, no stale finding.
                db.add(Ticket(
                    title=title, description=body, project_id=project_id,
                    category=TicketCategory.BUG, status=TicketStatus.REGISTERED,
                    # ⚠️ **모델을 반드시 박는다. 비우면 CLI 가 고르고, 그 선택이 티켓을 죽인다.**
                    # 비워 두면 `settings.claude_model`("default")로 떨어져 `--model` 인자가
                    # 아예 안 붙고, CLI 가 `claude-sonnet-5` 를 고른다. 그 모델은 같은 글자를
                    # **더 비싼 토큰으로 센다**.
                    #
                    # ⚠️ **조인 키는 DB 의 `recommended_model` 이 아니라 실행 시점의 CLI
                    # `--model` 인자다**(`events.jsonl` 의 command). DB 값은 **지금** 값이고
                    # 실행은 **그때** 값으로 돌았다 — #3860 이 그 사례다(사람이 나중에 opus 로
                    # 바꿔서, 죽은 두 실행의 DB 값이 opus 로 보인다). DB 로 조인하면 허위 예외가
                    # 18건 생긴다. CLI 인자로 조인하면 **n=828 에 예외 0**:
                    #   --model 없음        → claude-sonnet-5    157/157
                    #   --model sonnet(4-6) → claude-sonnet-4-6  414/414
                    #   --model opus        → claude-opus-5      255/255
                    #
                    # 배율(15만자 이상 n=616. 작은 프롬프트는 CLI 고정 오버헤드가 지배해 제외):
                    #   claude-sonnet-4-6   min 0.475 · **중앙 0.608** · max 0.725
                    #   claude-opus-5       min 0.603 · **중앙 0.745** · max 0.834
                    #   claude-sonnet-5     min 0.725 · **중앙 0.807** · max 0.881
                    # ⚠️ **범위는 세 쌍 모두 겹친다** — sonnet-4-6 의 최댓값과 sonnet-5 의
                    # 최솟값이 0.725 로 **같고**, opus 는 양쪽과 겹친다. 가르는 것은 중앙값이다.
                    # (첫 판에 "겹침 0"이라고 적었는데 그건 n=28 의 우연이었다.)
                    #
                    # 결정적 증거는 **#3860 한 티켓 안에** 있다(내용이 같아 교란이 없다):
                    #   199,636자 → 172,004 tok  sonnet-5  사망
                    #   198,033자 → 171,436 tok  sonnet-5  사망   ← 더 작은데 죽었다
                    #   199,751자 → 160,645 tok  opus-5    생존   ← 가장 큰데 살았다
                    # 즉 생사를 가른 것은 크기가 아니라 모델이다.
                    #
                    # opus 인 이유: 이 티켓은 보안·인프라 결함 수정이라 품질 우선이다. sonnet 이
                    # 배율은 더 싸지만, 이 줄의 목적은 크기가 아니라 **추첨을 없애는 것**이다.
                    # ⚠️ opus 여유는 넉넉하지 않다 — 벽(172,922) 기준 관측 최악 배율로 환산하면
                    # opus 는 207,255자에서 벽에 닿고 p71 현재(199,751자)에서 **여유 7,504자**인데,
                    # 이는 실측 가이드 변동폭(13,651자)보다 작다. 알고 고른 값이다. 크기 자체는
                    # 별건이다(프롬프트의 81%가 티켓과 무관한 고정분이다).
                    # opus 는 2026-10-28 부터 `model_alias.MODELS` 에서 `claude-opus-5` 로
                    # 고정된다(1콜 확인). 그 전엔 CLI 가 opus 를 골랐다 — 그때 opus-5 가
                    # 255/255 였지만, 새 opus 가 나오면 이 줄이 없앤 비결정성이 한 층 위에서
                    # 돌아올 수 있었다. (코퍼스의 `claude-opus-5[1m]` 2건은 롱컨텍스트 승격이다.)
                    recommended_model="opus",
                ))
                existing.append(title)
                # ⚠️ `run_keys` 한 곳에만 넣는다. 예전에는 `existing_keys` 에도 넣었는데
                # 그건 하는 일이 없었다 — `run_keys` 는 `seen_keys` 가 없어도 지역 집합이라
                # 이 루프 내내 살아 있으므로, 같은 응답 안의 두 번째 같은 키도 그걸로 걸린다.
                # (변이 검사에서 그 줄만 지워도 아무 테스트가 안 깨졌다 = 미보호 지점이
                # 아니라 죽은 줄이었다.)
                if key:
                    run_keys.add(key)
                    call_keys.add(key)
                created += 1
            await db.commit()
            return created

    @staticmethod
    def _current_kst_hour() -> int:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Seoul")).hour

    async def run_scheduled_review(self) -> int:
        """Off-peak scheduler job: review verified-but-unreviewed web projects on their
        CURRENT diff and file [CODE REVIEW] tickets (REGISTERED → processed right away).
        Because the review runs at fix-time on current code, findings never go stale.
        Drip-paced by free executor slots (reviews at most `free` projects per run) so
        the fixes don't spill into daytime peak; unreviewed projects wait for the next
        run / next night. No-op outside the window / when no free slots. Never raises."""
        try:
            hour = self._current_kst_hour()
            if not (PROMOTE_WINDOW_START_HOUR <= hour < PROMOTE_WINDOW_END_HOUR):
                return 0
            from app.core.config import settings
            from app.models import async_session_maker, Ticket
            from app.models.ticket import TicketStatus
            from sqlalchemy import select, func
            max_concurrent = settings.max_concurrent_executors
            async with async_session_maker() as db:
                busy = (await db.execute(
                    select(func.count(Ticket.id)).where(
                        Ticket.status.in_([TicketStatus.PROCESSING, TicketStatus.REGISTERED])
                    )
                )).scalar() or 0
            free = max_concurrent - int(busy)
            if free <= 0:
                # ⚠️ 이 갈래도 예전에는 **아무 흔적 없이** 그 밤을 통째로 건너뛰었다.
                # `busy` 는 **전역** REGISTERED/PROCESSING 이라, 밤에 티켓 몇 건만 큐에
                # 남아 있어도 코드리뷰는 한 판도 못 돈다. 자기가 만든 `[CODE REVIEW]`
                # 티켓도 같은 예산을 먹으므로, 지적이 많이 나온 밤일수록 뒤이은 판이
                # 막힌다. 20분 주기라 최대 9줄/밤이고, 그 줄이 있어야 "리뷰가 없었다"와
                # "리뷰할 게 없었다"가 구분된다.
                logger.info(
                    "[CodeReview] NO_FREE_SLOT: busy=%d, max_concurrent=%d — 이 사이클은 "
                    "리뷰하지 않는다(큐가 비면 다음 사이클에 다시 본다).",
                    int(busy), max_concurrent,
                )
                return 0

            projects = await self._eligible_for_review(limit=free)
            reviewed = 0
            for pid, pname, repo_url, repo_branch, last_rev, last_test in projects:
                # ⚠️ 프로젝트 하나의 실패가 같은 배치의 나머지를 죽이지 않게 한다.
                # `_record_reviewed`(DB 쓰기)가 두 곳에서 이 루프에 그대로 노출돼 있어,
                # 가드가 없으면 A 의 포인터 기록이 실패했을 때 B·C 가 통째로 스킵되고
                # 요약 로그도 안 남는다. 이 잡의 계약은 `Never raises` 다.
                try:
                    base = last_rev or "{}~1".format(last_test)
                    files = await self._changed_production_files(
                        pid, repo_url, repo_branch, base, last_test)
                    if files is None:
                        # clone/diff failed — retry next run, don't advance pointer.
                        # ⚠️ 로그가 없으면 이 스킵은 **아무 흔적도 남기지 않는다.**
                        logger.warning(
                            "[CodeReview] Project #%d NO_FILE_LIST %s..%s — 변경 파일 목록을 "
                            "만들지 못했다(클론/diff 실패). 포인터 유지, 다음 실행에서 재시도.",
                            pid, str(base)[:8], str(last_test)[:8],
                        )
                        continue
                    files, generated = split_generated_data(files)
                    if generated:
                        # 제외분은 **이름을 남긴다.** 조용히 빼면 리뷰된 범위와 구분되지 않는다.
                        logger.info(
                            "[CodeReview] Project #%d GENERATED_DATA_EXCLUDED %s..%s: %d개 파일을 "
                            "리뷰 diff 에서 제외(생성 데이터라 리뷰 예산을 쓸 값어치가 없다): %s",
                            pid, str(base)[:8], str(last_test)[:8], len(generated),
                            _fmt_files(generated),
                        )
                    if not files:
                        # 리뷰할 운영 파일이 없다 → 포인터만 전진(결정적: 재실행해도 같다).
                        # ⚠️ 예전에는 이 분기가 로그를 한 줄도 남기지 않으면서 아래 요약에는
                        # 집계됐다. 그래서 **리뷰가 실제로 돌았는지**를 로그만 보고 알 수
                        # 없었다 — 2026-08-18 밤이 정확히 이 모양이었고(요약 1건,
                        # DIFF_SIZE·REVIEW_DONE 0건), 무슨 일이 있었는지 사후에 규명할
                        # 방법이 없었다. 요약 한 줄로는 **프로젝트조차 특정되지 않는다**:
                        # 그날 1건이 #70 이 아님은 포인터로만 알 수 있었고(08-17 02:44
                        # 리뷰 head `54792ea8` = 08-19 SCOPE_OVERSIZED 의 base, 즉 08-18 에
                        # 전진하지 않았다), 남는 #71 에 대해서는 **형제 서비스가 같은 판정을
                        # 이미 남기고 있었다** — `[BrowserTest] Project #71 diff scope empty:
                        # only non-production files changed`. 즉 이 로그는 브라우저 테스트엔
                        # 있고 코드리뷰에만 없던 것이다.
                        logger.info(
                            "[CodeReview] Project #%d NOTHING_TO_REVIEW %s..%s — 변경이 전부 "
                            "비운영 파일%s. 리뷰 없이 포인터만 전진.",
                            pid, str(base)[:8], str(last_test)[:8],
                            "/생성 데이터" if generated else "",
                        )
                        await self._record_reviewed(pid, last_test)
                        reviewed += 1
                        continue
                    await self.review_and_register(
                        pid, pname, repo_url, repo_branch, base, last_test, files)
                    reviewed += 1
                except Exception as e:
                    logger.error("[CodeReview] Project #%d skipped: %s", pid, e)
                    continue
            if reviewed:
                # ⚠️ **"processed" 이지 "reviewed" 가 아니다.** 이 카운터는 리뷰가 실제로
                # 돌았는지와 무관하게 증가한다(oversized 스킵·NOTHING_TO_REVIEW 도 +1).
                # 보유 로그 9일의 이 줄 9개 중 **4개**(08-13·08-17·08-18·08-19)가 실제
                # 리뷰 0건이었다. 태그(`DIFF_SIZE`/`REVIEW_DONE`)를 대조하면 풀리지만,
                # 이 저장소는 대조가 아니라 **이름을 바꿔 오해가 안 생기게** 하는 쪽을
                # 택해 왔다(`_NON_PRODUCTION_DIR_SEGMENTS`·`advances_pointer`).
                logger.info(
                    "[CodeReview] Scheduled review: %d project(s) processed on current diff "
                    "(free slots=%d, off-peak %02d:00-%02d:00 KST)",
                    reviewed, free, PROMOTE_WINDOW_START_HOUR, PROMOTE_WINDOW_END_HOUR,
                )
            return reviewed
        except Exception as e:
            logger.error("[CodeReview] run_scheduled_review failed: %s", e)
            return 0

    async def _eligible_for_review(self, limit: int) -> List[tuple]:
        """Web projects that passed E2E, are idle, and have a verified commit not yet
        code-reviewed. Returns up to `limit` (id, name, repo_url, branch, last_reviewed,
        last_tested) tuples (detached from the session)."""
        from app.models import async_session_maker, Project, Ticket
        from app.models.ticket import TicketStatus
        from app.services.failure_gate import has_blocking_failure
        from sqlalchemy import select, func, and_
        out = []
        async with async_session_maker() as db:
            rows = (await db.execute(
                select(Project).where(
                    Project.is_active == True,  # noqa: E712
                    Project.is_verified == True,  # noqa: E712
                    Project.project_type == "web",
                    Project.repository_url.isnot(None),
                    Project.last_tested_commit.isnot(None),
                )
            )).scalars().all()
            for p in rows:
                if (p.last_reviewed_commit or "") == (p.last_tested_commit or ""):
                    continue  # already reviewed this verified commit
                inc = (await db.execute(
                    select(func.count(Ticket.id)).where(and_(
                        Ticket.project_id == p.id,
                        Ticket.status.in_([
                            TicketStatus.REGISTERED, TicketStatus.PROCESSING,
                        ]),
                    ))
                )).scalar() or 0
                if inc > 0:
                    continue  # project busy — don't review mid-flight
                # FAILED 는 '진행 중'이 아니다. PR #118 의 규칙(최신 완료보다 새로운 실패만
                # 차단)을 공용 판정으로 적용한다 — 오래된 실패 한 건이 리뷰를 영구히 멈추던
                # 것을 없앤다. app/services/failure_gate.py 참고.
                if await has_blocking_failure(db, p.id):
                    continue
                out.append((p.id, p.name, p.repository_url, p.repository_branch,
                            p.last_reviewed_commit, p.last_tested_commit))
                if len(out) >= limit:
                    break
        return out

    async def _changed_production_files(self, project_id, repo_url, repo_branch, base, head):
        """shallow clone → production files changed in base..head (test/docs filtered).
        None on clone/diff failure; [] when only non-production files changed."""
        from app.services.browser_test_service import _is_production_file
        tmp_dir = Path(tempfile.mkdtemp(prefix="crfiles_{}_".format(project_id)))
        repo_dir = tmp_dir / "repo"
        try:
            clone = await asyncio.create_subprocess_exec(
                "git", "clone", "--quiet", "--branch", repo_branch, "--depth", "50",
                repo_url, str(repo_dir),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _, err = await asyncio.wait_for(clone.communicate(), timeout=120)
            if clone.returncode != 0:
                logger.warning("[CodeReview] Project #%d files clone failed: %s",
                               project_id, err.decode(errors="replace")[:200])
                return None
            if base:
                chk = await asyncio.create_subprocess_exec(
                    "git", "cat-file", "-e", base, cwd=str(repo_dir),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                await chk.communicate()
                if chk.returncode != 0:
                    un = await asyncio.create_subprocess_exec(
                        "git", "fetch", "--unshallow", cwd=str(repo_dir),
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    )
                    await asyncio.wait_for(un.communicate(), timeout=120)
            diff_range = "{}..{}".format(base, head) if base else head
            dp = await asyncio.create_subprocess_exec(
                "git", "diff", "--name-only", diff_range, cwd=str(repo_dir),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            out, derr = await asyncio.wait_for(dp.communicate(), timeout=60)
            if dp.returncode != 0:
                logger.warning("[CodeReview] Project #%d name-only diff failed: %s",
                               project_id, derr.decode(errors="replace")[:200])
                return None
            names = out.decode(errors="replace").split()
            return [n for n in names if _is_production_file(n)]
        except asyncio.TimeoutError:
            logger.warning("[CodeReview] Project #%d files extract timeout", project_id)
            return None
        except Exception as e:
            logger.warning("[CodeReview] Project #%d files extract error: %s", project_id, e)
            return None
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


code_review_service = CodeReviewService()
