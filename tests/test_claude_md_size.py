"""`CLAUDE.md` 가 조용히 다시 자라는 것을 막는다.

🔴 **이 파일은 모든 실행이 자기 프롬프트 전에 치르는 고정비다.** Claude CLI 는 cwd 의
`CLAUDE.md` 를 메모리로 자동 로드하므로, 그 크기는 티켓·요약·리뷰·사양서가 쓸 수 있는
창을 그만큼 줄인다. 실측(2026-08-31, alpha, `--print --model opus 'say OK'`):

    빈 디렉터리                = 36,407 토큰
    CLAUDE.md(222,067자)만 둠  = 156,704 토큰   → 이 파일 값 = 120,297 (200k 창의 60%)

⚠️ **그 성장은 아무도 보지 못했다.** 2026-06-01 62KB → 08-31 226KB(하루 약 4.5KB)로
자라는 동안, 팩토리 자신을 저장소로 갖는 프로젝트(p76)의 티켓은 **2026-08-04 이후
4주간 한 건도 실행되지 못했다**. 그동안 팩토리 로그는 `[PROMPT-SIZE] … 22%` 라고
찍고 있었다 — 그 계측기가 재는 것은 팩토리가 **조립한** 프롬프트뿐이고, CLI 가 창에
넣는 것(= 이 파일 + CLI 기본)은 아무도 안 봤기 때문이다.

그래서 상한을 **테스트로** 둔다. 사람이 눈으로 보는 것에 기대면 같은 일이 반복된다.
"""

from pathlib import Path

import pytest


CLAUDE_MD = Path(__file__).resolve().parent.parent / "CLAUDE.md"
DOCS_ARCH = Path(__file__).resolve().parent.parent / "docs" / "architecture"

# 실측 비 — CLAUDE.md 222,067자 = 120,297토큰 (2026-08-31 프로브).
TOKENS_PER_CHAR = 120297 / 222067

# 상한. 분할 직후가 약 33,000자(약 18,000토큰)이고, 이 값은 그 **2배**다.
#
# ⚠️ **이 숫자를 올려서 초록을 만들지 말 것.** 빨개졌다는 것은 「상한이 낮다」가 아니라
# 「상세가 다시 여기로 들어왔다」는 신호다. 할 일은 그 절을
# `docs/architecture/<subsystem>.md` 로 옮기고 포인터 3줄만 남기는 것이다
# (`scripts/split_claude_md.py` 가 그 작업을 하고 본문 동일성을 검증한다).
#
# 여유를 2배로 잡은 이유: 이 파일은 저장소 전체 규약이 늘면 정당하게 조금씩 자란다.
# 빡빡하게 잡으면 정당한 증가마다 빨개져 테스트가 소음이 되고, 소음이 되면 값을
# 올려서 끄게 된다 — 그게 이 가드가 죽는 경로다.
MAX_CHARS = 66_000


def _chars() -> int:
    return len(CLAUDE_MD.read_text(encoding="utf-8"))


class TestSize:
    def test_claude_md_stays_within_budget(self):
        n = _chars()
        # ⚠️ 안내에 `split_claude_md.py --check` 를 적지 말 것 — 그 도구는 **분할
        #    전** 트리에서만 의미가 있는 일회성 마이그레이션 도구라, 지금 트리에서
        #    돌리면 포인터 스텁을 「아직 남아 있다」로 오보고한다. 동작하지 않는
        #    명령을 시키는 안내는 안 하느니만 못하다.
        assert n <= MAX_CHARS, (
            f"CLAUDE.md 가 {n:,}자(약 {n * TOKENS_PER_CHAR:,.0f}토큰)로 상한 "
            f"{MAX_CHARS:,}자를 넘었다.\n"
            "[!] 상한을 올리지 말 것 — 늘어난 절을 골라 docs/architecture/<subsystem>.md "
            "로 옮기고, 자리에는 포인터 3줄(한 줄 요약 -> 링크 -> 언제 읽어야 하는가)만 "
            "남길 것.\n"
            "    앵커·링크가 안 깨졌는지: py -3 scripts/check_doc_anchors.py"
        )

    def test_the_budget_is_reported_even_when_green(self, capsys):
        """분포가 쌓여야 값을 고칠 수 있다 — 넘을 때만 알면 늦다.

        `_MAX_DIFF_CHARS` 가 세 번 잘릴 때까지 아무도 몰랐고, 그걸 끝낸 것이 매
        리뷰마다 찍는 `DIFF_SIZE` 였다. 같은 이유로 현재 크기를 항상 남긴다.

        ⚠️ **여기 출력에 ASCII 밖 기호를 쓰지 말 것.** `capsys.disabled()` 는 실제
        stdout 에 직접 쓰므로 콘솔 인코딩을 그대로 탄다 — Windows(cp949)에서 `≈`
        (U+2248) 하나로 `UnicodeEncodeError` 가 나 이 테스트가 **확정 실패**했다.
        (`capsys.disabled()` 자체는 옳다 — `-s` 없이도 실제로 출력된다.)
        """
        n = _chars()
        with capsys.disabled():
            print(
                f"\n[CLAUDE-MD-SIZE] {n:,}chars ~ {n * TOKENS_PER_CHAR:,.0f}tok "
                f"(limit {MAX_CHARS:,}, headroom {MAX_CHARS - n:,})"
            )


class TestSplitIsIntact:
    """분할이 조용히 되돌려지지 않았는가."""

    def test_the_architecture_docs_exist(self):
        assert DOCS_ARCH.is_dir(), "docs/architecture/ 가 사라졌다"
        files = list(DOCS_ARCH.glob("*.md"))
        assert len(files) >= 10, f"분할 문서가 {len(files)}개뿐이다 — 되돌려졌나?"

    def test_every_pointer_resolves(self):
        """포인터가 가리키는 파일이 실재하는가.

        깨진 링크는 조용하다 — AI 는 Read 에 실패하고 그냥 모르는 채로 고친다.
        """
        import re

        text = CLAUDE_MD.read_text(encoding="utf-8")
        targets = set(re.findall(r"\((docs/architecture/[^)]+\.md)\)", text))
        assert targets, "CLAUDE.md 에 docs/architecture 포인터가 하나도 없다"
        missing = [t for t in targets if not (CLAUDE_MD.parent / t).is_file()]
        assert not missing, f"가리키는 파일이 없다: {sorted(missing)}"

    def test_no_at_import_syntax(self):
        """[!] `@docs/...` 는 CLI 가 따라가 본문을 통째로 창에 넣는다.

        실측(alpha, 같은 내용을 가리키는 세 가지 형태의 1턴 입력):

            줄 단독  `@docs/big.md`            160,790   따라간다
            줄 중간  "자세히는 @docs/big.md 를"  160,792   **따라간다**
            백틱 안  `` `@docs/big.md` ``        37,049   안 따라간다

        `@` 를 쓰면 이 분할이 **아무 일도 하지 않으면서 초록**이 되므로, 크기
        상한만으로는 못 잡는다.

        ⚠️ **줄머리만 보면 안 된다** — 초안이 `line.lstrip().startswith("@")` 였는데,
        위 실측대로 **줄 중간도 따라간다**. 그래서 인라인 코드 스팬(백틱)만 걷어내고
        나머지에서 전수로 찾는다. 백틱 안은 안 따라가므로, 이 금지를 **설명하는 산문**
        (바로 이 독스트링 같은)에는 걸리지 않는다.
        """
        import re

        text = CLAUDE_MD.read_text(encoding="utf-8")
        # 펜스 코드블록과 인라인 코드 스팬을 제거한다 — 거기 있는 `@docs/` 는
        # CLI 가 따라가지 않으므로 위반이 아니다.
        stripped = re.sub(r"```.*?```", "", text, flags=re.S)
        stripped = re.sub(r"`[^`\n]*`", "", stripped)

        offenders = [
            line.strip()
            for line in stripped.split("\n")
            if re.search(r"@docs/", line)
        ]
        assert not offenders, (
            "CLAUDE.md 에 `@docs/...` import 구문이 있다 — 평범한 마크다운 링크로 "
            f"바꿀 것(줄 중간도 따라간다): {offenders}"
        )

    def test_internal_anchors_resolve_in_their_own_file(self):
        """[!] `[라벨](#앵커)` 는 **같은 파일**에서만 해석된다.

        분할의 기계적 위험이 정확히 여기 있다 — 본문을 한 글자도 안 바꾸고 옮겼기
        때문에, 원문에서 같은 파일이던 상호참조가 파일을 가로지르게 된다. 무손실이
        곧 원인이다(두 사실은 모순이 아니라 같은 사실이다).

        ⚠️ 크기 테스트도 파일 링크 테스트도 이 자리를 못 본다. 그리고 **깨진 앵커는
        조용하다** — 사람은 클릭했다가 아무 데도 안 가고, AI 는 참조를 따라가지 못한
        채 그냥 모르는 상태로 고친다.
        """
        import importlib.util

        script = CLAUDE_MD.parent / "scripts" / "check_doc_anchors.py"
        spec = importlib.util.spec_from_file_location("check_doc_anchors", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        bad = mod.broken()
        assert not bad, "같은 파일에서 해석되지 않는 앵커: " + ", ".join(
            f"{p.name}:{ln} [{lab}]({rel}#{a})" for p, ln, lab, rel, a in bad
        )

    @pytest.mark.parametrize(
        "doc",
        [
            "services-layer.md",
            "ticket-execution-flow.md",
            "deployment.md",
            "api-structure.md",
        ],
    )
    def test_the_largest_sections_really_left(self, doc):
        """가장 큰 절들이 실제로 나가 있는가 — 되돌아오면 예산이 즉시 무너진다."""
        path = DOCS_ARCH / doc
        assert path.is_file(), f"{doc} 이 없다"
        assert len(path.read_text(encoding="utf-8")) > 5_000, (
            f"{doc} 이 비어 있다 — 내용이 CLAUDE.md 로 되돌아갔나?"
        )
