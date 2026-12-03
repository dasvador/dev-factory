"""배포 실패의 판독 — 사유를 뽑고, 재시도해도 되는지 가른다.

여기 있는 것은 **전부 순수 함수**다(네트워크·파일·시계 없음). 배포를 실제로 실패시켜
보며 검증할 수 없으므로, "언제 재시도하고 언제 포기하는가"는 이 함수들의 테스트로
보장한다 — `prod_health_monitor.evaluate` 와 같은 이유, 같은 모양이다.

⚠️ **분류 입력과 표시용 발췌를 분리한다.** 진단 문구가 블록의 어디에 있는지는 실패마다
다르므로, "마지막 N줄"로 자른 문자열을 그대로 분류에 쓰면 N 이 분류 결과를 바꾼다.
N 은 사람이 로그에서 읽을 분량의 문제(표시)이지 판정의 문제가 아니다. 그래서
`extract_failure_block` (분류용, 블록 전체) 과 `extract_failure_reason` (표시용, 꼬리)
을 나눈다. 블록 전체를 보는 비용은 0이다.

⚠️ **미분류는 재시도 쪽으로 떨어진다.** 근거는 Coolify `/applications` **전수**다 —
등록 앱 42개 · 배포 920건 · 실패 9건(1.0%), 2026-07-06~08-21. 원본은
`tests/fixtures/coolify_deploy_logs/`(README 에 모집단·함정 기록):

  07-06 16:16  dev-p80   exit 128  clone 단계 `already exists…`   → retryable
  07-30 12:15  dev-p91   exit 1    `npm error` / `from lock file`  → **deterministic**
  07-31 06:28  dev-p70   exit 1    `No space left on device`       → retryable
  08-14 08:34  prod-p70  exit 255  `kex_exchange_identification`   → retryable
  08-14 08:52  prod-p70  —         `Server is not functional`      → retryable
  08-14 10:25  dev-p70   exit 255  **마커 없음**                    → retryable
  08-17 23:19  dev-p70   exit 1    `Too Many Requests` (nixpkgs)   → retryable
  08-20 10:54  dev-p70   exit 255  **마커 없음**                    → retryable
  08-20 21:31  dev-p70   exit 255  **마커 없음**                    → retryable

9건 중 **재시도가 무의미한 것은 lockfile 1건뿐이고, 3건은 판독 가능한 에러 문구를
아예 남기지 않는다.** 미분류를 `DETERMINISTIC` 으로 두면 그 3건이 재시도를 못 받아
이 기능의 주된 대상이 통째로 빠진다. 반대 실수(고칠 수 없는 실패를 3번 다시 태우는
것)의 대가는 빌드 약 8.5분으로 **유한하고 예측 가능**하다.

⚠️ **`exit 255` 는 이제 원인이 확정됐다** — `p70prod_20260814_0834` 에 문자로 남아 있다:
`kex_exchange_identification: read: Connection reset by peer`, 즉 Coolify→서버 **SSH
연결 끊김**이다. 그리고 Coolify 는 연결 *설정*만 3회 재시도하고 **빌드는 재시도하지
않는다**(`SSH connection failed. Retrying... (Attempt 2/3)`). 이 계층의 재배포가
중복이 아니라 보완인 이유다.

⚠️ `_DETERMINISTIC_MARKERS` 는 좁게 유지할 것. 여기 한 줄이 늘 때마다 재시도를 못 받는
실패가 늘고, 그 실패는 2026-08-20 처럼 12시간 정체로 돌아온다.

⚠️ 그리고 "코드 오류는 배포 전에 파이프라인의 `npm run build` 가 이미 거른다"는 **틀린
근거다**. lockfile 불일치는 `npm ci` 에서만 터지고 `npm run build` 는 못 잡는다(팩토리는
`npm install` 로 돌고 Coolify 는 `npm ci` 로 돈다 — 실측 07-30 dev-p91 이 그 사례이고,
메모리 `factory-bug-package-lock-not-synced` 에도 알려진 팩토리 버그로 있다). 이 문장을
근거로 목록을 줄이면 그 실패가 재시도 3회를 헛되이 태운다.

⚠️ **부분 스캔은 결론을 뒤집는다.** 같은 날 두 번의 부분 스캔이 각각 4건·5건만 보고
서로 다른 건을 놓쳐 "lockfile 실패는 0건" / "디스크 풀은 없다" 는 **반대되는 오결론**이
나왔다. 앱 목록은 팩토리 DB(`dev_coolify_app_uuid`)가 아니라 Coolify `/applications`
에서 받을 것 — DB 에 없는 앱(prod)이 실제로 실패하고 있다.
"""
from __future__ import annotations

import json
import logging
from typing import List, Optional, Union

logger = logging.getLogger(__name__)

# Coolify 가 실패를 보고하는 항목의 머리말. 이 문자열이 실패 로그의 앵커다.
#
# ⚠️ **`Deployment failed: Command execution failed` 로 좁히면 안 된다.** 실측 9건 중
# `p70prod_20260814_0852` 는 빌드에 들어가기도 전에 죽어서 `Deployment failed: Server is
# not functional.` 을 남긴다 — 좁은 앵커로는 이 1건의 사유를 통째로 놓치고 "원인 미기록"
# 으로 보고하게 된다. 실제로 로그에는 원인이 적혀 있는데도.
#
# 콜론이 구분자다: `Deployment failed. Removing the new version…` 은 **마침표**이고 실패
# 사유가 아니라 뒤처리 안내라, 콜론 없는 형태까지 받으면 앵커가 그 줄에 걸린다.
_FAILURE_MARKER = "Deployment failed: "

# 분류에 넘길 블록의 상한. 실측 최대가 10,913자라 넉넉하다. 상한이 있는 이유는 로그가
# 예상 밖으로 커졌을 때 메모리를 지키기 위해서지 판정을 좁히기 위해서가 아니므로,
# **뒤에서부터** 남긴다(진단 문구는 늘 끝쪽에 있다).
_BLOCK_MAX_CHARS = 200_000

# 로그에 남길 발췌 길이. 실측상 판독 가능한 마커는 전부 **끝에서 12~13줄** 안에 있어
# 25줄이면 사람이 읽기에 충분하다. 앞쪽은 npm install 로그 수백 줄이라 옮겨 봐야
# 읽는 사람만 지친다. ⚠️ 이 값은 분류에 영향을 주지 않는다 — 위 docstring 참고.
_REASON_TAIL_LINES = 25
_REASON_MAX_CHARS = 2000

# 다시 해도 같은 결과인 실패. **좁게 유지할 것** — 위 docstring 의 경고 참고.
#
# ⚠️ `npm ERR!` / `npm error` 만으로는 안 된다 — 네트워크 실패도 그 접두사로 찍힌다
# (ETIMEDOUT, ECONNRESET, 429). 그래서 lockfile 불일치처럼 **재실행이 바꿀 수 없는
# 것**만 문장 단위로 고른다. 접두사는 npm 10 에서 `npm ERR!` → `npm error` 로 바뀌었고
# 어느 쪽이 나올지는 빌드 이미지의 npm 버전에 달렸으므로 **둘 다** 넣는다.
_DETERMINISTIC_MARKERS = (
    "error ts",                       # tsc: error TS2345 …
    "type error:",                    # next build 의 타입 오류
    "module not found",               # import 대상이 없다
    "cannot find module",
    "syntaxerror",                    # 파싱 불가
    "`npm ci` can only install packages when",   # lockfile 불일치 (접두사 무관)
    "from lock file",                 # "Missing: pkg@x from lock file"
)

# 재시도가 정확히 옳다고 **알고 있는** 것. 분류에는 쓰이지 않는다(미분류도 재시도라서).
# 로그에 이름을 남겨 사람이 사유 분포를 볼 수 있게 하는 용도다 — 그 분포가 쌓여야
# 백오프 간격을 사유별로 나눌지(예: 429 는 더 길게) 실측으로 정할 수 있다.
_KNOWN_TRANSIENT_MARKERS = (
    "too many requests",
    "429",
    "no space left on device",
    "etimedout",
    "econnreset",
    "econnrefused",
    "temporary failure in name resolution",
    "signal: killed",
    "exit code: 137",                 # OOM kill
)

DETERMINISTIC = "deterministic"
RETRYABLE = "retryable"


def _parse_logs(logs: Union[str, List[dict], None]) -> List[dict]:
    """Coolify 의 `logs` 는 JSON **문자열**로 온다. 리스트를 그대로 받는 것도 허용."""
    if not logs:
        return []
    if isinstance(logs, list):
        return [e for e in logs if isinstance(e, dict)]
    try:
        parsed = json.loads(logs)
    except (ValueError, TypeError):
        return []
    return [e for e in parsed if isinstance(e, dict)] if isinstance(parsed, list) else []


def extract_failure_block(logs: Union[str, List[dict], None]) -> str:
    """실패 항목의 **본문 전체**. 분류(`classify_failure`)의 입력이다.

    못 찾으면 `""`(= 모른다). ⚠️ **모르면 모른다고 한다** — 아무 항목이나 집어 실패 본문인
    척하면, 나중에 이 값을 근거로 처방을 정하는 사람이 없는 사실 위에 결론을 쌓는다.
    실측 5건 중 3건이 실제로 "원인 미기록"이었고, 그 사실 자체가 다음 조치(원인 로깅
    강화)를 정한 근거였다.
    """
    entries = _parse_logs(logs)
    for i, entry in enumerate(entries):
        if _FAILURE_MARKER in (entry.get("output") or ""):
            # ⚠️ 앵커 **항목 하나**만 쓰면 안 된다. 항목은 연속된 로그를 잘라 담은 조각이라,
            # 사유가 앵커 뒤 항목에 이어지는 경우가 있다 — `p70prod_20260814_0852` 는 앵커
            # 항목이 한 줄뿐이고 실제 원인(`Connection timed out during banner exchange`)은
            # 그 뒤에 있다. 앵커부터 끝까지 이어 붙인다.
            #
            # 앵커 **앞**은 담지 않는다: 거기는 정상 빌드 출력(npm 경고 등)이고, 그걸
            # 분류기에 넣으면 경고 문구 하나로 `deterministic` 오판이 날 수 있다 — 그
            # 오판의 방향은 "재시도하지 않음"이라 손해가 크다.
            joined = "\n".join((e.get("output") or "") for e in entries[i:])
            return joined[-_BLOCK_MAX_CHARS:]
    return ""


def extract_failure_reason(logs: Union[str, List[dict], None]) -> str:
    """로그/알림에 실을 **발췌**(블록의 마지막 몇 줄). 분류에는 쓰지 않는다."""
    block = extract_failure_block(logs)
    if not block:
        return ""
    tail = [ln.rstrip() for ln in block.splitlines()[-_REASON_TAIL_LINES:] if ln.strip()]
    reason = "\n".join(tail).strip()
    return reason[-_REASON_MAX_CHARS:] if len(reason) > _REASON_MAX_CHARS else reason


def classify_failure(block: str) -> str:
    """`DETERMINISTIC` (다시 해도 같다) 또는 `RETRYABLE`.

    입력은 **실패 블록 전체**여야 한다(`extract_failure_block`). 발췌를 넘기면 진단 문구가
    발췌 밖에 있을 때 조용히 오분류된다.

    미분류·빈 문자열은 **`RETRYABLE`** 이다 — 모듈 docstring 의 비대칭 참고.
    """
    haystack = (block or "").lower()
    for marker in _DETERMINISTIC_MARKERS:
        if marker in haystack:
            return DETERMINISTIC
    return RETRYABLE


def transient_hint(block: str) -> Optional[str]:
    """재시도가 옳다고 알고 있는 신호가 보이면 그 이름. 로그용이며 분류를 바꾸지 않는다."""
    haystack = (block or "").lower()
    for marker in _KNOWN_TRANSIENT_MARKERS:
        if marker in haystack:
            return marker
    return None


def summarize_reason(reason: str, max_chars: int = 300) -> str:
    """한 줄 로그/알림에 실을 요약. 줄바꿈을 ` / ` 로 접고 길이를 자른다."""
    if not reason:
        return "(원인 미기록 — Coolify 로그에 에러 문구가 없음)"
    folded = " / ".join(ln.strip() for ln in reason.splitlines() if ln.strip())
    return folded if len(folded) <= max_chars else folded[:max_chars] + "…"
