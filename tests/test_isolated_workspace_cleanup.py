"""Regression tests for isolated workspace cleanup (ticket #2688).

#2688 was a plain UI ticket that never reached the AI: cleaning up its leftover
workspace raised ``TypeError: open() missing required argument 'flags' (pos 2)``
out of ``_rmtree_on_error``, which propagated to the ticket executor as a bare
"System error". Two defects, both covered here:

1. ``func(path)`` — on POSIX ``shutil.rmtree`` walks with file descriptors, so
   ``func`` can be ``os.open``/``os.scandir``, which need more arguments.
2. ``os.chmod(path, stat.S_IWRITE)`` — replaced a directory's mode with 0o200,
   stripping r/x so nothing could ever descend into it again. Every retry of the
   ticket then died on the same path.
"""
import os
import shutil
import stat

import pytest

from app.services.isolated_git_service import _rmtree_on_error, isolated_git_service


def test_handler_survives_fd_based_rmtree_funcs(tmp_path):
    """`func` may be os.open/os.scandir — the handler must not call it blindly."""
    victim = tmp_path / "workspace"
    (victim / "nested").mkdir(parents=True)
    (victim / "nested" / "file.txt").write_text("x")

    # Exactly how CPython's _rmtree_safe_fd reports a failure on POSIX.
    _rmtree_on_error(os.open, str(victim), None)

    assert not victim.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permission semantics")
def test_unreadable_directory_is_recovered_not_poisoned(tmp_path):
    """A 0o200 directory must be recoverable, and must stay recoverable.

    The old handler chmod'd to a bare S_IWRITE, so a directory that was merely
    hard to delete became permanently undeletable.
    """
    victim = tmp_path / "workspace"
    blocked = victim / "node_modules" / "pkg" / "dist" / "esm"
    blocked.mkdir(parents=True)
    (blocked / "index.js").write_text("x")
    os.chmod(blocked, stat.S_IWUSR)  # 0o200 — the poisoned state seen on the server

    shutil.rmtree(victim, onerror=_rmtree_on_error)

    assert not victim.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permission semantics")
def test_rmtree_of_poisoned_tree_raises_no_exception(tmp_path):
    """The whole point: cleanup failure must never escape as a ticket error."""
    victim = tmp_path / "workspace"
    blocked = victim / "locked"
    blocked.mkdir(parents=True)
    (blocked / "a.txt").write_text("x")
    os.chmod(blocked, 0o000)

    try:
        shutil.rmtree(victim, onerror=_rmtree_on_error)
    except Exception as e:  # pragma: no cover - the regression itself
        pytest.fail(f"cleanup raised instead of degrading: {e!r}")


def test_cleanup_all_workspaces_skips_in_flight_tickets(tmp_path, monkeypatch):
    """Shutdown must not delete a workspace whose subprocesses are still writing."""
    monkeypatch.setattr(isolated_git_service, "ISOLATED_WORKSPACES_DIR", tmp_path)
    for name in ("ticket_100", "ticket_200", "chat_5"):
        (tmp_path / name).mkdir()

    count = isolated_git_service.cleanup_all_workspaces(skip_ticket_ids={200})

    assert (tmp_path / "ticket_200").exists()
    assert not (tmp_path / "ticket_100").exists()
    assert not (tmp_path / "chat_5").exists()
    assert count == 2


def test_cleanup_all_workspaces_continues_after_a_failure(tmp_path, monkeypatch):
    """One stubborn workspace must not abort the sweep for the others."""
    monkeypatch.setattr(isolated_git_service, "ISOLATED_WORKSPACES_DIR", tmp_path)
    (tmp_path / "ticket_1").mkdir()
    (tmp_path / "ticket_2").mkdir()

    real_rmtree = shutil.rmtree

    def exploding_rmtree(path, *args, **kwargs):
        if str(path).endswith("ticket_1"):
            raise OSError("simulated stubborn workspace")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(
        "app.services.isolated_git_service.shutil.rmtree", exploding_rmtree
    )

    count = isolated_git_service.cleanup_all_workspaces()

    assert not (tmp_path / "ticket_2").exists()
    assert count == 1
