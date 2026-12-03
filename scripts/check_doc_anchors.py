"""문서 안의 앵커 링크가 가리키는 제목이 **그 파일에 실제로 있는지** 본다.

같은 파일(`](#앵커)`)과 교차 파일(`](다른.md#앵커)`) 을 **둘 다** 검사한다.

⚠️ **처음엔 같은 파일만 봤고, 그게 정확히 뚫린 자리였다.** 분할 직후 분포는
`같은 파일 3건 / 교차 파일 14건` 인데 검사기는 3건만 보고 「내부 앵커 3건 모두
해석된다」고 말했다 — 즉 **분할 작업의 산출물 전체가 회귀 방어 밖**이었다.
`rag.md` 의 제목을 누가 손보면 `database-models.md` 의 `rag.md#…` 3건이 조용히
깨지는데 검사기도 테스트도 초록이다. 파손이 한 층 위에서 그대로 반복된다.

⚠️ **변이 검사 통과가 그 구멍을 가렸다.** 「링크 하나를 `#anchor` 로 되돌리면
빨강」은 교차 링크를 *같은 파일 링크로* 바꾸는 변이라 보이는 3건 쪽으로 들어온다.
정작 위험한 변이는 `](rag.md#없는앵커)` 인데 그건 안 잡혔다.

⚠️ **왜 필요한가**: `#앵커` 는 같은 파일 안에서만 해석된다. CLAUDE.md 를
`docs/architecture/` 로 쪼개면서 본문을 한 글자도 안 바꿨기 때문에, 원문에서 같은
파일이던 상호참조가 이제 **파일을 가로지른다**. 무손실이 곧 원인이다 — 두 사실은
모순이 아니라 같은 사실이다.

깨진 앵커는 **조용하다**: 사람은 클릭했다가 아무 데도 안 가고, AI 는 그 참조를
따라가지 못한 채 그냥 모르는 상태로 고친다. 그래서 자동으로 잡는다.

사용법:  py -3 scripts/check_doc_anchors.py
"""

from __future__ import annotations

import re
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 검사 대상 — CLAUDE.md 와 분할 문서들.
TARGETS = [ROOT / "CLAUDE.md", *sorted((ROOT / "docs" / "architecture").glob("*.md"))]

# 경로 부분은 비어 있을 수 있다(= 같은 파일). `](경로.md#앵커)` 도 함께 잡는다.
_ANCHOR_LINK = re.compile(r"\[([^\]]+)\]\(([^)#]*)#([^)]+)\)")
_HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*$")
_CODE_FENCE = re.compile(r"^\s*```")


def slugify(text: str) -> str:
    """GitHub 스타일 앵커 슬러그.

    소문자화 → 영숫자/공백/하이픈/CJK 만 남김 → 공백을 하이픈으로.
    `project_spec_service.py` 의 `_slugify_heading` 과 같은 규칙 계열이다.
    """
    text = unicodedata.normalize("NFC", text)
    # 마크다운 강조 표시는 앵커에 들어가지 않는다.
    text = re.sub(r"[`*]", "", text)
    out = []
    for ch in text.lower():
        # ⚠️ **`ord(ch) > 0x7F` 로 남기면 안 된다** — 그러면 `→`·`·` 같은 **기호**까지
        #    남아 한글 제목의 슬러그가 GitHub 과 달라진다. 실제로 그렇게 짰다가
        #    `Project Registration Intake (… 검사 → 0티켓 …)` 2건을 「깨졌다」고
        #    오보고했고, 하마터면 멀쩡한 링크를 고칠 뻔했다.
        #    기준은 "ASCII 인가"가 아니라 **"글자·숫자인가"** 다(한글은 Lo, `→` 는 So).
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "N") or ch in "-_":
            out.append(ch)
        elif ch.isspace():
            out.append("-")
        # 그 외(구두점·기호)는 버린다
    return "".join(out)


def headings(text: str) -> set[str]:
    """코드펜스 밖의 제목 슬러그 집합."""
    slugs: set[str] = set()
    in_fence = False
    for line in text.split("\n"):
        if _CODE_FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _HEADING.match(line)
        if m:
            slugs.add(slugify(m.group(1)))
    return slugs


def anchor_links(text: str) -> list[tuple[int, str, str, str]]:
    """코드펜스 밖의 앵커 링크 → (줄번호, 라벨, 경로, 앵커). 경로가 "" 면 같은 파일."""
    found: list[tuple[int, str, str, str]] = []
    in_fence = False
    for i, line in enumerate(text.split("\n"), 1):
        if _CODE_FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for label, path, anchor in _ANCHOR_LINK.findall(line):
            found.append((i, label, path, anchor))
    return found


def _resolve(src: Path, rel: str) -> Path | None:
    """링크가 가리키는 파일. 검사 대상 밖이면 None.

    ⚠️ 기준점은 **링크가 들어 있는 파일**이다 — ROOT 기준으로 잡으면
    `docs/architecture/` 에서 `../../CLAUDE.md` 를 가리키는 3건이 깨진다.
    """
    if not rel:
        return src
    try:
        target = (src.parent / rel).resolve()
    except OSError:
        return None
    # 검사 대상이 아닌 곳(docs/ 밖·외부 URL·존재하지 않는 파일)은 건너뛴다 —
    # 여기서 「깨짐」으로 보고하면 파일 링크 검사와 책임이 겹친다.
    return target if target in {t.resolve() for t in TARGETS} else None


def broken() -> list[tuple[Path, int, str, str, str]]:
    """(파일, 줄, 라벨, 경로, 앵커) — 가리키는 파일에 그 제목이 없는 것."""
    slug_cache: dict[Path, set[str]] = {}

    def slugs_of(p: Path) -> set[str]:
        if p not in slug_cache:
            slug_cache[p] = headings(p.read_text(encoding="utf-8"))
        return slug_cache[p]

    out: list[tuple[Path, int, str, str, str]] = []
    for path in TARGETS:
        if not path.is_file():
            continue
        for lineno, label, rel, anchor in anchor_links(path.read_text(encoding="utf-8")):
            target = _resolve(path, rel)
            if target is None:
                continue  # 검사 대상 밖
            if slugify(anchor) not in slugs_of(target):
                out.append((path, lineno, label, rel, anchor))
    return out


def _counts() -> tuple[int, int]:
    same = cross = 0
    for p in TARGETS:
        if not p.is_file():
            continue
        for _, _, rel, _ in anchor_links(p.read_text(encoding="utf-8")):
            if rel:
                cross += 1
            else:
                same += 1
    return same, cross


def main() -> int:
    bad = broken()
    same, cross = _counts()
    if not bad:
        # ⚠️ 「내부 앵커 N건」이라고만 쓰면 무엇을 검사했는지 알 수 없다.
        #    교차 파일을 안 세던 시절 그 문구가 구멍을 가렸다.
        print(f"OK - 앵커 {same + cross}건 해석됨 (같은 파일 {same} / 교차 파일 {cross})")
        return 0
    print(f"[!] 깨진 앵커 {len(bad)}건 / 전체 {same + cross}건 "
          f"(같은 파일 {same} / 교차 파일 {cross}):\n")
    for path, lineno, label, rel, anchor in bad:
        where = f"{rel}#{anchor}" if rel else f"#{anchor}"
        tgt = rel or "같은 파일"
        print(f"  {path.relative_to(ROOT).as_posix()}:{lineno}  [{label}]({where})  -> {tgt} 에 그 제목이 없다")
    print("\n제목이 다른 파일에 있으면 경로를 붙일 것: [라벨](docs/architecture/xxx.md#앵커)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
