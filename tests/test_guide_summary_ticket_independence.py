"""가이드 요약은 티켓을 봐서는 안 된다 — 캐시가 티켓을 안 보기 때문이다.

2026-08-25 실측(`data/guide_summary_cache.json`): web/spec 티켓에 실리는 가이드 9개 중
5개가 문자 그대로 `NONE`(4자), 2개가 남의 티켓용 요약이었다.

    ai_api_guide.md               08-17   4자   NONE
    batch_jobs_guide.md           08-04   4자   NONE
    openai_vision_guide.md        07-27   4자   NONE   ← 29일 동결
    payment_integration_guide.md  08-14   4자   NONE   ← p70/p71 결제 작업 중이었다
    social_login_guide.md         08-14   4자   NONE
    unit_test_writing_guide.md    08-14  1282자  어느 일본어 문구 삭제 티켓용

원인은 **티켓 조건부 생성 + 티켓 무관 캐싱**이다. 요약 프롬프트가 티켓 제목·설명을 받고
"무관하면 NONE"을 허용했는데, 캐시 키는 `{guide}:{mtime}` 이라 티켓이 없었다. 그래서 그
가이드가 마지막으로 바뀐 날 처음 도착한 티켓 하나가 그 뒤 모든 티켓이 볼 내용을 정했다.

여기서 잠그는 계약은 셋이다.
  1) 요약 입력에 티켓이 섞이지 않는다 (같은 가이드 → 같은 프롬프트 → 같은 키).
  2) `NONE` 은 캐시되지 않는다 (실패로 취급 → 원문 폴백).
  3) 캐시 키는 내용 해시다 (mtime 동결 없음).
"""

import pytest
from unittest.mock import patch, AsyncMock

import sys
from app.services.claude_service import ClaudeService

_cs_module = sys.modules["app.services.claude_service"]

# 원문 주입 하한(GUIDE_RAW_INJECT_MAX) 위 — 실제 가이드는 수만 자다.
_BIG_GUIDE = ("GUIDE BODY LINE" + chr(10)) * 400


from tests.test_summary_cache import _phase


@pytest.fixture
def service():
    with patch("shutil.which", return_value="/usr/bin/claude"):
        return ClaudeService()


async def _summarize(service, *, title, description, ticket_type="web", category="spec",
                     response="### Mandatory Rules\n- always X", saved=None):
    """Run the guide summarizer once, returning (prompt_sent, cache_written)."""
    store = {}

    def _save(_path, data):
        store.update(data)

    with patch.object(_cs_module, "_load_json_cache", return_value=dict(saved or {})), \
         patch.object(_cs_module, "_save_json_cache", side_effect=_save), \
         patch.object(_cs_module, "_get_file_mtimes", return_value={"/guides/a.md": 1000.0}), \
         patch.object(service, "_load_template", return_value=_BIG_GUIDE), \
         patch.object(service, "_get_guide_file_paths", return_value=["/guides/a.md"]), \
         patch.object(service, "_run_text_phase_via_pty", new_callable=AsyncMock,
                      return_value=_phase(response)) as run:
        out = await service.analyze_and_summarize_guides(
            full_guides="full guide content", guide_names=["a.md"],
            ticket_title=title, ticket_description=description,
            ticket_type=ticket_type, ticket_category=category,
        )
    prompt = run.call_args.kwargs["prompt"] if run.call_args else None
    return prompt, store, out


@pytest.mark.asyncio
async def test_prompt_does_not_carry_the_ticket(service):
    """티켓 제목·설명이 프롬프트에 들어가면, 그 결과를 공유 캐시에 넣는 순간 오염된다."""
    prompt, _store, _out = await _summarize(
        service,
        title="決済ページのバージョン表記を削除",
        description="mypage の「バージョン：2026年8月時点」を消す",
    )
    assert prompt is not None
    assert "バージョン" not in prompt, "티켓 설명이 요약 프롬프트에 실렸다"
    assert "決済ページ" not in prompt, "티켓 제목이 요약 프롬프트에 실렸다"
    assert "GUIDE BODY" in prompt, "정작 가이드 본문이 빠졌다"


@pytest.mark.asyncio
async def test_two_different_tickets_produce_the_same_cache_key(service):
    """같은 가이드면 어떤 티켓이 와도 같은 키여야 한다 — 그래야 캐시 공유가 정당하다."""
    _p1, store1, _ = await _summarize(service, title="결제 환불 API", description="Stripe 환불")
    _p2, store2, _ = await _summarize(service, title="마이페이지 폰트 통일", description="라벨 크기")
    k1 = set(store1.get("per_guide", {}))
    k2 = set(store2.get("per_guide", {}))
    assert k1 and k1 == k2, f"티켓마다 키가 갈렸다: {k1} vs {k2}"


@pytest.mark.asyncio
async def test_none_is_never_cached(service):
    """⚠️ 이게 5개 가이드를 몇 주간 4자로 만든 그 경로다.

    옛 프롬프트에서 `NONE` 은 "이 티켓엔 무관하다"는 **정상 응답**이었고 `ok=True` 로
    캐시됐다. 이제는 거절로 취급해 캐시에 넣지 않고 원문 폴백으로 간다.
    """
    _p, store, out = await _summarize(service, title="t", description="d", response="NONE")
    assert store.get("per_guide", {}) == {}, "NONE 이 캐시에 저장됐다"
    assert "NONE" not in out.replace("# Guide: a.md", ""), "NONE 이 티켓 프롬프트로 나갔다"
    assert "GUIDE BODY" in out, "폴백 원문이 실리지 않았다"


def test_none_variants_are_treated_as_failure():
    assert _cs_module._looks_like_summary_failure("NONE")
    assert _cs_module._looks_like_summary_failure("  none  ")
    assert _cs_module._looks_like_summary_failure("없음")
    # 진짜 요약이 본문에서 NONE 을 언급하는 것은 실패가 아니다
    assert not _cs_module._looks_like_summary_failure(
        "### Mandatory Rules\n- Return NONE from the handler when no row matches"
    )


def test_cache_key_is_content_addressed_and_versioned():
    """mtime 키는 거의 안 바뀌는 가이드를 영구 동결시켰다(openai_vision 29일)."""
    a = _cs_module._guide_cache_key("g.md", "BODY A")
    b = _cs_module._guide_cache_key("g.md", "BODY B")
    assert a != b, "내용이 달라졌는데 같은 키다"
    assert _cs_module._guide_cache_key("g.md", "BODY A") == a, "같은 내용인데 키가 흔들린다"
    assert _cs_module._GUIDE_SUMMARY_PROMPT_VERSION in a, (
        "프롬프트 버전이 키에 없으면 프롬프트를 고쳐도 옛 요약이 그대로 나온다"
    )


# ---------- 분량 예산 (리뷰 조건 3종) ----------

@pytest.mark.asyncio
async def test_prompt_carries_a_length_target(service):
    """티켓 무관 요약은 분량이 는다 — 예산을 프롬프트에 실어야 한다.

    실측(예산 없이): 가이드 섹션 13,151자 → 약 88,000자(+22,000 토큰). 최근 티켓 입력이
    이미 199,305 토큰(창의 100%)까지 있어서 그걸 얹으면 벽을 넘는다.
    """
    prompt, _s, _o = await _summarize(service, title="t", description="d")
    assert str(_cs_module.GUIDE_SUMMARY_TARGET) in prompt, "분량 목표가 프롬프트에 없다"
    assert "MUST/NEVER" in prompt, "무엇을 먼저 버릴지 순서가 없다"


def test_budget_is_total_not_per_guide():
    """⚠️ 가이드당 예산은 8~9개가 모이면 합이 예측 불가다. 구속 조건은 프롬프트 총량이다."""
    assert _cs_module.GUIDE_SECTION_BUDGET > _cs_module.GUIDE_SUMMARY_TARGET
    # 현행 13,151자의 2배 근처 — 85% 티켓이 87% 로 가는 선
    assert 20_000 <= _cs_module.GUIDE_SECTION_BUDGET <= 32_000


def test_raw_inject_threshold_can_never_grow_the_section():
    """⚠️ 하한을 압축비로 잡으면 역효과다.

    `openai_vision` 은 압축비 79%라 "요약 이득 없음"으로 보이지만 원문 13,038 vs 요약
    10,316 이라 원문 주입은 **+2,722자**다. 하한은 시간을 아끼지 크기를 아끼지 못한다.
    그래서 기준은 절대 크기 — 목표치 이하만 원문으로 보낸다.
    """
    assert _cs_module.GUIDE_RAW_INJECT_MAX <= _cs_module.GUIDE_SUMMARY_TARGET


@pytest.mark.asyncio
async def test_small_guide_is_injected_raw_without_calling_the_cli(service):
    small = "MUST do X.\n"  # tech_stack_guide 는 703바이트다
    store = {}
    with patch.object(_cs_module, "_load_json_cache", return_value={}), \
         patch.object(_cs_module, "_save_json_cache", side_effect=lambda p, d: store.update(d)), \
         patch.object(_cs_module, "_get_file_mtimes", return_value={"/g/a.md": 1.0}), \
         patch.object(service, "_load_template", return_value=small), \
         patch.object(service, "_get_guide_file_paths", return_value=["/g/a.md"]), \
         patch.object(service, "_run_text_phase_via_pty", new_callable=AsyncMock) as run:
        out = await service.analyze_and_summarize_guides(
            full_guides="full", guide_names=["a.md"], ticket_title="t",
            ticket_description="d", ticket_type="web", ticket_category="spec")
    run.assert_not_called()          # CLI 한 번을 던다
    assert "MUST do X." in out       # 압축 손실 없음
    assert store.get("per_guide", {}) == {}


def test_over_budget_warns_and_names_the_offender(caplog):
    """⚠️ 프롬프트에 「N자 이내」를 적는 것만으로는 부족하다 — 넘쳐도 아무 일이 안 일어난다.

    코드리뷰의 `_MAX_DIFF_CHARS` 60,000 이 **세 번 잘릴 때까지** 아무도 몰랐고, 그걸 끝낸
    게 매 리뷰마다 찍는 `DIFF_SIZE` 였다. 여기도 코드가 재고 범인 이름을 남겨야 한다.
    """
    import logging
    big = "x" * (_cs_module.GUIDE_SECTION_BUDGET + 5_000)
    with caplog.at_level(logging.INFO, logger="app.services.claude_service"):
        _cs_module._log_guide_section_size(
            big, [("social_login_guide.md", 27_178, "fresh"), ("tiny.md", 300, "raw")])
    text = caplog.text
    assert "[GUIDE-SECTION]" in text, "매번 찍는 계측이 없다(분포가 안 쌓인다)"
    assert "[GUIDE-BUDGET][WARN]" in text, "예산 초과가 조용히 지나갔다"
    assert "social_login_guide.md" in text, "어느 가이드가 넘겼는지 이름이 없다"


@pytest.mark.asyncio
async def test_assembly_actually_logs_the_section_size(service, caplog):
    """🔴 글루 테스트 — `analyze_and_summarize_guides` 가 계측을 **실제로 부르는가**.

    ⚠️ 순수 함수(`_log_guide_section_size`)를 직접 부르는 테스트만 있으면, 호출 한 줄이
    사라져도 전부 초록이다(리뷰 B1: 호출을 지워도 37 passed). 하필 이 조건의 존재 이유가
    「재조정 데이터를 쌓는 것」이라, 조용히 빠지면 `_MAX_DIFF_CHARS` 가 세 번 잘릴 때까지
    아무도 몰랐던 그 상태로 정확히 돌아간다. PR #184 blocker 와 같은 자리 —
    **순수 함수는 테스트되고 글루는 공백**.
    """
    import logging
    with caplog.at_level(logging.INFO, logger="app.services.claude_service"):
        await _summarize(service, title="t", description="d")
    assert "[GUIDE-SECTION]" in caplog.text, (
        "조립부가 길이 계측을 부르지 않는다 — 호출 한 줄이 빠져도 다른 테스트는 전부 통과한다"
    )


def test_over_budget_warning_is_not_per_ticket(caplog):
    """예산 초과는 (b) 가 끝날 때까지 **상시 조건**이라 티켓마다 찍으면 배경 소음이 된다.

    v3 실측 소계가 36,649자라 거의 모든 web 티켓에서 발화한다 — `_CORE_CEILING_WARNED` 가
    core 450K 에 대해 내린 것과 같은 판단(PR #222 가 고친 잡음과도 같은 종류).
    """
    import logging
    _cs_module._GUIDE_BUDGET_WARNED.clear()
    big = "x" * (_cs_module.GUIDE_SECTION_BUDGET + 5_000)
    rows = [("social_login_guide.md", 27_178, "fresh"), ("tiny.md", 300, "raw")]
    with caplog.at_level(logging.INFO, logger="app.services.claude_service"):
        for _ in range(4):
            _cs_module._log_guide_section_size(big, rows)
    assert caplog.text.count("[GUIDE-BUDGET][WARN]") == 1, "티켓마다 경고가 찍힌다"
    assert caplog.text.count("[GUIDE-SECTION]") == 4, "INFO 는 매번 찍혀야 분포가 쌓인다"


def test_size_log_never_breaks_the_ticket():
    _cs_module._log_guide_section_size("abc", [("bad", "not-an-int", "x")])  # 예외 없이 통과


@pytest.mark.asyncio
async def test_cache_hit_is_shared_across_tickets(service):
    """한 티켓이 채운 캐시를 다른 티켓이 그대로 쓴다 — 이제 그래도 되기 때문이다."""
    ck = _cs_module._guide_cache_key("a.md", _BIG_GUIDE)
    _p, _store, out = await _summarize(
        service, title="완전히 다른 티켓", description="무관한 작업",
        saved={"per_guide": {ck: "### Mandatory Rules\n- shared rule"}},
    )
    assert "shared rule" in out
