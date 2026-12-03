"""Project stacks (app/core/stacks.py) — what a new project is built with, which template it
branches from, how "웹 화면 제외" turns SPA + API into API only, and which guides each stack's
tickets get."""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core import stacks
from app.core.repo_defaults import template_for_stack
from app.services.claude_service import ClaudeService  # noqa: F401
from app.services.github_service import strip_web_screens

cs = sys.modules["app.services.claude_service"]


# ------------------------------------------------------------------ the stack itself ----

@pytest.mark.parametrize("ptype, stored, expected", [
    ("web", None, "nextjs"),            # every web project before the column was Next.js
    ("web", "ts_spa_api", "ts_spa_api"),
    ("api", None, "api"),               # an existing repo registered as is: any language
    ("api", "ts_api", "ts_api"),
    ("mobile", None, "flutter"),
    (SimpleNamespace(value="web"), "", "nextjs"),
])
def test_effective_stack(ptype, stored, expected):
    assert stacks.effective_stack(ptype, stored) == expected


@pytest.mark.parametrize("ptype, stack, web_screens, expected", [
    ("web", None, True, ("web", "nextjs")),                 # the old create form: Next.js
    ("web", "nextjs", True, ("web", "nextjs")),
    ("web", "ts_spa_api", True, ("web", "ts_spa_api")),
    ("web", "ts_spa_api", False, ("api", "ts_api")),        # 웹 화면 제외 → API only, type api
    ("api", "ts_spa_api", False, ("api", "ts_api")),
    ("api", "ts_api", True, ("api", "ts_api")),
    ("mobile", None, True, ("mobile", None)),
])
def test_resolve_creation(ptype, stack, web_screens, expected):
    assert stacks.resolve_creation(ptype, stack, web_screens) == expected


@pytest.mark.parametrize("ptype, stack, web_screens", [
    ("web", "nextjs", False),     # 웹 화면 제외 is an SPA + API option only
    ("api", None, True),          # a new api project needs a stack (there is no other api template)
    ("web", "django", True),
    ("mobile", "ts_api", True),
    ("desktop", None, True),      # an unknown type says so (not "a new api project needs a stack")
])
def test_resolve_creation_refuses(ptype, stack, web_screens):
    with pytest.raises(ValueError):
        stacks.resolve_creation(ptype, stack, web_screens)


def test_each_stack_branches_from_its_template():
    env = {}
    assert template_for_stack("nextjs", env).endswith("/project-default")
    assert template_for_stack("ts_spa_api", env).endswith("/project-default-ts")
    assert template_for_stack("ts_api", env).endswith("/project-default-ts")
    assert template_for_stack("ts_api", {"FACTORY_TS_TEMPLATE_REPO_URL": "https://x/y/"}) == "https://x/y"


# ------------------------------------------------------------------ 웹 화면 제외 ----

def _template(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "web" / "src").mkdir(parents=True)
    (repo / "api" / "src").mkdir(parents=True)
    (repo / "web" / "src" / "main.tsx").write_text("x")
    (repo / "package-lock.json").write_text("{}")
    (repo / "package.json").write_text(json.dumps({
        "name": "app", "workspaces": ["api", "web"],
        "scripts": {"build": "npm run build --workspaces --if-present", "start": "node api/dist/server.js",
                    "dev:api": "npm run dev -w api", "dev:web": "npm run dev -w web"}}))
    return repo


def test_strip_web_screens_leaves_an_api_only_repo(tmp_path):
    repo = _template(tmp_path)
    message = strip_web_screens(repo)
    assert "웹 화면" in message
    assert not (repo / "web").exists() and (repo / "api" / "src").exists()
    pkg = json.loads((repo / "package.json").read_text())
    assert pkg["workspaces"] == ["api"]
    assert "dev:web" not in pkg["scripts"] and pkg["scripts"]["start"] == "node api/dist/server.js"
    assert not (repo / "package-lock.json").exists()      # it pinned the web packages: npm ci would refuse


# ------------------------------------------------------------------ guides per stack ----

@pytest.fixture
def service():
    return cs.ClaudeService()


def _guides(service, ptype, stack, text="화면과 API 를 추가"):
    _, names = service.collect_applicable_guides(project_type=ptype, ticket_category="spec",
                                                 ticket_text=text, stack=stack)
    return set(names)


NEXT_ONLY = {"web_dev_guide.md", "social_login_guide.md", "payment_integration_guide.md",
             "openai_vision_guide.md", "batch_jobs_guide.md", "campaign_mail_guide.md"}
# a ticket that trips every keyword-gated Next.js guide
EVERY_KEYWORD = "로그인 결제 이미지 배치 캠페인"


def test_nextjs_keeps_its_guides(service):
    names = _guides(service, "web", None, EVERY_KEYWORD)            # NULL stack = Next.js
    assert NEXT_ONLY <= names and "tech_stack_guide.md" in names
    assert not names & {"ts_api_guide.md", "spa_guide.md"}
    assert _guides(service, "web", "nextjs", EVERY_KEYWORD) == names


def test_spa_api_gets_the_typescript_guides_and_none_of_the_nextjs_ones(service):
    names = _guides(service, "web", "ts_spa_api", EVERY_KEYWORD)
    assert {"ts_api_guide.md", "spa_guide.md", "unit_test_writing_guide.md"} <= names
    assert not names & NEXT_ONLY
    assert "tech_stack_guide.md" not in names          # it says "Web: Next.js by default"
    assert "api_dev_guide.md" not in names             # Python-centric


def test_api_only_gets_the_api_guide_but_no_spa_guide(service):
    names = _guides(service, "api", "ts_api")
    assert "ts_api_guide.md" in names
    assert not names & {"spa_guide.md", "api_dev_guide.md"} and not names & NEXT_ONLY


def test_an_unspecified_api_project_keeps_the_old_api_guide(service):
    names = _guides(service, "api", None)
    assert "api_dev_guide.md" in names and "ts_api_guide.md" not in names


def test_mobile_is_unchanged(service):
    names = _guides(service, "mobile", None)
    assert {"flutter_dev_guide.md", "tech_stack_guide.md"} <= names
    assert not names & {"ts_api_guide.md", "spa_guide.md"}


def test_every_configured_guide_has_its_template():
    root = Path(__file__).resolve().parents[1] / "app" / "prompt_templates"
    cfg = json.loads((root / "guide_config.json").read_text())
    for name in ("ts_api_guide", "spa_guide"):
        assert name in cfg["guides"] and (root / f"{name}.md").is_file()


# ------------------------------------------------------------------ create endpoint ----

class _Result:
    def scalar_one_or_none(self):
        return None


class _Session:
    def __init__(self):
        self.added = []

    async def execute(self, *a, **k):
        return _Result()

    def add(self, obj):
        obj.id = 501
        self.added.append(obj)

    async def commit(self):
        pass

    async def refresh(self, obj):
        pass

    async def delete(self, obj):
        self.added.remove(obj)


def _create(monkeypatch, **form):
    from app.api import projects as api
    calls = {}

    def create_branch(name, template_url=None, prepare=None):
        calls.update(name=name, template_url=template_url, prepare=prepare)
        return True, name, ""

    monkeypatch.setattr(api.github_service, "create_branch_from_template", create_branch)
    monkeypatch.setattr(api.github_service, "verify_branch_exists", lambda **k: True)
    db = _Session()
    args = dict(name="p", project_type="web", repository_url="ignored", repository_branch=None,
                is_active=True, display_order=0, auto_generate=True, db_source_project_id=None,
                documents=None, stack=None, web_screens=True, db=db)
    args.update(form)
    project = asyncio.run(api.create_project(**args))
    return project, calls


def test_create_spa_api_branches_from_the_ts_template(monkeypatch):
    project, calls = _create(monkeypatch, stack="ts_spa_api")
    assert project.stack == "ts_spa_api" and project.project_type.value == "web"
    assert calls["template_url"].endswith("/project-default-ts") and calls["prepare"] is None
    assert project.repository_url == calls["template_url"] and project.repository_branch == "project_501"


def test_create_api_only_strips_the_web_screens(monkeypatch):
    project, calls = _create(monkeypatch, stack="ts_spa_api", web_screens=False)
    assert project.stack == "ts_api" and project.project_type.value == "api"
    assert calls["prepare"] is strip_web_screens


def test_create_without_a_stack_is_the_nextjs_web_app_as_before(monkeypatch):
    project, calls = _create(monkeypatch)
    assert project.stack == "nextjs"
    assert calls["template_url"].endswith("/project-default") and calls["prepare"] is None


def test_create_refuses_a_bad_combination_before_touching_github(monkeypatch):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        _create(monkeypatch, stack="nextjs", web_screens=False)
    assert e.value.status_code == 400


def test_nextjs_only_behaviour_follows_the_stack_not_the_type():
    assert stacks.is_nextjs(SimpleNamespace(project_type="web", stack=None))
    assert stacks.is_nextjs(SimpleNamespace(project_type="web", stack="nextjs"))
    assert not stacks.is_nextjs(SimpleNamespace(project_type="web", stack="ts_spa_api"))
    assert not stacks.is_nextjs(SimpleNamespace(project_type="api", stack=None))


def test_the_stack_may_not_silently_override_the_chosen_type():
    """Review: ('api', 'nextjs') became a web project without a word."""
    with pytest.raises(ValueError):
        stacks.resolve_creation("api", "nextjs", True)
    with pytest.raises(ValueError):
        stacks.resolve_creation("api", "ts_spa_api", True)      # api type = no screens


def test_the_executor_tells_the_guides_and_the_boilerplate_the_stack():
    """Review: dropping the stack argument in ticket_executor failed no test — the guide tests call
    collect_applicable_guides directly. Read the call itself."""
    import ast
    src = (Path(__file__).resolve().parents[1] / "app" / "services" / "ticket_executor.py").read_text()
    tree = ast.parse(src)
    guide_calls = [c for c in ast.walk(tree) if isinstance(c, ast.Call)
                   and getattr(c.func, "attr", None) == "collect_applicable_guides"]
    assert guide_calls and all(any(k.arg == "stack" for k in c.keywords) for c in guide_calls)
    inject = [n for n in ast.walk(tree) if isinstance(n, ast.IfExp)
              and any(getattr(c.func, "attr", None) == "inject_boilerplate" for c in ast.walk(n.body)
                      if isinstance(c, ast.Call))]
    assert inject and "is_nextjs" in ast.unparse(inject[0].test)


def test_design_rules_find_the_spa_tokens(tmp_path):
    from app.services import design_rules_service as d
    css = tmp_path / "web" / "src" / "styles" / "globals.css"
    css.parent.mkdir(parents=True)
    css.write_text(":root { --text-body: 1rem; }")
    found = d.find_tokens_file(str(tmp_path))
    assert found and Path(found).resolve() == css.resolve()


def test_an_unknown_type_is_named_as_such():
    with pytest.raises(ValueError, match="알 수 없는 프로젝트 타입"):
        stacks.resolve_creation("desktop", None, True)
