"""Tests for the fence-aware guide Part splitter (app/services/guide_parts.py)."""
import os

from app.services.guide_parts import (
    split_guide_parts,
    parse_part_number,
    extract_headings,
    assemble_selected,
)

GUIDE = os.path.join(
    os.path.dirname(os.path.dirname(__file__)),
    "app", "prompt_templates", "web_dev_guide.md",
)

FENCE_TRAP = """# Web Development Guide

intro text

# Part 0: Setup

```bash
# this is a comment, NOT a heading
grep -n '# also not a heading' file
```

body of part 0

# Part 1: Real (MANDATORY — Ticket #1234)

```python
# def foo(): pass  <- still inside fence
```

more body

# Part 11: Untagged old learning

text
"""


def test_fence_comments_are_not_headings():
    parts = split_guide_parts(FENCE_TRAP)
    headers = [p.header for p in parts if p.header]
    assert headers == [
        "# Web Development Guide",
        "# Part 0: Setup",
        "# Part 1: Real (MANDATORY — Ticket #1234)",
        "# Part 11: Untagged old learning",
    ]
    # the in-fence "# this is a comment" / "# def foo" must NOT split
    naive = sum(1 for ln in FENCE_TRAP.splitlines() if ln.startswith("# "))
    assert naive > len(headers)  # naive over-counts the code comments


def test_roundtrip_and_core_classification():
    parts = split_guide_parts(FENCE_TRAP)
    assert "".join(p.body for p in parts) == FENCE_TRAP
    by_header = {p.header: p for p in parts}
    assert by_header["# Web Development Guide"].is_core      # title
    assert by_header["# Part 0: Setup"].is_core             # <= core_part_max
    assert by_header["# Part 1: Real (MANDATORY — Ticket #1234)"].is_core
    assert by_header["# Part 1: Real (MANDATORY — Ticket #1234)"].ticket_ids == [1234]
    assert not by_header["# Part 11: Untagged old learning"].is_core  # >10 -> rule


def test_unterminated_fence_does_not_crash():
    txt = "# Part 0\n```\n# not a heading\n\nstill open\n# Part 1\n"
    parts = split_guide_parts(txt)
    # unterminated fence swallows the rest into Part 0 (documented behavior)
    assert parts[0].header == "# Part 0"
    assert "".join(p.body for p in parts) == txt


def test_parse_part_number():
    assert parse_part_number("# Part 49.5: x") == 49.5
    assert parse_part_number("# Part 7: y") == 7.0
    assert parse_part_number("# Web Development Guide") is None
    assert parse_part_number(None) is None


def test_assemble_selected_respects_budget_and_doc_order():
    parts = split_guide_parts(FENCE_TRAP)
    rule_ids = [p.index for p in parts if not p.is_core]
    core_text = "".join(p.body for p in parts if p.is_core)
    out = assemble_selected(parts, rule_ids, budget_chars=10_000)
    # core always present, selected rule present, output in document order
    assert "# Web Development Guide" in out
    assert "# Part 11: Untagged old learning" in out
    assert out.index("# Part 0") < out.index("# Part 11")

    # A budget too small for even one rule Part drops the RULE Parts — never the
    # core. The old contract ("never exceeds budget_chars") made the whole slice
    # shrink, so a guide whose core outgrew the budget silently shipped without
    # its Security/Accessibility sections. Core is not negotiable; rules are.
    tiny = assemble_selected(parts, rule_ids, budget_chars=1)
    assert tiny == core_text
    assert "# Part 11: Untagged old learning" not in tiny


def test_assemble_selected_never_drops_core_however_small_the_budget():
    """The invariant that the 2026-08-06 fix exists to guarantee."""
    parts = split_guide_parts(FENCE_TRAP)
    rule_ids = [p.index for p in parts if not p.is_core]
    core_headers = [p.header for p in parts if p.is_core and p.header]
    assert core_headers, "fixture must contain core parts"
    for budget in (0, 1, 50, 10_000):
        out = assemble_selected(parts, rule_ids, budget_chars=budget)
        for h in core_headers:
            assert h in out, f"core dropped at budget={budget}: {h}"


def test_real_guide_regression_counts():
    """Locks the structural invariants of the splitter on the real guide.

    ⚠️ **지금 이 테스트는 빨갛고, 그게 정상이다 — 살아있는 신고다.** 무엇을 신고하고
    있는지 여기 적어 둔다(2026-08-05 실측, `web_dev_guide.md`):

        CORE_PART_MAX = 10
        # Part 0 … # Part 10   (헤더 10개 존재, Part 4 만 없음)
        전부 pn <= 10 -> 전부 core -> rotatable 0 -> 파트 선택이 아무것도 못 고른다
        Ticket 태그가 달린 파트: **0개**
        Part 0 = 108K · Part 2 = 90K · Part 7 = 83K  (기존 파트가 부어 있다)

    (은퇴한) `scripts/update_prompt_templates_from_bugs.py:38` 은 설계를 이렇게 적고 있었다 —
    "버그마다 `# Part N (... Ticket #X)` 를 하나씩 추가한다". 그런데 태그 달린 파트가
    0개이고 기존 파트만 비대해졌다. 즉 **크론이 새 파트를 만들지 않고 기존 파트에
    밀어넣고 있다.** 출발 질문은 "헤더를 넣어야 하나"가 아니라 **"크론은 왜 새 파트를
    만들지 않는가"** 다.

    ⚠️ 이 진단은 한 번 틀렸다. 처음엔 "가이드에 `# Part N` 헤더가 하나도 없다"고 적었는데
    `pn` 을 출력해보지 않고 코드만 읽고 추론한 것이었다. 헤더는 있다. 다음 사람이 이미
    있는 헤더를 다시 넣는 일이 없도록 실측값을 그대로 남긴다.

    ⚠️ **원인이 하나 더 있었다(2026-08-06 실측).** #204 로 파트 생성은 고쳐졌고, 그날 밤
    크론은 실제로 Part 127~133 을 만들었다(티켓 #3175/#3181/#3183~#3186/#3189~#3191,
    17,332자). 그런데 **같은 실행이 그 일곱 개를 전부 아카이브로 내보냈다** — 커밋
    `10c5ae9` 은 아카이브 파일 204줄 추가뿐이고 `web_dev_guide.md` 는 한 바이트도 안 바뀌었다.
    상한이 **파일 전체**를 320,000과 비교했는데 core 만 448,038자라, 회전이 도달할 수 없는
    목표를 매일 밤 쫓으며 그날의 학습을 통째로 지우고 있었다. 예산 기준을 non-core 합계로
    바꿔 끊었다.

    그래서 **이 테스트가 초록이 되는 것이 그 수정의 인수 조건이다** — 다음 크론 실행이
    만든 파트가 살아남으면 여기서 rotatable 이 0이 아니게 된다. 그때까지는 빨간 게 맞다.


    Asserts properties (not hardcoded content counts, which drift as the guide
    is edited and would otherwise spawn a follow-up bug on every guide change):
      - fence-aware splitting never over-counts vs a naive ``# `` line scan
        (the original bug was naive over-counting ``#`` lines inside code fences)
      - the title is always part of the foundational core
      - reassembling the parts is lossless
    """
    if not os.path.exists(GUIDE):
        return
    text = open(GUIDE, encoding="utf-8").read()
    parts = split_guide_parts(text)
    core = [p for p in parts if p.is_core]
    naive = sum(1 for ln in text.splitlines() if ln.startswith("# "))
    assert len(parts) >= 2                        # at least title + one Part
    assert len(parts) <= naive                    # fence-aware never over-counts
    assert any(not p.is_core for p in parts)      # there are rotatable Parts
    assert parts[0].is_core                       # title is always core
    assert 1 <= len(core) <= len(parts)           # core is a non-empty subset
    assert "".join(p.body for p in parts) == text  # lossless reconstruction
