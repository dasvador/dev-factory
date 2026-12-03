"""
AI self-commit detection (isolated_git_service.detect_ticket_self_commit).

Regression cover for Ticket #2798: the AI committed AND pushed its own fix with the
message "Fix: … (#2798)". The detector only grepped for the literal "[Ticket #2798]"
marker, so it missed the commit, the executor saw a clean tree and failed the ticket
as `no_code_change` — while the fix was already live on the dev branch and (because
the push path never ran) never deployed.

Uses real git repos in a tmp dir rather than mocks: the whole point of the fallback
is what git itself reports about the clone, so mocking it would test nothing.
"""
import subprocess

import pytest

from app.services.isolated_git_service import isolated_git_service


def _git(cwd, *args):
    # encoding pinned: git's own output is UTF-8, while the default on Windows is
    # the ANSI codepage (cp949 here) — which blows up on non-ASCII git messages.
    return subprocess.run(
        ["git"] + list(args), cwd=str(cwd), check=True,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


@pytest.fixture
def workspace(tmp_path):
    """A bare 'remote' with one commit + a fresh clone of it (= a ticket workspace)."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    clone = tmp_path / "clone"

    _git(tmp_path, "init", "--bare", "-b", "main", str(remote))

    _git(tmp_path, "init", "-b", "main", str(seed))
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "t")
    (seed / "app.txt").write_text("base\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "[Ticket #1] base commit from an earlier ticket")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "-u", "origin", "main")

    _git(tmp_path, "clone", str(remote), str(clone))
    _git(clone, "config", "user.email", "t@example.com")
    _git(clone, "config", "user.name", "t")
    return clone


def _ai_commits(clone, message):
    path = clone / "app.txt"
    path.write_text(path.read_text(encoding="utf-8") + message + "\n", encoding="utf-8")
    _git(clone, "add", "-A")
    _git(clone, "commit", "-m", message)
    return _git(clone, "rev-parse", "HEAD").stdout.strip()


def test_returns_none_on_untouched_clone(workspace):
    """A clone the AI did not commit into must not look like a self-commit."""
    assert isolated_git_service.detect_ticket_self_commit(str(workspace), 2798) is None


def test_detects_marker_commit(workspace):
    """The original marker path still works."""
    sha = _ai_commits(workspace, "[Ticket #2798] fix assessment tab refresh")
    assert isolated_git_service.detect_ticket_self_commit(str(workspace), 2798) == sha


def test_detects_commit_without_marker(workspace):
    """Ticket #2798's actual message shape — no marker, only '(#2798)'."""
    sha = _ai_commits(workspace, "Fix: アセスメントタブが基本情報保存後に即時反映されない (#2798)")
    assert isolated_git_service.detect_ticket_self_commit(str(workspace), 2798) == sha


def test_detects_commit_with_no_ticket_reference_at_all(workspace):
    """Being ahead of the tracking ref is the signal — the message is irrelevant."""
    sha = _ai_commits(workspace, "chore: tidy up")
    assert isolated_git_service.detect_ticket_self_commit(str(workspace), 2798) == sha


def test_detects_after_the_ai_also_pushed(workspace):
    """
    The AI usually pushes too. The remote-tracking ref does not move until something
    This is the case a remote-tracking-ref comparison CANNOT see: `git push` moves
    the local `origin/{branch}` ref, so `@{u}..HEAD` is empty here. Hence the
    reflog-based clone point.
    """
    sha = _ai_commits(workspace, "Fix: something (#2798)")
    _git(workspace, "push", "origin", "main")
    assert isolated_git_service.detect_ticket_self_commit(str(workspace), 2798) == sha


def test_returns_none_when_the_ai_undid_its_own_commit(workspace):
    """Committed then reset back to the clone point — there is nothing to adopt."""
    _ai_commits(workspace, "Fix: something (#2798)")
    _git(workspace, "reset", "--hard", "HEAD~1")
    assert isolated_git_service.detect_ticket_self_commit(str(workspace), 2798) is None


def test_returns_newest_when_the_ai_made_several_commits(workspace):
    _ai_commits(workspace, "wip")
    sha = _ai_commits(workspace, "Fix: final (#2798)")
    assert isolated_git_service.detect_ticket_self_commit(str(workspace), 2798) == sha
