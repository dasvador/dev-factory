"""팩토리의 이름과 "팩토리 자신" 프로젝트 — Renaissance Factory (2026-10-03).

- 화면·API 문서·프롬프트의 이름은 `app/core/identity.DISPLAY_NAME` 하나다(예전엔 "Jang2su" 와
  "Dev Factory" 가 섞여 있었다).
- 자동 등록이 "팩토리 자체 수정"으로 판정한 티켓은 `FACTORY_PROJECT_ID` 프로젝트로 간다.
  예전엔 이름에 'jang2su' 가 든 프로젝트를 찾고, 없으면(모든 로컬 설치) **사용자가 고른 프로젝트**에
  그 티켓을 만들었다.
"""
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import identity

ROOT = Path(__file__).resolve().parent.parent


def test_factory_project_id_comes_from_the_setting_only():
    assert identity.factory_project_id({}) is None
    assert identity.factory_project_id({"FACTORY_PROJECT_ID": "12"}) == 12
    assert identity.factory_project_id({"FACTORY_PROJECT_ID": "abc"}) is None


def test_every_page_title_and_the_navbar_use_the_display_name():
    pages = list((ROOT / "app/templates").glob("*.html"))
    titled = [p for p in pages if "{% block title %}" in p.read_text(encoding="utf-8")]
    assert len(titled) >= 10
    for page in titled:
        text = page.read_text(encoding="utf-8")
        title = re.search(r"{% block title %}(.*?){% endblock %}", text).group(1)
        assert "Dev Factory" not in title and "Jang2su" not in title, (page.name, title)
        if " - " not in title or "{{" in title:
            continue                                  # a title with no brand part (e.g. project name)
        assert title.endswith(identity.DISPLAY_NAME), (page.name, title)
    base = (ROOT / "app/templates/base.html").read_text(encoding="utf-8")
    assert f"</i>{identity.DISPLAY_NAME}" in base
    for page in pages:
        assert "Jang2su" not in page.read_text(encoding="utf-8"), page.name


def test_the_api_docs_title_and_app_name():
    from app.core.config import settings
    from app.main import app

    assert app.title == identity.DISPLAY_NAME and settings.app_name == identity.DISPLAY_NAME


def test_the_boilerplate_package_name_is_neutral():
    import json

    assert json.loads((ROOT / "scripts/boilerplate/package.json").read_text())["name"] == "project-app"


# ------------------------------------------------------------------ auto-register routing ----

class _Stop(Exception):
    pass


class _SessionMaker:
    def __init__(self, db):
        self._db = db

    def __call__(self):
        return self

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *a):
        return False


def _db(project):
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = project
    scalars = MagicMock()
    scalars.all.return_value = []
    result.scalars.return_value = scalars
    db.execute.return_value = result
    db.added = []
    db.add = lambda obj: db.added.append(obj)
    return db


def _project(pid):
    p = MagicMock()
    p.id = pid
    p.name = "memo-app"
    p.project_type = MagicMock(value="web")
    p.connected_project_id = None
    p.db_source_project_id = None
    return p


async def _run(monkeypatch, *, factory_id, evo_type, project=None):
    from app.api import tickets as tickets_api

    if factory_id is None:
        monkeypatch.delenv("FACTORY_PROJECT_ID", raising=False)
    else:
        monkeypatch.setenv("FACTORY_PROJECT_ID", str(factory_id))
    db = _db(project if project is not None else _project(206))
    generated = []

    async def _gen(text, **kw):
        generated.append(text)
        raise _Stop()

    async def _intent(text, info):
        return {"is_evolution": True, "confidence": 0.95, "evolution_type": evo_type,
                "missing_capability": "결제 가이드", "reasoning": "r"}

    with patch("app.models.async_session_maker", _SessionMaker(db)), \
         patch.object(tickets_api.settings, "ai_primary_provider", "claude"), \
         patch.object(tickets_api.settings, "ai_fallback_provider", ""), \
         patch.object(tickets_api.claude_service, "generate_tickets_from_prompt", _gen), \
         patch.object(tickets_api.claude_service, "classify_evolution_intent", _intent):
        await tickets_api._process_auto_register_background(free_text="대시보드에 차트 추가해줘", project_id=206)
    return db, generated, dict(tickets_api._auto_register_status)


@pytest.mark.asyncio
async def test_a_factory_change_without_a_factory_project_is_not_filed_on_the_users_project(monkeypatch):
    db, generated, status = await _run(monkeypatch, factory_id=None, evo_type="system_only")
    assert db.added == [] and generated == []                   # nothing on project 206
    assert "FACTORY_PROJECT_ID" in status["status_message"]


@pytest.mark.asyncio
async def test_a_factory_change_goes_to_the_configured_factory_project(monkeypatch):
    db, generated, status = await _run(monkeypatch, factory_id=7, evo_type="system_only", project=_project(7))
    [ticket] = db.added
    assert ticket.project_id == 7 and ticket.title.startswith(identity.SYSTEM_TICKET_TAG)
    assert identity.DISPLAY_NAME in ticket.description and "jang2su" not in ticket.description.lower()
    assert generated == []


@pytest.mark.asyncio
async def test_a_factory_project_that_does_not_exist_counts_as_unset(monkeypatch):
    from app.api import tickets as tickets_api

    monkeypatch.setenv("FACTORY_PROJECT_ID", "999")
    db = _db(_project(206))
    calls = {"n": 0}
    real_execute = db.execute

    async def execute(stmt, *a, **k):
        calls["n"] += 1
        res = await real_execute(stmt, *a, **k)
        if "projects.id = " in str(stmt.compile(compile_kwargs={"literal_binds": True})) and "999" in str(
                stmt.compile(compile_kwargs={"literal_binds": True})):
            res = MagicMock()
            res.scalar_one_or_none.return_value = None
        return res

    db.execute = execute

    async def _intent(text, info):
        return {"is_evolution": True, "confidence": 0.95, "evolution_type": "system_only", "reasoning": "r"}

    with patch("app.models.async_session_maker", _SessionMaker(db)), \
         patch.object(tickets_api.settings, "ai_primary_provider", "claude"), \
         patch.object(tickets_api.claude_service, "classify_evolution_intent", _intent):
        await tickets_api._process_auto_register_background(free_text="x", project_id=206)
    assert db.added == []


@pytest.mark.asyncio
async def test_missing_infrastructure_without_a_factory_project_still_files_the_project_ticket(monkeypatch):
    db, generated, _ = await _run(monkeypatch, factory_id=None, evo_type="infrastructure_needed")
    assert generated == ["대시보드에 차트 추가해줘"]               # the project ticket goes ahead
    # (the fake generator fails → the raw-text fallback files it): one ticket, on the user's
    # project, NOT a system ticket and not blocked on one
    [ticket] = db.added
    assert ticket.project_id == 206 and not ticket.title.startswith(identity.SYSTEM_TICKET_TAG)
    assert getattr(ticket, "blocked_by_ticket_id", None) is None


def test_the_capability_prompt_names_the_factory_not_jang2su():
    src = (ROOT / "app/services/claude_service.py").read_text(encoding="utf-8")
    start = src.index('prompt = f"""You are a capability checker')
    block = src[start:src.index('Confidence: 0.9+', start)]
    assert "Renaissance Factory" in block
    # jang2su survives only as a keyword users may still type
    assert [line for line in block.splitlines() if "jang2su" in line] == [
        line for line in block.splitlines() if line.strip().startswith("Keywords:")]
