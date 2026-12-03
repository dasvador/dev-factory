"""CLI 가용성 실패(rate limit · auth)를 「시도」로 세지 않는다 — 자기증식 루프 차단.

실측 2026-08-27 의 사고를 그대로 잠근다.

  18:13  `You've hit your session limit · resets 6:40pm` → #3675·#3676 사망.
         둘 다 AI 가 한 줄도 못 돌린 인프라 사건인데 `failure_kind` 가 NULL 이라
         `evolution_immune` 이 **실패한 시도**로 셌다.
  18:47  1시간 성공률 2C/2F = 50% < 임계 60% → `[Immune] success_rate_drop_1h` #3677 자동 생성.
         올바로 분류했다면 67% 로 임계를 넘어 **애초에 만들어지지 않았을** 티켓이다.
  20:08~ #3677 은 팩토리 자기 저장소를 대상으로 돌아 프롬프트 벽(첫 턴 173,303 토큰)에
         걸려 죽기를 3사이클 11회 반복했고, 그 실패들이 다시 성공률을 끌어내렸다.

CLAUDE.md 의 #2834/#2835 → #2837 과 같은 모양이며, 거기서 `prompt_too_long` 이 하던
역할을 여기서는 rate limit 이 한다.
"""
import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.models.ticket import TicketCategory
from app.services.evolution_immune import EvolutionImmune
from app.services.ticket_executor import (
    AUTH_ERROR_KIND,
    RATE_LIMIT_KIND,
    TicketExecutor,
    _NON_ATTEMPT_FAILURE_KINDS,
    _NOT_A_CODE_LESSON_KINDS,
    _NO_AUTO_RETRY_FAILURE_KINDS,
)

EXECUTOR_SRC = Path(__file__).resolve().parent.parent / "app" / "services" / "ticket_executor.py"

# 예외 → 그 핸들러가 반드시 넘겨야 하는 상수 이름.
_HANDLER_KIND = {
    "ClaudeRateLimitError": "RATE_LIMIT_KIND",
    "ClaudeAuthError": "AUTH_ERROR_KIND",
}


# ── 1. 세 축 판정 ────────────────────────────────────────────────────────

def test_cli_availability_failures_are_not_attempts():
    """AI 가 실행조차 못 했다 — bug-loop 카운트·성공률·카나리아 롤백 세 채널에서 빠져야 한다."""
    for kind in (RATE_LIMIT_KIND, AUTH_ERROR_KIND):
        assert kind in _NON_ATTEMPT_FAILURE_KINDS


def test_cli_availability_failures_teach_nothing_about_the_code():
    """`_NOT_A_CODE_LESSON_KINDS` 는 `_NON_ATTEMPT_...` 를 포함하므로 자동으로 따라와야 한다."""
    for kind in (RATE_LIMIT_KIND, AUTH_ERROR_KIND):
        assert kind in _NOT_A_CODE_LESSON_KINDS


def test_cli_availability_failures_stay_auto_retryable():
    """⚠️ `prompt_too_long` 과 반대다 — 여기서 재등록을 막으면 회복 경로를 없앤다.

    한도는 시간이 지나면 풀리고 인증은 다시 하면 살아나므로, 같은 티켓을 다시 돌리면
    결과가 **달라진다**. 매시 스윕은 `claude_service.ping()` 이 성공한 뒤에만 재등록하므로
    그 게이트 자체가 회복 신호다. 넣으면 rate limit 한 번에 걸린 티켓이 영영 사람을 기다린다.
    """
    for kind in (RATE_LIMIT_KIND, AUTH_ERROR_KIND):
        assert kind not in _NO_AUTO_RETRY_FAILURE_KINDS


# ── 2. 배선 — 핸들러가 실제로 넘기는가 (새로 생길 핸들러까지 포함) ──────────

def _availability_handlers():
    """`except ClaudeRateLimitError/ClaudeAuthError` 핸들러를 전부 돌려준다."""
    tree = ast.parse(EXECUTOR_SRC.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler) or node.type is None:
            continue
        names = [node.type] if isinstance(node.type, ast.Name) else list(
            getattr(node.type, "elts", [])
        )
        for name in names:
            if isinstance(name, ast.Name) and name.id in _HANDLER_KIND:
                yield name.id, node


def test_every_availability_handler_classifies_the_failure():
    """핸들러가 늘어나도 분류를 빠뜨릴 수 없게 한다.

    동작 테스트를 두 곳에만 걸면 나중에 추가되는 세 번째 핸들러는 잡히지 않는다.
    이 사고의 원인이 정확히 그것(핸들러 4곳이 인자를 안 넘김)이라 배선을 소스로 강제한다.
    """
    handlers = list(_availability_handlers())
    assert len(handlers) >= 4, f"핸들러가 사라졌다 — 확인 필요: {len(handlers)}"

    for exc_name, handler in handlers:
        calls = [
            n for n in ast.walk(handler)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "_set_ticket_failed_if_not_canceled"
        ]
        assert calls, f"{exc_name} 핸들러가 티켓을 실패로 확정하지 않는다"
        for call in calls:
            kw = {k.arg: k.value for k in call.keywords}
            assert "failure_kind" in kw, (
                f"{exc_name} 핸들러가 failure_kind 를 넘기지 않는다 — "
                f"NULL 로 남으면 evolution_immune 이 실제 시도로 센다"
            )
            value = kw["failure_kind"]
            assert isinstance(value, ast.Name) and value.id == _HANDLER_KIND[exc_name], (
                f"{exc_name} 핸들러가 {_HANDLER_KIND[exc_name]} 이 아닌 값을 넘긴다"
            )


# ── 3. 결과 — 지식베이스에 코드 교훈으로 남지 않는다 ───────────────────────

def _ticket(kind):
    return SimpleNamespace(
        id=3676, title="[Auto-Bug] Build failure: Ticket #3665",
        description="build failed", failure_reason="🚫 Claude CLI rate limit",
        solution=None, category=TicketCategory.BUG, failure_kind=kind,
    )


@pytest.mark.parametrize("kind", [RATE_LIMIT_KIND, AUTH_ERROR_KIND])
def test_availability_failure_is_not_filed_as_a_past_lesson(kind):
    """인프라 사고를 '과거 실패 사례'로 주입하면 다음 티켓이 멀쩡한 접근을 피한다."""
    with patch(
        "app.services.lesson_service.schedule"
    ) as rec:
        TicketExecutor._record_ticket_knowledge(None, _ticket(kind), success=False)
    rec.assert_not_called()


# ── 4. 결과 — 그날의 경보가 더 이상 울리지 않는다 ─────────────────────────

def _metrics(completed_1h, failed_1h):
    total = completed_1h + failed_1h
    return {
        "total_completed_1h": completed_1h,
        "total_failed_1h": failed_1h,
        "ticket_success_rate_1h": completed_1h / total if total else 1.0,
        "total_completed_24h": 22, "total_failed_24h": 2,
        "ticket_success_rate_24h": 22 / 24,
        "timeout_count_24h": 0, "bug_loop_count_24h": 0,
        "stale_registered_ticket_count": 0, "error_patterns": [],
    }


@pytest.mark.asyncio
async def test_the_measured_incident_no_longer_raises_an_alarm():
    """2026-08-27 18:47 의 그 숫자 그대로 — 분류 하나가 경보를 갈랐다."""
    immune = EvolutionImmune()

    # 분류 전: rate limit 2건이 '실패한 시도'로 세어져 50%.
    before = await immune.detect_anomalies(_metrics(2, 2))
    assert any(a["type"] == "success_rate_drop_1h" for a in before)

    # 분류 후: 그중 실행조차 못 한 1건이 빠져 67% — 임계(60%)를 넘는다.
    after = await immune.detect_anomalies(_metrics(2, 1))
    assert not any(a["type"] == "success_rate_drop_1h" for a in after)
