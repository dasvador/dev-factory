from datetime import datetime
from enum import Enum
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy import Column, Integer, String, Text, DateTime, Enum as SQLEnum, JSON
from sqlalchemy.orm import relationship
from zoneinfo import ZoneInfo

from .database import Base

def get_kst_now():
    """Get current time in KST timezone (naive datetime for SQLite compatibility)"""
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class TicketType(str, Enum):
    """DEPRECATED: Ticket type is now derived from project.project_type (web/mobile/api).
    This enum is kept for backwards compatibility only."""
    FE = "fe"  # Frontend (deprecated)
    BE = "be"  # Backend (deprecated)


class TicketCategory(str, Enum):
    SPEC = "spec"  # Specification (new feature)
    BUG = "bug"  # Bug fix
    DB_OPERATION = "db_operation"  # Direct dev-DB data operation (system-side, no workspace/AI code path)


class TicketStatus(str, Enum):
    REGISTERED = "registered"  # Registered
    PROCESSING = "processing"  # Processing
    COMPLETED = "completed"  # Completed
    FAILED = "failed"  # Failed
    WAITING = "waiting"  # Waiting (waiting for related ticket completion)
    CANCELED = "canceled"  # Canceled (user stopped execution)
    # NOTE: a human-approval gate (e.g. AWAITING_APPROVAL) is intentionally NOT added yet.
    # DB operations are dev-only and auto-executed. When a prod DB-op capability is added,
    # reintroduce an approval status here and gate destructive ops (DbOpsService already
    # classifies destructive vs non-destructive via OpAnalysis.requires_approval).


class Ticket(Base):
    __tablename__ = "tickets"

    id = Column(Integer, primary_key=True, autoincrement=True)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    # The person's own words, as they asked — kept apart from `description`, which the auto-register
    # generator rewrites into an implementation plan. NULL for tickets the system wrote itself
    # ([Auto-Bug], [Browser Test], RCA …): there `description` is the requirement. Never edited
    # after creation, so "did the result meet the request?" is judged against the request, not
    # against the plan the same model wrote.
    # MEDIUMTEXT on MySQL: free_text has no length limit and STRICT mode would refuse a >64 KB
    # request outright (review) — a stored request must never be why a ticket isn't created.
    request_text = Column(Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=True)
    # who wrote `request_text`: "user" — the person typed it (auto-register / manual / DB-op);
    # "chat" — the 대화하기 model wrote the ticket action and the person confirmed it.
    request_source = Column(String(16), nullable=True)
    # Checkable conditions drawn from request_text (acceptance_criteria.py) — what step 3 judges
    # the result against. {"items": [str], "source": "auto"|"user", "model", "updated_at"}.
    # Written once in the background after creation; a person's edit ("user") is never overwritten.
    # none_as_null: clearing it must store SQL NULL. The default writes JSON 'null', which MySQL
    # does not see as IS NULL — the writer's conditional UPDATE then never fills a cleared row (review)
    acceptance_criteria = Column(JSON(none_as_null=True), nullable=True)
    # Step 3: each criterion judged against the work commit's diff (acceptance_judge.py, report-only,
    # FACTORY_ACCEPTANCE_JUDGE=on). {"items": [{"criterion", "status": met|not_met|unclear, "evidence"}],
    # "met", "not_met", "unclear", "total", "commit", "model", "criteria_source", "diff_truncated", "judged_at"}
    acceptance_verdict = Column(JSON(none_as_null=True), nullable=True)
    # type field removed - now derived from project.project_type
    project_id = Column(Integer, nullable=True)
    category = Column(SQLEnum(TicketCategory), nullable=True, default=TicketCategory.SPEC)
    status = Column(SQLEnum(TicketStatus), nullable=False, default=TicketStatus.REGISTERED)
    commit_hash = Column(String(64), nullable=True)
    commit_url = Column(String(512), nullable=True)
    solution = Column(Text, nullable=True)
    failure_reason = Column(Text, nullable=True)  # Failure reason
    failure_kind = Column(String(40), nullable=True)  # Structured failure marker (e.g. "no_code_change") for policy branching
    fix_verify_attempts = Column(Integer, nullable=False, default=0)  # For a [Browser Test] recurrence ticket: which fix attempt this is (1=original). Completed tickets are never mutated; each recurrence is a new linked ticket.
    # Which executor instance holds this ticket, and until when. Empty on every row
    # a single instance ever wrote; the claim path (app/services/ticket_claim.py)
    # fills them so a second instance cannot run the same ticket, and so a dead
    # instance's tickets return to the queue when its lease expires.
    executor_owner = Column(String(64), nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
    # when this run was claimed (CLAIM_SQL) — the window push_probe searches for this run's commit
    claimed_at = Column(DateTime, nullable=True)
    # set when this run's model returned (cleared by CLAIM_SQL) — tells push_probe whether a
    # commit found on the remote is the finished work or a mid-run self-push
    model_finished_at = Column(DateTime, nullable=True)
    # +1 on every claim (CLAIM_SQL). The fence: a run may write this row only while the
    # generation is still its own (run_fence) — a superseded run can't overwrite its successor
    run_generation = Column(Integer, nullable=False, default=0, server_default="0")
    retry_count = Column(Integer, nullable=False, default=0)  # Automatic retry count (timeout/conflict)
    recommended_model = Column(String(20), nullable=True)  # AI-recommended model for ticket execution (sonnet/opus)
    api_catalogs = Column(JSON, nullable=True)  # Selected API services: [{catalog_id, custom_api_key?}, ...]
    blocked_by_ticket_id = Column(Integer, nullable=True)  # Dependency: this ticket waits until the blocking ticket completes
    required_inputs = Column(JSON, nullable=True)  # Required credentials before execution: [{"catalog_id": 1, "service_name": "Google OAuth", "fields": [{"key": "client_id", "label": "Client ID", "filled": false}]}]
    # 브랜치 흐름 프로젝트에서 이 티켓의 작업 브랜치(`ticket/{id}`). push 가 성공한 뒤에 채운다 —
    # 다시 실행되면(재등록·재시작) 이 브랜치를 클론해 그 위에서 이어 간다(ticket_branch.py).
    work_branch = Column(String(255), nullable=True)
    # 이 티켓 브랜치의 PR 상태(ticket_pr_watch.py, 브랜치 주인 티켓에만):
    # open / checks_failed / merged / closed / conflict / needs_human / no_checks
    pr_state = Column(String(20), nullable=True)
    pr_handled_sha = Column(String(40), nullable=True)   # 수정 티켓을 이미 만든 PR head
    # 5단계: 머지 커밋과 그 커밋으로 돈 배포 워크플로 결과(ticket_pr_watch.py)
    merged_sha = Column(String(40), nullable=True)
    merged_at = Column(DateTime, nullable=True)
    deploy_state = Column(String(20), nullable=True)   # none / waiting / running / succeeded / failed / not_run
    # 실행 엔진 claude / codex (codex_phase.py). 사람이 [codex]/[claude] 로 지정했을 때만 기록 —
    # 비면 매 실행마다 프로젝트의 codex_routing 규칙으로 고른다. 같은 브랜치 수정 티켓이 물려받는다.
    engine = Column(String(10), nullable=True)
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    # Project relationship (no FK constraints in DB, managed by application - viewonly to avoid bi-directional issues)
    project = relationship(
        "Project",
        primaryjoin="Ticket.project_id == Project.id",
        foreign_keys="[Ticket.project_id]",
        viewonly=True
    )

    @property
    def type(self):
        """Get ticket type from associated project. Returns project type (web/mobile/api).

        Safe for async context - checks if relationship is loaded before accessing.
        """
        # Only read the relationship if it's already loaded — a loaded relationship
        # is present in the instance __dict__. Accessing it while unloaded would
        # trigger a lazy load, which raises MissingGreenlet in an async session
        # (this happens e.g. when Pydantic serializes a freshly-committed Ticket).
        # NOTE: do NOT use inspect(self).attrs.project.loaded_value for this check —
        # it returns the enum NO_VALUE (which is truthy) when unloaded, so
        # `not loaded_value` never guards and the lazy load fires anyway.
        if "project" not in self.__dict__:
            return None

        if self.project:
            return self.project.project_type
        return None

