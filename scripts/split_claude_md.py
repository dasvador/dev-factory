"""CLAUDE.md 의 큰 절을 `docs/architecture/` 로 옮기고 자리에 포인터를 남긴다.

⚠️ **왜 옮기나**: Claude CLI 는 cwd 의 `CLAUDE.md` 를 메모리로 자동 로드한다.
실측(2026-08-31, alpha, `--print --model opus 'say OK'`):

    빈 디렉터리                = 36,407 토큰
    CLAUDE.md(222,067자)만 둠  = 156,704 토큰   → CLAUDE.md = 120,297 (200k 창의 60%)

팩토리 자신을 저장소로 갖는 프로젝트(p76)에서는 그 60% 를 자기 프롬프트 전에 이미
쓴다. `context_budget` 이 롱컨텍스트 판으로 돌려 **지혈**하고 있지만, 매 phase 마다
12만 토큰을 내는 것은 그대로다. 이 스크립트가 그 원인을 없앤다.

🔴 **`@docs/…` import 구문을 쓰면 안 된다 — 실측으로 확인했다.**

    CLAUDE.md 에 `@docs/big.md`          → 1턴 160,790 토큰 (통째로 로드된다)
    CLAUDE.md 에 `[docs/big.md](...)`    → 1턴  36,985 토큰 (기준선 + 알파)

`@` 는 CLI 가 따라가 본문을 그대로 창에 넣으므로 **분할이 아무 일도 하지 않으면서
초록**이 된다. 포인터는 반드시 **평범한 마크다운 링크**여야 한다.

⚠️ **옮기는 곳이 `documents/` 가 아니라 `docs/` 인 것도 중요하다** —
`analyze_and_summarize_documents` 가 `documents/` 를 훑어 티켓 프롬프트에 요약을
주입하므로, 거기 두면 형태만 바꿔 같은 비용을 다시 낸다.

사용법:  py -3 scripts/split_claude_md.py [--check]
  --check : 파일을 쓰지 않고 계획과 검증만 출력한다.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLAUDE_MD = ROOT / "CLAUDE.md"
DOCS_DIR = ROOT / "docs" / "architecture"

# 옮길 절 → (파일명, 한 줄 요약, 언제 읽어야 하는가)
#
# ⚠️ 무엇을 남기고 무엇을 옮기는지의 기준은 크기가 아니라 **매번 알아야 하는가**다.
# 남기는 것: 저장소 전체에 걸리는 규약(디렉터리 구조·금지 목록·기동 명령)과
#            "어디를 봐야 하는지" 를 아는 데 필요한 지도.
# 옮기는 것: 한 서브시스템을 실제로 고칠 때만 필요한 상세와 그 값의 근거.
MOVES: list[tuple[str, str, str, str]] = [
    (
        "Services Layer",
        "services-layer.md",
        "서비스 15개+ 의 역할·계약과 각 상수의 실측 근거",
        "`app/services/` 아래를 고치기 전에 해당 서비스 절을 먼저 읽을 것 — "
        "임계값·상한이 전부 사고 실측에서 나온 값이라, 모르고 고치면 되돌린다.",
    ),
    (
        "Ticket Execution Flow",
        "ticket-execution-flow.md",
        "티켓 실행 전 과정 — 프롬프트 조립, 실패 분류, 커밋·푸시, post-commit 파이프라인",
        "`ticket_executor.py`·`claude_service.py`·`post_commit_pipeline.py` 를 고치기 전에.",
    ),
    (
        "Project Spec (사양서 작성기능)",
        "project-spec.md",
        "사양서 생성(v1 티켓 기반 / v2 화면 기반)과 코드 대조 검증",
        "`project_spec_service.py`·`spec_screen_service.py`·`spec_code_verifier.py` 를 고치기 전에.",
    ),
    (
        "API Structure",
        "api-structure.md",
        "라우터별 엔드포인트 목록과 각 파라미터의 의미",
        "`app/api/` 에 엔드포인트를 더하거나 고치기 전에.",
    ),
    (
        "Conversational AI (대화하기)",
        "conversational-ai.md",
        "대화하기 — SSE 스트리밍, 무음 구간 하트비트, 티켓 등록 게이트",
        "`conversation_service.py`·`app/api/conversations.py`·`chat.js` 를 고치기 전에. "
        "특히 무음 구간(beat)은 지우면 60초 프록시 절단이 재현된다.",
    ),
    (
        "Prompt Templates",
        "prompt-templates.md",
        "가이드 템플릿 로딩·요약·예산과 그 캐시 오염 이력",
        "`app/prompt_templates/` 나 가이드 요약·주입 경로를 고치기 전에.",
    ),
    (
        "Deployment Architecture (Dev vs RC vs Prod)",
        "deployment.md",
        "dev/rc/prod 3단 배포, 도메인·DB 매핑, 배포 실패 복구",
        "`cd_client_service.py`·`coolify_service.py`·`deploy_failure.py` 를 고치기 전에. "
        "⚠️ RC 는 PROD RDS 를 쓴다 — DROP 경로를 만지면 특히.",
    ),
    (
        "Admin Projects (DB-reference: managing another project's data)",
        "admin-projects.md",
        "어드민 프로젝트(타 프로젝트 DB 참조)와 스키마 동기화",
        "`db_source_project_id` 관련이나 `[Admin Sync]`·`[Source Schema]` 경로를 고치기 전에.",
    ),
    (
        "UI 디자인 생성 (planner '디자인' 탭)",
        "ui-design-generation.md",
        "디자인 생성 엔진과 티켓 실행에 걸리는 디자인 규율",
        "`app/design_guide/`·`design_rules_service.py` 를 고치기 전에.",
    ),
    (
        "RAG (Retrieval-Augmented Generation)",
        "rag.md",
        "지식베이스 인제스트·리트리벌과 컬렉션 모델",
        "`rag_ingest_service.py`·`rag_retrieval_service.py` 를 고치기 전에.",
    ),
    (
        "Database Models",
        "database-models.md",
        "모델별 컬럼과 그 의미",
        "`app/models/` 에 컬럼·테이블을 더하기 전에. ⚠️ ENUM 은 이름(대문자)으로 저장된다.",
    ),
    (
        "DB Operation Tickets (system-side dev-DB execution)",
        "db-operation-tickets.md",
        "`category=db_operation` 티켓이 dev DB 를 직접 조작하는 경로와 가드레일",
        "`db_ops_service.py` 를 고치기 전에.",
    ),
    (
        "Isolated Workspace System",
        "isolated-workspaces.md",
        "티켓별 격리 클론과 프로젝트 구조 문서",
        "`isolated_git_service.py` 나 워크스페이스 경로를 고치기 전에.",
    ),
    (
        "Project Registration Intake (등록 저장소 검사 → 0티켓 Next.js 배포)",
        "project-intake.md",
        "프로젝트 등록 시 스택 감지·빌드 검사·이관 티켓 생성",
        "`project_intake_service.py`·`stack_detector.py` 를 고치기 전에.",
    ),
]

_HEADING = re.compile(r"^(#{2,3})\s+(.*)$")


def parse_sections(text: str) -> list[tuple[str | None, str, list[str]]]:
    """(heading_text, heading_line, body_lines) 목록. `####` 이하는 본문으로 남는다."""
    out: list[tuple[str | None, str, list[str]]] = []
    cur: tuple[str | None, str, list[str]] = (None, "", [])
    for line in text.split("\n"):
        m = _HEADING.match(line)
        if m:
            out.append(cur)
            cur = (m.group(2).strip(), line, [])
        else:
            cur[2].append(line)
    out.append(cur)
    return out


def build(text: str) -> tuple[str, dict[str, str], list[str]]:
    """(새 CLAUDE.md, {파일명: 내용}, 경고)"""
    sections = parse_sections(text)
    by_heading = {h: (line, body) for h, line, body in sections if h}
    warnings: list[str] = []

    for heading, *_ in MOVES:
        if heading not in by_heading:
            warnings.append(f"CLAUDE.md 에 '### {heading}' 절이 없다 — 제목이 바뀌었나?")

    files: dict[str, str] = {}
    out_lines: list[str] = []
    moved = {h: (f, s, w) for h, f, s, w in MOVES}

    for heading, heading_line, body in sections:
        if heading is None:
            out_lines.extend(body)
            continue
        if heading not in moved:
            out_lines.append(heading_line)
            out_lines.extend(body)
            continue

        fname, summary, when = moved[heading]
        body_text = "\n".join(body).strip("\n")
        files[fname] = (
            f"# {heading}\n\n"
            f"> 이 문서는 `CLAUDE.md` 에서 분리됐다. 본문은 **한 글자도 바뀌지 않았다** —\n"
            f"> 옮긴 이유와 방법은 `scripts/split_claude_md.py` 에 있다.\n\n"
            f"{body_text}\n"
        )
        # ⚠️ 링크는 평범한 마크다운이어야 한다. `@docs/…` 는 CLI 가 따라가 본문을
        #    통째로 로드하므로 분할이 무의미해진다(모듈 독스트링의 실측 참조).
        out_lines.append(heading_line)
        out_lines.append("")
        out_lines.append(f"{summary} → **[docs/architecture/{fname}](docs/architecture/{fname})**")
        out_lines.append("")
        out_lines.append(f"⚠️ {when}")
        out_lines.append("")

    return "\n".join(out_lines), files, warnings


def verify(original: str, new_md: str, files: dict[str, str]) -> list[str]:
    """옮긴 본문이 **한 글자도 안 바뀌고** 새 파일 안에 그대로 있는가."""
    errors: list[str] = []
    by_heading = {h: b for h, _, b in parse_sections(original) if h}
    for heading, fname, _, _ in MOVES:
        if heading not in by_heading:
            continue
        body_text = "\n".join(by_heading[heading]).strip("\n")
        if not body_text:
            continue
        if fname not in files:
            errors.append(f"{fname} 이 생성되지 않았다")
        elif body_text not in files[fname]:
            errors.append(f"{fname}: 본문이 원문과 다르다(내용이 유실·변형됐다)")
        if body_text and body_text in new_md:
            errors.append(f"'{heading}' 본문이 CLAUDE.md 에 아직 남아 있다")
    if "@docs/" in new_md:
        errors.append("CLAUDE.md 에 `@docs/` import 구문이 있다 — 통째로 로드돼 분할이 무의미해진다")
    return errors


def main() -> int:
    check_only = "--check" in sys.argv
    original = CLAUDE_MD.read_text(encoding="utf-8")
    new_md, files, warnings = build(original)
    errors = verify(original, new_md, files)

    for w in warnings:
        print(f"[warn] {w}")
    for e in errors:
        print(f"[!] {e}")
    if errors:
        return 1

    tok = 120297 / 222067  # 실측 비 (tok/char)
    print(f"CLAUDE.md  {len(original):,}chars ({len(original)*tok:,.0f}tok)"
          f" -> {len(new_md):,}chars ({len(new_md)*tok:,.0f}tok)")
    print(f"moved {len(files)} sections / {sum(len(v) for v in files.values()):,} chars")
    for name, content in sorted(files.items(), key=lambda kv: -len(kv[1])):
        print(f"   {len(content):>8,}chars  docs/architecture/{name}")

    if check_only:
        print("\n(--check: 파일을 쓰지 않았다)")
        return 0

    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (DOCS_DIR / name).write_text(content, encoding="utf-8", newline="\n")
    CLAUDE_MD.write_text(new_md, encoding="utf-8", newline="\n")
    print("\n반영 완료")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
