"""Spec ↔ code verification (사양서 코드 대조 검증).

The spec (`project_spec_service`) is synthesized from **ticket text only** — it
never looks at the code. That makes one failure mode inevitable: a fact that a
later ticket *changed* can be lost in MAP's compression, and the stale fact then
lives in the spec forever (MAP notes are content-addressed ⇒ old batches are never
re-mapped; incremental patches only rewrite the sections assigned to NEW tickets).

Observed instance (project 80): ticket #2041 established the contract-status ladder
"契約前 → 契約済み(サービス待機) → 利用中 → 終了"; ticket #2344 later renamed the third
stage to 「サービス提供中」. The rename never made it into a single MAP note, so the
spec kept the dead label — while the code had moved on.

This module closes that hole by grounding the spec in the repo:

    the model proposes corrections, the code decides which ones are real.

Claude reads the actual repo (Grep/Read, cwd=clone) and returns **correction
candidates** — it never rewrites the document. Each candidate then passes a
deterministic gate (`gate_corrections`, no AI) before anything is replaced:

  1. `wrong` must occur **exactly once** in the spec  — a unique context span, so a
     short token (e.g. 利用中, which billing legitimately uses for its subscription
     badge) can never be blanket-replaced across unrelated sections.
  2. `code_token` (the new value) must be **literally present** in `evidence_file`.
  3. `stale_token` (the old value) must be **absent** from `evidence_file` — the code
     really moved off it, so the evidence is unambiguous.
  4. `evidence_file` must exist in the clone and must not be a test/doc file.

A candidate that fails any check is dropped with a logged reason. Failure anywhere
(clone, CLI, parse) leaves the document untouched — verification never degrades a
spec, it only ever corrects code-verifiable facts.
"""

import asyncio
import json
import logging
import re
import shutil
import time
from difflib import SequenceMatcher
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from app.core import workspace_paths
from app.models import Project
from app.services.claude_service import claude_service

logger = logging.getLogger(__name__)

VERIFY_MODEL = "opus"           # reads real code and reasons about it — worth the tier
MAX_CORRECTIONS = 40            # sanity bound on one verification pass
MAX_SPAN_CHARS = 400            # a correction span is a sentence-ish context, not a doc
MIN_SPAN_CHARS = 8              # too short ⇒ ambiguous, and uniqueness is a weak guard
MAX_SECTION_CHARS = 12_000      # one section handed to a review call
SECTION_CONCURRENCY = 4         # parallel section reviews (Claude CLI rate limit is shared)
_CLONE_TTL = 10 * 60            # reuse a clone for this long before refreshing

# Shared workspace root, outside the repo (app/core/workspace_paths.py) — a clone under
# the repo makes the CLI load the factory's own CLAUDE.md into every review call.
_WORKSPACES_DIR = workspace_paths.ISOLATED_WORKSPACES_DIR
_CLONE_DIR_PREFIX = "spec_verify_"

# Evidence must come from production source, not from tests/docs/fixtures: a test
# file can still assert the OLD label (or any string), so it proves nothing.
_NON_EVIDENCE_PARTS = ("/test/", "/tests/", "/__tests__/", "/documents/", "/node_modules/")
_NON_EVIDENCE_SUFFIXES = (".test.ts", ".test.tsx", ".test.js", ".spec.ts", ".spec.tsx", ".md")


@dataclass
class Correction:
    """One code-grounded correction to the spec text.

    Two shapes, because the spec drifts in two ways:

    - `op="replace"` — a sentence in the spec contradicts the code (a dead label, a wrong
      tab order, a claim that a step applies to both paths when the code branches).
    - `op="add"` — a rule that exists in the code is **missing** from the spec entirely
      (e.g. "계약 전 상태에서는 보험정보·면담기록 탭만 보인다"). A missing rule cannot be
      expressed as a replacement — there is no span to swap — so QA never learns about it.
      Adding is the riskier op (it puts new words in the document), so it carries its own
      checks: the target section must exist, the claim's values must be present in the
      evidence file, and the section must not already state it.
    """
    op: str               # "replace" | "add"
    evidence_file: str    # repo-relative path proving the claim
    reason: str = ""
    # op="replace"
    wrong: str = ""       # exact span currently in the spec (must be unique there)
    correct: str = ""     # replacement span
    stale_token: str = ""  # the dead value inside `wrong` (must be absent from evidence)
    code_token: str = ""  # the live value inside `correct` (must be present in evidence)
    # op="add"
    section: str = ""     # existing `## ` heading to append under
    text: str = ""        # the sentence to append (rendered as a bullet)
    code_tokens: List[str] = field(default_factory=list)  # values that must exist in evidence


@dataclass
class VerifyResult:
    spec_markdown: str
    applied: List[Correction] = field(default_factory=list)
    rejected: List[Tuple[dict, str]] = field(default_factory=list)  # (raw candidate, why)

    @property
    def changed(self) -> bool:
        return bool(self.applied)


# --- deterministic gate (no AI) -------------------------------------------

def _is_evidence_path(rel_path: str) -> bool:
    p = "/" + rel_path.replace("\\", "/").lstrip("/")
    if any(part in p for part in _NON_EVIDENCE_PARTS):
        return False
    return not p.endswith(_NON_EVIDENCE_SUFFIXES)


def _read_evidence(clone_root: Path, rel_path: str) -> Optional[str]:
    """Read an evidence file from inside the clone. None if missing or escaping the clone."""
    try:
        root = clone_root.resolve()
        target = (root / rel_path).resolve()
        if not str(target).startswith(str(root)) or not target.is_file():
            return None
        return target.read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return None


def _find_section(md: str, title: str):
    """Locate a `## ` section by title. Returns (start_line, end_line) or None.

    Matching is exact on the heading text minus the leading `## ` and any `N. ` numbering,
    so the model can name "이용자 상세" for "## 4. 이용자 상세·기본정보·계약 관리" only if it
    quotes it exactly — a near-miss is rejected rather than guessed at.
    """
    lines = md.split("\n")
    want = _norm_heading(title)
    start = None
    for i, line in enumerate(lines):
        if line.startswith("## "):
            if start is not None:
                return (start, i)
            if _norm_heading(line) == want:
                start = i
    return (start, len(lines)) if start is not None else None


_DUP_RATIO = 0.5   # measured: same rule reworded ≈ 0.62, a different rule in the same section ≈ 0.26
_DUP_STRIP = re.compile(r"[\s·・/,.()（）「」\-—:]+")


def _similar(a: str, b: str) -> float:
    """Similarity of two spec sentences, ignoring punctuation/spacing noise."""
    return SequenceMatcher(None, _DUP_STRIP.sub("", a), _DUP_STRIP.sub("", b)).ratio()


def _norm_heading(text: str) -> str:
    t = text.strip()
    if t.startswith("## "):
        t = t[3:]
    t = re.sub(r"^\d+\.\s*", "", t)          # drop "4. " numbering
    return re.sub(r"\s+", "", t)             # whitespace-insensitive


def _gate_add(spec_md: str, raw: dict, clone_root: Path, reject) -> Optional[tuple]:
    """Gate an `add` candidate. Returns (Correction, new_md) or None. Stricter than replace:
    adding text is the only op that can put words in the spec that no one wrote."""
    section = str(raw.get("section") or "").strip()
    text = " ".join(str(raw.get("text") or "").split())
    evidence = str(raw.get("evidence_file") or "").strip()
    tokens = raw.get("code_tokens") or []
    if isinstance(tokens, str):
        tokens = [tokens]
    tokens = [str(t) for t in tokens if str(t).strip()]

    if not (section and text and evidence and tokens):
        reject("missing field")
        return None
    if not (MIN_SPAN_CHARS <= len(text) <= MAX_SPAN_CHARS):
        reject(f"text length out of range ({len(text)})")
        return None

    # 1. the target section must exist in the spec — no inventing sections.
    span = _find_section(spec_md, section)
    if not span:
        reject(f"section not found: {section}")
        return None
    start, end = span
    lines = spec_md.split("\n")
    body = "\n".join(lines[start:end])

    # 2. every value the sentence asserts must exist in production source.
    if not _is_evidence_path(evidence):
        reject(f"evidence is not production source: {evidence}")
        return None
    content = _read_evidence(clone_root, evidence)
    if content is None:
        reject(f"evidence file not found: {evidence}")
        return None
    missing = [t for t in tokens if t not in content]
    if missing:
        reject(f"code_tokens absent from {evidence}: {missing}")
        return None
    if not all(t in text for t in tokens):
        reject("code_tokens not present in the added text")
        return None

    # 3. don't restate what the section already says. Token overlap alone is not enough
    #    ("保険情報/面談記録" also appear in the tab-order line, which is a *different* rule),
    #    so compare the sentence itself. Verification runs on every write, so without this a
    #    paraphrase of the same rule would pile up on each pass.
    if any(_similar(text, line) >= _DUP_RATIO for line in body.split("\n") if line.strip()):
        reject("section already states this")
        return None

    bullet = text if text.startswith("- ") else f"- {text}"
    while end > start and not lines[end - 1].strip():
        end -= 1  # append after the last non-empty line of the section
    new_lines = lines[:end] + [bullet] + lines[end:]
    c = Correction(op="add", evidence_file=evidence, reason=str(raw.get("reason") or ""),
                   section=section, text=bullet, code_tokens=tokens)
    return c, "\n".join(new_lines)


def gate_corrections(spec_md: str, candidates: List[dict], clone_root: Path) -> VerifyResult:
    """Keep only corrections the CODE itself proves. Pure function — no AI, no I/O beyond reads."""
    result = VerifyResult(spec_markdown=spec_md)
    # 조기 반환은 **동작이 동일한 최적화**다 — 지워도 아래 루프가 0회 돌고 같은 결과가
    # 나온다(변이 테스트로 확인: 이 두 줄을 지워도 어떤 테스트도 깨지지 않는다).
    # 테스트 구멍이 아니라 중복이므로 테스트를 새로 만들지 않았다.
    if not candidates:
        return result

    # Replacements first: they anchor on a unique span, so applying adds first could make a
    # span ambiguous. Adds only append inside a named section, so they are order-independent.
    ordered = sorted(candidates[:MAX_CORRECTIONS],
                     key=lambda c: 1 if isinstance(c, dict) and c.get("op") == "add" else 0)

    for raw in ordered:
        def reject(why: str):
            result.rejected.append((raw, why))

        if not isinstance(raw, dict):
            reject("not an object")
            continue

        if raw.get("op") == "add":
            gated = _gate_add(result.spec_markdown, raw, clone_root, reject)
            if gated:
                c, new_md = gated
                result.spec_markdown = new_md
                result.applied.append(c)
            continue

        wrong = str(raw.get("wrong") or "")
        correct = str(raw.get("correct") or "")
        stale = str(raw.get("stale_token") or "")
        token = str(raw.get("code_token") or "")
        evidence = str(raw.get("evidence_file") or "").strip()

        if not (wrong and correct and stale and token and evidence):
            reject("missing field")
            continue
        if wrong == correct:
            reject("no-op")
            continue
        if not (MIN_SPAN_CHARS <= len(wrong) <= MAX_SPAN_CHARS) or len(correct) > MAX_SPAN_CHARS:
            reject(f"span length out of range ({len(wrong)}/{len(correct)})")
            continue

        # 1. the span must be an EXACT, UNIQUE quote from the spec — this is what makes
        #    a targeted replacement safe (no blanket token substitution).
        occurrences = result.spec_markdown.count(wrong)
        if occurrences == 0:
            reject("`wrong` span not found in spec")
            continue
        if occurrences > 1:
            reject(f"`wrong` span is ambiguous ({occurrences} occurrences)")
            continue

        # 2. the tokens must actually be the thing being swapped.
        if stale not in wrong or stale in correct:
            reject("stale_token not swapped out")
            continue
        if token not in correct or token in wrong:
            reject("code_token not swapped in")
            continue

        # 3. evidence must be production source that proves it.
        if not _is_evidence_path(evidence):
            reject(f"evidence is not production source: {evidence}")
            continue
        content = _read_evidence(clone_root, evidence)
        if content is None:
            reject(f"evidence file not found: {evidence}")
            continue
        if token not in content:
            reject(f"code_token '{token}' absent from {evidence}")
            continue
        if stale in content:
            reject(f"stale_token '{stale}' still present in {evidence} — ambiguous evidence")
            continue

        c = Correction(op="replace", wrong=wrong, correct=correct, stale_token=stale,
                       code_token=token, evidence_file=evidence,
                       reason=str(raw.get("reason") or ""))
        result.spec_markdown = result.spec_markdown.replace(wrong, correct, 1)
        result.applied.append(c)

    return result


# --- clone + model call ----------------------------------------------------

_PROMPT = """"{project}" 프로젝트 **기능 사양서의 한 섹션**(`{section_title}`)이다. 이 사양서는 티켓 텍스트만 보고 합성돼서, 코드가 이미 바꾼 값을 낡은 채로 담고 있거나 코드에 있는 규칙을 빠뜨렸을 수 있다.

**이 섹션만** 책임지고 끝까지 검증하라 — 문장을 하나씩 코드와 대조하라. 다른 섹션은 다른 호출이 맡는다.

**이 사양서의 독자는 QA 담당자와 기획자**다(개발자가 아니다). 그들은 이 문서를 들고 **화면을 열어 대조**한다. 그래서 사양서에서 가장 치명적인 오류는 **화면에 보이는 값이 틀린 것**이다 — QA가 없는 버그를 올리거나, 진짜 변경을 놓치게 된다.

너의 임무는 사양서를 다시 쓰는 것이 **아니다**. 현재 작업 디렉토리의 **실제 코드**를 읽고, 코드와 어긋나는 **사실 오류만** 골라 정정 후보를 내는 것이다.

## 대상 — 화면에서 관찰 가능한 것 (코드에 근거가 있어 grep으로 확인 가능한 것만)
1. **화면 문구·라벨** — 버튼/메뉴/탭 이름, 안내 문구, 확인 다이얼로그 문구
2. **상태값·선택지** — 상태 라벨, 드롭다운/라디오 선택지, 필터의 기본 선택
3. **검증 규칙과 오류 메시지** — 자릿수·필수 여부·형식, 실패 시 뜨는 문구
4. **목록·화면 구성** — 탭 순서, 기본 정렬/필터, 표시 항목
5. **동작의 조건·범위** — "어느 경로에서만 이 단계를 거치는가", "어떤 상태일 때만 보이는가/막히는가". 코드가 분기(if/삼항/조건부 렌더)로 갈라놓은 것을 사양서가 뭉뚱그렸거나 반대로 말했다면 오류다.
6. **코드에 있는데 사양서에 아예 빠진 규칙** — 위 1~5에 해당하는 규칙인데 문서 어디에도 없으면 `add`로 채운다.

## 대상 아님 (후보로 내지 마라)
- **구현·운영 세부**: 테이블/컬럼명, API 경로, HTTP 상태코드, 환경변수, 인프라, 크론 — 이 사양서는 이런 내용을 싣지 않는다.
- 문체·표현·구성, 코드로 확인 불가한 정책·의도, 사소한 표현 차이

## 절차 (반드시 지킬 것)
1. Grep/Read로 실제 코드를 확인한다. **추측 금지** — 코드로 확인 못 한 건 내지 마라.
2. 근거는 **운영 소스 코드**여야 한다. 테스트 파일(`src/test/**`, `*.test.*`)·문서(.md)는 근거로 쓰지 마라 (테스트는 낡은 값을 그대로 단언하고 있을 수 있다).
3. 같은 문자열이 **다른 개념**으로 쓰이는지 반드시 확인해라. (예: 어떤 라벨이 A 화면에선 낡은 값이지만 B 화면에선 여전히 정당한 값일 수 있다. 그럴 땐 그 라벨 하나가 아니라, 사양서에서 **그 문장 전체**를 스팬으로 잡아라.)

## 출력 (마커 사이에 JSON만) — 항목은 두 종류다

**(1) `replace`** — 사양서의 문장이 코드와 다를 때. 문장을 통째로 바꾼다.
**(2) `add`** — 코드에 있는 규칙이 사양서에 **아예 없을 때**. 해당 섹션 끝에 한 줄 덧붙인다.

<<<CORRECTIONS_JSON>>>
{{"corrections":[
  {{"op":"replace",
    "wrong":"<사양서에 그대로 있는 문장/구절 — 복붙 수준으로 정확히, 사양서 전체에서 딱 한 번만 나오는 스팬>",
    "correct":"<그 스팬을 코드에 맞게 고친 문장>",
    "stale_token":"<wrong 안의 낡은 값>",
    "code_token":"<correct 안의 올바른 값 — evidence_file 안에 문자열로 실제 존재해야 함>",
    "evidence_file":"<저장소 루트 기준 상대 경로>",
    "reason":"<한 줄 근거>"}},
  {{"op":"add",
    "section":"{section_title}",
    "text":"<추가할 한 문장 (제품/사용자 언어)>",
    "code_tokens":["<text 안에 등장하고 evidence_file 안에도 문자열로 존재하는 값>", "…"],
    "evidence_file":"<저장소 루트 기준 상대 경로>",
    "reason":"<한 줄 근거>"}}
]}}
<<<END_CORRECTIONS_JSON>>>

## 자동 검사 (통과 못 하면 그 항목은 버려진다 — 지어내면 손해다)

`replace`:
- `wrong` 은 사양서에 **정확히 1회** 등장해야 한다.
- `code_token` 은 `evidence_file` 안에 **문자열로 존재**해야 한다.
- `stale_token` 은 `evidence_file` 안에 **존재하면 안 된다**.
- `stale_token` 은 `wrong` 안에만, `code_token` 은 `correct` 안에만 있어야 한다.

`add`:
- `section` 은 반드시 지금 검증 중인 섹션 제목(`{section_title}`)이어야 한다. 다른 섹션에 넣을 수 없다(그 섹션은 다른 호출이 맡는다).
- `code_tokens` 는 **전부** `evidence_file` 안에 존재해야 하고, **전부** `text` 안에도 나와야 한다.
- 그 섹션이 이미 같은 내용을 말하고 있으면 버려진다(중복 금지).
- 그러므로 `text` 에는 **코드에서 확인한 구체적인 값**(라벨·상태값 등)을 반드시 포함시켜라. 값 없이 뜬구름 잡는 문장은 통과하지 못한다.

고칠 게 없으면 `{{"corrections":[]}}` 를 내라. 억지로 만들지 마라.

## 검증할 섹션
{spec}
"""


def _parse_corrections(text: str) -> Optional[List[dict]]:
    start, end = "<<<CORRECTIONS_JSON>>>", "<<<END_CORRECTIONS_JSON>>>"
    try:
        i, j = text.find(start), text.find(end)
        blob = text[i + len(start):j] if (i != -1 and j != -1) else None
        if blob is None:
            a, b = text.find("{"), text.rfind("}") + 1
            blob = text[a:b] if (a != -1 and b > a) else None
        if not blob:
            return None
        data = json.loads(blob.strip())
        items = data.get("corrections")
        return items if isinstance(items, list) else None
    except Exception:  # noqa: BLE001
        return None


async def ensure_spec_clone(project: Project) -> Optional[str]:
    """Shallow clone of the project repo for evidence lookups (reused, refreshed by TTL)."""
    if not project or not getattr(project, "repository_url", None):
        return None
    target = _WORKSPACES_DIR / f"{_CLONE_DIR_PREFIX}{project.id}" / "main"
    try:
        if (target / ".git").exists():
            age = time.time() - target.stat().st_mtime
            if age <= _CLONE_TTL:
                return str(target)
            shutil.rmtree(target.parent, ignore_errors=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        from app.services.isolated_git_service import isolated_git_service
        ok = await asyncio.to_thread(
            isolated_git_service._clone_repo,
            project.repository_url, target, project.repository_branch,
        )
        if not ok:
            shutil.rmtree(target.parent, ignore_errors=True)
            return None
        return str(target)
    except Exception as e:  # noqa: BLE001
        logger.warning("[SpecVerify] clone failed (project=%s): %s", project.id, e)
        shutil.rmtree(target.parent, ignore_errors=True)
        return None


def cleanup_spec_clone(project_id: int) -> None:
    shutil.rmtree(_WORKSPACES_DIR / f"{_CLONE_DIR_PREFIX}{project_id}", ignore_errors=True)


def _sections_for_review(md: str) -> List[Tuple[str, str]]:
    """Split the spec into (title, text) per `## ` section, skipping 목차 and the h1 preamble."""
    out, title, buf = [], None, []
    for line in (md or "").split("\n"):
        if line.startswith("## "):
            if title and buf:
                out.append((title, "\n".join(buf)))
            title, buf = line[3:].strip(), [line]
        elif title:
            buf.append(line)
    if title and buf:
        out.append((title, "\n".join(buf)))
    return [(t, b) for t, b in out if "목차" not in t and len(b.strip()) > 40]


async def _review_section(project_name: str, title: str, body: str, clone: str) -> List[dict]:
    """One verification call scoped to a single section. Failure → no candidates (never raises)."""
    try:
        prompt = _PROMPT.format(project=project_name, section_title=title,
                                spec=body[:MAX_SECTION_CHARS])
        text = await claude_service._run_claude(prompt, model=VERIFY_MODEL, cwd=clone)
        return _parse_corrections(text or "") or []
    except Exception as e:  # noqa: BLE001
        logger.warning("[SpecVerify] section '%s' failed: %s", title, e)
        return []


async def verify_spec_against_code(project: Project, spec_md: str,
                                   only_sections: Optional[List[str]] = None) -> VerifyResult:
    """Correct code-verifiable facts in `spec_md`. Never raises; returns the input on any failure.

    Reviewed **section by section**, not in one pass over the whole document: a single call over
    ~38k chars skims — it found the tab-order error but walked past a wrong scope claim two
    sections away. One call per section makes each call responsible for a small, concrete piece,
    which is what recall depends on. Candidates from every section are then gated **against the
    full document** (span uniqueness must hold document-wide, or a replacement is not safe).
    """
    unchanged = VerifyResult(spec_markdown=spec_md)
    if not spec_md or not project:
        return unchanged
    try:
        clone = await ensure_spec_clone(project)
        if not clone:
            logger.info("[SpecVerify] project %s: no clone — skipped (spec unchanged)", project.id)
            return unchanged

        sections = _sections_for_review(spec_md)
        if only_sections is not None:
            # 검증 범위는 변경 범위를 따라간다. 티켓 하나가 섹션 하나를 바꿨는데 문서 전체
            # 25개 섹션을 다시 훑을 이유가 없다 — 실측 23분이 그렇게 낭비됐다.
            want = {_norm_heading(t) for t in only_sections}
            sections = [(t, b) for t, b in sections if _norm_heading(t) in want]
        if not sections:
            logger.info("[SpecVerify] project %s: 검증할 섹션 없음 — skip", project.id)
            return unchanged

        sem = asyncio.Semaphore(SECTION_CONCURRENCY)

        async def _one(title: str, body: str):
            async with sem:
                return await _review_section(project.name, title, body, clone)

        batches = await asyncio.gather(*[_one(t, b) for t, b in sections])
        candidates = [c for batch in batches for c in batch]
        logger.info("[SpecVerify] project %s: %s sections reviewed, %s candidate(s)",
                    project.id, len(sections), len(candidates))
        if not candidates:
            logger.info("[SpecVerify] project %s: no corrections proposed", project.id)
            return unchanged

        result = gate_corrections(spec_md, candidates, Path(clone))
        for c in result.applied:
            logger.info("[SpecVerify] project %s: '%s' → '%s' (%s)",
                        project.id, c.stale_token, c.code_token, c.evidence_file)
        for raw, why in result.rejected:
            logger.info("[SpecVerify] project %s: rejected candidate (%s): %s",
                        project.id, why, str(raw)[:200])
        logger.info("[SpecVerify] project %s: %s applied / %s rejected",
                    project.id, len(result.applied), len(result.rejected))
        return result
    except Exception as e:  # noqa: BLE001 — verification must never break generation
        logger.warning("[SpecVerify] project %s failed: %s", getattr(project, "id", "?"), e)
        return unchanged
