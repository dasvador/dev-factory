"""Branch flow, step 1 (docs/architecture/branch-flow.md): a ticket of a `branch_flow` project
works on `ticket/{id}` and never pushes the base branch.

The git part runs against a real local bare repository — the claim this whole step rests on is
"main is untouched", and only a real push can show that.
"""
import subprocess
import types

import pytest

from app.services import ticket_branch


def _ticket(tid=101, work_branch=None, title="로그인 버튼 색 변경", description="버튼을 파랗게"):
    return types.SimpleNamespace(id=tid, work_branch=work_branch, title=title, description=description)


def _project(branch_flow=True, guide_mode="repo", url="https://github.com/acme/shop.git",
             branch="main", pr_rules=None):
    return types.SimpleNamespace(branch_flow=branch_flow, guide_mode=guide_mode, repository_url=url,
                                 repository_branch=branch, pr_rules=pr_rules)


# ---------------------------------------------------------------------------
# pure parts
# ---------------------------------------------------------------------------

def test_switches():
    assert ticket_branch.enabled(_project())
    assert not ticket_branch.enabled(_project(branch_flow=False))
    assert not ticket_branch.enabled(types.SimpleNamespace())       # older rows / other callers
    assert ticket_branch.repo_guided(_project(guide_mode=" Repo "))
    assert not ticket_branch.repo_guided(_project(guide_mode=None))
    assert not ticket_branch.repo_guided(_project(guide_mode="factory"))


def test_work_branch_of_prefers_the_recorded_branch():
    assert ticket_branch.work_branch_of(_ticket(7)) == "ticket/7"
    # a fix ticket inherits its parent's branch (step 2) — recorded, so it wins
    assert ticket_branch.work_branch_of(_ticket(8, work_branch="ticket/7")) == "ticket/7"


def test_plan_clone():
    t, p = _ticket(5), _project()
    fresh = ticket_branch.plan_clone(t, p, exists=False)
    assert fresh.clone_branch is None and fresh.create_locally and fresh.work_branch == "ticket/5"
    resumed = ticket_branch.plan_clone(t, p, exists=True)
    assert resumed.clone_branch == "ticket/5" and not resumed.create_locally
    # the remote could not be asked: do not guess (cloning the base would start the work over)
    assert ticket_branch.plan_clone(t, p, exists=None) is None


def test_pr_title_template_and_braces():
    t = _ticket(42, title="{evil} 제목")
    assert ticket_branch.pr_title(t, None) == "[#42] {evil} 제목"
    rules = {"title_template": "P2-05 {title} (#{ticket_id})"}
    assert ticket_branch.pr_title(t, rules) == "P2-05 {evil} 제목 (#42)"


def test_pr_body_has_request_summary_footer_and_marker():
    body = ticket_branch.pr_body(_ticket(42), {"body_footer": "기술 지도: 변경 없음 (화면 문구)"}, "요약 한 줄")
    assert "> 버튼을 파랗게" in body
    assert "요약 한 줄" in body
    assert "기술 지도: 변경 없음 (화면 문구)" in body
    assert body.rstrip().endswith("<!-- ticket: 42 -->")


def test_repo_key_lets_branch_flow_tickets_run_side_by_side():
    from app.services.ticket_executor import TicketExecutor

    p = _project()
    a = types.SimpleNamespace(id=1, project_id=9, project=p, work_branch=None)
    b = types.SimpleNamespace(id=2, project_id=9, project=p, work_branch=None)
    fix = types.SimpleNamespace(id=3, project_id=9, project=p, work_branch="ticket/1")
    assert TicketExecutor._repo_key(a) != TicketExecutor._repo_key(b)
    assert TicketExecutor._repo_key(a) == TicketExecutor._repo_key(fix)   # same branch → serialized

    plain = _project(branch_flow=False)
    c = types.SimpleNamespace(id=4, project_id=10, project=plain, work_branch=None)
    d = types.SimpleNamespace(id=5, project_id=10, project=plain, work_branch=None)
    assert TicketExecutor._repo_key(c) == TicketExecutor._repo_key(d)     # unchanged for others


def test_restart_probe_reads_the_work_branch():
    from app.services.ticket_claim import ABANDONED_UNPUSHED_SQL
    assert "COALESCE(t.work_branch, p.repository_branch)" in ABANDONED_UNPUSHED_SQL


# ---------------------------------------------------------------------------
# real git: the base branch is never pushed
# ---------------------------------------------------------------------------

def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def remote(tmp_path):
    """A bare 'origin' with one commit on main."""
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(bare), str(seed))
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "t")
    (seed / "README.md").write_text("hello\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "init")
    _git(seed, "push", "-q", "origin", "HEAD:main")
    return bare


def _remote_sha(bare, branch):
    out = subprocess.run(["git", "ls-remote", "--heads", str(bare), f"refs/heads/{branch}"],
                         capture_output=True, text=True).stdout.split()
    return out[0] if out else None


def _work(tmp_path, bare, name, clone_branch, create):
    """Clone the way the executor does (shallow, one branch), then make the ticket's change."""
    from app.services.isolated_git_service import isolated_git_service

    d = tmp_path / name
    assert isolated_git_service._clone_repo(str(bare), d, clone_branch or "main")
    if create:
        assert ticket_branch.checkout_work_branch(str(d), "ticket/101")
    _git(d, "config", "user.email", "t@example.com")
    _git(d, "config", "user.name", "t")
    (d / f"{name}.txt").write_text(name)
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", f"[Ticket #101] {name}")
    return d


@pytest.mark.asyncio
async def test_first_run_pushes_the_work_branch_and_leaves_main_alone(tmp_path, remote):
    from app.services.isolated_git_service import isolated_git_service

    main_before = _remote_sha(remote, "main")
    assert ticket_branch.remote_branch_exists(str(remote), "ticket/101") is False

    plan = ticket_branch.plan_clone(_ticket(101), _project(url=str(remote)), exists=False)
    d = _work(tmp_path, remote, "first", plan.clone_branch, plan.create_locally)
    ok, sha, _url, reason = await isolated_git_service.pull_and_push(working_dir=str(d), ticket_id=101)

    assert ok and reason is None
    assert _remote_sha(remote, "ticket/101") == sha
    assert _remote_sha(remote, "main") == main_before, "the base branch must never move"


@pytest.mark.asyncio
async def test_rerun_continues_on_the_pushed_branch(tmp_path, remote):
    from app.services.isolated_git_service import isolated_git_service

    main_before = _remote_sha(remote, "main")
    d1 = _work(tmp_path, remote, "first", None, True)
    ok, first_sha, _u, _r = await isolated_git_service.pull_and_push(working_dir=str(d1), ticket_id=101)
    assert ok

    # second run (re-registered, or a fix ticket on the same branch): the branch exists → clone it
    exists = ticket_branch.remote_branch_exists(str(remote), "ticket/101")
    plan = ticket_branch.plan_clone(_ticket(101, work_branch="ticket/101"), _project(url=str(remote)), exists)
    assert plan.clone_branch == "ticket/101" and not plan.create_locally
    d2 = _work(tmp_path, remote, "second", plan.clone_branch, plan.create_locally)
    ok, second_sha, _u, _r = await isolated_git_service.pull_and_push(working_dir=str(d2), ticket_id=101)

    assert ok
    assert _remote_sha(remote, "ticket/101") == second_sha
    assert _git(d2, "rev-parse", "HEAD~1") == first_sha          # on top of the first run, not beside it
    assert _remote_sha(remote, "main") == main_before


# ---------------------------------------------------------------------------
# publish: work branch recorded after the push, PR against the base
# ---------------------------------------------------------------------------

@pytest.fixture
def recorded(monkeypatch):
    """record_work_branch writes the tickets table — never the real local DB from a test."""
    calls = []

    async def fake(ticket_id, branch):
        calls.append((ticket_id, branch))

    monkeypatch.setattr(ticket_branch, "record_work_branch", fake)
    return calls


@pytest.mark.asyncio
async def test_publish_records_the_branch_and_skips_pr_off_github(tmp_path, remote, recorded):
    from app.services.ticket_executor import TicketExecutor

    d = _work(tmp_path, remote, "first", None, True)
    t = _ticket(101)
    ok, sha, url, reason = await TicketExecutor._publish_commit(
        is_factory=False, working_dir=str(d), ticket=t, project=_project(url=str(remote)),
        review=None, self_commit=False, summary="요약")
    assert ok and reason is None and sha
    assert t.work_branch == "ticket/101"
    assert recorded == [(101, "ticket/101")]     # durable right after the push, before the PR call
    assert url is None                           # a local remote has no PR to open


@pytest.mark.asyncio
async def test_publish_without_gh_fails_as_pr_failure_not_a_crash(tmp_path, remote, recorded, monkeypatch):
    """Review 2026-12-04: no `gh` on PATH raised FileNotFoundError after the push → generic system
    error, no failure kind → hourly full re-run. Now it is ticket_pr_failed, branch recorded."""
    from app.services import factory_pr
    from app.services.isolated_git_service import isolated_git_service
    from app.services.ticket_executor import TicketExecutor, _NO_AUTO_RETRY_FAILURE_KINDS

    monkeypatch.setattr(isolated_git_service, "get_github_repo_info", lambda wd: ("acme", "shop"))

    async def no_gh(*a, **k):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(factory_pr, "_run", no_gh)
    monkeypatch.setattr(factory_pr, "_open_pr_url", no_gh)
    d = _work(tmp_path, remote, "first", None, True)
    t = _ticket(101)
    ok, sha, _url, reason = await TicketExecutor._publish_commit(
        is_factory=False, working_dir=str(d), ticket=t, project=_project(url=str(remote)),
        review=None, self_commit=False)
    assert not ok and sha and reason == ticket_branch.FAILED
    assert recorded == [(101, "ticket/101")]
    assert ticket_branch.FAILED in _NO_AUTO_RETRY_FAILURE_KINDS   # not replayed every hour


@pytest.mark.asyncio
async def test_publish_plain_project_does_not_touch_work_branch(tmp_path, remote, recorded):
    from app.services.ticket_executor import TicketExecutor

    d = tmp_path / "plain"
    _git(tmp_path, "clone", "-q", str(remote), str(d))
    _git(d, "config", "user.email", "t@example.com")
    _git(d, "config", "user.name", "t")
    (d / "x.txt").write_text("x")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "[Ticket #5] x")
    t = _ticket(5)
    ok, sha, _url, _r = await TicketExecutor._publish_commit(
        is_factory=False, working_dir=str(d), ticket=t, project=_project(branch_flow=False, url=str(remote)),
        review=None, self_commit=False)
    assert ok and t.work_branch is None and recorded == []
    assert _remote_sha(remote, "main") == sha    # today's behaviour for ordinary projects


@pytest.mark.asyncio
async def test_ensure_pr_opens_against_the_base(monkeypatch, tmp_path):
    from app.services import factory_pr
    from app.services.isolated_git_service import isolated_git_service

    monkeypatch.setattr(isolated_git_service, "get_github_repo_info", lambda wd: ("acme", "shop"))
    calls = []

    async def fake_open(repo, branch, cwd):
        return None

    async def fake_run(cmd, cwd, stdin=None, timeout=180):
        calls.append((cmd, stdin))
        return 0, "https://github.com/acme/shop/pull/7\n", ""

    monkeypatch.setattr(factory_pr, "_open_pr_url", fake_open)
    monkeypatch.setattr(factory_pr, "_run", fake_run)

    ok, url, _ = await ticket_branch.ensure_pr(
        working_dir=str(tmp_path), ticket=_ticket(101), project=_project(pr_rules={"body_footer": "기술 지도: 변경 없음"}),
        summary="요약")
    assert ok and url == "https://github.com/acme/shop/pull/7"
    cmd, body = calls[0]
    assert cmd[:3] == ["gh", "pr", "create"]
    assert cmd[cmd.index("--base") + 1] == "main"
    assert cmd[cmd.index("--head") + 1] == "ticket/101"
    assert "기술 지도: 변경 없음" in body


@pytest.mark.asyncio
async def test_ensure_pr_reuses_an_open_pr(monkeypatch, tmp_path):
    from app.services import factory_pr
    from app.services.isolated_git_service import isolated_git_service

    monkeypatch.setattr(isolated_git_service, "get_github_repo_info", lambda wd: ("acme", "shop"))

    async def fake_open(repo, branch, cwd):
        return "https://github.com/acme/shop/pull/3"

    async def boom(*a, **k):
        raise AssertionError("must not create a second PR")

    monkeypatch.setattr(factory_pr, "_open_pr_url", fake_open)
    monkeypatch.setattr(factory_pr, "_run", boom)
    ok, url, _ = await ticket_branch.ensure_pr(
        working_dir=str(tmp_path), ticket=_ticket(101), project=_project(), summary=None)
    assert ok and url.endswith("/pull/3")


# ---------------------------------------------------------------------------
# prompt: a repo-guided project gets the repository's rules, not the factory's
# ---------------------------------------------------------------------------

async def _prompt(monkeypatch, tmp_path, repo_guided):
    from app.services.claude_service import ClaudeService

    captured = {}

    async def fake_phase(self, **kwargs):
        captured["prompt"] = kwargs.get("prompt", "")
        return types.SimpleNamespace(status="success", output_text="done", raw_output_text="",
                                     marker_payload=None, session_id="t", failure_reason=None,
                                     exit_code=0, timed_out=False, idle_timed_out=False)

    monkeypatch.setattr(ClaudeService, "_run_execute_phase", fake_phase)
    monkeypatch.setattr("app.services.sdk_phase.memory_tools_enabled", lambda *a, **k: False)
    monkeypatch.setattr("app.services.lesson_service.read_enabled", lambda *a, **k: False)
    await ClaudeService().execute_ticket(
        ticket_title="배너 문구", ticket_description="문구 수정", ticket_type="web",
        working_directory=str(tmp_path), ticket_id=101, project_id=None,
        guides="FACTORY-GUIDE-TEXT", repo_guided=repo_guided)
    return captured["prompt"]


@pytest.mark.asyncio
async def test_repo_guided_prompt_uses_the_repository_rules(monkeypatch, tmp_path):
    prompt = await _prompt(monkeypatch, tmp_path, repo_guided=True)
    assert "repository-guided project" in prompt
    assert "AGENTS.md" in prompt
    assert "FACTORY-GUIDE-TEXT" not in prompt
    assert "Basic Work Instructions" not in prompt        # the factory's base template


@pytest.mark.asyncio
async def test_factory_prompt_unchanged_by_default(monkeypatch, tmp_path):
    monkeypatch.setattr("app.services.first_ticket_build_gate.build_first_ticket_build_gate_section",
                        lambda *a, **k: _empty())
    prompt = await _prompt(monkeypatch, tmp_path, repo_guided=False)
    assert "FACTORY-GUIDE-TEXT" in prompt
    assert "Basic Work Instructions" in prompt
    assert "repository-guided project" not in prompt


async def _empty():
    return ""


def test_guide_mode_validation():
    from fastapi import HTTPException
    from app.api.projects import _valid_guide_mode

    assert _valid_guide_mode(None) is None
    assert _valid_guide_mode("  ") is None
    assert _valid_guide_mode("REPO") == "repo"
    with pytest.raises(HTTPException):
        _valid_guide_mode("anything")


def test_plan_clone_refuses_a_work_branch_that_is_the_base():
    assert ticket_branch.plan_clone(_ticket(1, work_branch="main"), _project(branch="main"), exists=True) is None


def test_validate_pr_rules():
    assert ticket_branch.validate_pr_rules(None) is None
    assert ticket_branch.validate_pr_rules({}) is None
    ok = {"title_template": "P2 {title}", "body_footer": "기술 지도: 변경 없음"}
    assert ticket_branch.validate_pr_rules(ok) == ok
    for bad in ({"title_template": 123}, {"nope": "x"}, ["x"], {"body_footer": "x" * 1001}):
        with pytest.raises(ValueError):
            ticket_branch.validate_pr_rules(bad)
    # a row written before validation must not crash the publish
    assert ticket_branch.pr_title(_ticket(3, title="t"), {"title_template": 123}) == "[#3] t"


@pytest.mark.asyncio
async def test_resumed_branch_head_is_not_this_runs_self_commit(tmp_path, remote):
    """Review 2026-12-04: cloning an existing work branch puts the previous run's `[Ticket #N]`
    commit at HEAD; with no change this run, it was adopted as an AI self-commit → COMPLETED
    without the no-change checks."""
    from app.services.isolated_git_service import isolated_git_service

    d1 = _work(tmp_path, remote, "first", None, True)
    ok, first_sha, _u, _r = await isolated_git_service.pull_and_push(working_dir=str(d1), ticket_id=101)
    assert ok
    d2 = tmp_path / "rerun"
    assert isolated_git_service._clone_repo(str(remote), d2, "ticket/101")   # this run changes nothing
    assert isolated_git_service.detect_ticket_self_commit(str(d2), 101, since_clone_only=True) is None
    # without the flag (ordinary projects, unchanged) the old marker search still sees it
    assert isolated_git_service.detect_ticket_self_commit(str(d2), 101) == first_sha
    # a commit the model makes in THIS run is still found
    _git(d2, "config", "user.email", "t@example.com")
    _git(d2, "config", "user.name", "t")
    (d2 / "more.txt").write_text("m")
    _git(d2, "add", "-A")
    _git(d2, "commit", "-q", "-m", "[Ticket #101] more")
    assert isolated_git_service.detect_ticket_self_commit(str(d2), 101, since_clone_only=True) == _git(d2, "rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_repo_guided_data_attachment_note_has_no_factory_recipe(monkeypatch, tmp_path):
    from app.services.claude_service import ClaudeService

    captured = {}

    async def fake_phase(self, **kwargs):
        captured["prompt"] = kwargs.get("prompt", "")
        return types.SimpleNamespace(status="success", output_text="done", raw_output_text="",
                                     marker_payload=None, session_id="t", failure_reason=None,
                                     exit_code=0, timed_out=False, idle_timed_out=False)

    monkeypatch.setattr(ClaudeService, "_run_execute_phase", fake_phase)
    monkeypatch.setattr("app.services.sdk_phase.memory_tools_enabled", lambda *a, **k: False)
    monkeypatch.setattr("app.services.lesson_service.read_enabled", lambda *a, **k: False)
    await ClaudeService().execute_ticket(
        ticket_title="상품 목록", ticket_description="첨부 데이터 반영", ticket_type="web",
        working_directory=str(tmp_path), ticket_id=101, project_id=None, repo_guided=True,
        attachments=[{"filename": "items.csv", "path": str(tmp_path / "items.csv")}])
    p = captured["prompt"]
    assert "items.csv" in p
    assert "_doInit" not in p and "web_dev_guide" not in p
