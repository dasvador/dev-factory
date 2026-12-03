"""Planner "프로젝트 생성" (spec → project): the stack is chosen there too, and travels to the
projects API exactly as the settings page's create form sends it (app/core/stacks.py)."""
import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import spec_gen

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def spec(tmp_path, monkeypatch):
    d = tmp_path / "spec_1_x"
    d.mkdir()
    (d / "spec_summary.md").write_text("# 메모 앱 기획서\n")
    (d / "dev_summary.md").write_text("## 1. API 명세\n#### `GET` /api/memos\n")

    async def get_spec(spec_id):
        return SimpleNamespace(id=spec_id, output_dir=str(d))
    monkeypatch.setattr(spec_gen.spec_gen_service, "get_spec", get_spec)
    monkeypatch.setattr("app.services.mwb_generator.generate_mwb_file", lambda *a, **k: None)
    monkeypatch.setattr("app.services.mwb_generator.generate_erd_md_file", lambda *a, **k: None)

    sent = []

    class Resp:
        status_code = 201

        def json(self):
            return {"id": 77}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, data=None, files=None):
            sent.append(data)
            return Resp()

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, *a, **k):
            return SimpleNamespace(scalar_one=lambda: SimpleNamespace(project_id=None))

        async def commit(self):
            pass

    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr("app.models.async_session_maker", lambda: Session())
    return sent


def _confirm(**req):
    return asyncio.run(spec_gen.confirm_dev_spec(1, spec_gen.CreateProjectRequest(**req)))


@pytest.mark.parametrize("req, project_type, stack, web_screens, template", [
    ({}, "web", "nextjs", "true", "/project-default"),                     # the old button: Next.js
    ({"project_type": "web", "stack": "ts_spa_api"}, "web", "ts_spa_api", "true", "/project-default-ts"),
    ({"project_type": "api", "stack": "ts_spa_api", "web_screens": False}, "api", "ts_spa_api", "false",
     "/project-default-ts"),                                               # API only
])
def test_the_chosen_stack_reaches_the_projects_api(spec, req, project_type, stack, web_screens, template):
    out = _confirm(**req)
    assert out["success"] and out["project_id"] == 77
    data = spec[0]
    assert data["project_type"] == project_type and data["auto_generate"] == "true"
    assert data.get("stack") == stack and data.get("web_screens") == web_screens
    assert data["repository_url"].endswith(template)


def test_a_bad_combination_is_refused_before_anything_is_generated(spec, tmp_path):
    with pytest.raises(HTTPException) as e:
        _confirm(project_type="web", stack="nextjs", web_screens=False)
    assert e.value.status_code == 400 and not spec
    assert not any(p.name.endswith(".yaml") for p in tmp_path.rglob("*"))    # no api_spec.yaml written


def test_a_spec_makes_one_project_only(spec, tmp_path):
    """Review: a second click made a second project (the name retry turned its 409 into `_2`)."""
    assert _confirm(project_type="web", stack="ts_spa_api")["success"]
    with pytest.raises(HTTPException) as e:
        _confirm(project_type="web", stack="ts_spa_api")
    assert e.value.status_code == 409 and len(spec) == 1


def _page_js():
    html = (ROOT / "app/templates/planner.html").read_text()
    i = html.index("function createProjectRequest(")
    return html[i:html.index("\n}\n", i) + 2], html


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_page_sends_what_the_server_resolves():
    """Run the page's own mapping (review: the grep test passed with it broken) and feed each body
    through the server's rule."""
    from app.core import stacks
    fn, html = _page_js()
    radios = re.findall(r'name="create-stack" id="[^"]+" value="([^"]+)"', html)
    assert radios == ["nextjs", "ts_spa_api", "ts_api", "py_api"]  # no mobile here: it would get Next.js
    script = fn + "\nconsole.log(JSON.stringify(%s.map(createProjectRequest)));" % json.dumps(radios)
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    got = [stacks.resolve_creation(b["project_type"], b.get("stack"), b.get("web_screens", True)) for b in out]
    assert got == [("web", "nextjs"), ("web", "ts_spa_api"), ("api", "ts_api"), ("api", "py_api")]


def test_the_planner_button_opens_the_choice_and_locks_while_creating():
    _, html = _page_js()
    assert 'data-bs-target="#createProjectModal"' in html
    assert "if (creatingProject) return;" in html and "creatingProject = false;" in html
