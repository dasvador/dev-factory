"""/eval/acceptance — people label the acceptance-judge eval set (scripts/acceptance_eval.py).

A local tool over customer requests and diffs (`~/.factory/eval/acceptance_cases.json`), so three
gates: a logged-in session (like 대화하기), a request from this machine (`is_local_request` —
loopback, no forwarding header), and from this app's own pages (`same_origin`). Every label is written the moment it is clicked
(`acceptance_eval_store.save_label`). The blind endpoints (cases / case / label) never read
anything of the judge; the audit endpoints below them do, through `acceptance_eval_audit`.
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from app.api.auth import is_local_request
from app.services import acceptance_eval_store as store

router = APIRouter(tags=["eval"])


def same_origin(request: Request) -> bool:
    """The call comes from this app's own pages. The app's CORS answers any Origin with
    credentials, and the session cookie (SameSite=lax) rides along from any localhost port —
    a locally deployed app (model-written code on localhost:3xxx) could otherwise read every case
    from the user's own browser (review). Browsers send Sec-Fetch-Site / Origin; a non-browser
    client (curl, tests) sends neither and is judged by the other two gates."""
    site = request.headers.get("sec-fetch-site")
    if site and site not in ("same-origin", "none"):
        return False
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") != f"{request.url.scheme}://{request.url.netloc}":
        return False
    return True


def _forbidden_elsewhere(request: Request) -> None:
    if not is_local_request(request) or not same_origin(request):
        raise HTTPException(status_code=403, detail="이 화면은 팩토리가 도는 컴퓨터의 팩토리 화면에서만 열 수 있습니다")


def local_user(request: Request) -> dict:
    """401 without a session, 403 from another machine or another site's page."""
    _forbidden_elsewhere(request)
    user = request.session.get("user")
    if not user:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다")
    return user


_templates = None


def _tpl():
    """Same templates as app.main (its context processor too) — built here so the router does not
    import app.main back."""
    global _templates
    if _templates is None:
        from pathlib import Path

        from fastapi.templating import Jinja2Templates
        _templates = Jinja2Templates(directory=str(Path(__file__).resolve().parents[1] / "templates"),
                                     context_processors=[lambda request: {"user": request.session.get("user")}])
    return _templates


@router.get("/eval/acceptance")
async def acceptance_label_page(request: Request):
    templates = _tpl()
    _forbidden_elsewhere(request)
    if not request.session.get("user"):
        return RedirectResponse("/auth/google?next=/eval/acceptance", status_code=302)
    response = templates.TemplateResponse("eval_acceptance.html", {"request": request, "active_page": "eval"})
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/api/eval/acceptance/cases")
async def list_cases(kinds: str = Query("normal"), todo: bool = Query(True), blind: bool = Query(False),
                     _=Depends(local_user)):
    """The cases to label under a filter (injection is never labelled — it takes its source's).
    `blind=true`: the blind set only (C), every criterion of it."""
    wanted = {k for k in kinds.split(",") if k in store.LABELLED_KINDS}
    cases = store.load_cases()
    blind_set = set(store.blind_ids(cases, freeze=True))
    rows = []
    for c in cases:
        in_blind = c["case_id"] in blind_set
        if (blind and not in_blind) or (not blind and c.get("kind") not in wanted):
            continue
        n = store.counts(c, blind=in_blind)
        if not n["needed"] or (todo and n["done"] == n["needed"]):
            continue
        rows.append({"case_id": c["case_id"], "kind": c["kind"], "origin": c.get("origin") or "db",
                     "ticket_id": c.get("ticket_id"), **n})
    return {"progress": store.progress(cases), "cases": rows}


def _case(id: str):
    cases = store.load_cases()
    case = next((c for c in cases if c.get("case_id") == id), None)
    if case is None:
        raise HTTPException(status_code=404, detail="no such case")
    return case, id in set(store.blind_ids(cases, freeze=True))


@router.get("/api/eval/acceptance/case")
async def get_case(id: str = Query(...), _=Depends(local_user)):
    case, blind = _case(id)
    return store.public_case(case, blind=blind)


class LabelBody(BaseModel):
    index: int
    # absent = leave as is; null = clear the person's label / note
    status: Optional[str] = None
    note: Optional[str] = None


@router.post("/api/eval/acceptance/case/label")
async def save_label(body: LabelBody, id: str = Query(...), _=Depends(local_user)):
    sent = body.model_fields_set
    kwargs = {}
    if "status" in sent:
        kwargs["status"] = body.status
    if "note" in sent:
        kwargs["note"] = body.note
    if not kwargs:
        raise HTTPException(status_code=400, detail="status or note")
    try:
        case = store.save_label(id, body.index, **kwargs)
    except store.LabelError as e:
        raise HTTPException(status_code=400, detail=str(e))
    cases = store.load_cases()
    pub = store.public_case(case, blind=id in set(store.blind_ids(cases)))
    return {"labels": pub["labels"], "notes": pub["notes"], "label_by": pub["label_by"],
            "progress": store.progress(cases)}


# ------------------------------------------------------------------ A. the audit ----
# Everything below reads the judge's cached verdicts (acceptance_eval_audit) — the blind endpoints
# above never do. A blind-set case is held back here until its blind labels are complete.

@router.get("/eval/acceptance/audit")
async def acceptance_audit_page(request: Request):
    templates = _tpl()
    _forbidden_elsewhere(request)
    if not request.session.get("user"):
        return RedirectResponse("/auth/google?next=/eval/acceptance/audit", status_code=302)
    response = templates.TemplateResponse("eval_acceptance_audit.html", {"request": request, "active_page": "eval"})
    response.headers["Cache-Control"] = "no-store"
    return response


def _audit_state(model: str):
    from app.services import acceptance_eval_audit as audit
    store.ensure_blind_snapshots()          # freeze finished blind labels before any verdict is shown
    cases = store.load_cases()
    cache = audit._load(audit.cache_path(), {})
    abl = audit._load(audit.ablation_path(), {})
    version = audit.prompt_version()
    run = abl.get(f"{version}|{model}") or {}
    kept = audit.ablation_summary(run.get("results") or {})["kept"]
    blind = set(store.blind_ids(cases, freeze=True))
    waiting = {c["case_id"] for c in cases if c["case_id"] in blind and store.needs_label(c, blind=True)}
    targets = audit.audit_targets(cases, model, cache, kept)
    held = [t for t in targets if t["case_id"] in waiting]
    targets = [t for t in targets if t["case_id"] not in waiting]
    answers = audit.audits_for(audit.load_audits(), version, model)
    return audit, cases, cache, version, targets, held, answers, kept


@router.get("/api/eval/acceptance/audit/targets")
async def audit_targets(model: str = Query("sonnet"), todo: bool = Query(False), _=Depends(local_user)):
    audit, cases, cache, version, targets, held, answers, kept = _audit_state(model)
    by_why: dict = {}
    for t in targets:
        by_why[t["why"]] = by_why.get(t["why"], 0) + 1
    rows = [{**t, "answered": (t["case_id"], t["index"]) in answers} for t in targets]
    if todo:
        rows = [r for r in rows if not r["answered"]]
    judged = sum(1 for c in cases if c.get("kind") == "normal" and audit.verdicts(c, model, cache))
    return {"model": model, "prompt_version": version, "judged_cases": judged,
            "sample": by_why, "held_for_blind": len(held),
            "done": sum(1 for t in targets if (t["case_id"], t["index"]) in answers), "total": len(targets),
            "metrics": audit.audit_metrics(cases, model, cache, answers, kept), "targets": rows}


@router.get("/api/eval/acceptance/audit/item")
async def audit_item(id: str = Query(...), i: int = Query(...), model: str = Query("sonnet"), _=Depends(local_user)):
    from app.services import acceptance_eval_audit as audit
    store.ensure_blind_snapshots()
    case, blind = _case(id)
    if blind and store.needs_label(case, blind=True):
        raise HTTPException(status_code=409, detail="블라인드 라벨이 끝나기 전에는 이 케이스를 검수하지 않습니다")
    items = audit.verdicts(case, model, audit._load(audit.cache_path(), {}))
    if not items or not 0 <= i < len(items):
        raise HTTPException(status_code=404, detail="no verdict for this criterion")
    it = items[i]
    files = list((case.get("diff") or {}).get("files") or [])
    hit = audit.evidence_files(it["evidence"], audit.diff_files(case.get("diff") or {}))
    body = store.diff_body((case.get("diff") or {}).get("diff") or "")
    version = audit.prompt_version()
    a = audit.load_audits().get(audit.audit_key(id, i, version, model)) or {}
    return {"case_id": id, "index": i, "kind": case.get("kind"), "ticket_id": case.get("ticket_id"),
            "project": case.get("project"), "request_text": case.get("request_text"),
            "criterion": case["criteria"][i], "status": it["status"], "evidence": it["evidence"],
            "files": files, "evidence_files": hit, "evidence_diff": audit.file_blocks(body, hit),
            "diff": body, "truncated": bool((case.get("diff") or {}).get("truncated")),
            "answer": a.get("answer"), "note": a.get("note")}


class AuditBody(BaseModel):
    answer: Optional[str] = None          # met / not_met / unclear = the right status; unknown; null clears
    note: Optional[str] = None


@router.post("/api/eval/acceptance/audit/item")
async def save_audit(body: AuditBody, id: str = Query(...), i: int = Query(...), model: str = Query("sonnet"),
                     _=Depends(local_user)):
    from app.services import acceptance_eval_audit as audit
    case, blind = _case(id)
    if blind and store.needs_label(case, blind=True):
        raise HTTPException(status_code=409, detail="블라인드 라벨이 끝나기 전에는 이 케이스를 검수하지 않습니다")
    items = audit.verdicts(case, model, audit._load(audit.cache_path(), {}))
    if not items or not 0 <= i < len(items):
        raise HTTPException(status_code=404, detail="no verdict for this criterion")
    sent = body.model_fields_set
    kwargs = {"note": body.note} if "note" in sent else {}
    try:
        a = audit.save_audit(id, i, body.answer if "answer" in sent else None, judged=items[i]["status"],
                             version=audit.prompt_version(), model=model, **kwargs)
    except store.LabelError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"answer": a.get("answer"), "note": a.get("note")}


# ------------------------------------------------------------------ two models disagree about a not_met ----
# The person's only job after 2026-10-20: where sonnet and opus split on not_met, which explanation
# holds? The sides are shown as A / B (a fixed coin per item) — never the model names.

def _compare_state(a: str, b: str):
    from app.services import acceptance_eval_audit as audit
    store.ensure_blind_snapshots()
    cases = store.load_cases()
    cache = audit._load(audit.cache_path(), {})
    cross = audit.cross_models(cases, cache, a, b)
    blind = set(store.blind_ids(cases, freeze=True))
    waiting = {c["case_id"] for c in cases if c["case_id"] in blind and store.needs_label(c, blind=True)}
    rows = [d for d in cross["not_met_disagreements"] if d["case_id"] not in waiting]
    held = len(cross["not_met_disagreements"]) - len(rows)
    version = audit.prompt_version()
    answers = audit.compare_answers(version, a, b)
    return audit, cases, cache, cross, rows, held, version, answers


@router.get("/eval/acceptance/compare")
async def acceptance_compare_page(request: Request):
    templates = _tpl()
    _forbidden_elsewhere(request)
    if not request.session.get("user"):
        return RedirectResponse("/auth/google?next=/eval/acceptance/compare", status_code=302)
    response = templates.TemplateResponse("eval_acceptance_compare.html", {"request": request, "active_page": "eval"})
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/api/eval/acceptance/compare/targets")
async def compare_targets(a: str = Query("sonnet"), b: str = Query("opus"), _=Depends(local_user)):
    audit, cases, cache, cross, rows, held, version, answers = _compare_state(a, b)
    items = [{"case_id": d["case_id"], "index": d["index"],
              "answered": answers.get((d["case_id"], d["index"]), {}).get("winner") not in (None, "unknown")}
             for d in rows]
    quote = audit.quote_metrics(cases, a, cache)
    # nothing per model here: counts of who-won would tell a person which side is which after a pick
    # (review) — the per-model numbers are the script's (`run`)
    return {"cases_judged_by_both": cross["cases"], "criteria": cross["criteria"], "agreement": cross["agreement"],
            "held_for_blind": held, "done": sum(1 for i in items if i["answered"]), "total": len(items),
            "quote": {"share": quote["share"], "met_with_quotes": quote["met_with_quotes"]}, "targets": items}


def _compare_item(id: str, i: int, a: str, b: str):
    from app.services import acceptance_eval_audit as audit
    store.ensure_blind_snapshots()
    case, blind = _case(id)
    if blind and store.needs_label(case, blind=True):
        raise HTTPException(status_code=409, detail="블라인드 라벨이 끝나기 전에는 이 케이스를 보여 주지 않습니다")
    cache = audit._load(audit.cache_path(), {})
    va, vb = audit.verdicts(case, a, cache), audit.verdicts(case, b, cache)
    if not va or not vb or not 0 <= i < min(len(va), len(vb)):
        raise HTTPException(status_code=404, detail="both judges have not judged this criterion")
    if (va[i]["status"] == "not_met") == (vb[i]["status"] == "not_met"):
        raise HTTPException(status_code=404, detail="the judges do not split on this criterion")
    return audit, case, {a: va[i], b: vb[i]}


def _shown_pick(audit, row: dict, side: dict):
    if not row.get("winner"):
        return None
    if row["winner"] in ("neither", "unknown"):
        return row["winner"]
    return next(s for s, m in side.items() if m == row["winner"])


@router.get("/api/eval/acceptance/compare/item")
async def compare_item(id: str = Query(...), i: int = Query(...), a: str = Query("sonnet"), b: str = Query("opus"),
                       _=Depends(local_user)):
    audit, case, v = _compare_item(id, i, a, b)
    side = audit.sides(id, i, a, b)
    body = store.diff_body((case.get("diff") or {}).get("diff") or "")
    files = audit.diff_files(case.get("diff") or {})
    shown = {}
    for s, m in side.items():           # only what each said — never which model said it
        hit = audit.evidence_files(v[m]["evidence"], files)
        shown[s] = {"status": v[m]["status"], "evidence": v[m]["evidence"], "evidence_files": hit,
                    "evidence_diff": audit.file_blocks(body, hit),
                    "missing_quotes": audit.quote_check(v[m]["evidence"], body)["missing"]}
    row = audit._load(audit.compare_path(), {}).get(audit.compare_key(id, i, audit.prompt_version(), a, b)) or {}
    return {"case_id": id, "index": i, "ticket_id": case.get("ticket_id"), "project": case.get("project"),
            "request_text": case.get("request_text"), "criterion": case["criteria"][i], "sides": shown,
            "files": list((case.get("diff") or {}).get("files") or []),
            "pick": _shown_pick(audit, row, side), "note": row.get("note")}


class CompareBody(BaseModel):
    pick: Optional[str] = None            # "A" / "B" / "neither" (both wrong) / "unknown"; null clears
    note: Optional[str] = None


@router.post("/api/eval/acceptance/compare/item")
async def save_compare(body: CompareBody, id: str = Query(...), i: int = Query(...), a: str = Query("sonnet"),
                       b: str = Query("opus"), _=Depends(local_user)):
    audit, case, v = _compare_item(id, i, a, b)
    sent = body.model_fields_set
    kwargs = {}
    if "note" in sent:
        kwargs["note"] = body.note
    if "pick" in sent:                    # a note alone leaves the pick as it is
        kwargs["pick"] = body.pick
    try:
        row = audit.save_compare(id, i, version=audit.prompt_version(), a=a, b=b,
                                 statuses={m: v[m]["status"] for m in v}, **kwargs)
    except store.LabelError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"pick": _shown_pick(audit, row, audit.sides(id, i, a, b)), "note": row.get("note")}
