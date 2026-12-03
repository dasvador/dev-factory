# -*- coding: utf-8 -*-
"""티켓을 만드는 곳은 **모델을 반드시 박는다**.

⚠️ 비우면 `settings.claude_model`("default")로 떨어져 CLI 인자에 `--model` 이 안 붙고,
CLI 가 `claude-sonnet-5` 를 고른다. 그 모델은 같은 글자를 더 비싼 토큰으로 센다.

실측(n=828, 조인 키 = 실행 시점 CLI `--model` 인자. **DB 의 `recommended_model` 이 아니다**
— 그건 지금 값이고 실행은 그때 값으로 돌았다):

    --model 없음        → claude-sonnet-5    157/157
    --model sonnet(4-6) → claude-sonnet-4-6  414/414
    --model opus        → claude-opus-5      255/255      예외 0

배율(15만자 이상 n=616): sonnet-4-6 중앙 0.608 / opus-5 0.745 / sonnet-5 0.807.
⚠️ 범위는 세 쌍 모두 겹친다 — 가르는 것은 중앙값이다.

결정적 증거는 #3860 한 티켓 안에 있다(내용이 같아 교란 없음):

    199,636자 → 172,004 tok  sonnet-5  사망
    198,033자 → 171,436 tok  sonnet-5  사망   ← 더 작은데 죽었다
    199,751자 → 160,645 tok  opus-5    생존   ← 가장 큰데 살았다

⚠️ **이 파일이 없으면 이 PR 의 절반이 미보호다.** 브라우저 테스트 쪽 고정은 지워도
다른 테스트가 하나도 안 깨졌다(169 passed). 그리고 고장이 조용하다 — 몇 주 뒤
`prompt_too_long` 으로만 나타난다.
"""

import re
from pathlib import Path

import pytest

_SERVICES = Path(__file__).parent.parent / "app" / "services"


def _ticket_blocks(path: Path):
    """그 파일에서 티켓을 만드는 **모든** 지점.

    ⚠️ 처음엔 `REGISTERED` 만 봤는데 그게 구멍이었다 — 아래 park 테스트 참조."""
    src = path.read_text(encoding="utf-8")
    return re.findall(r"db\.add\(Ticket\((.*?)\)\)", src, re.DOTALL)


@pytest.mark.parametrize("service,expected", [
    ("browser_test_service.py", "sonnet"),   # UI 결함. 배율도 가장 싸다
    ("code_review_service.py", "opus"),      # 보안·인프라 결함이라 품질 우선
])
def test_every_ticket_pins_a_model(service, expected):
    """존재만이 아니라 **값까지** 본다 — 다른 모델로 바뀌면 배율이 바뀌고, 그게 이 PR 의 논지다."""
    blocks = _ticket_blocks(_SERVICES / service)
    assert blocks, f"{service} 에서 티켓 생성 지점을 못 찾았다 — 테스트가 낡았다"
    for b in blocks:
        assert "recommended_model" in b, (
            f"{service}: 모델을 안 박는 생성 지점이 있다 — CLI 추첨에 맡겨진다")
        assert f'recommended_model="{expected}"' in b, (
            f"{service}: 모델이 {expected} 가 아니다 — 배율이 달라진다")


def test_browser_test_pins_all_three_paths():
    """신규(create) · 재발(recur) · park 세 경로 모두. 한쪽만 박으면 나머지가 추첨을 뽑는다."""
    blocks = _ticket_blocks(_SERVICES / "browser_test_service.py")
    assert len(blocks) >= 3, "브라우저 테스트의 티켓 생성 지점이 3개 미만이다"


def test_the_parked_ticket_pins_a_model_too_because_a_human_will_re_register_it():
    """🔴 **park(FAILED)도 박는다. 처음엔 반대로 단언했고 그게 틀렸다.**

    park 은 지금 안 돈다(FAILED). 그래서 첫 판에서 "모델이 있으면 돌 티켓으로 오해된다"는
    이유로 **비어 있음을 단언**했다. 두 가지가 틀렸다:

    1. **도는지 여부를 말하는 것은 `status` 다.** `recommended_model` 은 그 신호가 아니다.
    2. park 은 사람 보라고 만든 티켓이고, 사람이 본 다음 하는 가장 흔한 행동이 **재등록**이다.
       그런데 `app/api/tickets.py::re_register_ticket` 은 `status`·`retry_count`·`failure_*`
       만 손대고 `recommended_model` 은 **그대로 둔다**. 비어 있으면 그 순간 `--model` 없음
       → `claude-sonnet-5` 로 돌아, 이 PR 이 없앤 추첨이 사람 손을 거쳐 되돌아온다.
       (자동 재등록은 `fix_unverified` 가 `_NO_AUTO_RETRY_FAILURE_KINDS` 에 있어 빠진다 —
        새는 경로는 사람이 누르는 재등록 하나뿐이다.)

    ⚠️ 그리고 **틀린 단언은 그냥 틀린 게 아니라 수리를 막는다** — 첫 판의 이 테스트는
    park 에 모델을 박으려는 사람을 1 failed 로 되돌려보냈다. 다음 사람이 구멍을 막으려면
    테스트와 먼저 싸워야 했다. 그래서 이 테스트는 이제 반대를 단언한다.
    """
    blocks = [b for b in _ticket_blocks(_SERVICES / "browser_test_service.py")
              if "TicketStatus.FAILED" in b]
    assert blocks, "park 경로가 사라졌다 — 이 테스트의 전제가 낡았다"
    for b in blocks:
        assert 'recommended_model="sonnet"' in b, (
            "park 에 모델이 없으면 사람이 재등록하는 순간 NULL 로 실행된다")


def test_the_human_re_register_path_still_does_not_fill_the_model():
    """위 테스트의 전제를 고정한다 — 재등록이 모델을 채워 주지 않는다는 사실.

    만약 나중에 `re_register_ticket` 이 모델을 채우게 되면 park 을 박을 이유가 약해지고,
    그때 이 테스트가 먼저 빨개져 그 판단을 다시 하게 만든다."""
    src = (Path(__file__).parent.parent / "app" / "api" / "tickets.py").read_text(encoding="utf-8")
    body = src.split("async def re_register_ticket")[1].split("\n@router")[0]
    assert "ticket.status = TicketStatus.REGISTERED" in body, "재등록 경로가 바뀌었다"
    assert "recommended_model" not in body, (
        "재등록이 모델을 채우게 됐다 — park 을 박는 근거를 다시 볼 것")
