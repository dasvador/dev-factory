"""DbMigrationService 안전 가드 테스트 (DB 불필요, 순수 로직)."""
import pytest

from app.services.db_migration_service import DbMigrationService


def test_validate_identifier_accepts_normal_table_names():
    assert DbMigrationService._validate_identifier("users") == "users"
    assert DbMigrationService._validate_identifier("care_records") == "care_records"
    assert DbMigrationService._validate_identifier("m_table2") == "m_table2"


@pytest.mark.parametrize("bad", ["", "users; DROP TABLE x", "a b", "tbl`", "a-b", "a.b"])
def test_validate_identifier_rejects_injection(bad):
    with pytest.raises(ValueError):
        DbMigrationService._validate_identifier(bad)


@pytest.mark.asyncio
@pytest.mark.parametrize("src,dst", [
    ("prod", "dev"),    # 역방향 금지
    ("prod", "prod"),
    ("dev", "dev"),     # 같은 pid dev→dev 는 무의미 → 거부
    ("rc", "prod"),
    ("dev", "rc"),
])
async def test_migrate_direction_guard_rejects_invalid(src, dst):
    """허용 조합(같은 pid dev→prod, 다른 pid dev→dev) 외에는 즉시 거부(연결 전)."""
    with pytest.raises(ValueError, match="허용된 마이그레이션"):
        await DbMigrationService.migrate_table(83, "users", source_env=src, dest_env=dst)


@pytest.mark.asyncio
async def test_migrate_rejects_dev_to_prod_across_projects():
    """dev→prod 는 반드시 같은 프로젝트여야 함(다른 pid로 prod 쓰기 금지)."""
    with pytest.raises(ValueError, match="허용된 마이그레이션"):
        await DbMigrationService.migrate_table(
            83, "users", source_env="dev", dest_env="prod",
            source_project_id=83, dest_project_id=84,
        )


@pytest.mark.asyncio
async def test_migrate_rejects_dev_to_dev_same_project():
    """dev→dev 인데 출처=대상(같은 pid)이면 거부(무의미/오조작 방지)."""
    with pytest.raises(ValueError, match="허용된 마이그레이션"):
        await DbMigrationService.migrate_table(
            83, "users", source_env="dev", dest_env="dev",
            source_project_id=83, dest_project_id=83,
        )
