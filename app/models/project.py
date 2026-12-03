from datetime import datetime
from enum import Enum
from sqlalchemy import Column, Integer, String, Boolean, DateTime, JSON, Enum as SQLEnum
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    """Get current time in KST timezone (naive datetime for SQLite compatibility)"""
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class ProjectType(str, Enum):
    web = "web"  # Web Application
    mobile = "mobile"  # Mobile Application
    api = "api"  # API/Backend


class Project(Base):
    __tablename__ = "projects"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)
    project_type = Column(SQLEnum(ProjectType, native_enum=False), nullable=False)
    repository_url = Column(String(512), nullable=False)
    repository_branch = Column(String(255), nullable=True)
    # what it is built with — nextjs / ts_spa_api / ts_api (app/core/stacks.py). NULL = registered
    # before the column or as an existing repo: read through stacks.effective_stack.
    stack = Column(String(30), nullable=True)
    connected_project_id = Column(Integer, nullable=True)  # 1:1 relationship: mobile <-> API
    db_source_project_id = Column(Integer, nullable=True)  # admin: 이 프로젝트의 DB(p{id}_db)를 SOURCE_DB로 참조한다. 값이 있으면 = 어드민 프로젝트 (단방향)
    rag_collection_keys = Column(JSON, nullable=True)      # 이 프로젝트가 RAG 참조하는 KB 컬렉션 kb_key 리스트(예: ["minnanocare-doc"]). 비면 RAG off. 컬렉션은 프로젝트와 독립(이름 기반)
    is_active = Column(Boolean, default=True)
    display_order = Column(Integer, default=0)
    pipeline_stage = Column(String(30), default="idle")  # idle, spec, design, dev, testing, deploying, deployed
    dev_coolify_app_uuid = Column(String(50), nullable=True)   # Coolify dev app UUID
    rc_coolify_app_uuid = Column(String(50), nullable=True)    # Coolify rc app UUID
    prod_coolify_app_uuid = Column(String(50), nullable=True)  # Coolify prod app UUID
    dev_domain = Column(String(255), nullable=True)            # Custom dev HTTPS domain ({sub}.dev.jan2s.ai), VPN-only via Traefik
    rc_domain = Column(String(255), nullable=True)             # RC HTTPS domain ({sub}.rc.jan2s.ai), VPN-only via dev Traefik
    is_verified = Column(Boolean, default=False)               # Browser test verification passed
    last_browser_test_time = Column(DateTime, nullable=True)   # Last browser test start time
    browser_parse_failures = Column(Integer, nullable=False, default=0)
    browser_parse_alerted = Column(Boolean, nullable=False, default=False)
    last_tested_commit = Column(String(40), nullable=True)     # Commit hash of last successful diff-focused verification
    last_reviewed_commit = Column(String(40), nullable=True)   # Commit hash of last automatic code review (보안/인프라 크리티컬, 커밋당 1회)
    spec_autoupdate_enabled = Column(Boolean, default=False)    # 사양서 자동 업데이트(티켓 완료 시 제자리 갱신) on/off — 기본 off
    # prod 생존 감시 알림(텔레그램) on/off — 기본 off. 전역 스위치는 두지 않는다
    # (스위치가 2단이면 "켰는데 왜 안 오지"가 생긴다). 프로젝트 편집에서 켠다.
    # ⚠️ 꺼져 있는 프로젝트는 prod 가 죽어도 알림이 가지 않는다. prod 를 새로 배포한
    # 프로젝트는 이 스위치를 켜는 것을 롤아웃 절차에 포함할 것.
    prod_health_alert_enabled = Column(Boolean, default=False)
    # 등록 인테이크 (project_intake_service) — 등록된 저장소를 검사한 결과.
    # 티켓 0개인 프로젝트의 dev 배포 허용 여부가 여기서 결정된다.
    detected_stack = Column(String(30), nullable=True)          # nextjs / node / python / java / php / ruby / ...
    intake_status = Column(String(30), nullable=True)           # running / deployed / build_failed / needs_migration / error / skipped
    intake_message = Column(String(2000), nullable=True)        # 사람이 읽는 사유 (UI 노출)
    intake_time = Column(DateTime, nullable=True)               # 마지막 인테이크 시각
    # 브랜치 흐름 (docs/architecture/branch-flow.md) — 켜면 티켓이 기본 브랜치에 push 하지 않고
    # `ticket/{id}` 작업 브랜치 + PR 로 끝난다. 기존 저장소를 그 스택 그대로 등록할 때 쓴다.
    branch_flow = Column(Boolean, nullable=False, default=False, server_default="0")
    # "repo" = 팩토리 가이드·보일러플레이트를 넣지 않고 저장소 자신의 지침(AGENTS.md/CLAUDE.md)을 따른다.
    # 비면 지금까지처럼 팩토리 가이드.
    guide_mode = Column(String(20), nullable=True)
    # PR 제목·본문 규칙: {"title_template": "...{ticket_id}...{title}...", "body_footer": "..."}
    pr_rules = Column(JSON, nullable=True)
    # 2단계(ticket_pr_watch.py): "factory" = 저장소 검사가 모두 초록이면 팩토리가 머지,
    # 그 밖(비움 포함) = 사람이나 저장소 자동 머지를 기다린다
    merge_policy = Column(String(20), nullable=True)
    # 머지 관문으로 볼 PR 검사 이름 목록. 비면 그 PR 에 보고된 모든 검사
    required_checks = Column(JSON, nullable=True)
    # 3단계(codex_phase.py): off / heavy(기본 — 등록 시 opus 로 분류된 티켓만 Codex) / all
    codex_routing = Column(String(10), nullable=True)
    # 5단계: 머지 뒤 결과를 지켜볼 배포 워크플로 파일 이름(예: ["deploy.yml"]). 비면 배포 추적 안 함
    deploy_workflows = Column(JSON, nullable=True)
    # 6단계: prod 승격 때 workflow_dispatch 로 돌릴 운영 배포 워크플로(예: "release.yml"). 비면 승격 없음
    prod_workflow = Column(String(255), nullable=True)
    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    def __repr__(self):
        return f"<Project(id={self.id}, name={self.name}, type={self.project_type})>"
