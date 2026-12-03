"""A factory ticket ends at a pull request, never on the running branch.

The factory's own repository (`identity.is_factory_project`) is the code this server runs.
Its tickets used to be pushed straight onto that branch, and the post-commit deploy step
then `git pull`ed it into the live checkout and restarted the server — no human in between
(removed 2026-10-05). Now the executor hands the committed workspace here: the commit goes
to `factory/t{ticket id}` and a PR against the project's branch carries the ticket and the
pre-push review verdict. A human merges; applying a merged PR is a separate step.

⚠️ A model that ran `git push` itself may already have put (part of) the change on the
base branch. That cannot be undone from here — it is reported loudly (log + Telegram)
instead of being dressed up as a PR.
"""

import asyncio
import logging
from typing import Optional, Sequence, Tuple

from app.services.isolated_git_service import isolated_git_service

logger = logging.getLogger(__name__)

BRANCH_PREFIX = "factory/t"
FAILED = "factory_pr_failed"


async def _run(cmd: Sequence[str], cwd: str, stdin: Optional[str] = None, timeout: int = 180) -> tuple:
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd, stdin=asyncio.subprocess.PIPE if stdin is not None else None,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env=_git_env(),
    )
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(stdin.encode() if stdin is not None else None), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", f"timed out after {timeout}s"
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _git_env():
    import os
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def branch_for(ticket_id: int) -> str:
    return f"{BRANCH_PREFIX}{ticket_id}"


def pr_body(ticket, review=None, self_commit: bool = False) -> str:
    lines = [f"팩토리 티켓 #{ticket.id} 의 변경입니다. 머지 전까지 실행 중인 서버에는 반영되지 않습니다.", ""]
    desc = (ticket.description or "").strip()
    if desc:
        lines.append("## 티켓")
        lines += ["> " + ln for ln in desc[:3000].splitlines()]
        lines.append("")
    lines.append("## 푸시 전 리뷰")
    if self_commit:
        lines.append("- 모델이 직접 커밋해서 푸시 전 리뷰를 건너뛰었습니다. 직접 확인이 필요합니다.")
    elif review is None:
        lines.append("- 실행되지 않았거나 오류로 끝났습니다(로그 참조). 직접 확인이 필요합니다.")
    else:
        verdict = "승인" if review.approved else "⚠️ 반려 (재시도 한도 소진 후에도 통과하지 못함)"
        lines.append(f"- 판정: {verdict}, 시도 {review.attempts}회")
        for i, issues in enumerate(review.rejection_history or [], 1):
            for issue in issues[:10]:
                lines.append(f"  - 시도 {i} 지적: {str(issue)[:300]}")
    lines += ["", f"<!-- factory-ticket: {ticket.id} -->"]
    return "\n".join(lines)


async def _open_pr_url(repo: str, branch: str, cwd: str) -> Optional[str]:
    code, out, _ = await _run(["gh", "pr", "list", "-R", repo, "--head", branch, "--state", "open",
                               "--json", "url", "--jq", ".[0].url // empty"], cwd=cwd, timeout=60)
    url = out.strip()
    return url if code == 0 and url else None


async def _rev(working_dir: str, *args) -> Optional[str]:
    code, out, _ = await _run(["git", "rev-parse", "--verify", "--quiet", *args], cwd=working_dir)
    return out.strip() if code == 0 and out.strip() else None


async def _is_ancestor(working_dir: str, a: str, b: str) -> bool:
    code, _, _ = await _run(["git", "merge-base", "--is-ancestor", a, b], cwd=working_dir)
    return code == 0


def _made_here(reflog_subject: str) -> bool:
    """A reflog entry that CREATED a commit in this workspace (vs. moved HEAD to an existing one)."""
    s = reflog_subject or ""
    # fast-forwards and a rebase's start/finish/abort only move HEAD onto existing commits
    if "Fast-forward" in s or any(t in s for t in ("(start)", "(finish)", "(abort)")):
        return False
    return s.startswith(("commit", "rebase", "cherry-pick", "revert", "merge", "pull"))


async def _open_ticket_prs(repo: str, ticket_id: int, cwd: str) -> list:
    """Open PRs of every attempt of this ticket (`factory/t{id}` and `factory/t{id}-…`)."""
    head = branch_for(ticket_id)
    code, out, _ = await _run(["gh", "pr", "list", "-R", repo, "--state", "open", "--limit", "200",
                               "--json", "url,headRefName", "--jq",
                               f'.[] | select(.headRefName == "{head}" or '
                               f'(.headRefName | startswith("{head}-"))) | .url'], cwd=cwd, timeout=60)
    return [u.strip() for u in out.splitlines() if u.strip()] if code == 0 else []


async def _remote_branch_sha(working_dir: str, branch: str) -> Optional[str]:
    code, out, _ = await _run(["git", "ls-remote", "origin", f"refs/heads/{branch}"], cwd=working_dir, timeout=60)
    return out.split()[0] if code == 0 and out.strip() else None


async def _alert(text: str) -> None:
    try:
        from app.services.telegram_alert_service import telegram_alert_service
        await telegram_alert_service.send(text)
    except Exception as e:  # noqa: BLE001 — the log line above is the record
        logger.warning(f"[FactoryPR] alert not sent: {e}")


async def publish_factory_pr(
    *, working_dir: str, ticket, base_branch: Optional[str], review=None, self_commit: bool = False,
) -> Tuple[bool, Optional[str], Optional[str], Optional[str]]:
    """Push the workspace HEAD to the ticket's branch and open (or reuse) its PR.

    Returns `(success, commit_hash, url, error_reason)` like `pull_and_push`; the url is the
    PR's. On failure nothing has touched the base branch; error_reason is `FAILED`, or
    `no_code_change` when there is nothing to propose.
    """
    head = await _rev(working_dir, "HEAD")
    if not head:
        logger.error(f"[FactoryPR] ticket #{ticket.id}: no HEAD")
        return False, None, None, FAILED
    if not base_branch:
        code, cur, _ = await _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=working_dir)
        base_branch = cur.strip() if code == 0 else ""
    info = isolated_git_service.get_github_repo_info(working_dir)
    if not info or not base_branch or base_branch == "HEAD":
        logger.error(f"[FactoryPR] ticket #{ticket.id}: cannot open a PR (repo={info}, base={base_branch!r})")
        return False, head, None, FAILED
    repo = f"{info[0]}/{info[1]}"

    # Where the base was when this workspace was cloned, and where it is now. The clone point
    # comes from HEAD's reflog (oldest entry = git's own "clone: from …"), NOT from
    # `origin/<base>`: a model's `git push` moves that ref locally too, which would hide the
    # very push this looks for (same reasoning as `_commit_made_since_clone`).
    code, out, _ = await _run(["git", "reflog", "show", "HEAD", "--format=%H %gs"], cwd=working_dir)
    entries = [ln.strip().split(" ", 1) for ln in out.splitlines() if ln.strip()] if code == 0 else []
    cloned_at = entries[-1][0] if entries else await _rev(working_dir, f"refs/remotes/origin/{base_branch}")
    code, _, err = await _run(["git", "fetch", "-q", "origin", base_branch], cwd=working_dir, timeout=120)
    base_now = await _rev(working_dir, "FETCH_HEAD") if code == 0 else None
    if not base_now:
        logger.warning(f"[FactoryPR] ticket #{ticket.id}: could not read {base_branch} ({err.strip()[:200]})"
                       f" — the 'already pushed' check is skipped")

    # 🔴 Did a commit MADE IN this workspace reach the base already (the model ran `git push`)?
    # Not only when the executor saw a self-commit: the model can push, then edit more files,
    # and the executor commits those on top (review). The commits it made are the reflog's
    # commit/merge/rebase entries — not a fast-forward `git pull`, which only brings in other
    # people's commits and must not raise a "the model pushed" alarm (review, round 2).
    landed = None
    if base_now:
        for sha, subject in (e for e in entries[:-1] if len(e) == 2):
            if _made_here(subject) and await _is_ancestor(working_dir, sha, "FETCH_HEAD"):
                landed = sha
                break
    if landed:
        msg = (f"🚨 팩토리 티켓 #{ticket.id}: 모델이 직접 {base_branch} 에 푸시했습니다 — PR 게이트를 "
               f"거치지 않았습니다. 커밋 {landed[:7]} 를 확인하세요.")
        logger.error(f"[FactoryPR] {msg}")
        await _alert(msg)
        if await _is_ancestor(working_dir, head, "FETCH_HEAD"):
            return True, head, f"https://github.com/{repo}/commit/{head}", None

    # nothing to propose (e.g. the pre-push review reset the commit and the retry wrote nothing)
    reference = base_now or cloned_at
    if reference and await _is_ancestor(working_dir, head, reference):
        logger.warning(f"[FactoryPR] ticket #{ticket.id}: HEAD {head[:7]} adds nothing to {base_branch}")
        return False, None, None, "no_code_change"

    # 🔴 Never overwrite a branch: a human may have pushed fixes onto an earlier attempt's PR.
    # A re-run whose HEAD differs gets its own branch (and PR) next to it.
    branch = branch_for(ticket.id)
    previous = await _remote_branch_sha(working_dir, branch)
    earlier_prs = []
    if previous and previous != head:
        earlier_prs = await _open_ticket_prs(repo, ticket.id, working_dir)
        branch = f"{branch}-{head[:7]}"
    code, _, err = await _run(["git", "push", "-q", "origin", f"HEAD:refs/heads/{branch}"],
                              cwd=working_dir, timeout=180)
    if code != 0:
        logger.error(f"[FactoryPR] ticket #{ticket.id}: push to {branch} failed: {err.strip()[:300]}")
        return False, head, None, FAILED

    existing = await _open_pr_url(repo, branch, working_dir)
    if existing:
        logger.info(f"[FactoryPR] ticket #{ticket.id}: PR already open {existing}")
        return True, head, existing, None

    body = pr_body(ticket, review, self_commit)
    if landed:
        body += f"\n\n⚠️ 이 티켓의 커밋 일부({landed[:7]} 까지)는 이미 {base_branch} 에 직접 푸시됐습니다. 이 PR 은 그 나머지입니다."
    if earlier_prs:
        body += ("\n\n⚠️ 같은 티켓의 이전 시도 PR 이 열려 있습니다(덮어쓰지 않았습니다). 하나만 머지하세요: "
                 + ", ".join(earlier_prs))
    title = f"[Factory #{ticket.id}] {(ticket.title or '').strip()}"[:200]
    code, out, err = await _run(["gh", "pr", "create", "-R", repo, "--base", base_branch, "--head", branch,
                                 "--title", title, "--body-file", "-"], cwd=working_dir, stdin=body)
    if code == 0 and out.strip():
        url = out.strip().splitlines()[-1]
        logger.info(f"[FactoryPR] ticket #{ticket.id}: opened {url}")
        return True, head, url, None
    # a timeout can still have created it
    existing = await _open_pr_url(repo, branch, working_dir)
    if existing:
        return True, head, existing, None
    logger.error(f"[FactoryPR] ticket #{ticket.id}: gh pr create failed ({err.strip()[:300]}); "
                 f"branch {branch} kept")
    return False, head, None, FAILED
