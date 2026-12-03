"""Next.js 이관 티켓 자동 생성.

등록 인테이크(`project_intake_service`)가 Next.js가 아닌 저장소를 만나면 여기로 넘긴다.
티켓이 만들어지면 그 다음은 **기존 티켓 파이프라인이 그대로 이어받는다**(실행 → 커밋 →
빌드/테스트 → 배포). 즉 이 모듈은 "보류되던 저장소를 기존 레일에 올려놓는" 역할만 한다.

## 스택 추가하는 법

`STACK_ORDER`/`STACK_SPECS`(stack_detector)에 감지 규칙이 있고, 여기서는 **자동화 여부**만 정한다.
ruby(Rails) 등을 켜려면:

1. **실제 저장소로 이관을 한 번 완주시켜 본다.** 보충 지침을 미리 쓰면 추측이 되고,
   AI가 실제로 무엇을 틀리는지는 돌려봐야 안다(python·java·php 모두 이 순서로 열었다).
2. 틀린 지점이 있으면 그것만 `app/prompt_templates/nextjs_migration_{stack}.md`에 적는다.
   보충 지침이 없어도 공통 지침만으로 동작한다 — java/php는 실제로 그렇게 통과했다.
3. 아래 `AUTO_MIGRATE_STACKS`에 스택을 추가한다.

그 외 코드 수정은 필요 없다 — 삭제 대상 빌드 마커·소스 확장자·프레임워크 판별은 전부
`stack_detector.STACK_SPECS`에서 파생된다. 자동 대상이 아닌 스택도 **수동 트리거**
(`POST /api/projects/{id}/migration-ticket`)로 언제든 티켓을 만들 수 있다.

## 원칙

- **fail-open**: 실패해도 예외를 밖으로 던지지 않는다. 티켓 생성 실패가 등록을 되돌리지 않는다.
- **중복 방지**: 열린 `[Migration]` 티켓이 있으면 만들지 않는다.
- **규모 가드**: 소스 파일이 너무 많으면 자동 생성하지 않는다. 이관 티켓은 opus로 길게 도는데
  Claude CLI rate limit은 티켓 실행·사양서·브라우저 테스트와 **공유**하므로, 거대 저장소가
  자동으로 그 용량을 잠식하지 않게 한다(수동 트리거는 이 가드를 무시한다).
"""

import logging
from pathlib import Path
from typing import Optional, Tuple

from sqlalchemy import func, select

from app.models import async_session_maker
from app.models.ticket import Ticket, TicketCategory, TicketStatus
from app.services import stack_detector

logger = logging.getLogger(__name__)

TICKET_TAG = "[Migration]"

# 자동 생성 대상 스택. 확대 시 여기에 추가한다(모듈 상단 docstring 참조).
#
# python으로 시작해 java/php를 실측 후 추가했다. 각 스택은 **실제 저장소로 이관을 한 번
# 완주시켜 본 뒤에만** 열었다 — 보충 가이드를 미리 쓰면 추측으로 쓰게 되고, 정작 AI가
# 무엇을 틀리는지는 돌려봐야 알 수 있기 때문이다.
#
#   python : WooDangTT/household-ledger (Flask)          — 문구 6/6, 정렬·상태코드 유지
#   java   : WooDangTT/book-loan-service (Spring/JPA)     — 문구 6/6, 예외→상태코드 매핑 유지,
#            JPA 엔티티 → ensureSchema DDL(스네이크 변환·UNIQUE 유지), 검증 순서 유지
#   php    : WooDangTT/meeting-room-booking (Laravel)     — 문구 17/17(FormRequest 9 + Service 7 +
#            보간 1), scopeOverlapping의 경계 맞닿음 허용, lockForUpdate → FOR UPDATE
#   ruby   : WooDangTT/subscription-rails (Rails 7.1)     — 문구 5/5, 환불액 floor(반올림 아님),
#            **Rails enum이 정수로 저장되는 것**(active=0…)을 status INT 로 옮김,
#            db/migrate 데이터 마이그레이션에만 있던 레거시 플랜 매핑(LITE→BASIC 등) 보존
#   go     : WooDangTT/coupon-go (gorilla/mux)            — 문구 7/7, 선착순의 조건부 단일 UPDATE
#            (`WHERE issued_count < total_quantity`)와 중복 사용 방지(`used_at IS NULL`) 보존,
#            할인액 버림 후 상한 적용
AUTO_MIGRATE_STACKS = {
    stack_detector.STACK_PYTHON,
    stack_detector.STACK_JAVA,
    stack_detector.STACK_PHP,
    stack_detector.STACK_RUBY,
    stack_detector.STACK_GO,
}

# 규모 가드 — 원본 소스 파일 수 상한. 넘으면 자동 생성하지 않고 사유만 남긴다.
MAX_SOURCE_FILES = 300

# 티켓 설명에 넣을 저장소 인벤토리 상한(전체 코드는 AI가 워크스페이스에서 직접 읽는다)
MAX_INVENTORY_ENTRIES = 40

PROMPT_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "prompt_templates"

# 인벤토리에서 제외할 디렉토리
_SKIP_DIRS = {".git", "node_modules", "vendor", "venv", ".venv", "__pycache__",
              "target", "build", "dist", ".gradle", ".idea", ".next"}


def _load_guide(name: str) -> str:
    """가이드 마크다운을 읽는다.

    ⚠️ `claude_service._load_template`을 쓰지 않는다 — 그쪽은 `.format(**kwargs)`를 태워서
    중괄호가 든 마크다운(코드 예시)이 깨진다. 여기서는 치환 없이 그대로 이어붙인다.
    """
    try:
        path = PROMPT_TEMPLATES_DIR / f"{name}.md"
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")
    except OSError as e:
        logger.warning("[migration] 가이드 로드 실패 %s: %s", name, e)
        return ""


def _inventory(repo_dir: str) -> list:
    """저장소 파일 목록(상대경로). 사람이 티켓만 보고 규모를 가늠할 수 있게 하기 위함."""
    out = []
    try:
        root = Path(repo_dir)
        for f in sorted(root.rglob("*")):
            if not f.is_file():
                continue
            if _SKIP_DIRS & set(f.parts):
                continue
            out.append(str(f.relative_to(root)))
            if len(out) >= MAX_INVENTORY_ENTRIES:
                break
    except Exception as e:  # noqa: BLE001
        logger.warning("[migration] 인벤토리 수집 실패: %s", e)
    return out


def build_description(repo_dir: str, stack: str) -> str:
    """공통 가이드 + 스택별 보충 가이드 + 이 저장소의 구체 정보."""
    parts = [_load_guide("nextjs_migration_guide")]

    stack_guide = _load_guide(f"nextjs_migration_{stack}")
    if stack_guide:
        parts.append(stack_guide)

    described = stack_detector.describe_stack(repo_dir, stack)
    markers = stack_detector.build_markers(stack)
    exts = stack_detector.source_extensions(stack)
    files = _inventory(repo_dir)

    detail = ["## 이 저장소 정보 (등록 인테이크가 감지한 값)", "", f"- 감지된 스택: **{described}**"]

    # 프레임워크를 못 짚었으면 **그 사실을 말해준다.** 감지는 의존성 선언과 루트 진입점만
    # 보므로(빠른 판별용), 흔치 않은 배치나 사내 프레임워크는 unknown 으로 남는다. 이때
    # 스택만 적어두면 AI 는 "프레임워크 정보가 주어졌다"고 여기고 넘어가기 쉽다 —
    # 라우팅·설정·ORM 규약이 프레임워크마다 달라서 그 추측이 그대로 이관 오류가 된다.
    if stack_detector.detect_framework(repo_dir, stack) == stack_detector.STACK_UNKNOWN:
        detail.append(
            "- ⚠️ **프레임워크는 판별하지 못했다** — 인테이크는 의존성 선언과 루트 진입점만 본다. "
            "의존성 파일과 진입점 코드를 직접 읽어 어떤 프레임워크인지 먼저 확정하고, "
            "그 프레임워크의 라우팅·설정·데이터 접근 규약에 맞춰 이관할 것. "
            "확정되지 않은 채로 추측해서 옮기지 말 것."
        )

    if exts:
        detail.append(f"- 원본 소스 확장자: {', '.join(exts)}")
    if markers:
        detail.append("- **삭제 대상 빌드 마커**(존재하는 것만): " + ", ".join(f"`{m}`" for m in markers))
    if files:
        shown = "\n".join(f"  - `{f}`" for f in files)
        more = " (이하 생략 — 전체는 워크스페이스에서 직접 확인할 것)" if len(files) >= MAX_INVENTORY_ENTRIES else ""
        detail.append(f"- 파일 목록{more}:\n{shown}")
    parts.append("\n".join(detail))

    return "\n\n---\n\n".join(p for p in parts if p)


def build_title(repo_dir: str, stack: str) -> str:
    return f"{TICKET_TAG} {stack_detector.describe_stack(repo_dir, stack)} → Next.js 전체 이관"


async def has_open_migration_ticket(project_id: int) -> bool:
    async with async_session_maker() as db:
        row = await db.execute(
            select(func.count(Ticket.id)).where(
                Ticket.project_id == project_id,
                Ticket.title.contains(TICKET_TAG),
                Ticket.status.in_([TicketStatus.REGISTERED, TicketStatus.PROCESSING]),
            )
        )
        return (row.scalar() or 0) > 0


async def create_migration_ticket(
    project_id: int,
    repo_dir: str,
    stack: str,
    *,
    force: bool = False,
) -> Tuple[Optional[int], str]:
    """이관 티켓을 만든다. 반환: (ticket_id | None, 사람이 읽는 사유)

    force=True 는 수동 트리거용 — 스택 allow-list와 규모 가드를 무시한다(중복 방지는 유지).
    """
    try:
        # 스택을 모르면 **수동 트리거로도 만들지 않는다.** force 는 "allow-list를 무시하고
        # 이 스택으로 진행하라"는 뜻이지 "스택 없이 진행하라"가 아니다. unknown 은
        # build_markers·source_extensions 가 모두 비어 있어서, 만들어봐야
        #   - 삭제 대상이 0건 → 구 스택 파일이 그대로 남아 Nixpacks 가 provider 를 잘못 고르고
        #   - 인벤토리가 비어 → 티켓이 원본에 대해 아무것도 말해주지 않는
        # 티켓이 된다. 제목마저 "[Migration] 판별 불가 → Next.js 전체 이관"이 된다.
        # opus 로 길게 도는 작업이므로 조용히 진행시키지 않고 사유를 남긴다.
        if stack == stack_detector.STACK_UNKNOWN:
            return None, (
                "저장소의 스택을 판별하지 못했습니다 — 이관 티켓을 만들 수 없습니다. "
                f"지원 스택: {', '.join(sorted(stack_detector.STACK_SPECS))}. "
                "새 스택이라면 stack_detector.STACK_SPECS 에 추가해야 합니다"
            )

        if not force and stack not in AUTO_MIGRATE_STACKS:
            return None, f"{stack_detector.stack_label(stack)}는 자동 이관 대상이 아닙니다 (수동 생성 가능)"

        if await has_open_migration_ticket(project_id):
            return None, "이미 열린 이관 티켓이 있습니다"

        if not force:
            n = stack_detector.count_source_files(repo_dir, stack)
            if n > MAX_SOURCE_FILES:
                return None, (
                    f"소스 파일이 {n}개로 자동 생성 상한({MAX_SOURCE_FILES})을 넘습니다 "
                    f"— 수동 생성으로 진행하거나 작업을 나눠주세요"
                )

        title = build_title(repo_dir, stack)[:200]
        description = build_description(repo_dir, stack)
        if not description.strip():
            return None, "이관 가이드를 읽지 못했습니다"

        async with async_session_maker() as db:
            ticket = Ticket(
                title=title,
                description=description,
                project_id=project_id,
                category=TicketCategory.SPEC,
                status=TicketStatus.REGISTERED,
                recommended_model="opus",  # 전면 재작성 — 복잡도가 높다
            )
            db.add(ticket)
            await db.commit()
            ticket_id = ticket.id

        logger.info("[Project#%d] 이관 티켓 #%d 생성: %s", project_id, ticket_id, title)
        return ticket_id, f"이관 티켓 #{ticket_id} 생성됨"

    except Exception as e:  # noqa: BLE001 — 티켓 생성 실패가 등록/인테이크를 되돌리지 않게
        logger.warning("[Project#%d] 이관 티켓 생성 실패: %s", project_id, e)
        return None, f"이관 티켓 생성 실패: {e}"
