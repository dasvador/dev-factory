"""Tests for the admin (DB-reference) feature — Phase 1.

어드민 프로젝트는 db_source_project_id 단일 필드로 판정한다:
- 검증 규칙 (자기참조/미존재/어드민대상 거부, 0→None)
- 배포 시 SOURCE_DB_* 추가 주입 (자기 DB는 DB_*=p{id}_db 유지)
"""

import pytest
import pytest_asyncio
from unittest.mock import AsyncMock, patch
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi import HTTPException

from app.models.project import Project, ProjectType
from app.services.coolify_service import coolify_service
from app.services.cd_client_service import CDClient


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        await conn.run_sync(Project.__table__.create)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


# ---------- _validate_db_source ----------

@pytest.mark.asyncio
async def test_validate_db_source_rules(session):
    from app.api.projects import _validate_db_source

    target = Project(name="minnanocare", project_type=ProjectType.web, repository_url="u")
    plain = Project(name="plain", project_type=ProjectType.web, repository_url="u")
    session.add_all([target, plain])
    await session.commit()
    await session.refresh(target)
    await session.refresh(plain)
    # target을 참조하는 어드민 (역방향 체인 테스트용)
    admin_a = Project(name="admin-a", project_type=ProjectType.web,
                      repository_url="u", db_source_project_id=target.id)
    session.add(admin_a)
    await session.commit()
    await session.refresh(admin_a)

    # 0/None → 해제(None)
    assert await _validate_db_source(session, 0) is None
    assert await _validate_db_source(session, None) is None

    # 유효한 대상 → 그대로 반환
    assert await _validate_db_source(session, plain.id) == plain.id

    # 자기 자신 참조 → 400
    with pytest.raises(HTTPException) as e_self:
        await _validate_db_source(session, plain.id, self_id=plain.id)
    assert e_self.value.status_code == 400

    # 미존재 대상 → 404
    with pytest.raises(HTTPException) as e_missing:
        await _validate_db_source(session, 999999)
    assert e_missing.value.status_code == 404

    # 대상이 이미 어드민(정방향 체인) → 400
    with pytest.raises(HTTPException) as e_chain:
        await _validate_db_source(session, admin_a.id)
    assert e_chain.value.status_code == 400

    # 이미 다른 어드민의 참조 대상인 프로젝트를 어드민으로 만들기(역방향 체인) → 400
    with pytest.raises(HTTPException) as e_rev:
        await _validate_db_source(session, plain.id, self_id=target.id)
    assert e_rev.value.status_code == 400


@pytest.mark.asyncio
async def test_delete_blocked_when_referenced_as_db_source(session):
    """참조 대상 프로젝트는 그를 가리키는 어드민이 있으면 삭제 차단(409)."""
    from app.api.projects import delete_project

    target = Project(name="src", project_type=ProjectType.web, repository_url="u")
    session.add(target)
    await session.commit()
    await session.refresh(target)
    admin = Project(name="admin", project_type=ProjectType.web,
                    repository_url="u", db_source_project_id=target.id)
    session.add(admin)
    await session.commit()

    with pytest.raises(HTTPException) as e:
        await delete_project(target.id, db=session)
    assert e.value.status_code == 409


# ---------- set_db_env SOURCE_DB 주입 ----------

_ENV = {"dev": {"DB_HOST": "beta-host", "DB_PORT": "3306", "DB_USER": "u", "DB_PASSWORD": "pw"}}


async def _capture_set_db_env(db_source_project_id, environment="dev", project_id=95):
    """set_db_env를 호출하고 주입된 (key→value)를 캡처해 반환."""
    recorded = {}

    async def fake_set_env_var(app_uuid, key, value):
        recorded[key] = value

    with patch.object(coolify_service, "set_env_var", side_effect=fake_set_env_var), \
         patch.dict(CDClient.ENV_CONFIG, _ENV, clear=False), \
         patch("app.services.rag_ingest_service.is_rag_enabled_for_project",
               new=AsyncMock(return_value=False)):
        await coolify_service.set_db_env(
            "app-uuid", project_id=project_id, environment=environment,
            db_source_project_id=db_source_project_id,
        )
    return recorded


@pytest.mark.asyncio
async def test_set_db_env_injects_source_db_for_admin():
    recorded = await _capture_set_db_env(db_source_project_id=80)
    # 자기 DB는 그대로 p{id}_db
    assert recorded["DB_NAME"] == "p95_db"
    # 관리 대상은 SOURCE_DB_* — dev 환경이므로 호스트/크리덴셜은 beta(env_config)
    assert recorded["SOURCE_DB_NAME"] == "p80_db"
    assert recorded["SOURCE_DB_HOST"] == "beta-host"
    assert recorded["SOURCE_DB_PORT"] == "3306"
    assert recorded["SOURCE_DB_USER"] == "u"
    assert recorded["SOURCE_DB_PASSWORD"] == "pw"


@pytest.mark.asyncio
async def test_set_db_env_clears_source_db_for_normal_project():
    # 일반(또는 강등) 프로젝트는 SOURCE_DB_*를 빈값으로 클리어해 잔존 연결을 무력화한다.
    recorded = await _capture_set_db_env(db_source_project_id=None)
    assert recorded["DB_NAME"] == "p95_db"
    for k in ("SOURCE_DB_HOST", "SOURCE_DB_PORT", "SOURCE_DB_USER",
              "SOURCE_DB_PASSWORD", "SOURCE_DB_NAME"):
        assert recorded[k] == ""
