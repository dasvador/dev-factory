"""끊긴 티켓 실행을 처음부터가 아니라 이어서 — 스냅샷 · 대화 이어 가기 · 일지 판정.

못박는 것:
- 판정은 이전 세대의 **일지**로만 한다. 스스로 끝난 실행(완료·실패·재등록)은 이어 가지 않는다 —
  사람이 실패한 티켓을 재등록하면 새 시도여야 한다. 이어 가기는 연속 1회까지.
- 스냅샷은 모델의 작업 트리·인덱스·HEAD 를 건드리지 않고, 프로젝트 브랜치가 아닌 비공개 참조에
  올라가며, 바뀐 게 없으면 다시 올리지 않고, 옛 실행이면 올리지 않는다 (실제 git).
- 복원은 "스냅샷 − 그 기준"을 새 클론 위에 얹는다 — 브랜치가 움직였어도 남의 변경을 되돌리지
  않고, 충돌하면 깨끗한 클론으로 돌아가 처음부터 (실제 git).
- sdk_phase: 이어 가기면 짧은 계속 지시 + `resume`, 바로 실패하면 새 대화로 한 번 더;
  스냅샷 훅은 도구 결과 전에; 볼륨 전송·다른 phase 는 손대지 않는다.
"""
import ast
import asyncio
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import run_fence, ticket_resume
from app.services.run_fence import Run
from app.services.ticket_resume import AFTER_MODEL, MID_MODEL, Plan, decide


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture(autouse=True)
def _namespace(monkeypatch):
    monkeypatch.setenv("FACTORY_RESUME_NAMESPACE", "test")


# The real-git tests snapshot to the clone's own remote, named "origin" for git commands: a
# store is any git location, and these tests are about snapshots/restores, not where they live
# (the store's own tests are below).
_STORE = "origin"


def ev(gen, kind, phase, **detail):
    return {"generation": gen, "kind": kind, "phase": phase, "detail": detail}


# ------------------------------------------------------------------ the journal decides ----

MID = [ev(1, "model", "intent"), ev(1, "model", "intent", session_id="S1", snapshots=True),
       ev(1, "snapshot", "done", sha="A", base="B0", n=1, final=False)]


def test_an_interrupted_mid_model_run_is_resumed_in_the_same_conversation():
    assert decide(MID, generation=2) == Plan(MID_MODEL, 1, "A", "B0", "S1")


def test_a_run_killed_before_any_file_change_resumes_with_nothing_to_restore():
    events = [ev(1, "model", "intent", session_id="S1", snapshots=True)]
    assert decide(events, generation=2) == Plan(MID_MODEL, 1, None, None, "S1")


def test_a_finished_model_whose_push_never_landed_is_resumed_without_the_model():
    events = MID + [ev(1, "snapshot", "done", sha="F", base="B0", n=2, final=True),
                    ev(1, "model", "done", summary="did it", session_id="S1"),
                    ev(1, "commit", "done", sha="C"), ev(1, "push", "intent", sha="C")]
    assert decide(events, generation=2) == Plan(AFTER_MODEL, 1, "F", "B0", "S1", summary="did it")


@pytest.mark.parametrize("tail", [
    [ev(1, "run", "done", outcome="ended")],          # ended by itself (failed, requeued, …)
    [ev(1, "complete", "done")],
    [ev(1, "push", "done", sha="C")],                  # pushed: push_probe/A finish it, not us
])
def test_a_run_that_ended_or_pushed_is_never_resumed(tail):
    assert decide(MID + tail, generation=2) is None


def test_a_superseded_run_counts_as_interrupted():
    assert decide(MID + [ev(1, "run", "done", outcome="superseded")], generation=2).mode == MID_MODEL


def test_without_snapshots_the_disk_cannot_match_the_conversation():
    events = [ev(1, "model", "intent", session_id="S1", snapshots=False),
              ev(1, "snapshot", "done", sha="A", base="B0", n=1)]
    assert decide(events, generation=2) is None


def test_a_model_done_without_its_final_snapshot_is_not_skipped():
    events = MID + [ev(1, "model", "done", summary="x", session_id="S1")]
    assert decide(events, generation=2) is None


def test_nothing_to_resume_before_the_model_started():
    assert decide([ev(1, "commit", "done", sha="x")], generation=2) is None
    assert decide([], generation=2) is None


def test_at_most_one_resume_in_a_row():
    resumed = MID + [ev(2, "resume", "intent", mode=MID_MODEL, from_generation=1),
                     ev(2, "model", "intent", session_id="S1", snapshots=True)]
    assert decide(resumed, generation=3) is None


def test_the_latest_earlier_generation_with_a_journal_is_the_one_looked_at():
    """세대 2 가 아무것도 못 남기고 죽었으면(모델 전) 세대 1 의 작업이 아직 유효하다."""
    assert decide(MID, generation=3).from_generation == 1
    later = MID + [ev(2, "run", "done", outcome="ended")]
    assert decide(later, generation=3) is None


def test_the_switch_is_off_by_default():
    assert ticket_resume.enabled({}) is False
    assert ticket_resume.enabled({"FACTORY_TICKET_RESUME": "on"}) is True


def test_plan_for_is_none_when_off(monkeypatch):
    monkeypatch.delenv("FACTORY_TICKET_RESUME", raising=False)
    assert _run(ticket_resume.plan_for(1, 2)) is None


# ------------------------------------------------------------------ real git: snapshots ----

def _git(cwd, *args, **kw):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, **kw).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(bare), str(seed)], check=True, capture_output=True)
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        _git(seed, "config", k, v)
    (seed / "app.txt").write_text("one\ntwo\nthree\n")
    (seed / "other.txt").write_text("x\n")
    (seed / ".gitignore").write_text("node_modules/\n")
    _git(seed, "add", "-A"); _git(seed, "commit", "-q", "-m", "base"); _git(seed, "push", "-q", "origin", "HEAD:main")

    def clone(name):
        d = tmp_path / name
        subprocess.run(["git", "clone", "-q", "--depth", "1", str(bare), str(d)], check=True, capture_output=True)
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            _git(d, "config", k, v)
        return d

    def upstream_commit(fname, content, msg="other ticket"):
        (seed / fname).write_text(content)
        _git(seed, "add", "-A"); _git(seed, "commit", "-q", "-m", msg); _git(seed, "push", "-q", "origin", "HEAD:main")

    return SimpleNamespace(bare=bare, clone=clone, upstream_commit=upstream_commit)


@pytest.fixture
def journal(monkeypatch):
    rows = []

    async def rec(kind, phase, detail=None, run=None):
        rows.append((kind, phase, detail))

    monkeypatch.setattr(run_fence, "record", rec)
    monkeypatch.setattr(run_fence, "still_current", AsyncMock(return_value=True))
    return rows


def _remote_ref(bare, ref):
    r = subprocess.run(["git", "rev-parse", "--verify", "-q", ref], cwd=bare, capture_output=True, text=True)
    return r.stdout.strip() or None


def test_a_snapshot_lands_on_a_private_ref_and_leaves_the_models_tree_alone(repo, journal):
    ws = repo.clone("ws")
    base = _git(ws, "rev-parse", "HEAD")
    (ws / "app.txt").write_text("one\nTWO\nthree\n")
    _git(ws, "add", "app.txt")                     # the model staged something itself
    (ws / "new.txt").write_text("untracked\n")
    (ws / "node_modules").mkdir(); (ws / "node_modules" / "x.js").write_text("ignored")
    before_status = _git(ws, "status", "--porcelain")
    snap = ticket_resume.Snapshotter(str(ws), Run(5, 3), base, namespace="test", store=_STORE)
    sha = _run(snap.take())
    assert sha and _remote_ref(repo.bare, "refs/factory/test/t5/g3") == sha
    assert _remote_ref(repo.bare, "refs/heads/main") == base, "프로젝트 브랜치는 그대로"
    assert _git(ws, "rev-parse", "HEAD") == base and _git(ws, "status", "--porcelain") == before_status
    files = _git(ws, "ls-tree", "-r", "--name-only", sha).split()
    assert "new.txt" in files and not any(f.startswith("node_modules") for f in files)
    assert _git(ws, "rev-parse", f"{sha}^") == base
    assert journal == [("snapshot", "done", {"sha": sha, "base": base, "n": 1, "final": False})]


def test_an_unchanged_tree_is_not_pushed_again_but_a_final_mark_is_journaled(repo, journal):
    ws = repo.clone("ws")
    base = _git(ws, "rev-parse", "HEAD")
    (ws / "app.txt").write_text("changed\n")
    snap = ticket_resume.Snapshotter(str(ws), Run(5, 3), base, namespace="test", store=_STORE)
    first = _run(snap.take())
    again = _run(snap.take())
    final = _run(snap.take(final=True))
    assert first == again == final and snap.count == 1
    assert journal[-1] == ("snapshot", "done", {"sha": first, "base": base, "n": 1, "final": True})


def test_a_superseded_run_does_not_snapshot(repo, journal, monkeypatch):
    ws = repo.clone("ws")
    monkeypatch.setattr(run_fence, "still_current", AsyncMock(return_value=False))
    (ws / "app.txt").write_text("changed\n")
    snap = ticket_resume.Snapshotter(str(ws), Run(5, 3), _git(ws, "rev-parse", "HEAD"), namespace="test", store=_STORE)
    assert _run(snap.take()) is None and _remote_ref(repo.bare, "refs/factory/test/t5/g3") is None


def test_a_snapshot_failure_never_raises(tmp_path, journal):
    snap = ticket_resume.Snapshotter(str(tmp_path), Run(5, 3), "deadbeef", namespace="test", store=_STORE)   # not a repo
    assert _run(snap.take()) is None


# ------------------------------------------------------------------ real git: restore ----

def _snapshot_of(repo, journal, edit):
    ws = repo.clone("first")
    base = _git(ws, "rev-parse", "HEAD")
    edit(ws)
    sha = _run(ticket_resume.Snapshotter(str(ws), Run(5, 1), base, namespace="test", store=_STORE).take())
    return Plan(MID_MODEL, 1, sha, base, "S1")


def test_restore_puts_the_changes_on_top_of_a_branch_that_moved(repo, journal):
    def edit(ws):
        (ws / "app.txt").write_text("one\nTWO\nthree\n")
        (ws / "added.txt").write_text("new\n")
        (ws / "other.txt").unlink()
    plan = _snapshot_of(repo, journal, edit)
    repo.upstream_commit("third.txt", "someone else's work\n")      # the branch moved meanwhile
    fresh = repo.clone("second")
    assert ticket_resume.restore_sync(str(fresh), plan, 5, namespace="test", store=_STORE) is True
    assert (fresh / "app.txt").read_text() == "one\nTWO\nthree\n"
    assert (fresh / "added.txt").exists() and not (fresh / "other.txt").exists()
    assert (fresh / "third.txt").read_text() == "someone else's work\n", "남의 변경을 되돌리면 안 된다"
    assert _git(fresh, "diff", "--cached", "--name-only") == "", "인덱스는 클론 그대로"


def test_a_snapshot_that_no_longer_applies_leaves_a_clean_clone(repo, journal):
    plan = _snapshot_of(repo, journal, lambda ws: (ws / "app.txt").write_text("mine\n"))
    repo.upstream_commit("app.txt", "theirs\n")
    fresh = repo.clone("second")
    assert ticket_resume.restore_sync(str(fresh), plan, 5, namespace="test", store=_STORE) is False
    assert _git(fresh, "status", "--porcelain") == "" and (fresh / "app.txt").read_text() == "theirs\n"


def test_restore_uses_the_refs_tip_even_when_the_journal_lags(repo, journal):
    """일지 기록은 push 뒤라 실패할 수 있다 — 대화와 맞는 것은 원격 참조의 최신 스냅샷이다."""
    ws = repo.clone("first")
    base = _git(ws, "rev-parse", "HEAD")
    snap = ticket_resume.Snapshotter(str(ws), Run(5, 1), base, namespace="test", store=_STORE)
    (ws / "app.txt").write_text("step 1\n")
    first = _run(snap.take())
    (ws / "app.txt").write_text("step 2\n")
    _run(snap.take())                                    # journal row "lost" for this one
    fresh = repo.clone("second")
    assert ticket_resume.restore_sync(str(fresh), Plan(MID_MODEL, 1, first, base, "S1"), 5, namespace="test", store=_STORE) is True
    assert (fresh / "app.txt").read_text() == "step 2\n"


def test_restore_with_a_missing_ref_is_a_fresh_start(repo):
    plan = Plan(MID_MODEL, 9, "a" * 40, "b" * 40, "S1")
    assert ticket_resume.restore_sync(str(repo.clone("second")), plan, 5, namespace="test", store=_STORE) is False


def test_nothing_to_restore_is_a_success(repo):
    assert ticket_resume.restore_sync(str(repo.clone("second")), Plan(MID_MODEL, 1, None, None, "S1"), 5,
                                      namespace="test", store=_STORE) is True


def test_a_snapshot_the_journal_lost_is_still_restored_from_the_ref(repo, journal):
    """리뷰: 일지에 스냅샷 행이 없으면 원격에 스냅샷이 있어도 아무것도 복원하지 않고 대화만 이었다."""
    plan = _snapshot_of(repo, journal, lambda ws: (ws / "app.txt").write_text("mine\n"))
    lost = Plan(MID_MODEL, 1, None, None, "S1")
    fresh = repo.clone("second")
    assert ticket_resume.restore_sync(str(fresh), lost, 5, namespace="test", store=_STORE) is True
    assert (fresh / "app.txt").read_text() == "mine\n"


def test_cleanup_deletes_every_snapshot_ref_of_the_ticket_only(repo, journal):
    ws = repo.clone("ws")
    base = _git(ws, "rev-parse", "HEAD")
    for gen in (1, 2):
        (ws / "app.txt").write_text(f"g{gen}\n")
        _run(ticket_resume.Snapshotter(str(ws), Run(5, gen), base, namespace="test", store=_STORE).take())
    (ws / "app.txt").write_text("other ticket\n")
    _run(ticket_resume.Snapshotter(str(ws), Run(6, 1), base, namespace="test", store=_STORE).take())
    assert ticket_resume.cleanup_refs_sync(str(repo.bare), 5, upto_generation=1, namespace="test") == 1
    assert _remote_ref(repo.bare, "refs/factory/test/t5/g2") is not None, "후속 세대의 참조는 남는다"
    assert ticket_resume.cleanup_refs_sync(str(repo.bare), 5, namespace="test") == 1
    assert _remote_ref(repo.bare, "refs/factory/test/t5/g1") is None and _remote_ref(repo.bare, "refs/factory/test/t5/g2") is None
    assert _remote_ref(repo.bare, "refs/factory/test/t6/g1") is not None
    assert ticket_resume.cleanup_refs_sync("--upload-pack=x", 5, namespace="test") == 0


def test_the_transcript_is_looked_up_where_the_cli_keeps_it(tmp_path):
    ws = tmp_path / "isolated_workspaces" / "ticket_5" / "main"
    ws.mkdir(parents=True)
    key = "".join(c if c.isalnum() else "-" for c in str(ws.resolve()))
    d = tmp_path / "cfg" / "projects" / key
    d.mkdir(parents=True)
    (d / "S1.jsonl").write_text("{}")
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path / "cfg")}
    assert ticket_resume.transcript_exists(str(ws), "S1", env) is True
    assert ticket_resume.transcript_exists(str(ws), "S2", env) is False


# ------------------------------------------------------------------ sdk_phase wiring ----

from app.services import claude_pty_runtime, sdk_phase


def _exec(**over):
    base = dict(success=True, summary="done", subtype="success", num_turns=4, total_cost_usd=0.01,
                duration_ms=10, session_id="x", stop_reason="end_turn", tool_calls=[], errors=[],
                stderr_tail=[], container_name="c")
    base.update(over)
    return SimpleNamespace(**base)


@pytest.fixture
def phase_env(tmp_path, monkeypatch, journal):
    monkeypatch.setattr(claude_pty_runtime, "SESSION_LOG_DIR", tmp_path / "logs")
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def _phase(ws, run_task, *, phase="execute_ticket", ticket_id=5):
    return _run(sdk_phase.run_sdk_execute_phase(
        phase_name=phase, prompt="FULL PROMPT", model="sonnet", cwd=str(ws), ticket_id=ticket_id,
        timeout_seconds=30, metadata={"project_id": 1}, run_task=run_task))


def _ctx(**kw):
    snap = SimpleNamespace(take=AsyncMock(return_value="s"))
    return ticket_resume.RunResume(run=Run(5, 2), snapshotter=snap, **kw)


def test_a_normal_run_gets_a_chosen_session_and_the_snapshot_hook(phase_env, journal):
    calls = []

    async def fake(prompt, ws, **kw):
        calls.append((prompt, kw))
        return _exec()

    ctx = _ctx()
    token = ticket_resume.current.set(ctx)
    try:
        _phase(phase_env, fake)
    finally:
        ticket_resume.current.reset(token)
    (prompt, kw), = calls
    assert prompt == "FULL PROMPT" and "resume" not in kw
    assert kw["session_id"] == ctx.session_id and kw["after_change"] is ctx.snapshotter.take
    assert ("model", "intent", {"session_id": ctx.session_id, "snapshots": True, "resumed_from": None}) in journal


def test_a_resume_continues_the_conversation_with_a_short_message(phase_env, journal):
    calls = []

    async def fake(prompt, ws, **kw):
        calls.append((prompt, kw))
        return _exec()

    ctx = _ctx(resume_session_id="S1")
    token = ticket_resume.current.set(ctx)
    try:
        _phase(phase_env, fake)
    finally:
        ticket_resume.current.reset(token)
    (prompt, kw), = calls
    assert prompt == ticket_resume.CONTINUE_PROMPT and kw["resume"] == "S1" and "session_id" not in kw
    assert ctx.resume_session_id is None, "한 번만 — 강제 재시도는 새 대화"


def test_a_resume_that_does_not_take_falls_back_to_a_new_conversation(phase_env, journal):
    calls = []

    async def fake(prompt, ws, **kw):
        calls.append((prompt, kw))
        if kw.get("resume"):
            raise RuntimeError("No conversation found with session ID: S1")
        return _exec()

    ctx = _ctx(resume_session_id="S1")
    token = ticket_resume.current.set(ctx)
    try:
        result = _phase(phase_env, fake)
    finally:
        ticket_resume.current.reset(token)
    assert result.status == "success" and len(calls) == 2
    prompt, kw = calls[1]
    assert prompt == "FULL PROMPT" and kw["session_id"] == ctx.session_id != "S1"
    assert ticket_resume.RESTORED_NOTE.strip() in kw["extra_system_prompt"]


def test_a_resumed_run_that_did_real_work_is_not_redone(phase_env, journal):
    calls = []

    async def fake(prompt, ws, **kw):
        calls.append(1)
        return _exec(success=False, subtype="error_max_turns", num_turns=40, tool_calls=[1, 2, 3])

    token = ticket_resume.current.set(_ctx(resume_session_id="S1"))
    try:
        _phase(phase_env, fake)
    finally:
        ticket_resume.current.reset(token)
    assert calls == [1]


def test_restored_changes_without_a_transcript_are_announced(phase_env, journal):
    seen = {}

    async def fake(prompt, ws, **kw):
        seen.update(kw)
        return _exec()

    token = ticket_resume.current.set(_ctx(restored_note=True))
    try:
        _phase(phase_env, fake)
    finally:
        ticket_resume.current.reset(token)
    assert ticket_resume.RESTORED_NOTE.strip() in seen["extra_system_prompt"]


@pytest.mark.parametrize("phase, ticket_id", [("rule_review", 5), ("execute_ticket", 6)])
def test_other_phases_and_other_tickets_are_untouched(phase_env, journal, phase, ticket_id):
    seen = {}

    async def fake(prompt, ws, **kw):
        seen.update(kw)
        return _exec()

    token = ticket_resume.current.set(_ctx(resume_session_id="S1"))
    try:
        _phase(phase_env, fake, phase=phase, ticket_id=ticket_id)
    finally:
        ticket_resume.current.reset(token)
    assert not ({"resume", "session_id", "after_change"} & set(seen)) and journal == []


def test_the_volume_transport_neither_snapshots_nor_resumes(phase_env, journal, monkeypatch):
    seen = {}

    async def fake(prompt, ws, **kw):
        seen.update(kw, prompt=prompt)
        return _exec()

    transport = SimpleNamespace(is_volume=True, mode="volume", volume_name=lambda t: "v")
    monkeypatch.setattr(sdk_phase, "workspace_transport", lambda: transport)
    monkeypatch.setattr(sdk_phase, "resolve_backend", AsyncMock(return_value=("container", "test")))
    monkeypatch.setattr(sdk_phase, "prepare_workspace_volume", AsyncMock())
    monkeypatch.setattr(sdk_phase, "discard_workspace_volume", AsyncMock())
    monkeypatch.setattr(sdk_phase, "apply_workspace_patches", AsyncMock(return_value=None))
    monkeypatch.setattr(sdk_phase, "prepare_workspace_deps", AsyncMock(return_value=None))
    token = ticket_resume.current.set(_ctx(resume_session_id="S1"))
    try:
        _phase(phase_env, fake)
    finally:
        ticket_resume.current.reset(token)
    assert "after_change" not in seen and "resume" not in seen and seen["prompt"] == "FULL PROMPT"
    assert ("model", "intent", {"session_id": seen["session_id"], "snapshots": False, "resumed_from": None}) in journal


# ------------------------------------------------------------------ the tools hook ----

def test_the_snapshot_runs_before_the_tool_result_is_returned():
    from sdk_executor.tools import build_sandbox_tools
    order = []

    class Box:
        async def write_file(self, path, data):
            order.append("write")

        async def read_file(self, path):
            return b"a b"

        async def exec(self, cmd, cwd=None, timeout_seconds=None):
            order.append("exec")
            return SimpleNamespace(exit_code=0, timed_out=False, stdout="", stderr="", ok=True)

        async def list_dir(self, path=None):
            return ""

    async def snap():
        order.append("snap")

    tools = {t.name: t for t in build_sandbox_tools(Box(), after_change=snap)}
    _run(tools["write_file"].handler({"path": "f", "content": "x"}))
    _run(tools["edit_file"].handler({"path": "f", "old_string": "a", "new_string": "c"}))
    _run(tools["run"].handler({"command": "true"}))
    _run(tools["read_file"].handler({"path": "f"}))
    _run(tools["list_dir"].handler({}))
    assert order == ["write", "snap", "write", "snap", "exec", "snap"]


def test_a_failing_snapshot_hook_does_not_fail_the_tool():
    from sdk_executor.tools import build_sandbox_tools

    class Box:
        async def write_file(self, path, data):
            pass

    async def boom():
        raise RuntimeError("push failed")

    tools = {t.name: t for t in build_sandbox_tools(Box(), after_change=boom)}
    assert _run(tools["write_file"].handler({"path": "f", "content": "x"}))["is_error"] is False


def test_options_pass_the_chosen_session_or_the_one_to_resume():
    from sdk_executor.executor import build_options
    box = SimpleNamespace(has_network=False)
    a = build_options(box, workspace="/w", session_id="S")
    b = build_options(box, workspace="/w", resume="R", session_id="S")
    assert a.session_id == "S" and not a.resume
    assert b.resume == "R" and not b.session_id


# ------------------------------------------------------------------ the executor wiring ----

def _te():
    from app.services import ticket_executor as te
    return te


def _prep(monkeypatch, *, plan, restored=True, transcript=True, run=Run(5, 2), on=True):
    te = _te()
    monkeypatch.setenv("FACTORY_TICKET_RESUME", "on" if on else "off")
    monkeypatch.setattr(te.ticket_resume, "plan_for", AsyncMock(return_value=plan))
    monkeypatch.setattr(te.ticket_resume, "restore", AsyncMock(return_value=restored))
    monkeypatch.setattr(te.ticket_resume, "transcript_exists", lambda ws, sid: transcript)
    monkeypatch.setattr(te.ticket_resume, "_git", lambda *a, **k: SimpleNamespace(returncode=0, stdout="BASE\n"))
    monkeypatch.setattr(te.ticket_resume, "store_for", lambda url, **k: "/store")
    monkeypatch.setattr(te.execution_logger, "log_ticket_warning", AsyncMock())
    ex = te.TicketExecutor.__new__(te.TicketExecutor)

    async def go():
        token = run_fence.current_run.set(run)
        try:
            got = await ex._prepare_resume(SimpleNamespace(id=5, project=SimpleNamespace(repository_url="u")), "/w")
            return got, ticket_resume.current.get()
        finally:
            run_fence.current_run.reset(token)
    return _run(go())


def test_prepare_arms_snapshots_even_with_nothing_to_resume(monkeypatch, journal):
    plan, ctx = _prep(monkeypatch, plan=None)
    assert plan is None and ctx.snapshotter.base_sha == "BASE" and ctx.snapshotter.ref == "refs/factory/test/t5/g2"


def test_prepare_resumes_the_same_conversation_when_its_transcript_exists(monkeypatch, journal):
    p = Plan(MID_MODEL, 1, "A", "B", "S1")
    plan, ctx = _prep(monkeypatch, plan=p)
    assert plan == p and ctx.resume_session_id == "S1" and not ctx.restored_note
    assert journal[-1][0:2] == ("resume", "intent") and journal[-1][2]["session"] == "S1"


def test_prepare_without_a_transcript_keeps_the_changes_and_says_so(monkeypatch, journal):
    plan, ctx = _prep(monkeypatch, plan=Plan(MID_MODEL, 1, "A", "B", "S1"), transcript=False)
    assert ctx.resume_session_id is None and ctx.restored_note is True


def test_prepare_that_cannot_restore_starts_over(monkeypatch, journal):
    plan, ctx = _prep(monkeypatch, plan=Plan(MID_MODEL, 1, "A", "B", "S1"), restored=False)
    assert plan is None and ctx.resume_session_id is None and journal == []


@pytest.mark.parametrize("kw", [{"on": False}, {"run": None}])
def test_prepare_is_inert_when_off_or_unclaimed(monkeypatch, journal, kw):
    plan, ctx = _prep(monkeypatch, plan=Plan(MID_MODEL, 1, "A", "B", "S1"), **kw)
    assert plan is None and ctx is None


def test_marking_the_model_done_snapshots_the_final_tree_first(monkeypatch, journal):
    te = _te()
    order = []
    snap = SimpleNamespace(take=AsyncMock(side_effect=lambda final=False: order.append(("snap", final))))

    async def rec(kind, phase, detail=None, run=None):
        order.append((kind, phase))
        journal.append((kind, phase, detail))

    monkeypatch.setattr(te.run_fence, "record", rec)
    db = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())
    ex = te.TicketExecutor.__new__(te.TicketExecutor)
    ex.worker_id = "me"
    ctx = ticket_resume.RunResume(run=Run(5, 2), snapshotter=snap)

    async def go():
        token = ticket_resume.current.set(ctx)
        try:
            await ex._mark_model_running(db, 5, running=False, summary="S" * 30000)
        finally:
            ticket_resume.current.reset(token)
    _run(go())
    assert order == [("snap", True), ("model", "done")]
    assert len(journal[-1][2]["summary"]) == ticket_resume.SUMMARY_CAP
    assert journal[-1][2]["session_id"] == ctx.session_id


def _executor_fn(name):
    src = Path(_te().__file__).read_text(encoding="utf-8")
    return next(n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.AsyncFunctionDef) and n.name == name)


def test_after_model_resume_skips_the_model_call():
    fn = _executor_fn("_process_ticket_in_scope")
    src = ast.unparse(fn)
    i = src.index("resume_plan.mode == ticket_resume.AFTER_MODEL")
    j = src.index("execution_result = await _run_ai(ticket.description or '')")
    assert i < j and "execution_result = resume_plan.summary" in src[i:j]


def test_a_run_that_ends_by_itself_journals_it_and_cleans_its_snapshots(monkeypatch, journal):
    te = _te()
    monkeypatch.setenv("FACTORY_TICKET_RESUME", "on")
    cleaned = []
    monkeypatch.setattr(te.ticket_resume, "cleanup_refs",
                        AsyncMock(side_effect=lambda url, tid, upto_generation=None: cleaned.append((url, tid, upto_generation))))
    monkeypatch.setattr(te.run_fence, "prune", AsyncMock())
    ticket = SimpleNamespace(id=5, project=SimpleNamespace(repository_url="git@x:r.git"))

    class Sess:
        sync_session = SimpleNamespace()

        async def execute(self, *a, **k):
            return SimpleNamespace(scalar_one_or_none=lambda: ticket)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(te, "async_session_maker", lambda: Sess())
    monkeypatch.setattr(te.run_fence, "install", lambda db, run: None)
    ex = te.TicketExecutor.__new__(te.TicketExecutor)
    ex._process_ticket = AsyncMock()

    async def go():
        await ex._process_ticket_by_id(5, generation=2)
        await asyncio.sleep(0)
    _run(go())
    assert ("run", "done", {"outcome": "ended"}) in journal
    assert cleaned == [("git@x:r.git", 5, 2)], "자기 세대 이하만 — 그 사이 선점한 후속 실행의 참조는 남긴다"


def test_a_failed_resume_with_no_tool_call_of_its_own_did_not_take(phase_env, journal):
    """num_turns 는 이어 간 대화의 앞선 턴까지 셀 수 있다 — 이번 호출의 도구 호출로 본다."""
    calls = []

    async def fake(prompt, ws, **kw):
        calls.append(kw.get("resume"))
        if kw.get("resume"):
            return _exec(success=False, subtype="error_during_execution", num_turns=37, tool_calls=[])
        return _exec()

    token = ticket_resume.current.set(_ctx(resume_session_id="S1"))
    try:
        _phase(phase_env, fake)
    finally:
        ticket_resume.current.reset(token)
    assert calls == ["S1", None]


def test_the_resume_chain_is_also_seen_in_the_model_intent():
    """resume 일지 행이 없어도, model/intent 의 resumed_from 이 이어 간 실행임을 말한다."""
    resumed = MID + [ev(2, "model", "intent", session_id="S1", snapshots=True, resumed_from="S1")]
    assert decide(resumed, generation=3) is None


@pytest.mark.parametrize("status, gen, current, kept", [
    ("PROCESSING", 3, 3, True), ("REGISTERED", 2, 3, True),
    ("REGISTERED", 1, 5, True),     # decide may resume from an older generation (review)
    ("COMPLETED", 3, 3, False), ("FAILED", 3, 3, False), ("CANCELED", 3, 3, False),
])
def test_stale_refs(status, gen, current, kept):
    refs = [(f"refs/factory/test/t5/g{gen}", 5, gen)]
    assert (ticket_resume.stale_refs(refs, {5: (status, current)}) == []) is kept
    assert ticket_resume.stale_refs([("refs/factory/test/t9/g1", 9, 1)], {}) == ["refs/factory/test/t9/g1"]


def test_refs_are_namespaced_per_factory_and_other_namespaces_are_never_listed(repo, journal, monkeypatch):
    """노트북과 서버가 한 원격을 쓰면 티켓 id 가 겹친다 — 남의 참조를 지우면 안 된다(리뷰)."""
    ws = repo.clone("ws")
    base = _git(ws, "rev-parse", "HEAD")
    (ws / "app.txt").write_text("mine\n")
    _run(ticket_resume.Snapshotter(str(ws), Run(5, 1), base, namespace="test", store=_STORE).take())
    (ws / "app.txt").write_text("theirs\n")
    _run(ticket_resume.Snapshotter(str(ws), Run(5, 1), base, namespace="other", store=_STORE).take())
    assert _remote_ref(repo.bare, "refs/factory/other/t5/g1") and _remote_ref(repo.bare, "refs/factory/test/t5/g1")
    assert [t for _, t, _ in ticket_resume.list_refs_sync(str(repo.bare), "refs/factory/*", namespace="test")] == [5]
    assert ticket_resume.cleanup_refs_sync(str(repo.bare), 5, namespace="test") == 1
    assert _remote_ref(repo.bare, "refs/factory/test/t5/g1") is None
    assert _remote_ref(repo.bare, "refs/factory/other/t5/g1") is not None, "다른 팩토리의 참조는 그대로"


def test_the_namespace_is_a_random_id_stored_once_in_the_factory_db(monkeypatch):
    """리뷰: DB 주소 해시는 로컬 팩토리 둘(둘 다 localhost:3306/dev_factory)이 겹쳤다."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.models.platform_secret import PlatformSecret
    monkeypatch.delenv("FACTORY_RESUME_NAMESPACE", raising=False)
    monkeypatch.setattr(ticket_resume, "_namespace_cache", None)

    async def go():
        made = []
        for _ in range(2):                                   # two factories, two databases
            eng = create_async_engine("sqlite+aiosqlite:///:memory:")
            async with eng.begin() as c:
                await c.run_sync(lambda conn: PlatformSecret.__table__.create(conn))
            mk = async_sessionmaker(eng, expire_on_commit=False)
            ticket_resume._namespace_cache = None
            first = await ticket_resume.namespace(mk)
            ticket_resume._namespace_cache = None            # another instance of the same factory
            again = await ticket_resume.namespace(mk)
            made.append((first, again))
        return made
    (a1, a2), (b1, b2) = _run(go())
    assert a1 == a2 and b1 == b2, "한 팩토리의 인스턴스는 같은 이름공간"
    assert a1 != b1, "두 팩토리는 다른 이름공간"
    assert re.fullmatch(r"[0-9a-f]{8}", a1)


def test_an_explicit_namespace_wins(monkeypatch):
    monkeypatch.setenv("FACTORY_RESUME_NAMESPACE", "Lap-Top_1")
    assert _run(ticket_resume.namespace()) == "laptop1"


def test_restore_refuses_a_snapshot_that_is_not_this_tickets(repo, journal):
    """이름공간이 겹쳐도 남의 스냅샷을 이 클론에 얹지 않는다 — 메시지와 기준점을 본다(리뷰 실측)."""
    plan = _snapshot_of(repo, journal, lambda ws: (ws / "app.txt").write_text("mine\n"))
    # another factory's ticket 6 snapshot ends up in OUR ticket 5's ref (a colliding namespace)
    ws = repo.clone("other-factory")
    (ws / "y_other_project.txt").write_text("not yours\n")
    foreign = _run(ticket_resume.Snapshotter(str(ws), Run(6, 1), plan.snapshot_base, namespace="x", store=_STORE).take())
    _git(ws, "push", "-q", "--force", "origin", f"{foreign}:refs/factory/test/t5/g1")
    fresh = repo.clone("second")
    assert ticket_resume.restore_sync(str(fresh), plan, 5, namespace="test", store=_STORE) is False
    assert not (fresh / "y_other_project.txt").exists()
    wrong_base = Plan(MID_MODEL, 1, plan.snapshot_sha, "f" * 40, "S1")
    assert ticket_resume.restore_sync(str(fresh), wrong_base, 5, namespace="test", store=_STORE) is False
    assert _git(fresh, "status", "--porcelain") == ""


def test_listing_keeps_only_this_factorys_namespace_whatever_the_pattern(repo, journal):
    ws = repo.clone("ws")
    base = _git(ws, "rev-parse", "HEAD")
    for ns in ("test", "other"):
        (ws / "app.txt").write_text(ns)
        _run(ticket_resume.Snapshotter(str(ws), Run(5, 1), base, namespace=ns, store=_STORE).take())
    got = ticket_resume.list_refs_sync(str(repo.bare), "refs/factory/*", namespace="test")
    assert [r for r, _, _ in got] == ["refs/factory/test/t5/g1"]


def test_an_unlistable_remote_raises_instead_of_reading_as_empty():
    with pytest.raises(RuntimeError):
        ticket_resume.list_refs_sync("/nonexistent/repo.git", namespace="test")


def test_secrets_are_never_snapshotted_even_when_not_ignored(repo, journal):
    ws = repo.clone("ws")
    base = _git(ws, "rev-parse", "HEAD")
    (ws / ".env.local").write_text("SECRET=1\n")
    (ws / "deploy.pem").write_text("key\n")
    (ws / "app.txt").write_text("changed\n")
    sha = _run(ticket_resume.Snapshotter(str(ws), Run(5, 1), base, namespace="test", store=_STORE).take())
    files = _git(ws, "ls-tree", "-r", "--name-only", sha).split()
    assert "app.txt" in files and ".env.local" not in files and "deploy.pem" not in files


def test_the_snapshot_index_persists_for_the_run_and_is_closed(repo, journal):
    ws = repo.clone("ws")
    snap = ticket_resume.Snapshotter(str(ws), Run(5, 1), _git(ws, "rev-parse", "HEAD"), namespace="test", store=_STORE)
    (ws / "app.txt").write_text("a\n"); _run(snap.take())
    idx = snap._index_dir
    (ws / "app.txt").write_text("b\n"); _run(snap.take())
    assert snap._index_dir == idx and os.path.isdir(idx) and snap.count == 2
    (ws / "app.txt").unlink()
    sha = _run(snap.take())
    assert "app.txt" not in _git(ws, "ls-tree", "-r", "--name-only", sha).split(), "지운 파일은 스냅샷에서도 빠진다"
    snap.close()
    assert not os.path.exists(idx)


def test_db_operation_writes_are_fenced():
    """비멱등 SQL 이 옛 실행·새 실행에서 두 번 반영되지 않게 (리뷰)."""
    src = ast.unparse(_executor_fn("_process_db_operation_ticket"))
    i = src.index("db_ops_service.execute(project.id, analysis)")
    assert "_fence_outside_effect('db operation')" in src[max(0, i - 200):i]
    src = ast.unparse(_executor_fn("_db_op_csv_load"))
    i = src.index("db_ops_service.bulk_insert(")
    assert "_fence_outside_effect('db operation CSV load')" in src[max(0, i - 200):i]


def test_restore_refuses_this_tickets_snapshot_on_another_base(repo, journal):
    """제목은 맞아도 일지의 기준점과 다르면 거부 — 기준점 확인을 따로 고정한다(5차 리뷰)."""
    plan = _snapshot_of(repo, journal, lambda ws: (ws / "app.txt").write_text("mine\n"))
    fresh = repo.clone("second")
    assert ticket_resume.restore_sync(str(fresh), Plan(MID_MODEL, 1, plan.snapshot_sha, "f" * 40, "S1"), 5,
                                      namespace="test", store=_STORE) is False
    assert ticket_resume.restore_sync(str(fresh), plan, 5, namespace="test", store=_STORE) is True


def test_restore_checks_the_generation_in_the_subject(repo, journal):
    plan = _snapshot_of(repo, journal, lambda ws: (ws / "app.txt").write_text("mine\n"))
    ws = repo.clone("gen-two")
    (ws / "app.txt").write_text("gen two\n")
    sha = _run(ticket_resume.Snapshotter(str(ws), Run(5, 2), plan.snapshot_base, namespace="x", store=_STORE).take())
    _git(ws, "push", "-q", "--force", "origin", f"{sha}:refs/factory/test/t5/g1")   # g2's snapshot in g1's ref
    assert ticket_resume.restore_sync(str(repo.clone("second")), plan, 5, namespace="test", store=_STORE) is False


def test_the_sweep_never_creates_a_namespace(monkeypatch):
    """스위치를 한 번도 켜지 않은 팩토리 DB 에 매시 청소가 행을 만들면 안 된다(5차 리뷰)."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.models.platform_secret import PlatformSecret
    monkeypatch.delenv("FACTORY_RESUME_NAMESPACE", raising=False)
    monkeypatch.setattr(ticket_resume, "_namespace_cache", None)

    async def go():
        eng = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with eng.begin() as c:
            await c.run_sync(lambda conn: PlatformSecret.__table__.create(conn))
        mk = async_sessionmaker(eng, expire_on_commit=False)
        got = await ticket_resume.namespace(mk, create=False)
        async with mk() as db:
            rows = (await db.execute(__import__("sqlalchemy").select(PlatformSecret))).scalars().all()
        return got, rows
    got, rows = _run(go())
    assert got is None and rows == []
    src = Path(ticket_resume.__file__).read_text(encoding="utf-8")
    sweep = src[src.index("async def sweep_refs"):]
    assert "namespace(create=False)" in sweep



# ------------------------------------------------------------------ the factory's own store ----

def test_the_default_store_is_a_local_bare_repo_outside_any_checkout(tmp_path, monkeypatch):
    """Temporal·LangGraph·DBOS·OpenHands 처럼 상태는 오케스트레이터 소유 저장소에 — 프로젝트 원격이 아니다."""
    monkeypatch.setattr(ticket_resume, "DEFAULT_STORE", tmp_path / "snapshots.git")
    monkeypatch.delenv("FACTORY_SNAPSHOT_STORE", raising=False)
    assert ticket_resume.store_for("git@github.com:o/r.git", create=False) is None, "청소는 저장소를 만들지 않는다"
    got = ticket_resume.store_for("git@github.com:o/r.git")
    assert got == str(tmp_path / "snapshots.git") and (tmp_path / "snapshots.git" / "HEAD").is_file()
    assert _git(got, "config", "receive.shallowUpdate") == "true"
    assert ticket_resume.store_for("git@github.com:o/r.git", create=False) == got


@pytest.mark.parametrize("setting, expected", [
    ("origin", "git@github.com:o/r.git"),
    ("ORIGIN", "git@github.com:o/r.git"),
    ("git@store.example:factory/snapshots.git", "git@store.example:factory/snapshots.git"),
    ("https://store.example/snapshots.git", "https://store.example/snapshots.git"),
    ("github.com:factory/snapshots.git", "github.com:factory/snapshots.git"),   # scp without user: remote
    ("myalias:snapshots.git", "myalias:snapshots.git"),
])
def test_the_store_can_be_the_project_remote_or_a_shared_one(monkeypatch, setting, expected):
    monkeypatch.setenv("FACTORY_SNAPSHOT_STORE", setting)
    assert ticket_resume.store_for("git@github.com:o/r.git") == expected


@pytest.mark.parametrize("setting, kind", [
    ("/abs/store.git", "local"), ("file:///abs/store.git", "local"), ("~/s.git", "local"),
    ("file://localhost/abs/s.git", "local"), ("file://~/s.git", "invalid"),
    ("~no_such_user_xyz/s.git", "invalid"),
    ("relative/store.git", "invalid"), ("store.git", "invalid"),
    ("ssh://h/s.git", "remote"), ("git@h:s.git", "remote"), ("h:s.git", "remote"),
])
def test_store_locations_are_read_the_way_git_reads_them(setting, kind):
    assert ticket_resume.classify_store(setting)[0] == kind


def test_a_relative_store_disables_snapshots_instead_of_littering_the_checkout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FACTORY_SNAPSHOT_STORE", "relative/store.git")
    assert ticket_resume.store_for("u") is None
    assert not (tmp_path / "relative").exists()


def test_a_store_made_by_hand_still_gets_shallow_pushes_enabled(tmp_path, monkeypatch):
    path = tmp_path / "hand.git"
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
    monkeypatch.setenv("FACTORY_SNAPSHOT_STORE", str(path))
    assert ticket_resume.store_for("u") == str(path)
    assert _git(path, "config", "receive.shallowUpdate") == "true"


def test_origin_mode_never_gcs_the_project_repository(monkeypatch):
    """리뷰: origin 모드 + 로컬 경로 프로젝트면 스윕이 프로젝트의 실제 저장소에 gc 를 돌렸다."""
    monkeypatch.setenv("FACTORY_SNAPSHOT_STORE", "origin")
    assert ticket_resume.owned_local_store() is None
    monkeypatch.setenv("FACTORY_SNAPSHOT_STORE", "/abs/store.git")
    assert ticket_resume.owned_local_store() == "/abs/store.git"


def test_a_shallow_workspace_snapshots_into_a_separate_store_and_restores_from_it(tmp_path, journal, monkeypatch):
    """실제 작업공간은 depth 1 클론이다 — 그 부모 없는 커밋을 별도 저장소로 올리고 거기서 되살린다."""
    remote = tmp_path / "project.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(remote), str(seed)], check=True, capture_output=True)
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        _git(seed, "config", k, v)
    for i in range(3):
        (seed / "app.txt").write_text(f"v{i}\n")
        _git(seed, "add", "-A"); _git(seed, "commit", "-q", "-m", f"c{i}")
    _git(seed, "push", "-q", "origin", "HEAD:main")
    monkeypatch.setattr(ticket_resume, "DEFAULT_STORE", tmp_path / "store.git")
    monkeypatch.delenv("FACTORY_SNAPSHOT_STORE", raising=False)
    store = ticket_resume.store_for(str(remote))

    def shallow(name):
        d = tmp_path / name
        subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{remote}", str(d)], check=True, capture_output=True)
        assert _git(d, "rev-parse", "--is-shallow-repository") == "true"
        return d

    ws = shallow("ws")
    base = _git(ws, "rev-parse", "HEAD")
    (ws / "new.txt").write_text("work\n")
    sha = _run(ticket_resume.Snapshotter(str(ws), Run(5, 1), base, namespace="test", store=store).take())
    assert sha and _remote_ref(Path(store), "refs/factory/test/t5/g1") == sha
    assert _remote_ref(remote, "refs/factory/test/t5/g1") is None, "프로젝트 원격에는 아무것도 가지 않는다"
    fresh = shallow("fresh")
    plan = Plan(MID_MODEL, 1, sha, base, "S1")
    assert ticket_resume.restore_sync(str(fresh), plan, 5, namespace="test", store=store) is True
    assert (fresh / "new.txt").read_text() == "work\n"
    assert ticket_resume.cleanup_refs_sync(store, 5, namespace="test") == 1


def test_cleanup_without_a_store_does_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(ticket_resume, "DEFAULT_STORE", tmp_path / "never.git")
    monkeypatch.delenv("FACTORY_SNAPSHOT_STORE", raising=False)
    assert _run(ticket_resume.cleanup_refs("git@github.com:o/r.git", 5)) == 0
    assert not (tmp_path / "never.git").exists()


def _sweep_with(monkeypatch, *, setting):
    seen, gc = [], []
    monkeypatch.setattr(ticket_resume, "store_for", lambda url, **k: "/the/store")
    monkeypatch.setenv("FACTORY_SNAPSHOT_STORE", setting)
    monkeypatch.setattr(ticket_resume, "namespace", AsyncMock(return_value="test"))
    monkeypatch.setattr(ticket_resume, "list_refs_sync",
                        lambda repo, pattern=None, *, namespace: seen.append(repo) or [("refs/factory/test/t5/g1", 5, 1)])
    monkeypatch.setattr(ticket_resume, "delete_refs_sync", lambda repo, refs: len(refs))
    real_run = ticket_resume.subprocess.run
    monkeypatch.setattr(ticket_resume.subprocess, "run",
                        lambda args, **k: (gc.append(args), SimpleNamespace(returncode=0, stderr=""))[1]
                        if "gc" in args else real_run(args, **k))

    class Rows:
        def __init__(self, rows):
            self.rows = rows

        def fetchall(self):
            return self.rows

    class Sess:
        def __init__(self):
            self.n = 0

        async def execute(self, stmt, params=None):
            self.n += 1
            return Rows([("u1",), ("u2",)]) if "projects" in str(stmt) else Rows([(5, "COMPLETED", 1)])

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr("app.models.database.async_session_maker", lambda: Sess())
    assert _run(ticket_resume.sweep_refs()) == 1
    return seen, gc


def test_the_sweep_visits_one_local_store_for_every_project_and_gcs_it(tmp_path, monkeypatch):
    seen, gc = _sweep_with(monkeypatch, setting="/the/store")
    assert seen == ["/the/store"], "프로젝트가 여럿이어도 저장소 하나를 한 번"
    assert gc == [["git", "-C", "/the/store", "gc", "-q"]], "유예 있는 gc — --prune=now 는 진행 중 push 와 겹쳐 저장소를 깨뜨렸다"


def test_the_sweep_never_gcs_a_store_the_factory_does_not_own(monkeypatch):
    """origin 모드에서 '저장소'는 프로젝트 자신의 저장소다 — 참조만 지우고 gc 는 하지 않는다."""
    seen, gc = _sweep_with(monkeypatch, setting="origin")
    assert seen == ["/the/store"] and gc == []


def test_a_run_end_cleans_its_refs_in_the_store_not_the_project_remote(repo, journal, tmp_path, monkeypatch):
    monkeypatch.setattr(ticket_resume, "DEFAULT_STORE", tmp_path / "store.git")
    monkeypatch.delenv("FACTORY_SNAPSHOT_STORE", raising=False)
    store = ticket_resume.store_for(str(repo.bare))
    ws = repo.clone("ws")
    (ws / "app.txt").write_text("x\n")
    _run(ticket_resume.Snapshotter(str(ws), Run(5, 1), _git(ws, "rev-parse", "HEAD"), namespace="test",
                                   store=store).take())
    assert _remote_ref(Path(store), "refs/factory/test/t5/g1")
    assert _run(ticket_resume.cleanup_refs(str(repo.bare), 5, upto_generation=1)) == 1
    assert _remote_ref(Path(store), "refs/factory/test/t5/g1") is None



def test_a_store_recreated_under_a_running_process_gets_shallow_pushes_again(tmp_path, monkeypatch):
    """리뷰: 설정 여부를 프로세스가 기억해, 실행 중 저장소를 다시 만들면 재기동 전까지 모든 push 가 거부됐다."""
    import shutil
    path = tmp_path / "s.git"
    monkeypatch.setenv("FACTORY_SNAPSHOT_STORE", str(path))
    ticket_resume.store_for("u")
    shutil.rmtree(path)
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
    ticket_resume.store_for("u")
    assert _git(path, "config", "receive.shallowUpdate") == "true"


def test_a_configured_store_is_only_read_not_rewritten(tmp_path, monkeypatch):
    """같은 호스트 인스턴스 여럿이 config.lock 을 두고 다투지 않게 — 이미 켜져 있으면 쓰지 않는다."""
    path = tmp_path / "s.git"
    monkeypatch.setenv("FACTORY_SNAPSHOT_STORE", str(path))
    ticket_resume.store_for("u")
    writes = []
    real = ticket_resume.subprocess.run
    monkeypatch.setattr(ticket_resume.subprocess, "run",
                        lambda args, **k: (writes.append(args) if "config" in args and "--get" not in args else None,
                                           real(args, **k))[1])
    ticket_resume.store_for("u")
    assert writes == []


def test_the_owned_store_is_repacked_every_hour_even_with_nothing_to_delete(monkeypatch):
    """얕은 작업공간은 티켓마다 기준점 트리를 통째로 보낸다 — 매시 재압축이 최고점을 한 시간치로 묶는다."""
    gc = []
    monkeypatch.setenv("FACTORY_SNAPSHOT_STORE", "/the/store")
    monkeypatch.setattr(ticket_resume, "store_for", lambda url, **k: "/the/store")
    monkeypatch.setattr(ticket_resume, "namespace", AsyncMock(return_value="test"))
    monkeypatch.setattr(ticket_resume, "list_refs_sync", lambda repo, pattern=None, *, namespace: [])
    real_run = ticket_resume.subprocess.run
    monkeypatch.setattr(ticket_resume.subprocess, "run",
                        lambda args, **k: (gc.append(args), SimpleNamespace(returncode=0, stderr=""))[1]
                        if "gc" in args else real_run(args, **k))

    class Sess:
        async def execute(self, stmt, params=None):
            return SimpleNamespace(fetchall=lambda: [("u1",)])

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr("app.models.database.async_session_maker", lambda: Sess())
    assert _run(ticket_resume.sweep_refs()) == 0
    assert gc == [["git", "-C", "/the/store", "gc", "-q"]]


def test_one_unresolvable_store_does_not_stop_the_sweep(monkeypatch):
    seen = []
    monkeypatch.setattr(ticket_resume, "namespace", AsyncMock(return_value="test"))

    def store_for(url, **k):
        if url == "bad":
            raise RuntimeError("boom")
        return "/good/store"

    monkeypatch.setattr(ticket_resume, "store_for", store_for)
    monkeypatch.setattr(ticket_resume, "list_refs_sync", lambda repo, pattern=None, *, namespace: seen.append(repo) or [])
    monkeypatch.setenv("FACTORY_SNAPSHOT_STORE", "origin")

    class Sess:
        async def execute(self, stmt, params=None):
            return SimpleNamespace(fetchall=lambda: [("bad",), ("good",)])

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr("app.models.database.async_session_maker", lambda: Sess())
    _run(ticket_resume.sweep_refs())
    assert seen == ["/good/store"]
