"""Branch flow step 2 — the rules that turn a PR's checks into the next action."""
from app.services.ticket_pr_watch import deploy_verdict, DEPLOY_NOT_RUN_SECONDS, decide, repo_slug, summarize_checks, MAX_FIX_TICKETS, NO_CHECKS_GRACE_SECONDS

RUN_OK = {"__typename": "CheckRun", "name": "check", "status": "COMPLETED", "conclusion": "SUCCESS"}
RUN_FAIL = {"__typename": "CheckRun", "name": "check", "status": "COMPLETED", "conclusion": "FAILURE",
            "detailsUrl": "https://github.com/a/b/actions/runs/42/job/7"}
RUN_BUSY = {"__typename": "CheckRun", "name": "check", "status": "IN_PROGRESS", "conclusion": ""}
CTX_OK = {"__typename": "StatusContext", "context": "independent-review", "state": "SUCCESS"}


def test_summarize_checks():
    assert summarize_checks([]) == ("none", [])
    assert summarize_checks([RUN_OK, CTX_OK])[0] == "passed"
    assert summarize_checks([RUN_OK, RUN_BUSY])[0] == "pending"
    state, failed = summarize_checks([RUN_FAIL, RUN_BUSY])
    assert state == "failed" and failed[0][0] == "check"
    # a required check that has not reported is pending — never passed by absence
    assert summarize_checks([CTX_OK], required=["check"])[0] == "pending"
    # only required ones count
    assert summarize_checks([RUN_FAIL | {"name": "optional"}, RUN_OK], required=["check"])[0] == "passed"


def _pr(**kw):
    return {"state": "OPEN", "headRefOid": "abc", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", **kw}


def test_decide():
    d = lambda pr, cs, **kw: decide(pr, cs, merge_policy=kw.get("mp"), handled_sha=kw.get("h"),
                                    fix_count=kw.get("n", 0), age_seconds=kw.get("age", 0))
    assert d(_pr(state="MERGED"), "passed") == "merged"
    assert d(_pr(state="CLOSED"), "failed") == "closed"
    assert d(_pr(), "pending") == "wait"
    assert d(_pr(), "failed") == "fix_checks"
    assert d(_pr(), "failed", h="abc") == "wait"                       # already filed for this head
    assert d(_pr(), "failed", n=MAX_FIX_TICKETS) == "needs_human"
    assert d(_pr(), "none") == "wait"
    assert d(_pr(), "none", age=NO_CHECKS_GRACE_SECONDS) == "no_checks"
    assert d(_pr(mergeable="CONFLICTING"), "passed", mp="factory") == "conflict"
    assert d(_pr(mergeStateStatus="BEHIND"), "passed", mp="factory") == "update_branch"
    assert d(_pr(), "passed", mp="factory") == "merge"
    assert d(_pr(), "passed") == "wait"                                # external: a person merges


def test_repo_slug():
    assert repo_slug("https://github.com/acme/x.git") == "acme/x"
    assert repo_slug("git@github.com:a/b.git") == "a/b"
    assert repo_slug("/tmp/origin.git") is None


def test_deploy_verdict():
    wf = ["deploy.yml"]
    run = lambda **kw: {"path": ".github/workflows/deploy.yml", "name": "Deploy", "status": "completed",
                        "conclusion": "success", **kw}
    ci = {"path": ".github/workflows/ci.yml", "name": "CI", "status": "completed", "conclusion": "failure"}
    assert deploy_verdict([run()], wf, 0)[0] == "succeeded"
    assert deploy_verdict([run(), ci], wf, 0)[0] == "succeeded"           # only deploy workflows count
    assert deploy_verdict([run(status="in_progress", conclusion=None)], wf, 0)[0] == "running"
    state, failed = deploy_verdict([run(conclusion="failure")], wf, 0)
    assert state == "failed" and len(failed) == 1
    assert deploy_verdict([ci], wf, 0)[0] == "waiting"
    assert deploy_verdict([ci], wf, DEPLOY_NOT_RUN_SECONDS)[0] == "not_run"  # path filters skipped it
