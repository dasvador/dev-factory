from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import AsyncAdaptedQueuePool

from app.core.config import settings


# MySQL engine with connection pooling
engine = create_async_engine(
    settings.database_url,
    echo=settings.debug,
    pool_size=10,  # Number of connections to maintain in the pool
    max_overflow=20,  # Allow up to 20 additional connections beyond pool_size
    pool_pre_ping=True,  # Verify connections before using them
    pool_recycle=3600,  # Recycle connections after 1 hour to avoid timeout issues
    poolclass=AsyncAdaptedQueuePool,  # Use connection pooling for better performance
)

async_session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


async def get_db():
    async with async_session_maker() as session:
        try:
            yield session
        finally:
            await session.close()


import logging

logger = logging.getLogger(__name__)

# 모델에 컬럼이 추가돼도 create_all은 기존 테이블을 ALTER하지 않으므로, 신규 컬럼을
# 기동 시 멱등하게 보강한다. MySQL은 ADD COLUMN IF NOT EXISTS를 지원하지 않아
# information_schema로 존재 여부를 먼저 확인한다. (table, column, column_ddl)
_COLUMN_MIGRATIONS = [
    ("tickets", "request_text", "MEDIUMTEXT NULL"),
    ("tickets", "request_source", "VARCHAR(16) NULL"),
    ("tickets", "acceptance_criteria", "JSON NULL"),
    ("tickets", "acceptance_verdict", "JSON NULL"),
    ("ps_products", "plan_key", "VARCHAR(40) NULL"),
    ("ps_products", "level", "INT NOT NULL DEFAULT 1"),
    ("project_questions", "output_files", "JSON NULL"),
    ("project_questions", "rag_sources", "JSON NULL"),
    ("conversation_messages", "rag_sources", "JSON NULL"),
    ("conversation_messages", "output_files", "JSON NULL"),
    ("ps_project_settings", "cron_secret", "VARCHAR(64) NULL"),
    ("conversations", "summary", "TEXT NULL"),
    ("conversations", "summarized_upto_id", "INT NOT NULL DEFAULT 0"),
    ("projects", "db_source_project_id", "INT NULL"),
    ("projects", "rag_collection_keys", "JSON NULL"),
    ("projects", "last_reviewed_commit", "VARCHAR(40) NULL"),
    ("projects", "browser_parse_failures", "INT NOT NULL DEFAULT 0"),
    ("projects", "browser_parse_alerted", "TINYINT(1) NOT NULL DEFAULT 0"),
    ("projects", "spec_autoupdate_enabled", "TINYINT(1) NOT NULL DEFAULT 0"),
    ("projects", "prod_health_alert_enabled", "TINYINT(1) NOT NULL DEFAULT 0"),
    ("projects", "detected_stack", "VARCHAR(30) NULL"),
    ("projects", "stack", "VARCHAR(30) NULL"),     # nextjs / ts_spa_api / ts_api — app/core/stacks.py
    ("projects", "intake_status", "VARCHAR(30) NULL"),
    ("projects", "intake_message", "VARCHAR(2000) NULL"),
    ("projects", "intake_time", "DATETIME NULL"),
    # 브랜치 흐름 — docs/architecture/branch-flow.md
    ("projects", "branch_flow", "TINYINT(1) NOT NULL DEFAULT 0"),
    ("projects", "guide_mode", "VARCHAR(20) NULL"),
    ("projects", "pr_rules", "JSON NULL"),
    ("tickets", "work_branch", "VARCHAR(255) NULL"),
    ("tickets", "pr_state", "VARCHAR(20) NULL"),
    ("tickets", "pr_handled_sha", "VARCHAR(40) NULL"),
    ("projects", "merge_policy", "VARCHAR(20) NULL"),
    ("projects", "required_checks", "JSON NULL"),
    ("projects", "codex_routing", "VARCHAR(10) NULL"),
    ("tickets", "engine", "VARCHAR(10) NULL"),
    ("tickets", "merged_sha", "VARCHAR(40) NULL"),
    ("tickets", "merged_at", "DATETIME NULL"),
    ("tickets", "deploy_state", "VARCHAR(20) NULL"),
    ("projects", "deploy_workflows", "JSON NULL"),
    ("projects", "prod_workflow", "VARCHAR(255) NULL"),
    ("project_specs", "source_hash", "VARCHAR(64) NULL"),
    # spec v2(화면 단위) — 렌더 입력 스냅샷 + 조사 커밋 + v1/v2 구분
    ("project_specs", "source_data", "JSON NULL"),
    ("project_specs", "last_surveyed_commit", "VARCHAR(40) NULL"),
    ("project_specs", "kind", "VARCHAR(20) NOT NULL DEFAULT 'ticket'"),
    ("ps_mail_accounts", "resend_api_key", "VARCHAR(512) NULL"),
    ("ps_mail_accounts", "campaign_from", "VARCHAR(255) NULL"),
    ("ps_mail_accounts", "campaign_sender_address", "VARCHAR(255) NULL"),
    ("ps_mail_accounts", "campaign_inquiry_contact", "VARCHAR(255) NULL"),
    ("ci_test_request", "executor_owner", "VARCHAR(64) NULL"),
    ("ci_test_request", "lease_expires_at", "DATETIME NULL"),
    ("tickets", "executor_owner", "VARCHAR(64) NULL"),
    ("tickets", "lease_expires_at", "DATETIME NULL"),
    ("tickets", "claimed_at", "DATETIME NULL"),
    ("tickets", "model_finished_at", "DATETIME NULL"),
    ("tickets", "run_generation", "INT NOT NULL DEFAULT 0"),
    ("tickets", "failure_kind", "VARCHAR(40) NULL"),
    ("tickets", "fix_verify_attempts", "INT NOT NULL DEFAULT 0"),
    # lessons step 2 — the source ticket's words, for retrieval (docs/architecture/lessons.md)
    ("lessons", "source_title", "VARCHAR(300) NULL"),
    ("lessons", "source_excerpt", "TEXT NULL"),
    ("lessons", "merged_into", "INT NULL"),                       # step 3a merge batch
    ("lessons", "archive_reason", "VARCHAR(16) NULL"),             # step 3b archive batch
    ("lessons", "promotion_key", "VARCHAR(64) NULL"),              # step 3c stack promotion
]


# 기존 컬럼의 **타입을 넓히는** 마이그레이션 (_COLUMN_MIGRATIONS는 추가 전용이라 못 한다).
# (table, column, 기대 DATA_TYPE(소문자), MODIFY DDL)
_COLUMN_TYPE_MIGRATIONS = [
    # 사양서 본문은 일본어·한국어가 대부분이고 MySQL TEXT의 한계는 65,535 **바이트**
    # (문자 수가 아니다 — 3바이트 문자면 약 21,845자). 실제로 프로젝트 80의 사양서가
    # 65,530바이트까지 차올랐고, 비엄격 모드인 alpha는 초과분을 **조용히 잘라** 저장해
    # 개발·운영 부록 꼬리가 유실됐다(엄격 모드인 로컬에서는 1406 에러로 생성 실패).
    # MEDIUMTEXT(16MB)로 넓힌다.
    ("project_specs", "spec_markdown", "mediumtext", "MEDIUMTEXT NULL"),
]


async def _ensure_column_types(conn):
    for table, column, want_type, ddl in _COLUMN_TYPE_MIGRATIONS:
        try:
            current = (
                await conn.exec_driver_sql(
                    "SELECT DATA_TYPE FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s",
                    (table, column),
                )
            ).scalar()
            if current and current.lower() != want_type:
                await conn.exec_driver_sql(
                    f"ALTER TABLE {table} MODIFY COLUMN `{column}` {ddl}"
                )
                logger.info("Widened column type: %s.%s %s → %s", table, column, current, want_type)
        except Exception as e:  # noqa: BLE001 — 마이그레이션 실패가 전체 기동을 막지 않게 한다
            logger.warning("Column type migration skipped for %s.%s: %s", table, column, e)


async def _ensure_columns(conn):
    for table, column, ddl in _COLUMN_MIGRATIONS:
        try:
            exists = (
                await conn.exec_driver_sql(
                    "SELECT COUNT(*) FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s",
                    (table, column),
                )
            ).scalar()
            if not exists:
                await conn.exec_driver_sql(
                    f"ALTER TABLE {table} ADD COLUMN `{column}` {ddl}"
                )
                logger.info("Applied column migration: %s.%s", table, column)
        except Exception as e:  # noqa: BLE001 — 마이그레이션 실패가 전체 기동을 막지 않게 한다
            logger.warning("Column migration skipped for %s.%s: %s", table, column, e)


# 네이티브 MySQL ENUM 컬럼에 새 멤버가 추가되면(예: 새 TicketStatus/TicketCategory)
# 기존 테이블 정의를 멱등하게 넓힌다. create_all은 ENUM 값 변경을 반영하지 않는다.
#
# 중요: SQLAlchemy의 기본 Enum 매핑은 멤버의 **이름**(대문자, 예: 'SPEC'/'REGISTERED')을
# DB에 저장하고 그 이름으로 다시 조회한다(.value 소문자가 아님). MySQL ENUM은 내부적으로
# 인덱스로 저장하므로, 소문자 .value로 MODIFY하면 기존 행의 라벨이 소문자로 바뀌어 조회 시
# LookupError가 난다. 따라서 ENUM 정의는 반드시 멤버 **이름**으로 맞춘다.
# (table, column, enum 클래스명, nullability)
_ENUM_MIGRATIONS = [
    ("tickets", "status", "TicketStatus", "NOT NULL"),
    ("tickets", "category", "TicketCategory", "NULL"),
]


async def _ensure_enum_values(conn):
    from app.models.ticket import TicketStatus, TicketCategory  # local import: avoid circular
    enum_map = {"TicketStatus": TicketStatus, "TicketCategory": TicketCategory}
    for table, column, enum_name, nullability in _ENUM_MIGRATIONS:
        try:
            names = [m.name for m in enum_map[enum_name]]  # SQLAlchemy stores by NAME
            row = (
                await conn.exec_driver_sql(
                    "SELECT COLUMN_TYPE FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s",
                    (table, column),
                )
            ).first()
            if not row:
                continue
            col_type = row[0] or ""  # e.g. "enum('SPEC','BUG')" — compare case-sensitively
            missing = [n for n in names if f"'{n}'" not in col_type]
            if not missing:
                continue
            enum_def = ", ".join(f"'{n}'" for n in names)
            await conn.exec_driver_sql(
                f"ALTER TABLE {table} MODIFY COLUMN `{column}` ENUM({enum_def}) {nullability}"
            )
            logger.info("Widened ENUM %s.%s with members: %s", table, column, missing)
        except Exception as e:  # noqa: BLE001 — 마이그레이션 실패가 전체 기동을 막지 않게 한다
            logger.warning("ENUM migration skipped for %s.%s: %s", table, column, e)


# 멱등 데이터 마이그레이션. 환경 용어를 배포 사다리(dev→rc→prod)에 맞춰 'staging'→'rc'로 통일.
# environment는 varchar라 스키마 변경 없이 값만 갱신한다(배치 테이블은 dev/prod뿐이라 대상 아님).
_DATA_MIGRATIONS = [
    "UPDATE ps_project_settings SET environment='rc' WHERE environment='staging'",
    "UPDATE ps_payment_accounts SET environment='rc' WHERE environment='staging'",
    "UPDATE ps_oauth_clients SET environment='rc' WHERE environment='staging'",
    "UPDATE ps_mail_accounts SET environment='rc' WHERE environment='staging'",
    "UPDATE ps_products SET environment='rc' WHERE environment='staging'",
    "UPDATE ps_audit_logs SET environment='rc' WHERE environment='staging'",
]


async def _ensure_data_migrations(conn):
    for sql in _DATA_MIGRATIONS:
        try:
            result = await conn.exec_driver_sql(sql)
            if getattr(result, "rowcount", 0):
                logger.info("Applied data migration (%s rows): %s", result.rowcount, sql)
        except Exception as e:  # noqa: BLE001 — 마이그레이션 실패가 전체 기동을 막지 않게 한다
            logger.warning("Data migration skipped: %s — %s", sql, e)


async def init_db():
    async with engine.begin() as conn:
        # Create all tables (if not exists)
        await conn.run_sync(Base.metadata.create_all)
        # Incremental column additions for existing tables
        await _ensure_columns(conn)
        # Widen existing column types (e.g. TEXT → MEDIUMTEXT for the spec body)
        await _ensure_column_types(conn)
        # Widen native ENUM columns for newly added enum values
        await _ensure_enum_values(conn)
        # Idempotent data fixes (e.g. staging→rc env rename)
        await _ensure_data_migrations(conn)
