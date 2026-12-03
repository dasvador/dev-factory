"""Branch flow, step 2: watch each ticket's PR — the repository's own checks decide, then merge
(docs/architecture/branch-flow.md).

A branch-flow ticket ends COMPLETED with its work on `ticket/{id}` and an open PR (step 1). This
job looks at those PRs every couple of minutes:

- checks still running (or not reported yet) → wait
- a check failed → a fix ticket on the SAME branch (its push updates the PR), with the failing
  checks and the tail of the failed job's log; at most MAX_FIX_TICKETS per PR, then a person
- conflict with the base → `conflict` (a person — resolving needs history the shallow clone lacks)
- behind the base only (a protection rule wants it up to date) → `gh pr update-branch`
- all green → merge when `projects.merge_policy == "factory"`; otherwise wait for a person or the
  repository's own auto-merge
- merged / closed elsewhere → recorded

The PR's state lives on the ticket whose branch it is (`tickets.pr_state`, the "root" ticket:
`work_branch == "ticket/{its id}"`). Fix tickets share the branch and are not roots.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

MAX_FIX_TICKETS = 3
NO_CHECKS_GRACE_SECONDS = 15 * 60   # a PR with no check at all after this → a person decides
FIX_TITLE_PREFIX = "[PR Check]"
LOG_TAIL_LINES = 150
ACTIVE_STATES = (None, "open", "checks_failed")   # still being driven by this job

_PENDING_RUN = {"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED", "EXPECTED"}
_PASSED = {"SUCCESS", "NEUTRAL", "SKIPPED"}


def enabled(environ=None) -> bool:
    e = os.environ if environ is None else environ
    return (e.get("TICKET_PR_WATCH") or "on").strip().lower() not in ("0", "off", "false", "no")


def repo_slug(url: Optional[str]) -> Optional[str]:
    """`owner/name` of a GitHub URL (https or ssh), else None."""
    m = re.match(r"(?:https://github\.com/|git@github\.com:)([^/]+)/(.+?)(?:\.git)?/?$", (url or "").strip())
    return f"{m.group(1)}/{m.group(2)}" if m else None


def _check(item: dict) -> Tuple[str, str, Optional[str]]:
    """(name, pending|passed|failed, details url) of one statusCheckRollup entry."""
    if item.get("__typename") == "StatusContext" or "context" in item:
        state = (item.get("state") or "").upper()
        verdict = "passed" if state == "SUCCESS" else "pending" if state in _PENDING_RUN else "failed"
        return item.get("context") or "?", verdict, item.get("targetUrl")
    status = (item.get("status") or "").upper()
    conclusion = (item.get("conclusion") or "").upper()
    if status and status != "COMPLETED":
        verdict = "pending"
    elif conclusion in _PASSED:
        verdict = "passed"
    elif not conclusion:
        verdict = "pending"
    else:
        verdict = "failed"
    return item.get("name") or "?", verdict, item.get("detailsUrl")


def summarize_checks(rollup: Optional[Sequence[dict]], required: Optional[Sequence[str]] = None
                     ) -> Tuple[str, List[Tuple[str, Optional[str]]]]:
    """`(state, failed)` — state is `none` | `pending` | `failed` | `passed`.

    With `required`, only those names count, and a required check that has not reported yet is
    pending (never "passed by absence"). Without it, every reported check counts."""
    checks = [_check(i) for i in (rollup or [])]
    if required:
        names = {n for n, _, _ in checks}
        checks = [c for c in checks if c[0] in set(required)]
        if any(r not in names for r in required):
            checks.append(("(not reported yet)", "pending", None))
    if not checks:
        return "none", []
    failed = [(n, u) for n, v, u in checks if v == "failed"]
    if failed:
        return "failed", failed
    if any(v == "pending" for _, v, _ in checks):
        return "pending", []
    return "passed", []


def decide(pr: dict, checks_state: str, *, merge_policy: Optional[str], handled_sha: Optional[str],
           fix_count: int, age_seconds: Optional[float]) -> str:
    """What to do with one PR. Pure, so the rules are tested without GitHub."""
    state = (pr.get("state") or "").upper()
    if state == "MERGED":
        return "merged"
    if state == "CLOSED":
        return "closed"
    head = pr.get("headRefOid")
    if checks_state == "failed":
        if handled_sha and handled_sha == head:
            return "wait"            # a fix for this head is already queued or done
        return "needs_human" if fix_count >= MAX_FIX_TICKETS else "fix_checks"
    if checks_state == "pending":
        return "wait"
    if checks_state == "none":
        if age_seconds is not None and age_seconds >= NO_CHECKS_GRACE_SECONDS:
            return "no_checks"
        return "wait"                # checks may not have registered yet
    # passed
    if (pr.get("mergeable") or "").upper() == "CONFLICTING":
        return "conflict"
    if (pr.get("mergeStateStatus") or "").upper() == "BEHIND":
        return "update_branch"
    if (merge_policy or "").strip().lower() == "factory":
        return "merge"
    return "wait"                    # external: a person or the repository's auto-merge merges


def fix_description(root, failed: Sequence[Tuple[str, Optional[str]]], log_tail: str, pr_url: str) -> str:
    names = ", ".join(n for n, _ in failed)
    lines = [
        f"## PR 검사 실패 (자동 생성)", "",
        f"원래 티켓: #{root.id} - {root.title}",
        f"PR: {pr_url}",
        f"실패한 검사: {names}", "",
        "이 브랜치에서 실패 원인을 고쳐 주세요. 저장소 지침(AGENTS.md/CLAUDE.md)이 정한 검사를 "
        "직접 돌려 통과를 확인하세요. 검사를 끄거나 건너뛰게 바꾸지 마세요.",
    ]
    for n, u in failed:
        if u:
            lines.append(f"- {n}: {u}")
    if log_tail.strip():
        lines += ["", "### 실패한 job 로그 (끝부분)", "```", log_tail.strip(), "```"]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# GitHub
# ---------------------------------------------------------------------------

async def _gh(args: Sequence[str], timeout: int = 120) -> Tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "gh", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"})
    except OSError as e:   # no gh on PATH
        return 127, "", str(e)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", f"timed out after {timeout}s"
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


PR_FIELDS = "number,state,url,headRefOid,mergeable,mergeStateStatus,statusCheckRollup,createdAt,mergeCommit"


async def view_pr(slug: str, branch: str) -> Optional[dict]:
    code, out, err = await _gh(["pr", "view", branch, "-R", slug, "--json", PR_FIELDS])
    if code != 0:
        logger.warning(f"[PRWatch] gh pr view {slug} {branch} failed: {err.strip()[:200]}")
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


async def failed_log_tail(slug: str, failed: Sequence[Tuple[str, Optional[str]]]) -> str:
    """Tail of the first failed Actions job's log (`gh run view --log-failed`), best effort."""
    for _name, url in failed:
        m = re.search(r"/actions/runs/(\d+)", url or "")
        if not m:
            continue
        code, out, _ = await _gh(["run", "view", m.group(1), "-R", slug, "--log-failed"], timeout=180)
        if code == 0 and out.strip():
            return "\n".join(out.splitlines()[-LOG_TAIL_LINES:])[-12000:]
    return ""


def _age_seconds(pr: dict) -> Optional[float]:
    try:
        created = datetime.fromisoformat((pr.get("createdAt") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - created).total_seconds()


# ---------------------------------------------------------------------------
# one tick
# ---------------------------------------------------------------------------

async def run_once() -> None:
    """Drive every open ticket PR of the branch-flow projects one step. Never raises."""
    try:
        await _run_once()
    except Exception as e:  # noqa: BLE001 — a scheduler job must not die
        logger.error(f"[PRWatch] tick failed: {e}", exc_info=True)


async def _run_once() -> None:
    from sqlalchemy import select, func
    from sqlalchemy.orm import selectinload
    from app.models import async_session_maker, Ticket, TicketStatus, TicketCategory, Project

    async with async_session_maker() as db:
        roots = (await db.execute(
            select(Ticket).options(selectinload(Ticket.project)).join(Project, Project.id == Ticket.project_id)
            .where(Project.branch_flow == True)  # noqa: E712
            .where(Ticket.status == TicketStatus.COMPLETED)
            .where(Ticket.work_branch == func.concat("ticket/", Ticket.id))
            .where((Ticket.pr_state.is_(None)) | (Ticket.pr_state.in_([s for s in ACTIVE_STATES if s])))
        )).scalars().all()

        for root in roots:
            project = root.project
            branch = root.work_branch
            slug = repo_slug(project.repository_url)
            if not slug:
                continue
            same_branch = (await db.execute(
                select(Ticket).where(Ticket.project_id == root.project_id)
                .where(Ticket.work_branch == branch).where(Ticket.id != root.id)
            )).scalars().all()
            if any(t.status in (TicketStatus.REGISTERED, TicketStatus.PROCESSING, TicketStatus.WAITING)
                   for t in same_branch):
                continue   # a fix is in flight on this branch — its push will move the PR
            pr = await view_pr(slug, branch)
            if not pr:
                continue
            checks_state, failed = summarize_checks(pr.get("statusCheckRollup"),
                                                    getattr(project, "required_checks", None))
            fix_count = sum(1 for t in same_branch if (t.title or "").startswith(FIX_TITLE_PREFIX))
            action = decide(pr, checks_state, merge_policy=getattr(project, "merge_policy", None),
                            handled_sha=root.pr_handled_sha, fix_count=fix_count,
                            age_seconds=_age_seconds(pr))
            if action == "wait":
                if root.pr_state is None:
                    root.pr_state = "open"
                continue
            logger.info(f"[PRWatch] ticket #{root.id} {branch} ({pr.get('url')}): {action} "
                        f"[checks={checks_state}, fixes={fix_count}]")

            if action == "merged":
                root.pr_state = "merged"
                _note_merge(root, project, pr)
            elif action in ("closed", "conflict", "needs_human", "no_checks"):
                root.pr_state = action
            elif action == "fix_checks":
                tail = await failed_log_tail(slug, failed)
                fix = Ticket(
                    title=f"{FIX_TITLE_PREFIX} {', '.join(n for n, _ in failed)[:120]} 실패: Ticket #{root.id}",
                    description=fix_description(root, failed, tail, pr.get("url") or ""),
                    project_id=root.project_id, category=TicketCategory.BUG,
                    status=TicketStatus.REGISTERED, recommended_model=root.recommended_model,
                    work_branch=branch, engine=root.engine,
                )
                db.add(fix)
                root.pr_state = "checks_failed"
                root.pr_handled_sha = pr.get("headRefOid")
            elif action == "update_branch":
                code, _, err = await _gh(["pr", "update-branch", str(pr["number"]), "-R", slug])
                if code != 0:
                    logger.warning(f"[PRWatch] update-branch #{pr['number']} failed: {err.strip()[:200]}")
            elif action == "merge":
                code, _, err = await _gh(["pr", "merge", str(pr["number"]), "-R", slug, "--merge",
                                          "--match-head-commit", pr.get("headRefOid") or "",
                                          "--delete-branch"], timeout=180)
                if code == 0:
                    root.pr_state = "merged"
                    _note_merge(root, project, await view_pr(slug, str(pr["number"])) or {})
                else:
                    logger.warning(f"[PRWatch] merge #{pr['number']} failed: {err.strip()[:300]}")
            await db.commit()
        await db.commit()
        await _track_deploys(db)
        from app.services.board import track_promotions
        await track_promotions(db)


# ---------------------------------------------------------------------------
# step 5: after the merge — the repository's own deploy workflows
# ---------------------------------------------------------------------------

DEPLOY_NOT_RUN_SECONDS = 10 * 60    # no matching run this long after the merge = path filters skipped it
DEPLOY_FIX_PREFIX = "[Deploy]"
_RUN_OK = {"success", "skipped", "neutral"}


def _note_merge(root, project, pr: dict) -> None:
    from datetime import datetime as _dt
    root.merged_sha = ((pr.get("mergeCommit") or {}).get("oid") or root.merged_sha)
    root.merged_at = root.merged_at or _dt.now()
    wf = getattr(project, "deploy_workflows", None)
    root.deploy_state = "waiting" if (wf and root.merged_sha) else "none"


def deploy_verdict(runs: Sequence[dict], workflows: Sequence[str], age_seconds: Optional[float]
                   ) -> Tuple[str, List[dict]]:
    """`(state, failed runs)` for the merge commit's push-triggered runs. Pure.

    Only the configured deploy workflows count (by file name or run name). None of them ran
    long after the merge is `not_run` — normal when the change touched no deploy path."""
    want = set(workflows or [])
    mine = [r for r in runs or [] if os.path.basename(r.get("path") or "") in want or r.get("name") in want]
    if not mine:
        if age_seconds is not None and age_seconds >= DEPLOY_NOT_RUN_SECONDS:
            return "not_run", []
        return "waiting", []
    if any((r.get("status") or "") != "completed" for r in mine):
        return "running", []
    failed = [r for r in mine if (r.get("conclusion") or "") not in _RUN_OK]
    return ("failed", failed) if failed else ("succeeded", [])


async def merge_runs(slug: str, sha: str) -> Optional[List[dict]]:
    code, out, err = await _gh(["api", f"repos/{slug}/actions/runs?head_sha={sha}&event=push",
                                "--jq", ".workflow_runs"])
    if code != 0:
        logger.warning(f"[PRWatch] runs of {slug}@{sha[:8]}: {err.strip()[:200]}")
        return None
    try:
        return json.loads(out or "[]")
    except ValueError:
        return None


async def _track_deploys(db) -> None:
    from datetime import datetime as _dt
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload
    from app.models import Ticket, TicketStatus, TicketCategory

    rows = (await db.execute(
        select(Ticket).options(selectinload(Ticket.project))
        .where(Ticket.pr_state == "merged").where(Ticket.deploy_state.in_(["waiting", "running"]))
    )).scalars().all()
    for root in rows:
        project = root.project
        slug = repo_slug(project.repository_url)
        if not slug or not root.merged_sha:
            root.deploy_state = "none"
            continue
        runs = await merge_runs(slug, root.merged_sha)
        if runs is None:
            continue
        age = (_dt.now() - root.merged_at).total_seconds() if root.merged_at else None
        state, failed = deploy_verdict(runs, getattr(project, "deploy_workflows", None) or [], age)
        if state == root.deploy_state or state == "waiting":
            continue
        logger.info(f"[PRWatch] ticket #{root.id} deploy of {root.merged_sha[:8]}: {state}")
        root.deploy_state = state
        if state == "failed":
            tail = await failed_log_tail(slug, [(r.get("name"), r.get("html_url")) for r in failed])
            names = ", ".join(r.get("name") or "?" for r in failed)
            lines = [f"## 배포 실패 (자동 생성)", "", f"원래 티켓: #{root.id} - {root.title}",
                     f"머지 커밋: {root.merged_sha}", f"실패한 배포: {names}", ""]
            lines += [f"- {r.get('name')}: {r.get('html_url')}" for r in failed]
            lines += ["", "배포가 실패한 원인을 고쳐 주세요. 배포 설정·비밀값 문제라 코드로 고칠 수 없으면 "
                      "고치지 말고 그 사실과 사람이 할 일을 요약에 적으세요."]
            if tail.strip():
                lines += ["", "### 실패한 job 로그 (끝부분)", "```", tail.strip(), "```"]
            db.add(Ticket(
                title=f"{DEPLOY_FIX_PREFIX} {names[:120]} 실패: Ticket #{root.id}",
                description="\n".join(lines), project_id=root.project_id,
                category=TicketCategory.BUG, status=TicketStatus.REGISTERED,
                recommended_model=root.recommended_model, engine=root.engine,
            ))
        await db.commit()
