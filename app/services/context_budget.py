"""클론 안의 `CLAUDE.md` 가 창을 먹어 티켓이 실행조차 못 되는 것을 막는다.

⚠️ **이건 프롬프트 조립의 문제가 아니다.** Claude CLI 는 cwd 에서 위로 걸어올라가며
`CLAUDE.md` 를 메모리로 자동 로드한다. `app/core/workspace_paths.py` 가 고친 것은 그
**조상** 경로였고(클론을 저장소 밖으로 옮겼다), 그래서 대부분의 프로젝트는 이 세금을
내지 않는다. 남은 하나가 **팩토리 자신을 저장소로 갖는 프로젝트**다 — 그 클론의 루트가
곧 `dev-factory` 라 `CLAUDE.md` 가 조상이 아니라 **cwd 바로 그 자리**에 있다. 이사로는
해결되지 않는 유일한 경우다.

실측(2026-08-31, alpha, CLI 2.1.247, `--print --model opus 'say OK'` 1콜):

    빈 디렉터리                = 36,407 토큰
    CLAUDE.md(222,067자)만 둠  = 156,704 토큰
    ─────────────────────────────────────────
    CLAUDE.md 값              = 120,297 토큰  (= 200k 창의 60%)

그 위에서 티켓 #3806 이 죽은 모양(트랜스크립트 실측):

    1턴  36,407(CLI) + 120,297(CLAUDE.md) + 21,748(팩토리 프롬프트) = 178,452  → 통과
    2턴  + 툴 결과 950자                                            → Prompt is too long

🔴 **첫 프롬프트가 거절된 게 아니다.** 여유 0 으로 시작해 `ls` 한 번에 넘쳤다. 그래서
팩토리 프롬프트를 줄이는 것으로는 못 고친다 — 그건 전체의 11% 다. p76 의 마지막 성공은
2026-08-04(CLAUDE.md 179KB)이고, 그 뒤 4주간 성공 0건이다.

**여기서 하는 일**: cwd 의 메모리 파일이 비정상적으로 크면 그 실행만 **롱컨텍스트 모델**로
돌린다. 근본 해법은 `CLAUDE.md` 분할이고 이건 그때까지의 지혈이다 — 다만 분할이 끝나면
임계 아래로 내려가 **저절로 꺼진다**(손으로 되돌릴 것이 없다).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


# CLI 가 cwd 에서 자동 로드하는 메모리 파일. 조상 경로는 보지 않는다 —
# `workspace_paths` 가 클론을 저장소 밖에 두어 조상에는 `CLAUDE.md` 가 없고,
# 있다면 그건 이 모듈이 아니라 그쪽 계약이 깨진 것이다.
MEMORY_FILENAMES = ("CLAUDE.md", "CLAUDE.local.md")


# 이 크기를 넘는 메모리 파일이 cwd 에 있으면 롱컨텍스트로 돌린다.
#
# ⚠️ **토큰이 아니라 문자로 잰다.** char→token 비를 쓰면 그 비가 틀렸을 때 조용히
# 틀리는데, 실제로 저장소에 있는 추정기(`code_review_service.estimate_tokens`,
# ASCII 0.70 / CJK 0.91)를 이 파일에 대보면 **161,595 vs 실측 120,297 = +34%** 다.
# 그 상수는 코드 diff 로 보정된 것이라 산문 마크다운에는 맞지 않는다. 실측 두 점은
# CLAUDE.md 0.542 · 팩토리 프롬프트 0.422 tok/char 로 둘 다 그보다 한참 낮다.
# 자릿수만 필요한 판정에 틀린 비를 끼워 넣을 이유가 없다.
#
# 값의 근거(2026-08-31 전수 확인, 프로젝트 저장소의 루트 CLAUDE.md):
#
#     dev-factory          280,274 B / 222,067자   ← 유일하게 걸린다
#     jangisu-ci             38,752 B               ← 임계의 1/2.6
#     minnanocare-jp                없음
#     minnanocare-jp-admin          없음
#     jang2su-prototype             없음
#
# 100,000자는 실측상 **양쪽 모두 2.2배 이상 여유**가 있는 자리다. 값을 고른 근거는
# 이 분포이지 토큰 환산이 아니다 — 바로 위에서 char→token 비를 배척해 놓고 그 비로
# 임계를 정당화하면 같은 말을 두 번 뒤집는 것이다.
#
# 🔴 **프로젝트 id 목록으로 하지 않는 이유**: 이 저장소가 반복해서 데인 자리다.
# `SCHEMA_INJECT_PROJECT_IDS` 는 손으로 관리되는 명단이라 티켓이 가장 많던 p90·p91 이
# 기능을 한 번도 못 받았고, `DEPLOY_KEY_MAP` 은 stale UUID 로 배포를 죽였다. 조건을
# 직접 재면 다음에 CLAUDE.md 를 갖게 되는 저장소가 자동으로 포함되고, 분할이 끝나면
# 자동으로 빠진다.
MEMORY_CHAR_THRESHOLD = 100_000


# 알리아스 → 롱컨텍스트 판. **표는 `model_alias.MODELS` 한 곳에 있다**(2026-10-28 —
# 예전엔 일반판은 model_alias, 롱컨텍스트판은 여기에 따로 있어서 "sonnet 이 무슨 모델인가"의
# 답이 두 파일에 갈라져 있었다). 모든 id 는 실제로 1콜을 태워 확인했다. 매핑을 넓힐 때도
# **반드시 그 모델로 1콜을 태워 보고** 넣을 것 — 없는 이름을 넘기면 티켓이 통째로 죽고,
# 그 실패는 이 모듈이 막으려던 실패와 구분되지 않는다.
from app.services.model_alias import DEFAULT_LONG_CONTEXT_MODEL, LONG_CONTEXT_MODELS  # noqa: E402,F401

# 🔴 **미매핑 값을 그대로 통과시키면 안 된다 — 기본값이 바로 미매핑이다.**
# `execute_ticket` 의 모델은 `ticket.recommended_model or settings.claude_model or
# "sonnet"` 인데 `settings.claude_model` 의 기본값이 문자열 `"default"` 이고
# (`core/config.py`, 그리고 alpha 의 `data/app_settings.json` 실측도 `"default"`),
# `POST /api/tickets/` 로 손수 만든 티켓은 `recommended_model` 이 비어 있다. 즉
# **사람이 손으로 등록한 팩토리 티켓이 정확히 이 값으로 들어온다** — 자가치유 자동
# 수정을 접은 뒤 이 기능이 지켜야 할 바로 그 경로다. 초안은 미매핑을 경고만 남기고
# 통과시켰는데, 그러면 A 가 자기 목적을 못 덮는다(#3806 은 `opus` 라 우연히 걸렸다).
#
# 승격이 안전한 이유는 값이 **검증된 실재 모델**이기 때문이다. "없는 이름을 지어내면
# 죽는다"는 우려는 여기에 해당하지 않는다. 그리고 대가가 비대칭이다 — 모델이 바뀌는
# 것은 비용/성능 차이지만, 안 바꾸면 그 티켓은 **확실히 죽는다.**
#
# opus 를 고른 이유: 이 승격이 발화하는 유일한 저장소가 팩토리 자신이고(위 분포),
# 거기서 도는 일은 팩토리 자기 수정이다. 값(`DEFAULT_LONG_CONTEXT_MODEL`)은
# `model_alias.py` 의 한 줄이다.


def memory_file_chars(working_dir: Optional[str]) -> int:
    """cwd 의 메모리 파일 문자 수 합. 읽을 수 없으면 0(= 판정하지 않음)."""
    if not working_dir:
        return 0
    total = 0
    for name in MEMORY_FILENAMES:
        try:
            path = Path(working_dir) / name
            if path.is_file():
                total += len(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            # 못 읽으면 없는 것으로 친다. 이 판정은 최적화이지 안전장치가 아니므로
            # 여기서 예외를 올리면 티켓 실행을 못 하게 만든다 — 고치려는 것보다 나쁘다.
            continue
    return total


def needs_long_context(working_dir: Optional[str]) -> bool:
    """이 작업 디렉터리에서 실행하면 메모리 자동로드가 창을 먹는가."""
    return memory_file_chars(working_dir) >= MEMORY_CHAR_THRESHOLD


def resolve_execution_model(model: Optional[str], working_dir: Optional[str]) -> Optional[str]:
    """필요하면 롱컨텍스트 판으로 바꾼 모델명. 아니면 인자를 그대로 돌려준다.

    ⚠️ **클론을 cwd 로 받는 phase 는 전부 이 함수를 지나야 한다** — 현재
    `execute_ticket` 과 `execute_ticket_with_constraints` 둘이다. 반면
    `_get_model_args` 는 모든 phase(요약·문서·코드리뷰·사양서)가 지나는 단일
    초크포인트라 거기서 갈아끼우면 안 된다. `tests/test_context_budget.py::TestWiring`
    이 이 두 방향을 함께 잠근다.
    """
    if not model:
        return model

    # 이미 롱컨텍스트 판이면 그대로 둔다. 없으면 **멱등이 아니다** — 롱컨텍스트
    # 모델 id 는 `LONG_CONTEXT_MODELS` 의 *값*이지 *키*가 아니라 미매핑으로 읽혀
    # `DEFAULT_LONG_CONTEXT_MODEL` 로 승격된다(예: sonnet-1m → opus-1m). 지금
    # 호출부는 원시 알리아스만 넘겨 도달 불가지만, 두 번 감싸는 호출부가 하나만
    # 생겨도 모델이 조용히 바뀐다.
    if model in LONG_CONTEXT_MODELS.values() or model == DEFAULT_LONG_CONTEXT_MODEL:
        return model

    # 한 번만 잰다 — 이 판정은 티켓마다 돌고 대상은 200KB 급 파일이다.
    chars = memory_file_chars(working_dir)
    if chars < MEMORY_CHAR_THRESHOLD:
        return model

    long_model = LONG_CONTEXT_MODELS.get(model, DEFAULT_LONG_CONTEXT_MODEL)
    logger.warning(
        "[CONTEXT-BUDGET] cwd 메모리 %d자(임계 %d) — CLI 가 이를 자동 로드하므로 "
        "%s → %s 로 실행한다%s (cwd=%s)",
        chars, MEMORY_CHAR_THRESHOLD, model, long_model,
        "" if model in LONG_CONTEXT_MODELS else " [미매핑 → 기본 롱컨텍스트 판으로 승격]",
        working_dir,
    )
    return long_model
