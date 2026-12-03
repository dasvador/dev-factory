"""Applying merged factory PRs to the running factory — stage 3 of the self-modification design.

A factory ticket ends at a PR (`factory_pr.py`), the PR is verified (`factory_verify.py`), and a
human merges it. This job takes it from there:

1. **What to apply** — the commits the checkout's branch is behind its remote, oldest first,
   taken only while each one is the merge (or squash) commit of a merged `factory/t…` PR into
   that branch. The first commit that is not — a person's PR, a direct push, a rebase-merged
   PR's inner commits — stops the run: those keep the manual routine (decision 2026-10-05:
   only factory PRs apply themselves). A commit that was rolled back once is `blocked` and stops
   the run too, until a person sorts it out.
2. **Drain** — this process stops claiming (`worker_registry.hold_claims`), sibling workers are
   asked to drain, and the job waits for the whole fleet to hold nothing: no PROCESSING ticket,
   no TESTING CI request, no running model call, no factory verification. 🔴 It never forces:
   past `DRAIN_SECONDS` it lets go and tries again `DEFER_SECONDS` later.
3. **Restart** — `scripts/factory_apply.sh`, in its own session (it stops the server that
   launched it): stop → `merge --ff-only` to exactly the target → start → health + smoke, twice
   → on failure back to the previous commit (`reset --keep`) and start again.
4. **Report** — the server that comes up (new code or old) reads the script's result file:
   a PR comment per applied PR, a Telegram line, and after a rollback the commits are blocked
   and a revert PR is opened (a person merges it — nothing reverts the remote by itself).

Local deployments survive all of this: they are host services and no shutdown stops them
(`local_deploy_service.py`; decision 2026-10-05).

⚠️ The checkout must be the one serving: on the factory project's branch, no tracked edits,
and HEAD still the commit this process booted from. Anything else means a person is working
in it, and the job does nothing.
"""

import asyncio
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

FACTORY_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = FACTORY_ROOT / "scripts" / "factory_apply.sh"
STATE_FILE = FACTORY_ROOT / "data" / "factory_apply.json"
RESULT_FILE = FACTORY_ROOT / "data" / "factory_apply_result.json"
LOG_FILE = FACTORY_ROOT / "logs" / "factory_apply.log"

PR_PREFIX = "factory/t"
REVERT_PREFIX = "factory/revert-"
DRAIN_SECONDS = 1800
DEFER_SECONDS = 1800
# an apply whose script never wrote a result (killed, machine slept) stops blocking new ones
APPLYING_STALE_SECONDS = 3600
APPLY_COMMENT_MARKER = "<!-- factory-apply: "


def enabled() -> bool:
    return (os.getenv("FACTORY_APPLY") or "on").strip().lower() not in ("0", "off", "false", "no")


def _int_env(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name) or default))
    except ValueError:
        return default


def drain_seconds() -> int:
    return _int_env("FACTORY_APPLY_DRAIN_SECONDS", DRAIN_SECONDS)


def defer_seconds() -> int:
    return _int_env("FACTORY_APPLY_DEFER_SECONDS", DEFER_SECONDS)


# ------------------------------------------------------------------ pure helpers ----

def factory_pr_of(sha: str, prs: Sequence[dict], base: str) -> Optional[dict]:
    """The merged factory PR whose merge (or squash) commit `sha` is, if any. `prs` are the
    PRs GitHub associates with the commit (`/commits/{sha}/pulls`)."""
    for pr in prs:
        if (pr.get("merge_commit_sha") == sha and pr.get("merged_at")
                and str(pr.get("head") or "").startswith(PR_PREFIX) and pr.get("base") == base):
            return pr
    return None


HUMAN_LABEL = "사람 필수 확인"      # factory_verify.LABEL: the PR touches the PR/verify/apply machinery


def refusal(sha: str, pr: Optional[dict], blocked: Sequence[str]) -> Optional[str]:
    """Why this commit may not apply by itself (None = it may)."""
    if sha in blocked:
        return f"{sha[:7]} 은 자동 적용이 막힌 커밋입니다(적용 후 되돌렸거나 적용에 실패) — 사람이 정리할 때까지 멈춥니다"
    if pr is None:
        return f"{sha[:7]} 은 팩토리 PR 머지가 아닙니다 — 이후는 수동 적용 대상입니다"
    if HUMAN_LABEL in (pr.get("labels") or []) or pr.get("sensitive"):
        what = ", ".join((pr.get("sensitive") or [])[:3]) or f"'{HUMAN_LABEL}' 라벨"
        return f"PR #{pr['number']} 은 검증·적용 장치를 바꿉니다({what}) — 수동 적용합니다"
    if not pr.get("verified"):
        return (f"PR #{pr['number']} 의 머지된 head({str(pr.get('head_sha'))[:7]})에 팩토리 검증 ✅ 통과 "
                f"코멘트가 없습니다 — 수동 적용 대상입니다")
    return None


def applicable(commits: Sequence[Tuple[str, Optional[dict]]], blocked: Sequence[str]) -> Tuple[list, Optional[str]]:
    """`commits` = (sha, its factory PR or None), oldest first (first-parent). Returns the
    leading run that may apply, and why the run stopped (None when it covers everything)."""
    run = []
    for sha, pr in commits:
        why = refusal(sha, pr, blocked)
        if why:
            return run, why
        run.append((sha, pr))
    return run, None


def verified_ok(comments: Sequence[tuple], head_sha: str, me: str) -> bool:
    """The factory's own verification comment for exactly this head commit, and it passed.
    Same trust rule as `factory_verify.already_verified` (own account, marker as the LAST line);
    the headline is the comment's first line."""
    from app.services.factory_verify import marker
    for author, body in comments:
        lines = (body or "").rstrip().splitlines()
        if author == me and lines and lines[-1] == marker(head_sha) and "✅ 통과" in lines[0]:
            return True
    return False


def fleet_idle(*, own_load: dict, others: Sequence[dict], processing: int, testing: int,
               verifying: bool, llm_inflight: int = 0) -> Optional[str]:
    """None when nothing in the fleet would be cut off by a restart, else what is still busy."""
    if processing:
        return f"처리 중인 티켓 {processing}건"
    if testing:
        return f"진행 중인 CI {testing}건"
    if llm_inflight:
        # the gateway ledger: every model call of every instance, 대화하기 turns included
        return f"진행 중인 모델 호출 {llm_inflight}건(함대 전체)"
    if own_load.get("active_tickets") or own_load.get("active_pipelines"):
        return "이 인스턴스가 작업을 쥐고 있음"
    if own_load.get("active_llm"):
        return f"이 인스턴스의 모델 호출 {own_load['active_llm']}건"
    if verifying:
        return "팩토리 PR 검증 중"
    for w in others:
        if w.get("active_tickets") or w.get("active_pipelines"):
            return f"인스턴스 {w.get('worker_id')} 가 작업을 쥐고 있음"
        if w.get("role") == "worker" and w.get("state") != "draining":
            return f"워커 {w.get('worker_id')} 가 아직 드레인되지 않음"
    return None


def load_state(path: Optional[Path] = None) -> dict:
    try:
        data = json.loads((path or STATE_FILE).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict, path: Optional[Path] = None) -> None:
    path = path or STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    os.replace(tmp, path)


def apply_comment(outcome: str, result: dict, pr: dict, revert_url: Optional[str]) -> str:
    target = str(result.get("target") or "")[:7]
    prev = str(result.get("prev") or "")[:7]
    detail = str(result.get("detail") or "").replace("<!--", "&lt;!--")
    if outcome == "applied":
        head = f"🟢 실행 중인 팩토리에 자동 적용됐습니다 ({prev} → {target}). 재기동 후 헬스·스모크 확인을 통과했습니다."
    elif outcome == "rolled_back":
        head = (f"🔴 자동 적용 후 재기동이 건강하지 않아 {prev} 로 되돌렸습니다.\n\n- 원인: {detail}\n"
                f"- 이 커밋은 자동 적용이 막혔습니다."
                + (f" 원격 브랜치를 되돌리는 PR: {revert_url}" if revert_url else
                   " 되돌리는 PR 을 만들지 못했습니다 — 직접 되돌려 주세요."))
    else:
        head = f"🚨 자동 적용이 끝나지 못했습니다 ({outcome}): {detail}\n\n서버 상태를 직접 확인해 주세요."
    return f"{head}\n\n{APPLY_COMMENT_MARKER}{result.get('target')} {outcome} -->"


# ------------------------------------------------------------------ git / gh ----

async def _run(cmd: Sequence[str], cwd: Optional[str] = None, stdin: Optional[str] = None,
               timeout: int = 120) -> tuple:
    from app.services.factory_verify import _run as run
    return await run(cmd, cwd=cwd, stdin=stdin, timeout=timeout)


async def _git(*args, timeout: int = 120) -> tuple:
    return await _run(["git", *args], cwd=str(FACTORY_ROOT), timeout=timeout)


async def _git_out(*args) -> Optional[str]:
    code, out, _ = await _git(*args)
    return out.strip() if code == 0 else None


_boot_head: Optional[str] = None


def note_boot_head() -> None:
    """Startup: the commit this process serves. A checkout that moves away from it later was
    moved by a person, and the job leaves it alone."""
    global _boot_head
    try:
        _boot_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(FACTORY_ROOT), capture_output=True,
                                    text=True, timeout=10).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        _boot_head = None
    hold_if_applying()


def halted(state: Optional[dict] = None) -> Optional[str]:
    return (state if state is not None else load_state()).get("halted")


def hold_if_applying() -> None:
    """Startup, before the queue jobs run: a server started BY the apply script is still on
    probation — the script may judge it unhealthy and stop it — so it claims nothing until the
    result is in (review: it claimed tickets during the settle period and the rollback restart
    then cut them off)."""
    from app.services import worker_registry
    state = load_state()
    if halted(state):
        worker_registry.hold_claims(f"자동 적용 정지: {halted(state)}")
        return
    try:     # a rollback_failed result not reported yet: the server it started failed its checks
        if json.loads(RESULT_FILE.read_text()).get("outcome") == "rollback_failed":
            worker_registry.hold_claims("자동 적용 rollback_failed 보고 대기")
            return
    except (OSError, ValueError):
        pass
    applying = state.get("applying")
    if applying and not RESULT_FILE.exists() and \
            time.time() - float(applying.get("started_at") or 0) < APPLYING_STALE_SECONDS:
        worker_registry.hold_claims(f"자동 적용 {str(applying.get('target'))[:7]} 판정 대기")


def _target_query(pid: int):
    from sqlalchemy import select

    from app.models import Project
    return select(Project.repository_url, Project.repository_branch).where(Project.id == pid)


async def _factory_target() -> Optional[Tuple[str, str]]:
    """(owner/repo, base branch) of the factory project, or None when there is none."""
    from app.core.identity import factory_project_id
    from app.models import async_session_maker
    from app.services.factory_verify import repo_slug
    pid = factory_project_id()
    if pid is None:
        return None
    async with async_session_maker() as db:
        row = (await db.execute(_target_query(pid))).first()
    if not row or not repo_slug(row[0] or ""):
        return None
    return repo_slug(row[0]), (row[1] or "main").strip() or "main"


async def _remote_for(repo: str) -> Optional[str]:
    from app.services.factory_verify import repo_slug
    out = await _git_out("remote", "-v")
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and repo_slug(parts[1]) == repo:
            return parts[0]
    return None


async def _checkout_problem(base: str) -> Optional[str]:
    branch = await _git_out("rev-parse", "--abbrev-ref", "HEAD")
    if branch != base:
        return f"체크아웃 브랜치가 {branch!r} 입니다({base} 이 아님)"
    if await _git_out("status", "--porcelain", "--untracked-files=no"):
        return "체크아웃에 커밋되지 않은 수정이 있습니다"
    head = await _git_out("rev-parse", "HEAD")
    if _boot_head and head != _boot_head:
        return f"체크아웃 HEAD({(head or '')[:7]})가 이 서버가 기동한 커밋({_boot_head[:7]})과 다릅니다"
    return None


async def _untracked_collisions(target: str) -> List[str]:
    """Files the target adds that already sit untracked in the checkout — `merge --ff-only`
    refuses to overwrite them, and the apply would fail after the restart (review)."""
    # -z: no quoting of non-ASCII paths (a Korean file name was missed — review r3)
    out = await _git_out("diff", "-z", "--name-only", "--no-renames", "--diff-filter=A", "HEAD", target)
    # 🔴 IGNORED files count too: git would overwrite them silently, and a rollback (`reset
    # --keep`) then deletes them for good — e.g. the gitignored start-local.sh (review r3)
    return [p for p in (out or "").split("\0") if p and os.path.lexists(FACTORY_ROOT / p)]


# Only a commit found to be an applicable factory merge is cached: "no PR yet" may be GitHub
# still linking a fresh merge, and "not verified" may be a verification comment still to come.
_pr_cache: Dict[str, dict] = {}
_me: Optional[str] = None


async def _factory_pr(repo: str, base: str, sha: str) -> Optional[dict]:
    """The merged factory PR of `sha` with its head sha, labels and whether that head passed
    factory verification — or None when `sha` is not a factory merge."""
    global _me
    if sha in _pr_cache:
        return _pr_cache[sha]
    code, out, err = await _run(["gh", "api", f"repos/{repo}/commits/{sha}/pulls", "--jq",
                                 "[.[] | {number, url: .html_url, head: .head.ref, head_sha: .head.sha, "
                                 "base: .base.ref, merged_at, merge_commit_sha, labels: [.labels[].name]}]"],
                                timeout=60)
    if code != 0:
        raise RuntimeError(f"gh: PRs of {sha[:7]} unreadable: {err.strip()[:200]}")
    pr = factory_pr_of(sha, json.loads(out or "[]"), base)
    if pr is None:
        return None
    from app.services import factory_verify
    try:
        _me = _me or await factory_verify._gh_login()
        comments = await factory_verify._comments(repo, pr["number"])
    except factory_verify.InfraError as e:
        raise RuntimeError(str(e)) from e
    # Decided from the merged commit's own files, not only from the label: attaching the label
    # can fail (only logged) and a person can remove it — fail closed (review, round 2).
    changed = await _git_out("diff", "--name-only", "--no-renames", f"{sha}^1", sha)
    if changed is None:
        raise RuntimeError(f"files of {sha[:7]} unreadable")
    pr = {**pr, "verified": verified_ok(comments, str(pr.get("head_sha") or ""), _me),
          "sensitive": factory_verify.sensitive_files(changed.splitlines())}
    if refusal(sha, pr, ()) is None:
        _pr_cache[sha] = pr
    return pr


async def _pending(repo: str, remote: str, base: str) -> Optional[List[str]]:
    """Every first-parent commit the checkout is behind, oldest first; None when the remote
    cannot be read or the checkout has diverged from it."""
    code, _, err = await _git("fetch", "-q", remote, f"+refs/heads/{base}:refs/remotes/{remote}/{base}",
                              timeout=180)
    if code != 0:
        raise RuntimeError(f"fetch {remote}/{base} 실패: {err.strip()[:200]}")
    tip = f"refs/remotes/{remote}/{base}"
    code, _, _ = await _git("merge-base", "--is-ancestor", "HEAD", tip)
    if code != 0:
        # HEAD has commits the remote lacks — nothing can fast-forward (equal returns 0 here)
        _say("diverged", f"체크아웃이 {remote}/{base} 와 갈라졌습니다 — 자동 적용 안 함", logging.WARNING)
        return None
    _said.pop("diverged", None)
    out = await _git_out("rev-list", "--first-parent", "--reverse", f"HEAD..{tip}")
    return (out or "").split()


async def _classified(repo: str, base: str, shas: Sequence[str], blocked: Sequence[str]) -> list:
    """(sha, factory PR or None) up to and including the first commit that may not apply — the
    rest cannot be fast-forwarded past it, so GitHub is not asked about them."""
    out = []
    for s in shas:
        pr = None if s in blocked else await _factory_pr(repo, base, s)
        out.append((s, pr))
        if refusal(s, pr, blocked):
            break
    return out


async def _db_counts() -> Tuple[int, int, int]:
    from sqlalchemy import text

    from app.models import async_session_maker
    async with async_session_maker() as db:
        processing = (await db.execute(text("SELECT COUNT(*) FROM tickets WHERE status = 'PROCESSING'"))).scalar()
        testing = (await db.execute(text("SELECT COUNT(*) FROM ci_test_request WHERE status = 'TESTING'"))).scalar()
        # same rule as llm_gateway.SqlGatewayStore.count_inflight
        llm = (await db.execute(text("SELECT COUNT(*) FROM llm_calls WHERE status = 'running' "
                                     "AND (lease_expires_at IS NULL OR lease_expires_at > NOW())"))).scalar()
    return int(processing or 0), int(testing or 0), int(llm or 0)


async def _fleet() -> Tuple[dict, List[dict]]:
    from app.services import worker_registry
    from app.services.ticket_claim import worker_id
    me = worker_id()
    others = [w for w in await worker_registry.live_workers() if w.get("worker_id") != me]
    return worker_registry.current_load(), others


async def _busy() -> Optional[str]:
    from app.services import factory_verify
    processing, testing, llm = await _db_counts()
    own, others = await _fleet()
    return fleet_idle(own_load=own, others=others, processing=processing, testing=testing,
                      verifying=factory_verify._running, llm_inflight=llm)


DRAIN_REASON = "factory apply"


async def _undrain_siblings() -> None:
    """The apply was deferred or dropped: workers this job asked to drain that are still here
    go back to claiming (without the autoscaler nothing would bring them back — review)."""
    from app.services import worker_registry
    n = await worker_registry.cancel_drain(DRAIN_REASON)
    if n:
        logger.info(f"[FactoryApply] {n} worker(s) no longer draining")


async def _drain_siblings(reason: str) -> None:
    from app.services import worker_registry
    _, others = await _fleet()
    for w in others:
        if w.get("role") == "worker" and w.get("state") == "running":
            if await worker_registry.request_drain(w["worker_id"], reason):
                logger.info(f"[FactoryApply] asked worker {w['worker_id']} to drain")


async def _alert(text: str) -> None:
    try:
        from app.services.telegram_alert_service import telegram_alert_service
        await telegram_alert_service.send(text)
    except Exception as e:  # noqa: BLE001 — the log line is the record
        logger.warning(f"[FactoryApply] telegram not sent: {e}")


async def _comment(repo: str, number: int, body: str) -> None:
    code, _, err = await _run(["gh", "pr", "comment", str(number), "-R", repo, "--body-file", "-"],
                              stdin=body, timeout=120)
    if code != 0:
        logger.warning(f"[FactoryApply] PR #{number}: comment not posted ({err.strip()[:200]})")


async def _open_revert_pr(repo: str, remote: str, base: str, shas: Sequence[str],
                          prs: Sequence[dict], why: str) -> Optional[str]:
    """Revert `shas` on top of the remote branch in a throwaway worktree and open a PR. Never
    pushes to `base` itself — merging the revert is a person's call."""
    branch = f"{REVERT_PREFIX}{shas[-1][:7]}"
    tmp = tempfile.mkdtemp(prefix="factory-revert-")
    wt = os.path.join(tmp, "wt")
    try:
        code, _, err = await _git("worktree", "add", "-q", "--detach", wt, f"refs/remotes/{remote}/{base}")
        if code != 0:
            raise RuntimeError(f"worktree: {err.strip()[:200]}")
        for sha in reversed(shas):
            parents = (await _run(["git", "rev-list", "--parents", "-n", "1", sha], cwd=wt))[1].split()
            cmd = ["git", "revert", "--no-edit"] + (["-m", "1"] if len(parents) > 2 else []) + [sha]
            code, _, err = await _run(cmd, cwd=wt)
            if code != 0:
                await _run(["git", "revert", "--abort"], cwd=wt)
                raise RuntimeError(f"revert {sha[:7]} conflicts: {err.strip()[:200]}")
        code, _, err = await _run(["git", "push", "-q", remote, f"HEAD:refs/heads/{branch}"], cwd=wt, timeout=180)
        if code != 0:
            raise RuntimeError(f"push {branch}: {err.strip()[:200]}")
        body = ("자동 적용 후 재기동이 건강하지 않아 실행 중인 팩토리를 되돌렸습니다. 이 PR 은 원격 "
                f"`{base}` 에서도 같은 변경을 되돌립니다.\n\n- 원인: {why}\n- 되돌리는 PR: "
                + ", ".join(f"#{p['number']}" for p in prs)
                + "\n\n머지하면 이후 팩토리 PR 의 자동 적용이 다시 이어집니다. 머지 후 실행 중인 체크아웃은 "
                  "수동으로 당겨 주세요(되돌림 PR 은 팩토리 PR 이 아니라 자동 적용 대상이 아닙니다).")
        title = "[Factory revert] " + ", ".join(f"#{p['number']}" for p in prs)
        code, out, err = await _run(["gh", "pr", "create", "-R", repo, "--base", base, "--head", branch,
                                     "--title", title[:200], "--body-file", "-"], stdin=body, timeout=120)
        if code != 0:
            raise RuntimeError(f"gh pr create: {err.strip()[:200]}")
        return out.strip().splitlines()[-1] if out.strip() else None
    except Exception as e:  # noqa: BLE001 — the rollback itself already happened; this is the follow-up
        logger.error(f"[FactoryApply] revert PR not opened: {e}")
        return None
    finally:
        await _git("worktree", "remove", "--force", wt)
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ the job ----

def _spawn(prev: str, target: str) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    with open(LOG_FILE, "a") as log:
        subprocess.Popen(["bash", str(SCRIPT), str(FACTORY_ROOT), prev, target, str(RESULT_FILE)],
                         cwd=str(FACTORY_ROOT), stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                         env=env, start_new_session=True)


async def _report(state: dict, repo: Optional[str], remote: Optional[str], base: Optional[str]) -> None:
    """The server that came up after an apply: record and announce what the script did."""
    try:
        result = json.loads(RESULT_FILE.read_text())
    except (OSError, ValueError) as e:
        logger.error(f"[FactoryApply] result file unreadable: {e}")
        RESULT_FILE.unlink(missing_ok=True)
        return
    applying = state.get("applying") or {}
    outcome = str(result.get("outcome") or "unknown")
    shas = list(applying.get("shas") or [])
    prs = list(applying.get("prs") or [])
    logger.info(f"[FactoryApply] apply {str(result.get('prev'))[:7]} → {str(result.get('target'))[:7]}: "
                f"{outcome} — {result.get('detail')}")
    revert_url = None
    if outcome == "rollback_failed":
        # recorded FIRST: the follow-ups below (revert PR, comments, Telegram) can fail, and a
        # failure there must not leave the server that failed its checks taking tickets (review r4)
        state["halted"] = f"rollback_failed at {str(result.get('target'))[:7]}: {str(result.get('detail'))[:200]}"
        save_state(state)
    if outcome in BLOCKING_OUTCOMES and shas:
        # never tried again by itself: a rollback, or an apply that could not even be merged
        # (else every tick drains the fleet and restarts into the same failure — review)
        state["blocked"] = sorted(set(state.get("blocked") or []) | set(shas))
    if outcome in ("stop_failed", "skipped"):
        # not the commit's fault, but the next tick would only repeat it right away — and a
        # stop that keeps failing must not drain the fleet every half hour forever (review)
        n = int(state.get("retries") or 0) + 1
        state["retries"] = n
        state["deferred_until"] = time.time() + min(defer_seconds() * 2 ** (n - 1), 24 * 3600)
    else:
        state.pop("retries", None)
    if outcome == "applied":
        # what the manual-rollback check compares against — only a real apply moves it (review:
        # `last` is overwritten by every outcome, and a later failed attempt hid the rollback)
        state["last_applied"] = {"target": result.get("target"), "at": time.time()}
    if outcome in ("rolled_back", "rollback_failed") and shas:
        if repo and remote and base:
            revert_url = await _open_revert_pr(repo, remote, base, shas, prs, str(result.get("detail") or ""))
    if repo and outcome in ("applied", "rolled_back", "rollback_failed"):
        for pr in prs:
            await _comment(repo, pr["number"], apply_comment(outcome, result, pr, revert_url))
    names = ", ".join(f"#{p['number']}" for p in prs) or str(result.get("target"))[:7]
    icon = {"applied": "🟢", "rolled_back": "🔴", "skipped": "⚪", "merge_failed": "⚠️",
            "stop_failed": "⚠️"}.get(outcome, "🚨")
    await _alert(f"{icon} 팩토리 PR {names} 자동 적용: {outcome} — {str(result.get('detail'))[:300]}"
                 + (f"\n되돌림 PR: {revert_url}" if revert_url else "")
                 + ("\n🛑 티켓 처리를 멈췄습니다. 서버를 확인한 뒤 data/factory_apply.json 의 halted 를 지우세요."
                    if outcome == "rollback_failed" else ""))
    state["applying"] = None
    state["last"] = {**result, "prs": [p["number"] for p in prs], "revert_pr": revert_url}
    # rollback_failed set `halted` above: the server running now failed its checks (or could not
    # be put back) — it takes no tickets and nothing more applies on top of it until a person looks
    save_state(state)
    RESULT_FILE.unlink(missing_ok=True)
    from app.services import worker_registry
    worker_registry.release_claims()       # held since this server booted into the apply
    hold_if_applying()                     # …and held again if halted


BLOCKING_OUTCOMES = ("rolled_back", "rollback_failed", "merge_failed")

_running = False
_said: Dict[str, str] = {}      # what was last logged per topic — say each condition once


def _say(topic: str, msg: str, level=logging.INFO) -> None:
    if _said.get(topic) != msg:
        _said[topic] = msg
        logger.log(level, f"[FactoryApply] {msg}")


async def _let_go(state: dict) -> None:
    """Nothing to apply now (or not now): stop holding, give drained siblings back, and forget
    the drain clock — a later hold starts its own full wait (review: a kept `hold_since` let
    the next tick skip the wait)."""
    from app.services import worker_registry
    was_holding = state.pop("hold_since", None) is not None or worker_registry.claims_held()
    save_state(state)               # first: a file write, works while the DB is down (review r4)
    if was_holding:
        worker_registry.release_claims()
        await _undrain_siblings()


async def _note_manual_rollback(state: dict) -> bool:
    """A person took the checkout back below what the job last applied (the bug showed up later
    — `git reset` + restart, the manual rollback). Those commits must not come back on the next
    tick (review): they join `blocked` once, and say so."""
    last = state.get("last_applied") or {}
    target = str(last.get("target") or "")
    if not target or last.get("manual_rollback"):
        return False
    code, _, _ = await _git("merge-base", "--is-ancestor", target, "HEAD")
    if code == 0:
        return False                      # still applied (or moved past it)
    code, _, _ = await _git("merge-base", "--is-ancestor", "HEAD", target)
    if code != 0:
        return False                      # unrelated history — not a rollback of it
    out = await _git_out("rev-list", "--first-parent", f"HEAD..{target}")
    shas = (out or "").split()
    state["blocked"] = sorted(set(state.get("blocked") or []) | set(shas))
    last["manual_rollback"] = True
    save_state(state)
    msg = (f"자동 적용했던 {target[:7]} 아래로 체크아웃이 되돌려졌습니다(수동 롤백). 커밋 {len(shas)}개를 "
           f"자동 적용에서 막았습니다 — 원격에서도 되돌린 뒤 수동으로 당겨 주세요.")
    logger.warning(f"[FactoryApply] {msg}")
    await _alert(f"⏪ {msg}")
    return True


async def run_once() -> Optional[str]:
    """One tick. Returns what it did (for logs and tests)."""
    global _running
    if _running or not enabled():
        return None
    _running = True
    try:
        return await _tick()
    except Exception as e:  # noqa: BLE001 — a broken tick must not hold the queue
        from app.services import worker_registry
        worker_registry.release_claims()
        try:
            # a whole new drain later, not a stale clock and drained siblings left behind (review r3)
            state = load_state()
            if not state.get("applying") and not halted(state):
                await _let_go(state)
        except Exception:  # noqa: BLE001 — e.g. the DB is what is down
            pass
        hold_if_applying()                  # …unless this server is on probation or halted
        if isinstance(e, RuntimeError):     # GitHub / git unreachable: said once, retried next tick
            _say("error", f"이번 틱 건너뜀: {e}", logging.WARNING)
        else:
            logger.exception(f"[FactoryApply] tick failed: {e}")
        return "error"
    finally:
        _running = False


async def _tick() -> Optional[str]:
    from app.services import worker_registry

    state = load_state()
    target = await _factory_target()
    repo, base = target if target else (None, None)
    remote = await _remote_for(repo) if repo else None

    if RESULT_FILE.exists():
        await _report(state, repo, remote, base)
        return "reported"
    applying = state.get("applying")
    if applying:
        if time.time() - float(applying.get("started_at") or 0) < APPLYING_STALE_SECONDS:
            worker_registry.hold_claims(f"자동 적용 {str(applying.get('target'))[:7]} 판정 대기")
            return "applying"
        logger.error(f"[FactoryApply] apply to {str(applying.get('target'))[:7]} never reported a result — "
                     f"giving up on it (see {LOG_FILE})")
        state["applying"] = None
        save_state(state)
        worker_registry.release_claims()

    if halted(state):
        worker_registry.hold_claims(f"자동 적용 정지: {halted(state)}")
        _say("halted", f"정지 상태 — 티켓을 받지 않습니다({halted(state)}). 확인 후 "
                       f"{STATE_FILE} 의 halted 를 지우세요", logging.ERROR)
        return "halted"
    _said.pop("halted", None)
    if not repo:
        await _let_go(state)
        return None
    if not remote:
        await _let_go(state)
        _say("remote", f"체크아웃에 {repo} 를 가리키는 remote 가 없습니다 — 자동 적용 안 함", logging.WARNING)
        return None
    problem = await _checkout_problem(base)
    if problem:
        await _let_go(state)
        _say("checkout", f"{problem} — 자동 적용 안 함")
        return "checkout"
    _said.pop("checkout", None)

    if await _note_manual_rollback(state):
        await _let_go(state)
        return "manual_rollback"

    pending = await _pending(repo, remote, base)
    blocked = state.get("blocked") or []
    run, stop = applicable(await _classified(repo, base, pending or [], blocked), blocked)
    if stop:
        _say("stop", stop)
    if not run:
        await _let_go(state)
        return None

    target_sha = run[-1][0]
    prs = [{"number": pr["number"], "url": pr.get("url")} for _, pr in run]
    names = ", ".join(f"#{p['number']}" for p in prs)
    if time.time() < float(state.get("deferred_until") or 0):
        return "deferred"
    collisions = await _untracked_collisions(target_sha)
    if collisions:
        await _let_go(state)
        _say("collide", f"{target_sha[:7]} 이 추가하는 파일이 체크아웃에 추적 안 된 채로 있습니다"
                        f"({', '.join(collisions[:5])}) — 치우기 전에는 적용 안 함", logging.WARNING)
        return "collision"
    _said.pop("collide", None)

    if not state.get("hold_since"):
        state["hold_since"] = time.time()
        save_state(state)
        worker_registry.hold_claims(f"팩토리 PR {names} 적용 대기")
        await _drain_siblings(f"{DRAIN_REASON} {target_sha[:7]}")
        logger.info(f"[FactoryApply] {names} merged → applying {target_sha[:7]} once the fleet is idle")
        return "holding"
    worker_registry.hold_claims(f"팩토리 PR {names} 적용 대기")     # a restart in between clears it

    busy = await _busy()
    if busy:
        if time.time() - float(state["hold_since"]) > drain_seconds():
            state["deferred_until"] = time.time() + defer_seconds()
            await _let_go(state)
            msg = (f"팩토리 PR {names} 적용을 미룹니다: {drain_seconds() // 60}분 동안 비지 않음({busy}). "
                   f"{defer_seconds() // 60}분 뒤 다시 시도합니다.")
            logger.warning(f"[FactoryApply] {msg}")
            await _alert(f"⏸ {msg}")
            return "deferred"
        _say("busy", f"적용 대기 중 — {busy}")
        await _drain_siblings(f"{DRAIN_REASON} {target_sha[:7]}")   # workers started since the hold
        return "waiting"

    prev = await _git_out("rev-parse", "HEAD")
    state.update(applying={"prev": prev, "target": target_sha, "shas": [s for s, _ in run], "prs": prs,
                           "started_at": time.time()})
    state.pop("hold_since", None)
    state.pop("deferred_until", None)
    save_state(state)
    logger.info(f"[FactoryApply] fleet idle — applying {names}: {prev[:7]} → {target_sha[:7]} "
                f"(scripts/factory_apply.sh, log {LOG_FILE})")
    try:
        _spawn(prev, target_sha)
    except OSError as e:     # no script to wait for: do not sit on the hold for an hour (review)
        state["applying"] = None
        state["deferred_until"] = time.time() + defer_seconds()
        await _let_go(state)
        logger.error(f"[FactoryApply] could not launch {SCRIPT}: {e}")
        await _alert(f"🚨 팩토리 PR {names} 자동 적용 스크립트를 실행하지 못했습니다: {e}")
        return "error"
    return "spawned"
