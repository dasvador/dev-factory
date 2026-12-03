from datetime import datetime
from typing import Optional, List
from pydantic import BaseModel

from app.models import TicketType, TicketCategory, TicketStatus, ProjectType, ProjectQuestionStatus, ProjectSpecStatus


# Ticket Schemas
class TicketCreate(BaseModel):
    title: str
    description: Optional[str] = None
    # type removed - derived from project.project_type
    project_id: int  # Required: ticket must be associated with a project
    category: Optional[TicketCategory] = TicketCategory.SPEC


class TicketAutoCreateRequest(BaseModel):
    free_text: str
    project_id: Optional[int] = None
    attachment_ids: Optional[List[int]] = None
    use_ai_analysis: bool = True  # True: AI analyzes and generates title/description, False: use free_text as-is
    recommended_model: Optional[str] = None  # Override model for ticket execution (sonnet/opus)
    api_catalogs: Optional[List[dict]] = None  # [{catalog_id, custom_api_key?}, ...]
    category: Optional[str] = None  # Explicit category override. "db_operation" → manual DB-op ticket (no AI); free_text used verbatim (should contain a ```sql block)
    # "user" (default): free_text is what a person typed → stored as the ticket's request_text.
    # "system": the caller generated free_text itself (e.g. project creation from documents) → not stored.
    request_source: Optional[str] = "user"
    data_ownership: Optional[str] = None  # admin projects only: 새 데이터의 저장 위치를 기획자가 명시. "parent"(부모 앱 소유) | "admin_only"(어드민 전용) | "none"/None(해당 없음). 어드민 프로젝트가 아니면 무시.


class AcceptanceCriteriaUpdate(BaseModel):
    items: List[str]  # one condition per entry; empty → cleared (written again on regenerate)


class TicketUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    # type removed - derived from project.project_type
    project_id: Optional[int] = None
    category: Optional[TicketCategory] = None
    status: Optional[TicketStatus] = None
    commit_hash: Optional[str] = None
    commit_url: Optional[str] = None
    solution: Optional[str] = None


class TicketResponse(BaseModel):
    id: int
    title: str
    description: Optional[str]
    request_text: Optional[str] = None  # the original request (NULL = system-written ticket)
    request_source: Optional[str] = None  # "user" | "chat" (who wrote request_text)
    acceptance_criteria: Optional[dict] = None  # {"items": [...], "source": "auto"|"user", ...}
    acceptance_verdict: Optional[dict] = None  # per-criterion met/not_met/unclear (acceptance_judge.py)
    type: Optional[str] = None  # Derived from project.project_type (web/mobile/api)
    project_id: Optional[int]
    project_name: Optional[str] = None  # Will be populated manually
    project_type: Optional[str] = None  # Will be populated manually from project
    category: Optional[TicketCategory]
    status: TicketStatus
    commit_hash: Optional[str]
    commit_url: Optional[str]
    solution: Optional[str]
    failure_reason: Optional[str]
    recommended_model: Optional[str] = None
    api_catalogs: Optional[list] = None  # [{catalog_id, custom_api_key?}, ...]
    blocked_by_ticket_id: Optional[int] = None  # Dependency: waits for this ticket to complete
    required_inputs: Optional[list] = None  # Required credentials before execution
    work_branch: Optional[str] = None  # branch flow: this ticket's ticket/{id} branch
    pr_state: Optional[str] = None     # branch flow: open / checks_failed / merged / closed / conflict / needs_human / no_checks
    engine: Optional[str] = None       # claude / codex when chosen explicitly
    deploy_state: Optional[str] = None # branch flow: deploy after the merge (none / waiting / running / succeeded / failed / not_run)
    created_time: datetime
    updated_time: datetime

    class Config:
        from_attributes = True


class PaginatedTicketResponse(BaseModel):
    items: List[TicketResponse]
    total: int
    page: int
    page_size: int
    total_pages: int


# Project Schemas
class ProjectCreate(BaseModel):
    name: str
    project_type: ProjectType
    repository_url: str
    repository_branch: Optional[str] = None
    is_active: bool = True
    display_order: int = 0
    auto_generate: bool = False  # If True, create branch from template repository
    db_source_project_id: Optional[int] = None  # admin: 참조할 대상 프로젝트 DB (값 있으면 어드민)


class ProjectUpdate(BaseModel):
    name: Optional[str] = None
    project_type: Optional[ProjectType] = None
    repository_url: Optional[str] = None
    repository_branch: Optional[str] = None
    connected_project_id: Optional[int] = None  # 1:1 relationship: mobile <-> API
    db_source_project_id: Optional[int] = None  # admin: 참조할 대상 프로젝트 DB (값 있으면 어드민)
    is_active: Optional[bool] = None
    display_order: Optional[int] = None
    spec_autoupdate_enabled: Optional[bool] = None  # 사양서 자동 업데이트 on/off
    prod_health_alert_enabled: Optional[bool] = None  # prod 생존 감시 알림 on/off
    # 브랜치 흐름 — docs/architecture/branch-flow.md
    branch_flow: Optional[bool] = None
    guide_mode: Optional[str] = None      # "factory" / "repo"; "" 이면 비움(= factory)
    pr_rules: Optional[dict] = None       # {"title_template": "...", "body_footer": "..."}; {} 이면 비움
    merge_policy: Optional[str] = None    # "factory" = 검사 초록이면 팩토리가 머지; "" 이면 비움(= 사람)
    required_checks: Optional[List[str]] = None   # 머지 관문 검사 이름; [] 이면 비움(= 보고된 전부)
    codex_routing: Optional[str] = None   # off / heavy / all; "" 이면 비움(= heavy)
    deploy_workflows: Optional[List[str]] = None   # 머지 뒤 추적할 배포 워크플로 파일; [] 이면 비움(추적 안 함)
    prod_workflow: Optional[str] = None   # prod 승격 워크플로 파일; "" 이면 비움


class ProjectResponse(BaseModel):
    id: int
    name: str
    project_type: ProjectType
    repository_url: str
    repository_branch: Optional[str]
    connected_project_id: Optional[int] = None  # 1:1 relationship: mobile <-> API
    db_source_project_id: Optional[int] = None  # admin: 참조할 대상 프로젝트 DB (값 있으면 어드민)
    is_active: bool
    display_order: int
    spec_autoupdate_enabled: bool = False  # 사양서 자동 업데이트 on/off (기본 off)
    prod_health_alert_enabled: bool = False  # prod 생존 감시 알림 on/off (기본 off)
    dev_domain: Optional[str] = None  # Custom dev HTTPS domain ({sub}.dev.jan2s.ai)
    rc_domain: Optional[str] = None   # RC HTTPS domain ({sub}.rc.jan2s.ai)
    detected_stack: Optional[str] = None    # 등록 인테이크가 감지한 스택 (nextjs/python/php/…)
    stack: Optional[str] = None             # 생성 스택 nextjs / ts_spa_api / ts_api (app/core/stacks.py)
    intake_status: Optional[str] = None     # running / deployed / build_failed / needs_migration / error / skipped
    intake_message: Optional[str] = None    # 인테이크 결과 사유
    intake_time: Optional[datetime] = None
    branch_flow: bool = False
    guide_mode: Optional[str] = None
    pr_rules: Optional[dict] = None
    merge_policy: Optional[str] = None
    required_checks: Optional[List[str]] = None
    codex_routing: Optional[str] = None
    deploy_workflows: Optional[List[str]] = None
    prod_workflow: Optional[str] = None
    created_time: datetime
    updated_time: datetime

    class Config:
        from_attributes = True


# Admin Lock Schemas
class AdminLockUpdate(BaseModel):
    executor_type: str  # Changed from ExecutorType for flexibility
    is_locked: bool
    locked_reason: Optional[str] = None


class AdminLockResponse(BaseModel):
    """Response schema for admin locks (file-based storage)."""
    executor_type: str  # Changed from ExecutorType for flexibility
    is_locked: bool
    locked_reason: Optional[str] = None

    class Config:
        from_attributes = True


# Dashboard Stats
class DashboardStats(BaseModel):
    total_tickets: int
    pending_tickets: int
    waiting_tickets: int
    processing_tickets: int
    completed_tickets: int
    failed_tickets: int
    canceled_tickets: int


class ServerUptimeResponse(BaseModel):
    uptime_seconds: float
    uptime_formatted: str
    started_at: Optional[str] = None


# Settings Schema
class SettingsUpdate(BaseModel):
    github_token_fe: Optional[str] = None
    github_token_be: Optional[str] = None
    atlassian_token: Optional[str] = None
    atlassian_email: Optional[str] = None
    atlassian_domain: Optional[str] = None
    figma_token: Optional[str] = None


# Test Generation Schemas
class GenerateTestRequest(BaseModel):
    app_type: str  # "fe" or "be"
    feature_description: str
    test_name: Optional[str] = None  # Auto-generated if not provided


class GenerateTestResponse(BaseModel):
    success: bool
    test_filepath: Optional[str] = None
    test_content: Optional[str] = None
    commit_hash: Optional[str] = None
    commit_url: Optional[str] = None
    error: Optional[str] = None


# Ticket Attachment Schemas
class TicketAttachmentResponse(BaseModel):
    id: int
    ticket_id: int
    original_filename: str
    storage_path: str
    file_size: int
    content_type: str
    width: Optional[int] = None
    height: Optional[int] = None
    is_compressed: bool = False
    url: str
    created_time: datetime

    class Config:
        from_attributes = True


# Project Question Schemas
class ProjectQuestionRequest(BaseModel):
    project_id: int
    question_text: str


class ProjectQuestionResponse(BaseModel):
    id: int
    project_id: int
    project_name: Optional[str] = None
    question_text: str
    answer_text: Optional[str]
    status: ProjectQuestionStatus
    failure_reason: Optional[str]
    attachments: Optional[List[dict]] = None
    output_files: Optional[List[dict]] = None
    rag_sources: Optional[List[dict]] = None
    created_time: datetime
    updated_time: datetime

    class Config:
        from_attributes = True


class PaginatedProjectQuestionResponse(BaseModel):
    items: List[ProjectQuestionResponse]
    total: int
    page: int
    page_size: int
    total_pages: int


# Project Spec (사양서) Schemas
class ProjectSpecGenerateRequest(BaseModel):
    project_id: int
    # v2(화면 단위)에서만 의미가 있다. 직전 결과를 캐시·증분 기준으로 쓰지 않고 전체 인벤토리부터
    # 다시 돈다 — 직전 인벤토리가 불완전했을 때 그 혈통을 끊는 유일한 수단.
    force_full: bool = False
    # 화면 조사 캐시는 두고 플로우·영역 요약(산문 계층)만 다시 만든다 — 게이트/프롬프트를
    # 고쳤을 때 화면 조사 수백 콜을 헛되이 다시 돌리지 않으려는 용도.
    force_artifacts: bool = False
    # force_full 을 직전 조사 결과를 밑천으로 이어서 한다(레이트리밋으로 중단된 전체 조사 재개).
    resume: bool = False


class ProjectSpecSummary(BaseModel):
    """Lightweight metadata for a spec version (used in the version list)."""
    id: int
    project_id: int
    version: int
    status: ProjectSpecStatus
    kind: str = "ticket"          # 'ticket'(v1) | 'screen'(v2 화면 단위)
    ticket_count: Optional[int] = None
    model: Optional[str] = None
    failure_reason: Optional[str] = None
    created_time: datetime
    updated_time: datetime

    class Config:
        from_attributes = True


class ProjectSpecResponse(BaseModel):
    """Full spec version: the synthesized markdown + change-log metadata.

    The change log itself is NOT inlined here (it can be hundreds of entries) —
    only `change_log_total` is sent; entries are fetched paginated/filtered via
    `GET /api/project-specs/{id}/changelog`.
    """
    id: int
    project_id: int
    project_name: Optional[str] = None
    version: int
    status: ProjectSpecStatus
    kind: str = "ticket"          # 'ticket'(v1) | 'screen'(v2 화면 단위)
    spec_markdown: Optional[str] = None
    change_log_total: Optional[int] = None
    ticket_count: Optional[int] = None
    model: Optional[str] = None
    failure_reason: Optional[str] = None
    created_time: datetime
    updated_time: datetime

    class Config:
        from_attributes = True


class ChangelogPage(BaseModel):
    """A page of a spec's ticket-based change log (server-side sliced/filtered)."""
    items: List[dict]
    total: int
    offset: int
    limit: int


# Project Dashboard Schemas
class ProjectDashboardItem(BaseModel):
    project_id: int
    project_name: str
    project_type: str  # web, mobile, api
    status: str  # UI labels in Korean: 개발 중, 테스트 중, 배포 중, 배포 완료, 준비 중
    deploy_url: Optional[str] = None
    last_deploy_time: Optional[datetime] = None  # Last deployment time
    proxy_url: Optional[str] = None  # Proxy URL for web/api projects (https://{sub_domain}.jan2s.ai)
    today_request_count: Optional[int] = None  # Today's request count from proxy_request_stats
    yesterday_request_count: Optional[int] = None  # Yesterday's request count from proxy_request_stats
    is_verified: bool = False                # Browser test verification passed
    db_source_project_id: Optional[int] = None  # admin: 참조 대상 프로젝트 (값 있으면 어드민)
    # 배포 게이트 — 서버가 계산해서 내려준다. 프런트가 status 문자열을 파싱해
    # 판단하던 것을 대체(0티켓 Next.js 예외 등 조건이 늘어나도 서버 한 곳만 고친다).
    can_deploy_dev: bool = False
    can_deploy_rc: bool = False
    can_deploy_prod: bool = False
    ticket_count: int = 0
    detected_stack: Optional[str] = None     # nextjs / python / php / …
    detected_stack_label: Optional[str] = None
    intake_status: Optional[str] = None
    intake_message: Optional[str] = None
    # Dev/RC/Prod deployment status
    dev_status: Optional[str] = None      # "running", "building", "failed", "not_deployed"
    dev_url: Optional[str] = None         # "https://{sub}.dev.jan2s.ai" if dev_domain set, else "http://IP:port"
    dev_domain: Optional[str] = None      # Custom dev HTTPS domain ({sub}.dev.jan2s.ai), if set
    dev_app_uuid: Optional[str] = None
    rc_status: Optional[str] = None       # "running", "building", "failed", "not_deployed"
    rc_url: Optional[str] = None          # "https://{sub}.rc.jan2s.ai" if rc_domain set, else "http://IP:port"
    rc_domain: Optional[str] = None       # RC HTTPS domain ({sub}.rc.jan2s.ai), if set
    rc_app_uuid: Optional[str] = None
    prod_status: Optional[str] = None     # "running", "building", "failed", "not_deployed"
    prod_url: Optional[str] = None        # "https://xxx.domain"
    prod_app_uuid: Optional[str] = None

    class Config:
        from_attributes = True


# API Catalog Schemas
class ApiCatalogCreate(BaseModel):
    service_name: str
    description: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None  # 카탈로그 기본 키 (없으면 사용자가 직접 입력)
    client_id: Optional[str] = None  # OAuth client_id
    client_secret: Optional[str] = None  # OAuth client_secret
    auth_type: Optional[str] = None  # 인증 방식 (bearer, api_key, basic, custom, oauth)
    docs_url: Optional[str] = None  # API 문서 URL
    headers_template: Optional[str] = None  # 요청 헤더 템플릿 (JSON string)
    is_active: bool = True


class ApiCatalogUpdate(BaseModel):
    service_name: Optional[str] = None
    description: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    auth_type: Optional[str] = None
    docs_url: Optional[str] = None
    headers_template: Optional[str] = None
    is_active: Optional[bool] = None


class ApiCatalogResponse(BaseModel):
    id: int
    service_name: str
    description: Optional[str]
    base_url: Optional[str]
    auth_type: Optional[str] = None
    docs_url: Optional[str] = None
    headers_template: Optional[str] = None
    has_api_key: bool  # 공통 API 키 존재 여부 (보안)
    has_oauth_credentials: bool = False  # OAuth client_id + client_secret 존재 여부
    has_credentials: bool = False  # 인증 정보 존재 여부 (API 키 또는 OAuth)
    is_active: bool
    usage_count: int = 0  # 사용 횟수
    created_time: Optional[datetime] = None
    updated_time: Optional[datetime] = None

    class Config:
        from_attributes = True


class ApiCatalogUsageStatsResponse(BaseModel):
    catalog_id: int
    service_name: str
    total_usage: int
    last_used_at: Optional[datetime] = None
    project_usage: List[dict] = []  # [{project_id, project_name, count}, ...]

    class Config:
        from_attributes = True
