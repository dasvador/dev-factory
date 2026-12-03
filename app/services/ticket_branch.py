"""Branch flow: a ticket of a `branch_flow` project ends on its own branch + PR, never on the
project's base branch (docs/architecture/branch-flow.md, step 1).

The factory's own repository already works this way (`factory_pr.py`); this is the same idea for
ordinary projects — an existing company repository registered as is, whose own CI, review and
deploy take over from the PR.

How a run uses it (`ticket_executor`):

1. **Before the clone** — `plan_clone` decides what to clone. The work branch is
   `ticket.work_branch` (set after an earlier successful push, or inherited by a fix ticket) or
   `ticket/{id}`. If it already exists on the remote, the run clones **it** and continues on top
   of it; otherwise it clones the base branch and `checkout_work_branch` creates the work branch
   locally — before the model runs, so that every later commit and push in the run (the model's
   own included) lands on the work branch and never on the base branch.
2. **Publish** — the ordinary `pull_and_push` (the work branch has an upstream when it was
   cloned; the first push creates it with `push -u origin HEAD`), then `ensure_pr` opens the PR
   against the base branch, or finds the one already open.

⚠️ The work branch is recorded on the ticket only **after** the push succeeded. A run that died
before pushing leaves `work_branch` empty, so the restart probe (`push_probe`, which reads
`COALESCE(work_branch, repository_branch)`) looks at the base branch, finds nothing, and requeues —
and if the push had in fact landed, the re-run finds `ticket/{id}` on the remote and continues on it.
"""
from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

BRANCH_PREFIX = "ticket/"
FAILED = "ticket_pr_failed"
DEFAULT_TITLE_TEMPLATE = "[#{ticket_id}] {title}"
_GIT_TIMEOUT = 60


def enabled(project) -> bool:
    """Does this project use the branch flow? (`projects.branch_flow`)

    `is True`, not truthiness: the column is a real bool, and anything else (a stand-in object
    without the attribute set) must read as off — the safe side is today's behaviour."""
    return getattr(project, "branch_flow", False) is True


def repo_guided(project) -> bool:
    """`projects.guide_mode == "repo"`: no factory guides/boilerplate — the repository's own
    instruction files (AGENTS.md / CLAUDE.md) are the rules."""
    mode = getattr(project, "guide_mode", None)
    return isinstance(mode, str) and mode.strip().lower() == "repo"


def branch_for(ticket_id: int) -> str:
    return f"{BRANCH_PREFIX}{ticket_id}"


def work_branch_of(ticket) -> str:
    """The branch this ticket works on: its recorded one, else `ticket/{id}`."""
    return (getattr(ticket, "work_branch", None) or "").strip() or branch_for(ticket.id)


def _git_env() -> dict:
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LANG": "en_US.UTF-8"}


def remote_branch_exists(repo_url: str, branch: str) -> Optional[bool]:
    """True/False from `git ls-remote --heads`; None when the remote could not be asked."""
    if not repo_url or repo_url.startswith("-") or not branch:
        return None
    try:
        r = subprocess.run(
            ["git", "ls-remote", "--heads", "--", repo_url, f"refs/heads/{branch}"],
            capture_output=True, text=True, timeout=_GIT_TIMEOUT, env=_git_env(),
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.warning(f"[TicketBranch] ls-remote {branch} failed: {e}")
        return None
    if r.returncode != 0:
        logger.warning(f"[TicketBranch] ls-remote {branch} failed: {r.stderr.strip()[:200]}")
        return None
    return bool(r.stdout.strip())


@dataclass(frozen=True)
class ClonePlan:
    work_branch: str
    clone_branch: Optional[str]   # what to clone: the work branch, or None = the project's base branch
    create_locally: bool          # True: after cloning the base, create the work branch locally


def plan_clone(ticket, project, exists: Optional[bool]) -> Optional[ClonePlan]:
    """Pure: what to clone given whether the work branch exists on the remote.

    `exists is None` (the remote could not be asked) → None = do not guess. Cloning the base for
    a ticket whose branch already carries work would start it over and its push would then be
    refused (diverged) — or worse, look like a fresh branch."""
    wb = work_branch_of(ticket)
    if exists is None:
        return None
    base = (getattr(project, "repository_branch", None) or "").strip()
    if base and wb == base:
        return None   # a work branch that IS the base branch would push the base — refuse
    if exists:
        return ClonePlan(work_branch=wb, clone_branch=wb, create_locally=False)
    return ClonePlan(work_branch=wb, clone_branch=None, create_locally=True)


RECORD_WORK_BRANCH_SQL = (
    "UPDATE tickets SET work_branch = :branch WHERE id = :ticket_id "
    "AND (:generation IS NULL OR run_generation = :generation)"
)


async def record_work_branch(ticket_id: int, branch: str) -> None:
    """Write `tickets.work_branch` in its own short transaction, right after the push.

    The executor's own commit comes only after the PR call (seconds, `gh`). Dying in between
    used to leave the row without a branch, so the restart probe looked at the base branch,
    found nothing and re-ran the whole model on a ticket whose work was already on
    `ticket/{id}` (review 2026-12-04). Only while this run is still the ticket's run
    (run_fence generation). Never raises — the in-memory value is still committed later."""
    from sqlalchemy import text
    from app.models.database import async_session_maker
    from app.services import run_fence

    run = run_fence.current_run.get()
    try:
        async with async_session_maker() as db:
            await db.execute(text(RECORD_WORK_BRANCH_SQL), {
                "branch": branch, "ticket_id": ticket_id,
                "generation": run.generation if run is not None else None})
            await db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[TicketBranch] could not record work_branch of ticket #{ticket_id}: {e}")


def checkout_work_branch(repo_dir: str, branch: str) -> bool:
    try:
        r = subprocess.run(["git", "checkout", "-q", "-b", branch], cwd=repo_dir,
                           capture_output=True, text=True, timeout=_GIT_TIMEOUT, env=_git_env())
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.error(f"[TicketBranch] checkout -b {branch} failed: {e}")
        return False
    if r.returncode != 0:
        logger.error(f"[TicketBranch] checkout -b {branch} failed: {r.stderr.strip()[:300]}")
        return False
    return True


PR_RULE_KEYS = ("title_template", "body_footer")
PR_RULE_MAX = 1000


def validate_pr_rules(rules) -> Optional[dict]:
    """API-side check of `projects.pr_rules`: None/{} → None, else a dict with only the known
    keys, each a string of at most PR_RULE_MAX chars. Raises ValueError otherwise — a bad value
    must be refused when it is saved, not discovered after a push."""
    if rules is None or rules == {}:
        return None
    if not isinstance(rules, dict):
        raise ValueError("pr_rules must be an object")
    unknown = set(rules) - set(PR_RULE_KEYS)
    if unknown:
        raise ValueError(f"pr_rules: unknown keys {sorted(unknown)} (allowed: {PR_RULE_KEYS})")
    for k, v in rules.items():
        if not isinstance(v, str) or len(v) > PR_RULE_MAX:
            raise ValueError(f"pr_rules.{k} must be a string of at most {PR_RULE_MAX} chars")
    return dict(rules)


def _rule(rules, key: str) -> Optional[str]:
    """A rule value, or None when absent or not a string (rows written before validation)."""
    v = rules.get(key) if isinstance(rules, dict) else None
    return v if isinstance(v, str) else None


def pr_title(ticket, rules: Optional[dict]) -> str:
    """`pr_rules.title_template` with `{ticket_id}` / `{title}` replaced (plain replace, not
    `str.format` — the ticket title is user text and may contain braces)."""
    template = _rule(rules, "title_template") or DEFAULT_TITLE_TEMPLATE
    title = (getattr(ticket, "title", "") or "").strip()
    out = template.replace("{ticket_id}", str(ticket.id)).replace("{title}", title)
    return " ".join(out.split())[:200]


def pr_body(ticket, rules: Optional[dict], summary: Optional[str] = None) -> str:
    lines = [f"티켓 #{ticket.id} 의 변경입니다.", ""]
    desc = (getattr(ticket, "description", "") or "").strip()
    if desc:
        lines.append("## 요청")
        lines += ["> " + ln for ln in desc[:3000].splitlines()]
        lines.append("")
    if summary and summary.strip():
        lines.append("## 작업 요약")
        lines.append(summary.strip()[:4000])
        lines.append("")
    footer = (_rule(rules, "body_footer") or "").strip()
    if footer:
        lines += [footer, ""]
    lines.append(f"<!-- ticket: {ticket.id} -->")
    return "\n".join(lines)


async def ensure_pr(*, working_dir: str, ticket, project, summary: Optional[str] = None
                    ) -> Tuple[bool, Optional[str], str]:
    """Open the PR of the work branch against the base branch, or find the open one.

    Returns `(ok, pr_url, detail)`. A remote that is not on GitHub has no PR to open: ok with no
    url (the branch is pushed; nothing else can be done here).

    ⚠️ Never raises. It runs AFTER the push: an exception here (no `gh` on PATH, a malformed
    `pr_rules`) would escape as a generic system error with the push unrecorded and no failure
    kind — i.e. an hourly full re-run (review 2026-12-04). It becomes `(False, None, reason)`."""
    try:
        return await _ensure_pr(working_dir=working_dir, ticket=ticket, project=project, summary=summary)
    except Exception as e:  # noqa: BLE001 — see above
        logger.error(f"[TicketBranch] ensure_pr failed for ticket #{ticket.id}: {type(e).__name__}: {e}")
        return False, None, f"{type(e).__name__}: {e}"[:300]


async def _ensure_pr(*, working_dir: str, ticket, project, summary: Optional[str] = None
                     ) -> Tuple[bool, Optional[str], str]:
    from app.services.factory_pr import _open_pr_url, _run
    from app.services.isolated_git_service import isolated_git_service

    branch = work_branch_of(ticket)
    base = (getattr(project, "repository_branch", None) or "").strip()
    info = isolated_git_service.get_github_repo_info(working_dir)
    if not info:
        return True, None, "not a GitHub remote — branch pushed, no PR"
    if not base:
        code, out, _ = await _run(["git", "remote", "show", "origin"], cwd=working_dir, timeout=60)
        for line in out.splitlines() if code == 0 else []:
            if "HEAD branch:" in line:
                base = line.split(":", 1)[1].strip()
        if not base:
            return False, None, "base branch unknown (project has none and origin HEAD unreadable)"
    repo = f"{info[0]}/{info[1]}"

    existing = await _open_pr_url(repo, branch, working_dir)
    if existing:
        return True, existing, "PR already open"
    rules = getattr(project, "pr_rules", None) or {}
    code, out, err = await _run(
        ["gh", "pr", "create", "-R", repo, "--base", base, "--head", branch,
         "--title", pr_title(ticket, rules), "--body-file", "-"],
        cwd=working_dir, stdin=pr_body(ticket, rules, summary))
    if code == 0 and out.strip():
        return True, out.strip().splitlines()[-1], "PR opened"
    existing = await _open_pr_url(repo, branch, working_dir)   # a timeout can still have created it
    if existing:
        return True, existing, "PR opened (found after an unclear create)"
    return False, None, f"gh pr create failed: {err.strip()[:300]}"
