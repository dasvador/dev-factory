"""TypeScript stacks, phase 3 — the deploy health check proves the DB (API only has no page),
a Flutter app connects to an SPA + API backend, the browser test maps SPA files to screens,
and the nightly code review reads the API's routes early."""
import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.models import ProjectType
from app.services import local_deploy_service as lds
from app.services.code_review_service import _risk_tier

ROOT = Path(__file__).resolve().parents[1]


def test_ts_deploys_are_checked_on_the_db_backed_health_route():
    assert lds.health_url("http://localhost:4001", "ts_api") == "http://localhost:4001/api/health"
    assert lds.health_url("http://localhost:4001", "ts_spa_api") == "http://localhost:4001/api/health"
    assert lds.health_url("http://localhost:4001", None) == "http://localhost:4001"     # Next.js as before


def test_deploy_health_checks_that_url():
    calls = [c for c in ast.walk(ast.parse((ROOT / "app/services/local_deploy_service.py").read_text()))
             if isinstance(c, ast.Call) and getattr(c.func, "attr", None) == "_health_check"]
    assert calls and all("health_url" in ast.unparse(c.args[0]) for c in calls)


@pytest.mark.parametrize("path, tier", [
    ("api/src/routes/todos.ts", 1),       # the TS API's routes — like Next.js src/app/api/
    ("api/src/lib/db.ts", 0),             # db.ts stays tier 0 by name
    ("api/src/lib/auth/csrf.ts", 0),
    ("api/src/lib/mailer.ts", 2),
    ("web/src/lib/api.ts", 2),
    ("web/src/pages/HomePage.tsx", 3),
    ("src/app/api/foo/route.ts", 1),      # Next.js unchanged
    ("src/lib/util.ts", 2),
])
def test_review_order_knows_the_ts_layout(path, tier):
    assert _risk_tier(path) == tier


def test_the_browser_test_prompt_maps_spa_files():
    src = (ROOT / "app/services/browser_test_service.py").read_text()
    assert "web/src/pages/XxxPage.tsx" in src and "web/src/App.tsx" in src and "api/src/routes/" in src


# ------------------------------------------------------------------ Flutter → SPA + API ----

def _p(pid, ptype, stack=None, connected=None):
    return SimpleNamespace(id=pid, project_type=ProjectType(ptype), stack=stack, connected_project_id=connected,
                           name=f"p{pid}", repository_branch=None, repository_url="u", db_source_project_id=None)


class _Result:
    def __init__(self, obj):
        self.obj = obj

    def scalar_one_or_none(self):
        return self.obj


class _Session:
    """update_project's lookups in order: the project, (name check skipped), the connected one,
    then the old / new link targets."""
    def __init__(self, projects):
        self.projects = {p.id: p for p in projects}
        self.queue = []

    async def execute(self, stmt):
        # every lookup here is `select(Project).where(Project.id == X)` — read X off the clause
        crit = stmt.whereclause
        pid = getattr(getattr(crit, "right", None), "value", None)
        return _Result(self.projects.get(pid))

    async def commit(self):
        pass

    async def refresh(self, obj):
        pass


def _update(projects, project_id, connected_id):
    from app.api import projects as api
    from app.api.schemas import ProjectUpdate
    db = _Session(projects)
    return asyncio.run(api.update_project(project_id, ProjectUpdate(connected_project_id=connected_id), db))


def test_a_flutter_app_connects_to_an_spa_api_backend_both_ways():
    mobile, spa = _p(1, "mobile"), _p(2, "web", "ts_spa_api")
    _update([mobile, spa], 1, 2)
    assert mobile.connected_project_id == 2 and spa.connected_project_id == 1


def test_a_flutter_app_does_not_connect_to_a_nextjs_web_app():
    mobile, web = _p(1, "mobile"), _p(3, "web", None)
    with pytest.raises(HTTPException) as e:
        _update([mobile, web], 1, 3)
    assert e.value.status_code == 400


def test_the_backend_side_cannot_rewire_itself():
    spa = _p(2, "web", "ts_spa_api")
    with pytest.raises(HTTPException) as e:
        _update([spa], 2, 1)
    assert e.value.status_code == 400


def test_a_mobile_ticket_sees_its_spa_api_backend_as_its_api():
    src = (ROOT / "app/services/ticket_executor.py").read_text()
    assert '"api" if connected_project and project.project_type == ProjectType.mobile' in src


def test_a_failed_health_check_says_why(monkeypatch, caplog):
    """Review: a TS deploy's /api/health 500 carries the DB error, and the check threw it away."""
    import httpx

    class Resp:
        status_code = 500
        text = '{"ok":false,"error":"Access denied for user"}'

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            return Resp()

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(lds, "HEALTH_CHECK_TIMEOUT", 0.05)
    monkeypatch.setattr(lds, "HEALTH_CHECK_INTERVAL", 0.01)
    with caplog.at_level("WARNING"):
        assert asyncio.run(lds.LocalDeployService()._health_check("http://x/api/health")) is False
    assert "Access denied" in caplog.text and "500" in caplog.text
