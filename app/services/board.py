"""Step 6 (docs/architecture/branch-flow.md): the kanban board and test → staging → prod.

A card is one request: a ticket that owns its branch (`work_branch == ticket/{id}`) or one not run
yet. Fix tickets on that branch (`[PR Check] …`) are shown on their root's card, not as cards.
The column is derived from what the factory already records — nothing new is stored per card:

    접수 → 개발 → 검토(QA: PR + repository checks) → staging(merged, deploy) → prod(promoted) / 확인 필요

- test    = the PR and its checks (step 2)
- staging = what the repository deploys on merge (step 5, `deploy_workflows`)
- prod    = a person presses "prod 승격": the project's `prod_workflow` runs by workflow_dispatch on the
            base branch (`promotions` table); every card merged before a successful promotion is in prod.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import List, Optional

logger = logging.getLogger(__name__)

COLUMNS = ["접수", "개발", "검토", "staging", "prod", "확인 필요"]
PROBLEM_PR = {"conflict", "needs_human", "no_checks"}


def stage_of(t, promoted_at: Optional[datetime] = None) -> Optional[str]:
    """Column of one card. None = not shown (canceled, or a PR closed without merging). Pure."""
    status = getattr(t.status, "value", t.status)
    status = (status or "").lower()
    pr = t.pr_state
    if status == "canceled" or pr == "closed":
        return None
    if status in ("registered", "waiting"):
        return "접수"
    if status == "processing":
        return "개발"
    if status == "failed":
        return "확인 필요"
    if pr in PROBLEM_PR or t.deploy_state == "failed":
        return "확인 필요"
    if pr == "merged":
        if promoted_at and t.merged_at and t.merged_at <= promoted_at:
            return "prod"
        return "staging"
    if t.work_branch:            # completed, PR open / checks running / being fixed
        return "검토"
    return "staging"             # an ordinary (non-branch-flow) project: done = pushed


def is_card(t) -> bool:
    wb = (t.work_branch or "").strip()
    return not wb or wb == f"ticket/{t.id}"


async def build(db, project_id: int, limit: int = 300) -> dict:
    from sqlalchemy import select
    from app.models import Ticket
    from app.models.promotion import Promotion

    tickets = (await db.execute(
        select(Ticket).where(Ticket.project_id == project_id).order_by(Ticket.id.desc()).limit(limit)
    )).scalars().all()
    promos = (await db.execute(
        select(Promotion).where(Promotion.project_id == project_id).order_by(Promotion.id.desc()).limit(10)
    )).scalars().all()
    promoted_at = next((p.created_at for p in promos if p.state == "succeeded"), None)

    fixes: dict = {}
    for t in tickets:
        if not is_card(t):
            fixes.setdefault(t.work_branch, []).append(t)
    columns = {c: [] for c in COLUMNS}
    for t in tickets:
        if not is_card(t):
            continue
        col = stage_of(t, promoted_at)
        if col is None:
            continue
        fx = fixes.get(f"ticket/{t.id}", [])
        columns[col].append({
            "id": t.id, "title": t.title, "status": getattr(t.status, "value", t.status),
            "pr_url": t.commit_url if (t.commit_url or "").startswith("http") else None,
            "pr_state": t.pr_state, "deploy_state": t.deploy_state, "engine": t.engine,
            "fix_tickets": [{"id": f.id, "status": getattr(f.status, "value", f.status)} for f in fx],
            "failure_reason": (t.failure_reason or "")[:300] or None,
            "updated_time": t.updated_time.isoformat() if t.updated_time else None,
        })
    return {"columns": [{"name": c, "cards": columns[c]} for c in COLUMNS],
            "promotions": [{"id": p.id, "state": p.state, "head_sha": p.head_sha, "run_url": p.run_url,
                            "created_at": p.created_at.isoformat() if p.created_at else None}
                           for p in promos]}


async def promote(db, project) -> dict:
    """Run the project's prod workflow on its base branch (a person pressed the button)."""
    from app.models.promotion import Promotion
    from app.services.ticket_pr_watch import _gh, repo_slug

    wf = (getattr(project, "prod_workflow", None) or "").strip()
    slug = repo_slug(project.repository_url)
    base = (project.repository_branch or "main").strip()
    if not wf or not slug:
        raise ValueError("prod_workflow 와 GitHub 저장소가 있어야 승격할 수 있습니다")
    code, sha, err = await _gh(["api", f"repos/{slug}/commits/{base}", "--jq", ".sha"])
    if code != 0 or not sha.strip():
        raise ValueError(f"{base} 의 커밋을 읽지 못했습니다: {err.strip()[:200]}")
    code, _, err = await _gh(["workflow", "run", wf, "-R", slug, "--ref", base])
    if code != 0:
        raise ValueError(f"{wf} 실행 실패: {err.strip()[:300]}")
    p = Promotion(project_id=project.id, head_sha=sha.strip(), state="requested", created_at=datetime.now())
    db.add(p)
    await db.commit()
    return {"id": p.id, "head_sha": p.head_sha, "state": p.state}


async def track_promotions(db) -> None:
    """Follow requested/running promotions to their run's conclusion (PR watch tick)."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload
    from app.models.promotion import Promotion
    from app.models import Project
    from app.services.ticket_pr_watch import _gh, repo_slug

    rows = (await db.execute(select(Promotion).where(Promotion.state.in_(["requested", "running"])))).scalars().all()
    for p in rows:
        project = (await db.execute(select(Project).where(Project.id == p.project_id))).scalar_one_or_none()
        slug = repo_slug(getattr(project, "repository_url", None))
        wf = (getattr(project, "prod_workflow", None) or "").strip()
        if not slug or not wf:
            p.state = "failed"
            continue
        code, out, _ = await _gh(["api", f"repos/{slug}/actions/workflows/{wf}/runs"
                                         f"?event=workflow_dispatch&head_sha={p.head_sha}", "--jq", ".workflow_runs"])
        if code != 0:
            continue
        try:
            runs = json.loads(out or "[]")
        except ValueError:
            continue
        if not runs:
            if (datetime.now() - p.created_at).total_seconds() > 30 * 60:
                p.state = "failed"       # the dispatch never produced a run
            continue
        run = runs[0]
        p.run_url = run.get("html_url")
        if run.get("status") != "completed":
            p.state = "running"
        else:
            p.state = "succeeded" if run.get("conclusion") == "success" else "failed"
            p.finished_at = datetime.now()
    await db.commit()
