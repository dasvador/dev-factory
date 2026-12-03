"""A factory ticket ends at a PR — never on the branch the server runs.

Real git (a bare "remote" + a ticket clone) and a fake `gh` on PATH that records its calls.
"""
import asyncio
import os
import stat
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.core.identity import is_factory_project
from app.services import factory_pr
from app.services.isolated_git_service import isolated_git_service


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


FAKE_GH = """#!/bin/sh
echo "$@" >> "$GH_LOG"
case "$1 $2" in
  "pr list") [ -f "$GH_EXISTING" ] && cat "$GH_EXISTING"; exit 0 ;;
  "pr create") cat > "$GH_BODY"; [ -n "$GH_FAIL" ] && exit 1; echo "https://github.com/acme/factory/pull/42"; exit 0 ;;
esac
exit 1
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(remote), str(seed)], check=True, capture_output=True)
    for args in (["config", "user.email", "t@t"], ["config", "user.name", "t"],
                 ["commit", "-q", "--allow-empty", "-m", "base"], ["push", "-q", "origin", "HEAD:main"]):
        _git(seed, *args)
    work = tmp_path / "ticket"
    subprocess.run(["git", "clone", "-q", "--branch", "main", str(remote), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.email", "t@t")
    _git(work, "config", "user.name", "t")
    (work / "fix.py").write_text("x = 1\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "[Ticket #77] fix")

    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GH_LOG", str(tmp_path / "gh.log"))
    monkeypatch.setenv("GH_BODY", str(tmp_path / "gh.body"))
    monkeypatch.setenv("GH_EXISTING", str(tmp_path / "existing"))
    monkeypatch.setattr(isolated_git_service, "get_github_repo_info", lambda wd: ("acme", "factory"))
    return SimpleNamespace(remote=str(remote), work=str(work), tmp=tmp_path,
                           head=_git(work, "rev-parse", "HEAD"), base=_git(seed, "rev-parse", "HEAD"))


def _ticket():
    return SimpleNamespace(id=77, title="팩토리 수정", description="무엇을 고친다")


def _publish(env, **kw):
    kw.setdefault("review", None)
    kw.setdefault("self_commit", False)
    return asyncio.run(factory_pr.publish_factory_pr(
        working_dir=env.work, ticket=_ticket(), base_branch="main", **kw))


def _remote_ref(env, ref):
    out = subprocess.run(["git", "rev-parse", "--verify", "--quiet", ref], cwd=env.remote,
                         capture_output=True, text=True)
    return out.stdout.strip() or None


def _gh_calls(env):
    log = env.tmp / "gh.log"
    return log.read_text().splitlines() if log.exists() else []


def test_the_change_goes_to_its_own_branch_and_a_pr_never_onto_main(env):
    ok, sha, url, err = _publish(env)
    assert (ok, sha, url, err) == (True, env.head, "https://github.com/acme/factory/pull/42", None)
    assert _remote_ref(env, "refs/heads/main") == env.base          # 🔴 the running branch is untouched
    assert _remote_ref(env, "refs/heads/factory/t77") == env.head
    create = [c for c in _gh_calls(env) if c.startswith("pr create")]
    assert len(create) == 1
    assert "--base main --head factory/t77" in create[0] and "-R acme/factory" in create[0]
    body = (env.tmp / "gh.body").read_text()
    assert "#77" in body and "무엇을 고친다" in body


def test_the_review_verdict_is_in_the_pr_so_a_rejection_is_not_silent(env):
    review = SimpleNamespace(approved=False, attempts=2, rejection_history=[["SQL 주입 위험"]])
    _publish(env, review=review)
    body = (env.tmp / "gh.body").read_text()
    assert "반려" in body and "SQL 주입 위험" in body


def test_a_rerun_updates_the_open_pr_instead_of_opening_another(env):
    (env.tmp / "existing").write_text("https://github.com/acme/factory/pull/9\n")
    ok, _, url, _ = _publish(env)
    assert ok and url == "https://github.com/acme/factory/pull/9"
    assert not [c for c in _gh_calls(env) if c.startswith("pr create")]
    assert _remote_ref(env, "refs/heads/factory/t77") == env.head


def test_a_failed_pr_create_fails_the_ticket_and_leaves_main_alone(env, monkeypatch):
    monkeypatch.setenv("GH_FAIL", "1")
    ok, sha, url, err = _publish(env)
    assert (ok, url, err) == (False, None, factory_pr.FAILED)
    assert sha == env.head
    assert _remote_ref(env, "refs/heads/main") == env.base


def test_a_failed_push_fails_without_a_pr(env):
    _git(env.work, "remote", "set-url", "origin", str(env.tmp / "missing.git"))
    ok, _, url, err = _publish(env)
    assert (ok, url, err) == (False, None, factory_pr.FAILED)
    assert not [c for c in _gh_calls(env) if c.startswith("pr create")]


def test_a_model_that_pushed_main_itself_is_reported_not_dressed_up_as_a_pr(env):
    _git(env.work, "push", "-q", "origin", "HEAD:main")          # the model ran git push
    with patch.object(factory_pr, "_alert", AsyncMock()) as alert:
        ok, sha, url, err = _publish(env, self_commit=True)
    assert ok and err is None and url.endswith(f"/commit/{env.head}")
    alert.assert_awaited_once()
    assert "PR 게이트" in alert.await_args.args[0]
    assert _remote_ref(env, "refs/heads/factory/t77") is None
    assert not [c for c in _gh_calls(env) if c.startswith("pr ")]


def test_a_self_commit_not_on_main_still_gets_a_pr(env):
    with patch.object(factory_pr, "_alert", AsyncMock()) as alert:
        ok, _, url, _ = _publish(env, self_commit=True)
    assert ok and url.endswith("/pull/42")
    alert.assert_not_awaited()
    assert "직접 커밋" in (env.tmp / "gh.body").read_text()


# ---- wiring ---------------------------------------------------------------------------

def test_the_executor_routes_only_the_factory_to_a_pr():
    from app.services.ticket_executor import TicketExecutor

    project = SimpleNamespace(repository_branch="main")
    with patch("app.services.factory_pr.publish_factory_pr", AsyncMock(return_value=(True, "a", "pr", None))) as pr, \
            patch.object(isolated_git_service, "pull_and_push", AsyncMock(return_value=(True, "b", "c", None))) as push:
        assert asyncio.run(TicketExecutor._publish_commit(
            is_factory=True, working_dir="/w", ticket=_ticket(), project=project, review=None,
            self_commit=False)) == (True, "a", "pr", None)
        push.assert_not_awaited()
        assert pr.await_args.kwargs["base_branch"] == "main"
        asyncio.run(TicketExecutor._publish_commit(
            is_factory=False, working_dir="/w", ticket=_ticket(), project=project, review=None,
            self_commit=False))
        push.assert_awaited_once()
        assert pr.await_count == 1


@pytest.mark.parametrize("env_value, project_id, expected", [
    ("12", 12, True), ("12", "12", True), ("12", 13, False), ("", 12, False),
    ("abc", 12, False), ("12", None, False), ("12", "x", False),
])
def test_is_factory_project(env_value, project_id, expected):
    assert is_factory_project(project_id, {"FACTORY_PROJECT_ID": env_value}) is expected


def test_the_executor_and_the_pipeline_read_the_same_source(monkeypatch):
    """The admin setting `evolution_project_id` no longer decides anything."""
    from app.services.ticket_executor import TicketExecutor

    monkeypatch.setenv("FACTORY_PROJECT_ID", "12")
    with patch("app.services.file_storage_service.file_storage_service.get_setting", return_value="99"):
        assert TicketExecutor._is_evolution_project(12) is True
        assert TicketExecutor._is_evolution_project(99) is False


def test_the_admin_api_refuses_a_second_copy_of_the_setting():
    from fastapi import HTTPException

    from app.api.admin import L5SettingsUpdate, update_l5_settings

    with pytest.raises(HTTPException) as e, patch("app.api.admin.file_storage_service") as fs:
        asyncio.run(update_l5_settings(L5SettingsUpdate(evolution_project_id=5)))
    fs.set_setting.assert_not_called()
    assert e.value.status_code == 400 and "FACTORY_PROJECT_ID" in e.value.detail


# ---- review round 1 -------------------------------------------------------------------

def test_a_push_to_main_followed_by_more_edits_is_still_caught(env):
    """모델이 main 에 푸시한 뒤 파일을 더 고쳐 두면 executor 는 self-commit 으로 보지 않는다 —
    그래도 잡아야 한다(리뷰 재현)."""
    _git(env.work, "push", "-q", "origin", "HEAD:main")          # the model ran git push …
    (env.tmp / "ticket" / "more.py").write_text("y = 2\n")       # … then kept editing
    _git(env.work, "add", "-A")
    _git(env.work, "commit", "-q", "-m", "rest")
    with patch.object(factory_pr, "_alert", AsyncMock()) as alert:
        ok, _, url, _ = _publish(env, self_commit=False)
    alert.assert_awaited_once()
    assert ok and url.endswith("/pull/42")                       # the remainder still goes to a PR
    assert "이미 main 에 직접 푸시" in (env.tmp / "gh.body").read_text()


def test_a_branch_someone_else_pushed_to_is_never_overwritten(env):
    """재실행이 사람이 PR 브랜치에 올린 커밋을 지우면 안 된다(리뷰 재현: --force)."""
    human = env.tmp / "human"
    subprocess.run(["git", "clone", "-q", env.remote, str(human)], check=True, capture_output=True)
    _git(human, "config", "user.email", "h@h")
    _git(human, "config", "user.name", "h")
    _git(human, "commit", "-q", "--allow-empty", "-m", "human fix")
    _git(human, "push", "-q", "origin", "HEAD:refs/heads/factory/t77")
    human_tip = _git(human, "rev-parse", "HEAD")
    (env.tmp / "existing").write_text("https://github.com/acme/factory/pull/9\n")

    real = factory_pr._open_pr_url

    async def open_pr(repo, branch, cwd):              # the new -sha7 branch has no PR yet
        return await real(repo, branch, cwd) if branch == "factory/t77" else None
    with patch.object(factory_pr, "_open_pr_url", open_pr):
        ok, _, url, _ = _publish(env)
    assert ok and url.endswith("/pull/42")
    assert _remote_ref(env, "refs/heads/factory/t77") == human_tip            # untouched
    assert _remote_ref(env, f"refs/heads/factory/t77-{env.head[:7]}") == env.head
    body = (env.tmp / "gh.body").read_text()
    assert "pull/9" in body and "하나만 머지" in body
    listing = [c for c in _gh_calls(env) if c.startswith("pr list") and "headRefName" in c][0]
    assert 'startswith("factory/t77-")' in listing and '== "factory/t77"' in listing


def test_pulling_other_peoples_commits_is_not_a_push_alarm(env):
    """모델이 `git pull` 로 남의 커밋을 받기만 했으면 '직접 푸시' 경보가 나가면 안 된다(재리뷰 재현)."""
    other = env.tmp / "other"
    subprocess.run(["git", "clone", "-q", env.remote, str(other)], check=True, capture_output=True)
    _git(other, "config", "user.email", "o@o")
    _git(other, "config", "user.name", "o")
    _git(other, "commit", "-q", "--allow-empty", "-m", "someone else")
    _git(other, "push", "-q", "origin", "HEAD:main")
    _git(env.work, "pull", "-q", "--rebase", "origin", "main")      # the model pulled, did not push
    with patch.object(factory_pr, "_alert", AsyncMock()) as alert:
        ok, _, url, _ = _publish(env)
    alert.assert_not_awaited()
    assert ok and url.endswith("/pull/42")
    assert "직접 푸시" not in (env.tmp / "gh.body").read_text()


@pytest.mark.parametrize("subject, made", [
    ("commit: fix", True), ("commit (amend): fix", True), ("commit (merge): m", True),
    ("pull: Merge made by the 'ort' strategy.", True), ("pull: Fast-forward", False),
    ("pull --rebase (start): checkout abc", False), ("pull --rebase (pick): fix", True),
    ("pull --rebase (finish): returning to refs/heads/main", False),
    ("rebase (pick): fix", True), ("rebase (finish): returning", False),
    ("reset: moving to HEAD~1", False), ("checkout: moving from a to b", False),
    ("clone: from x", False), ("cherry-pick: fix", True), ("merge origin/main: Fast-forward", False),
])
def test_made_here(subject, made):
    assert factory_pr._made_here(subject) is made


def test_a_typo_in_the_variable_is_said_out_loud(caplog):
    from app.core import identity
    with caplog.at_level("WARNING", logger="app.core.identity"):
        assert identity.factory_project_id({"FACTORY_PROJECT_ID": "l2"}) is None
    assert any("not a project id" in r.message for r in caplog.records)


def test_nothing_to_propose_is_no_code_change_not_an_empty_pr(env):
    _git(env.work, "reset", "-q", "--hard", "HEAD~1")              # review reset, retry wrote nothing
    ok, sha, url, err = _publish(env)
    assert (ok, sha, url, err) == (False, None, None, "no_code_change")
    assert _remote_ref(env, "refs/heads/factory/t77") is None
    assert not _gh_calls(env)


def test_a_legacy_admin_setting_still_marks_the_factory(monkeypatch, _no_legacy_factory_setting):
    """🔴 fail closed: 변수 없이 옛 설정만 있는 설치에서 팩토리가 일반 프로젝트가 되면 main 에
    바로 푸시된다(리뷰 재현)."""
    from app.core import identity
    from app.services.ticket_executor import TicketExecutor

    monkeypatch.setattr(identity, "_read_legacy_setting", _no_legacy_factory_setting)  # the real reader
    monkeypatch.delenv("FACTORY_PROJECT_ID", raising=False)
    with patch("app.services.file_storage_service.file_storage_service.get_setting",
               side_effect=lambda k: "80" if k == "evolution_project_id" else None):
        assert TicketExecutor._is_evolution_project(80) is True
        assert identity.factory_project_id({}) is None             # explicit environ stays pure
    monkeypatch.setenv("FACTORY_PROJECT_ID", "12")
    with patch("app.services.file_storage_service.file_storage_service.get_setting", return_value="80"):
        assert TicketExecutor._is_evolution_project(80) is False   # the variable wins


def test_a_failed_pr_is_not_re_run_every_hour():
    from app.services import ticket_executor as te
    assert te.FACTORY_PR_FAILED_KIND in te._NO_AUTO_RETRY_FAILURE_KINDS


def test_the_admin_api_can_still_clear_the_legacy_value():
    from app.api.admin import L5SettingsUpdate, update_l5_settings

    with patch("app.api.admin.file_storage_service") as fs:
        fs.load_settings.return_value = {}
        asyncio.run(update_l5_settings(L5SettingsUpdate(evolution_project_id=0)))
    fs.set_setting.assert_called_once_with("evolution_project_id", "")


def test_an_unknown_base_is_not_read_as_no_change(env):
    """reflog 도, origin/<base> 도, fetch 도 없으면 '변경 없음'이라 단정할 근거가 없다 — 정상 티켓을
    no_code_change 로 버리면 안 된다(재리뷰)."""
    _git(env.work, "config", "core.logAllRefUpdates", "false")
    _git(env.work, "reflog", "expire", "--expire=now", "--all")
    _git(env.work, "update-ref", "-d", "refs/remotes/origin/main")
    _git(env.work, "remote", "set-url", "origin", str(env.tmp / "missing.git"))
    ok, _, _, err = _publish(env)
    assert not ok and err == factory_pr.FAILED                  # push fails — but it is not "no change"
