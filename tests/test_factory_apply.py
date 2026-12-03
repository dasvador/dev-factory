"""Applying merged factory PRs (factory_apply.py + scripts/factory_apply.sh) — what may apply,
when the fleet counts as idle, the tick's hold → wait → spawn / defer, the report after the
restart, and the restart script itself against a real git checkout and a stand-in server."""
import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.services import factory_apply as fa
from app.services import worker_registry

ROOT = Path(__file__).resolve().parents[1]
BASE = "main"


def _pr(n, sha, head="factory/t1", base=BASE, merged=True, verified=True, labels=()):
    return {"number": n, "url": f"https://x/pull/{n}", "head": head, "base": base, "head_sha": "h" * 40,
            "merged_at": "2026-10-08T00:00:00Z" if merged else None, "merge_commit_sha": sha,
            "verified": verified, "labels": list(labels)}


# ------------------------------------------------------------------ what may apply ----

def test_factory_pr_of_needs_a_merged_factory_pr_into_the_base_whose_merge_commit_it_is():
    assert fa.factory_pr_of("a", [_pr(1, "a")], BASE)["number"] == 1
    assert fa.factory_pr_of("a", [_pr(1, "a", head="feat/x")], BASE) is None          # a person's PR
    assert fa.factory_pr_of("a", [_pr(1, "a", base="dev")], BASE) is None             # other base
    assert fa.factory_pr_of("a", [_pr(1, "a", merged=False)], BASE) is None
    assert fa.factory_pr_of("a", [_pr(1, "b")], BASE) is None    # a rebase-merged PR's inner commit
    assert fa.factory_pr_of("a", [], BASE) is None                                     # direct push


def test_applicable_takes_the_leading_run_of_factory_merges_only():
    p1, p2 = _pr(1, "a"), _pr(2, "c")
    run, stop = fa.applicable([("a", p1), ("b", None), ("c", p2)], blocked=[])
    assert [s for s, _ in run] == ["a"] and "b" in stop        # a person's commit stops the run
    run, stop = fa.applicable([("a", p1), ("c", p2)], blocked=[])
    assert [s for s, _ in run] == ["a", "c"] and stop is None
    run, stop = fa.applicable([("a", p1), ("c", p2)], blocked=["a"])
    assert run == [] and "막힌" in stop                         # a rolled-back commit blocks all after it
    assert fa.applicable([], blocked=[]) == ([], None)


def test_only_a_verified_unlabelled_factory_pr_applies_by_itself():
    assert fa.refusal("a", _pr(1, "a"), []) is None
    assert "검증" in fa.refusal("a", _pr(1, "a", verified=False), [])
    assert "수동" in fa.refusal("a", _pr(1, "a", labels=[fa.HUMAN_LABEL]), [])
    # no label (attaching it failed, or a person removed it) — the files still decide (review r2)
    assert "factory_apply.py" in fa.refusal("a", {**_pr(1, "a"), "sensitive": ["app/services/factory_apply.py"]}, [])
    run, stop = fa.applicable([("a", _pr(1, "a")), ("c", _pr(2, "c", verified=False))], blocked=[])
    assert [x for x, _ in run] == ["a"] and "#2" in stop


def test_verified_ok_reads_only_our_own_passing_comment_for_that_head():
    from app.services.factory_verify import marker
    ok = "## 팩토리 PR 검증 — ✅ 통과\n…\n" + marker("h1")
    assert fa.verified_ok([("me", ok)], "h1", "me")
    assert not fa.verified_ok([("me", ok)], "h2", "me")                       # a later push
    assert not fa.verified_ok([("someone", ok)], "h1", "me")                  # not our account
    assert not fa.verified_ok([("me", ok.replace("✅ 통과", "❌ 문제 있음"))], "h1", "me")
    assert not fa.verified_ok([("me", "## 팩토리 PR 검증 — ❌ 문제 있음\n✅ 통과\n" + marker("h1"))], "h1", "me")
    assert not fa.verified_ok([("me", ok + "\ntrailing")], "h1", "me")       # marker must be last


@pytest.mark.parametrize("kw, busy", [
    ({}, None),
    ({"processing": 1}, "티켓"),
    ({"testing": 2}, "CI"),
    ({"own_load": {"active_tickets": 1}}, "작업"),
    ({"own_load": {"active_llm": 1}}, "모델 호출"),
    ({"verifying": True}, "검증"),
    ({"llm_inflight": 1}, "함대 전체"),
    ({"others": [{"worker_id": "w2", "role": "worker", "state": "running"}]}, "드레인"),
    ({"others": [{"worker_id": "w2", "role": "worker", "state": "draining", "active_pipelines": 1}]}, "w2"),
    ({"others": [{"worker_id": "w2", "role": "worker", "state": "draining"}]}, None),
])
def test_fleet_idle(kw, busy):
    args = dict(own_load={}, others=[], processing=0, testing=0, verifying=False)
    args.update(kw)
    got = fa.fleet_idle(**args)
    assert (got is None) if busy is None else (busy in got)


def test_a_claim_hold_stops_claiming_without_draining_the_process():
    worker_registry.release_claims()
    assert not worker_registry.is_draining()
    worker_registry.hold_claims("x")
    try:
        assert worker_registry.is_draining() and worker_registry.claims_held() == "x"
        assert not worker_registry._state["draining"]          # the heartbeat's exit rule does not see it
    finally:
        worker_registry.release_claims()
    assert not worker_registry.is_draining()


def test_the_factory_target_query_names_real_columns():
    """Live run 2026-10-08: `Project.branch` does not exist (it is `repository_branch`) and every
    tick failed — the tick tests replace `_factory_target`, so only a real query catches it."""
    sql = str(fa._target_query(1).compile())
    assert "repository_url" in sql and "repository_branch" in sql


def test_factory_target_reads_the_project_row(monkeypatch):
    class Row:
        def first(self):
            return ("https://github.com/dasvador/dev-factory.git", None)

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, q):
            str(q.compile())          # a bad column fails here, as it did live
            return Row()

    monkeypatch.setenv("FACTORY_PROJECT_ID", "7")
    monkeypatch.setattr("app.models.async_session_maker", lambda: Session())
    assert _run(fa._factory_target()) == ("dasvador/dev-factory", "main")


# ------------------------------------------------------------------ the tick ----

@pytest.fixture
def tick(tmp_path, monkeypatch):
    """`_tick` with git / GitHub / the fleet replaced; returns a controllable namespace."""
    class T:
        pending = [("a" * 40, _pr(7, "a" * 40))]
        busy = None
        problem = None
        spawned = []
        alerts = []
        drained = []
        undrained = []
        collisions = []

    monkeypatch.setattr(fa, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(fa, "RESULT_FILE", tmp_path / "result.json")
    monkeypatch.setattr(fa, "_said", {})

    async def target():
        return ("dasvador/dev-factory", BASE)

    async def remote_for(repo):
        return "personal"

    async def checkout_problem(base):
        return T.problem

    async def pending(repo, remote, base):
        return [x for x, _ in T.pending]

    async def factory_pr(repo, base, sha):
        return dict(T.pending).get(sha)

    async def no_collisions(target):
        return T.collisions

    async def undrain():
        T.undrained.append(1)

    async def busy():
        return T.busy

    async def drain(reason):
        T.drained.append(reason)

    async def git_out(*args):
        return "p" * 40 if args[:2] == ("rev-parse", "HEAD") else ""

    async def alert(text):
        T.alerts.append(text)

    monkeypatch.setattr(fa, "_factory_target", target)
    monkeypatch.setattr(fa, "_remote_for", remote_for)
    monkeypatch.setattr(fa, "_checkout_problem", checkout_problem)
    monkeypatch.setattr(fa, "_pending", pending)
    monkeypatch.setattr(fa, "_factory_pr", factory_pr)
    monkeypatch.setattr(fa, "_untracked_collisions", no_collisions)
    monkeypatch.setattr(fa, "_undrain_siblings", undrain)
    monkeypatch.setattr(fa, "_busy", busy)
    monkeypatch.setattr(fa, "_drain_siblings", drain)
    monkeypatch.setattr(fa, "_git_out", git_out)
    monkeypatch.setattr(fa, "_alert", alert)
    monkeypatch.setattr(fa, "_spawn", lambda prev, target: T.spawned.append((prev, target)))
    T.spawned, T.alerts, T.drained, T.undrained, T.collisions = [], [], [], [], []
    worker_registry.release_claims()
    yield T
    worker_registry.release_claims()


def _run(coro):
    return asyncio.run(coro)


def test_tick_holds_first_then_spawns_once_the_fleet_is_idle(tick):
    tick.busy = "처리 중인 티켓 1건"
    assert _run(fa.run_once()) == "holding"
    assert worker_registry.claims_held() and tick.drained and not tick.spawned
    assert _run(fa.run_once()) == "waiting"          # still busy: wait, never force
    assert not tick.spawned
    tick.busy = None
    assert _run(fa.run_once()) == "spawned"
    assert tick.spawned == [("p" * 40, "a" * 40)]
    st = fa.load_state()
    assert st["applying"]["target"] == "a" * 40 and st["applying"]["prs"][0]["number"] == 7
    assert _run(fa.run_once()) == "applying"         # the script owns it until it reports
    assert len(tick.spawned) == 1


def test_tick_defers_when_the_fleet_stays_busy_past_the_drain_window(tick, monkeypatch):
    tick.busy = "처리 중인 티켓 1건"
    assert _run(fa.run_once()) == "holding"
    st = fa.load_state()
    st["hold_since"] = time.time() - fa.drain_seconds() - 1
    fa.save_state(st)
    assert _run(fa.run_once()) == "deferred"
    assert not worker_registry.claims_held() and not tick.spawned
    assert tick.alerts and "미룹니다" in tick.alerts[0]
    tick.busy = None
    assert _run(fa.run_once()) == "deferred"         # until the defer window passes
    st = fa.load_state()
    st["deferred_until"] = time.time() - 1
    fa.save_state(st)
    assert _run(fa.run_once()) == "holding"          # a fresh drain, not an immediate restart


def test_tick_does_nothing_in_a_checkout_a_person_is_working_in(tick):
    tick.problem = "체크아웃에 커밋되지 않은 수정이 있습니다"
    worker_registry.hold_claims("earlier")
    assert _run(fa.run_once()) == "checkout"
    assert not worker_registry.claims_held() and not tick.spawned


def test_tick_releases_the_hold_when_nothing_is_left_to_apply(tick):
    assert _run(fa.run_once()) == "holding"
    tick.pending = [("b" * 40, None)]                # e.g. a person pulled it manually meanwhile
    assert _run(fa.run_once()) is None
    assert not worker_registry.claims_held()


def test_a_person_s_commit_first_is_never_applied(tick):
    tick.pending = [("b" * 40, None), ("a" * 40, _pr(7, "a" * 40))]
    assert _run(fa.run_once()) is None
    assert not worker_registry.claims_held() and not tick.spawned


def test_report_after_a_rollback_blocks_the_commits_and_opens_a_revert_pr(tick, monkeypatch):
    shas = ["a" * 40]
    fa.save_state({"applying": {"prev": "p" * 40, "target": shas[0], "shas": shas,
                                "prs": [{"number": 7, "url": "u"}], "started_at": time.time()}})
    fa.RESULT_FILE.write_text(json.dumps({"prev": "p" * 40, "target": shas[0], "outcome": "rolled_back",
                                          "detail": "/health → 500"}))
    reverts, comments = [], []

    async def revert(repo, remote, base, s, prs, why):
        reverts.append((s, why))
        return "https://x/pull/9"

    async def comment(repo, number, body):
        comments.append((number, body))

    monkeypatch.setattr(fa, "_open_revert_pr", revert)
    monkeypatch.setattr(fa, "_comment", comment)
    assert _run(fa.run_once()) == "reported"
    st = fa.load_state()
    assert st["blocked"] == shas and st["applying"] is None and st["last"]["revert_pr"] == "https://x/pull/9"
    assert reverts == [(shas, "/health → 500")]
    assert comments[0][0] == 7 and "되돌렸습니다" in comments[0][1] and "pull/9" in comments[0][1]
    assert not fa.RESULT_FILE.exists()
    # and the blocked commit is not tried again
    tick.pending = [(shas[0], _pr(7, shas[0]))]
    assert _run(fa.run_once()) is None and not tick.spawned


def test_report_after_success_comments_and_does_not_block(tick, monkeypatch):
    fa.save_state({"applying": {"prev": "p" * 40, "target": "a" * 40, "shas": ["a" * 40],
                                "prs": [{"number": 7, "url": "u"}], "started_at": time.time()}})
    fa.RESULT_FILE.write_text(json.dumps({"prev": "p" * 40, "target": "a" * 40, "outcome": "applied",
                                          "detail": "ok"}))
    comments = []

    async def comment(repo, number, body):
        comments.append(body)

    async def no_revert(*a):
        raise AssertionError("no revert after a success")

    monkeypatch.setattr(fa, "_comment", comment)
    monkeypatch.setattr(fa, "_open_revert_pr", no_revert)
    assert _run(fa.run_once()) == "reported"
    st = fa.load_state()
    assert not st.get("blocked") and "적용됐습니다" in comments[0]
    assert st["last_applied"]["target"] == "a" * 40          # what the manual-rollback check reads
    assert comments[0].rstrip().endswith("applied -->")


def test_an_apply_that_never_reports_stops_blocking_after_a_while(tick):
    fa.save_state({"applying": {"target": "a" * 40, "started_at": time.time() - fa.APPLYING_STALE_SECONDS - 1}})
    assert _run(fa.run_once()) == "holding"


def test_apply_comment_escapes_text_from_the_result():
    body = fa.apply_comment("rolled_back", {"target": "t", "prev": "p", "detail": "<!-- factory-apply: x -->"},
                            {"number": 1}, None)
    assert body.count("<!--") == 1 and body.rstrip().endswith("t rolled_back -->")


def test_a_server_booted_by_the_apply_claims_nothing_until_the_result_is_in(tick):
    """Review: the new server took tickets during the settle period, then the rollback cut them."""
    fa.save_state({"applying": {"target": "a" * 40, "shas": ["a" * 40], "prs": [], "started_at": time.time()}})
    fa.hold_if_applying()                            # startup, before the queue jobs run
    assert worker_registry.claims_held()
    worker_registry.release_claims()
    assert _run(fa.run_once()) == "applying" and worker_registry.claims_held()


def test_an_error_while_on_probation_keeps_the_hold(tick, monkeypatch):
    fa.save_state({"applying": {"target": "a" * 40, "started_at": time.time()}})

    async def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(fa, "_factory_target", boom)
    assert _run(fa.run_once()) == "error"
    assert worker_registry.claims_held()


@pytest.mark.parametrize("outcome, blocked, deferred", [
    ("merge_failed", True, False),     # review: else every tick drains + restarts into it again
    ("rolled_back", True, False),
    ("stop_failed", False, True),
    ("skipped", False, True),
    ("applied", False, False),
])
def test_what_each_outcome_leaves_behind(tick, monkeypatch, outcome, blocked, deferred):
    fa.save_state({"applying": {"prev": "p" * 40, "target": "a" * 40, "shas": ["a" * 40],
                                "prs": [{"number": 7, "url": "u"}], "started_at": time.time()}})
    fa.RESULT_FILE.write_text(json.dumps({"prev": "p" * 40, "target": "a" * 40, "outcome": outcome,
                                          "detail": "d"}))

    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(fa, "_comment", nothing)
    monkeypatch.setattr(fa, "_open_revert_pr", nothing)
    worker_registry.hold_claims("probation")
    assert _run(fa.run_once()) == "reported"
    st = fa.load_state()
    assert bool(st.get("blocked")) is blocked
    assert ("last_applied" in st) is (outcome == "applied")     # only a real apply moves it
    assert (float(st.get("deferred_until") or 0) > time.time()) is deferred
    assert not worker_registry.claims_held()          # the probation hold ends with the report


def test_an_untracked_file_in_the_way_stops_it_before_any_restart(tick):
    tick.collisions = ["runner/x.py"]
    assert _run(fa.run_once()) == "collision"
    assert not worker_registry.claims_held() and not tick.drained and not tick.spawned


def test_a_deferred_apply_gives_the_drained_workers_back(tick):
    tick.busy = "처리 중인 티켓 1건"
    assert _run(fa.run_once()) == "holding" and tick.drained
    st = fa.load_state()
    st["hold_since"] = time.time() - fa.drain_seconds() - 1
    fa.save_state(st)
    assert _run(fa.run_once()) == "deferred"
    assert tick.undrained and "hold_since" not in fa.load_state()


def test_a_stop_that_keeps_failing_backs_off(tick, monkeypatch):
    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(fa, "_comment", nothing)
    waits = []
    for _ in range(3):
        fa.save_state({**fa.load_state(), "applying": {"prev": "p" * 40, "target": "a" * 40, "shas": ["a" * 40],
                                                      "prs": [], "started_at": time.time()}})
        fa.RESULT_FILE.write_text(json.dumps({"prev": "p", "target": "a" * 40, "outcome": "stop_failed"}))
        assert _run(fa.run_once()) == "reported"
        waits.append(fa.load_state()["deferred_until"] - time.time())
    assert waits[0] < waits[1] < waits[2]                  # review r2: not every 30 min forever


def test_a_script_that_cannot_be_launched_does_not_sit_on_the_hold(tick, monkeypatch):
    def fail(prev, target):
        raise OSError("no bash")
    monkeypatch.setattr(fa, "_spawn", fail)
    assert _run(fa.run_once()) == "holding"
    assert _run(fa.run_once()) == "error"
    st = fa.load_state()
    assert not st.get("applying") and not worker_registry.claims_held() and tick.alerts


def test_waiting_drains_workers_that_started_after_the_hold(tick):
    tick.busy = "처리 중인 티켓 1건"
    _run(fa.run_once())
    _run(fa.run_once())
    assert len(tick.drained) == 2


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", BASE)
    _git(r, "config", "user.email", "t@t")
    _git(r, "config", "user.name", "t")
    shas = []
    for i in range(3):
        (r / f"f{i}.txt").write_text(str(i))
        _git(r, "add", ".")
        _git(r, "commit", "-qm", f"c{i}")
        shas.append(_git(r, "rev-parse", "HEAD"))
    monkeypatch.setattr(fa, "FACTORY_ROOT", r)
    return r, shas


def test_a_manual_rollback_below_the_applied_commit_blocks_it(repo, tmp_path, monkeypatch):
    """Review: a person's `git reset` + restart after a late bug was undone by the next tick."""
    r, shas = repo
    monkeypatch.setattr(fa, "STATE_FILE", tmp_path / "state.json")
    alerts = []

    async def alert(t):
        alerts.append(t)
    monkeypatch.setattr(fa, "_alert", alert)
    state = {"last_applied": {"target": shas[2]},
             # a later attempt's outcome overwrote `last` — must not hide the rollback (review r2)
             "last": {"outcome": "skipped", "target": "x" * 40}}
    _git(r, "reset", "-q", "--hard", shas[0])
    assert _run(fa._note_manual_rollback(state)) is True
    assert set(state["blocked"]) == {shas[1], shas[2]} and alerts
    assert _run(fa._note_manual_rollback(state)) is False          # once
    # still on (or past) the applied commit: nothing to note
    _git(r, "reset", "-q", "--hard", shas[2])
    assert _run(fa._note_manual_rollback({"last_applied": {"target": shas[2]}})) is False


def test_untracked_collisions_are_files_the_target_adds_that_already_sit_there(repo):
    r, shas = repo
    _git(r, "reset", "-q", "--hard", shas[0])
    assert _run(fa._untracked_collisions(shas[2])) == []
    (r / "f2.txt").write_text("someone's scratch file")
    assert _run(fa._untracked_collisions(shas[2])) == ["f2.txt"]


def test_untracked_collisions_see_a_rename_target(repo):
    """Review r2: `--diff-filter=A` with rename detection reported a rename as R, not A."""
    r, shas = repo
    _git(r, "mv", "f0.txt", "moved.txt")
    _git(r, "commit", "-qm", "rename")
    target = _git(r, "rev-parse", "HEAD")
    _git(r, "reset", "-q", "--hard", shas[2])
    (r / "moved.txt").write_text("someone's scratch file")
    assert _run(fa._untracked_collisions(target)) == ["moved.txt"]


def test_ignored_files_are_collisions_too(repo):
    """Review r3: skipping ignored files let a PR overwrite the gitignored start-local.sh, and
    the rollback then deleted it for good."""
    r, shas = repo
    (r / "start-local.sh").write_text("from the PR")
    _git(r, "add", "start-local.sh")
    _git(r, "commit", "-qm", "track it")
    target = _git(r, "rev-parse", "HEAD")
    _git(r, "reset", "-q", "--hard", shas[2])
    (r / ".git" / "info").mkdir(exist_ok=True)
    (r / ".git" / "info" / "exclude").write_text("start-local.sh\n")
    (r / "start-local.sh").write_text("the local one")
    assert _run(fa._untracked_collisions(target)) == ["start-local.sh"]


def test_non_ascii_paths_are_seen(repo):
    r, shas = repo
    (r / "한글.md").write_text("x")
    _git(r, "add", "한글.md")
    _git(r, "commit", "-qm", "ko")
    target = _git(r, "rev-parse", "HEAD")
    _git(r, "reset", "-q", "--hard", shas[2])
    (r / "한글.md").write_text("local")
    assert _run(fa._untracked_collisions(target)) == ["한글.md"]


def test_rollback_failed_halts_the_queue_until_a_person_clears_it(tick, monkeypatch):
    """Review r3: the server that failed its checks took tickets right after the report."""
    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(fa, "_comment", nothing)
    monkeypatch.setattr(fa, "_open_revert_pr", nothing)
    fa.save_state({"applying": {"prev": "p" * 40, "target": "a" * 40, "shas": ["a" * 40], "prs": [],
                                "started_at": time.time()}})
    fa.RESULT_FILE.write_text(json.dumps({"prev": "p", "target": "a" * 40, "outcome": "rollback_failed",
                                          "detail": "won't stop"}))
    assert _run(fa.run_once()) == "reported"
    assert worker_registry.claims_held()
    worker_registry.release_claims()
    fa.hold_if_applying()                                  # a restart keeps it halted
    assert worker_registry.claims_held()
    tick.pending = [("b" * 40, _pr(8, "b" * 40))]
    assert _run(fa.run_once()) == "halted" and not tick.spawned   # nothing applies on top
    st = fa.load_state()
    st.pop("halted")
    fa.save_state(st)
    assert _run(fa.run_once()) == "holding"                # cleared: back to normal


def test_a_server_up_before_a_rollback_failed_report_holds_from_the_start(tick):
    fa.RESULT_FILE.write_text(json.dumps({"outcome": "rollback_failed", "target": "a" * 40}))
    fa.hold_if_applying()
    assert worker_registry.claims_held()


def test_halt_is_recorded_even_if_the_follow_ups_fail(tick, monkeypatch):
    def boom(*a, **k):
        raise OSError("gh not found")
    monkeypatch.setattr(fa, "_open_revert_pr", boom)
    fa.save_state({"applying": {"prev": "p", "target": "a" * 40, "shas": ["a" * 40], "prs": [],
                                "started_at": time.time()}})
    fa.RESULT_FILE.write_text(json.dumps({"prev": "p", "target": "a" * 40, "outcome": "rollback_failed"}))
    assert _run(fa.run_once()) == "error"
    assert fa.halted() and worker_registry.claims_held()


def test_losing_the_factory_project_mid_hold_lets_go(tick, monkeypatch):
    """Review r3: an early return kept the in-memory hold until the next restart."""
    assert _run(fa.run_once()) == "holding"

    async def none():
        return None
    monkeypatch.setattr(fa, "_factory_target", none)
    assert _run(fa.run_once()) is None
    assert not worker_registry.claims_held() and tick.undrained


def test_a_github_outage_mid_hold_lets_go_fully(tick, monkeypatch):
    assert _run(fa.run_once()) == "holding"

    async def down(repo, remote, base):
        raise RuntimeError("fetch failed")
    monkeypatch.setattr(fa, "_pending", down)
    assert _run(fa.run_once()) == "error"
    assert not worker_registry.claims_held() and tick.undrained
    assert "hold_since" not in fa.load_state()             # a fresh drain clock afterwards


# ------------------------------------------------------------------ the restart script ----

SERVER = r'''
import http.server, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
'''


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def checkout(tmp_path):
    """A git checkout with two commits and start/stop commands that serve only when the
    checkout has no BROKEN file — a stand-in for the factory booting or not."""
    repo = tmp_path / "factory"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", BASE)
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "app.txt").write_text("v1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "v1")
    prev = _git(repo, "rev-parse", "HEAD")
    port = _free_port()
    (tmp_path / "server.py").write_text(SERVER)
    pidf = tmp_path / "server.pid"
    start = tmp_path / "start.sh"
    start.write_text(f"#!/bin/bash\ncd {repo}\n[ -f BROKEN ] && exit 0\n"
                     f"nohup {sys.executable} {tmp_path / 'server.py'} {port} >/dev/null 2>&1 &\n"
                     f"echo $! > {pidf}\nsleep 0.5\n")
    stop = tmp_path / "stop.sh"
    stop.write_text(f"#!/bin/bash\n[ -f {pidf} ] && kill $(cat {pidf}) 2>/dev/null; rm -f {pidf}; exit 0\n")
    env = {**os.environ, "FACTORY_START_CMD": f"bash {start}", "FACTORY_STOP_CMD": f"bash {stop}",
           "FACTORY_APPLY_BASE_URL": f"http://127.0.0.1:{port}",
           "FACTORY_APPLY_BOOT_SECONDS": "4", "FACTORY_APPLY_SETTLE_SECONDS": "0"}
    subprocess.run(["bash", str(start)], check=True)

    class C:
        pass
    c = C()
    c.repo, c.prev, c.env, c.result, c.pidf = repo, prev, env, tmp_path / "result.json", pidf
    c.port = port
    yield c
    subprocess.run(["bash", str(stop)])


def _commit(c, name, text):
    (c.repo / name).write_text(text)
    _git(c.repo, "checkout", "-q", "-b", "feature")
    _git(c.repo, "add", ".")
    _git(c.repo, "commit", "-qm", name)
    target = _git(c.repo, "rev-parse", "HEAD")
    _git(c.repo, "checkout", "-q", BASE)       # the branch stays at prev; target is only fetched
    return target


def _apply(c, target, prev=None):
    subprocess.run(["bash", str(ROOT / "scripts" / "factory_apply.sh"), str(c.repo), prev or c.prev, target,
                    str(c.result)], env=c.env, capture_output=True, timeout=60)
    return json.loads(c.result.read_text())


def _serving(c):
    import urllib.request
    try:
        return urllib.request.urlopen(f"http://127.0.0.1:{c.port}/health", timeout=2).status == 200
    except OSError:
        return False


def test_script_applies_a_healthy_target(checkout):
    target = _commit(checkout, "app.txt", "v2\n")
    res = _apply(checkout, target)
    assert res["outcome"] == "applied", res
    assert _git(checkout.repo, "rev-parse", "HEAD") == target and _serving(checkout)


def test_script_rolls_back_a_target_that_does_not_come_up(checkout):
    target = _commit(checkout, "BROKEN", "x\n")
    res = _apply(checkout, target)
    assert res["outcome"] == "rolled_back", res
    assert "/health" in res["detail"]
    assert _git(checkout.repo, "rev-parse", "HEAD") == checkout.prev
    assert _git(checkout.repo, "rev-parse", "--abbrev-ref", "HEAD") == BASE
    assert not (checkout.repo / "BROKEN").exists() and _serving(checkout)


def test_script_leaves_a_moved_checkout_alone(checkout):
    target = _commit(checkout, "app.txt", "v2\n")
    (checkout.repo / "other.txt").write_text("a person's commit\n")
    _git(checkout.repo, "add", ".")
    _git(checkout.repo, "commit", "-qm", "manual")
    moved = _git(checkout.repo, "rev-parse", "HEAD")
    res = _apply(checkout, target)
    assert res["outcome"] == "skipped", res
    assert _git(checkout.repo, "rev-parse", "HEAD") == moved and _serving(checkout)


def test_script_does_nothing_when_the_old_server_will_not_stop(checkout):
    """Review: a stop that left the old server answering made the checks judge OLD code."""
    target = _commit(checkout, "app.txt", "v2\n")
    env = {**checkout.env, "FACTORY_STOP_CMD": "true", "FACTORY_APPLY_STOP_SECONDS": "2"}
    subprocess.run(["bash", str(ROOT / "scripts" / "factory_apply.sh"), str(checkout.repo), checkout.prev,
                    target, str(checkout.result)], env=env, capture_output=True, timeout=60)
    res = json.loads(checkout.result.read_text())
    assert res["outcome"] == "stop_failed", res
    assert _git(checkout.repo, "rev-parse", "HEAD") == checkout.prev


def test_script_does_not_move_the_checkout_under_a_server_it_cannot_stop(checkout, tmp_path):
    """Rollback phase, review r2: the unhealthy server will not stop → leave the checkout on the
    code it runs and say rollback_failed, instead of reporting 'rolled_back' over it."""
    target = _commit(checkout, "app.txt", "v2\n")
    # the target "boots" but its smoke check fails: answer 500 on /tickets
    srv = (tmp_path / "server.py").read_text().replace(
        "self.send_response(200)", "self.send_response(500 if self.path == '/tickets' else 200)")
    (tmp_path / "server.py").write_text(srv)
    once = tmp_path / "stopped-once"
    stop = tmp_path / "stop_once.sh"
    stop.write_text(f"#!/bin/bash\n[ -f {once} ] && exit 0\ntouch {once}\n"
                    f"[ -f {checkout.pidf} ] && kill $(cat {checkout.pidf}); rm -f {checkout.pidf}\n")
    env = {**checkout.env, "FACTORY_STOP_CMD": f"bash {stop}", "FACTORY_APPLY_STOP_SECONDS": "2"}
    subprocess.run(["bash", str(ROOT / "scripts" / "factory_apply.sh"), str(checkout.repo), checkout.prev,
                    target, str(checkout.result)], env=env, capture_output=True, timeout=90)
    res = json.loads(checkout.result.read_text())
    assert res["outcome"] == "rollback_failed", res
    assert _git(checkout.repo, "rev-parse", "HEAD") == target


def test_script_never_discards_local_edits():
    """The rollback is `reset --keep` (refuses when an uncommitted edit is in the way) — never
    `--hard` — and nothing in the script stashes, cleans or checks out over the tree."""
    script = (ROOT / "scripts" / "factory_apply.sh").read_text()
    code = "\n".join(ln for ln in script.splitlines() if not ln.lstrip().startswith("#"))
    assert "reset -q --keep" in code
    for bad in ("--hard", "git stash", "git clean", "git checkout"):
        assert bad not in code, bad


def test_no_shutdown_stops_the_local_deployments():
    """Decision 2026-10-05: apps outlive a factory restart — the apply restarts the factory by
    itself and must not take every deployed app down with it."""
    import ast
    src = (ROOT / "app" / "main.py").read_text()
    lifespan = next(n for n in ast.walk(ast.parse(src))
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan")
    calls = {getattr(c.func, "attr", None) for c in ast.walk(lifespan) if isinstance(c, ast.Call)}
    assert "stop_all" not in calls
