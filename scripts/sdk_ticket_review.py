#!/usr/bin/env python3
"""Rule review of SDK-mode ticket output: did the commit honour the guide's core rules?

`sdk_ticket_metrics.py` says whether a ticket *searched* the guide. This says whether
it *needed* to: the ticket's commit diff is checked against the web guide's core
rules by a reviewer model that has the same `search_guide` / `similar_cases` tools
the executor had (host-side, no sandbox), so it can read a rule's body before
judging. Results go to `ai_outputs/sdk_reviews/ticket_<id>.json`, which the metrics
script joins as a `viol` column — so "skipped search AND violated a rule" becomes
countable.

    venv/bin/python scripts/sdk_ticket_review.py --repo /path/to/repo.git 99060 99061
    venv/bin/python scripts/sdk_ticket_review.py --repo … --commit 99060=<sha> …   # no DB
    venv/bin/python scripts/sdk_ticket_review.py --repo … --model opus --dry-run 99060   # prompt only

Ticket → commit comes from the factory DB (`db_config.json`, like the nightly guide
updater) unless `--commit` pins it. The repo may be a bare repo (local projects) or
any clone that has the commits.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# One judgement, two callers: the review itself lives in the service so the pipeline step
# (`post_commit_pipeline`, FACTORY_RULE_REVIEW=on) and this measurement script cannot drift.
from app.services.rule_review import (  # noqa: E402
    DEFAULT_GUIDE,
    DEFAULT_MODEL,
    DIFF_MAX_CHARS,
    NOISE_FILES,
    REVIEWS_DIR,
    REVIEW_SYSTEM,
    build_review_prompt,
    core_digest_text,
    parse_verdicts,
    review_record,
    review_ticket,
    run_reviewer,
    save_review,
    ticket_diff,
)

def load_commits_from_db(ticket_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    """{ticket_id: {title, commit_hash, project_id, repository_url}} via db_config.json (pymysql)."""
    import pymysql

    cfg = json.loads((ROOT / "db_config.json").read_text(encoding="utf-8"))
    password = base64.b64decode(cfg.get("password", "")).decode("utf-8") if cfg.get("password") else ""
    conn = pymysql.connect(host=cfg.get("host", "localhost"), port=int(cfg.get("port", 3306)), user=cfg.get("username", "root"),
                           password=password, database=cfg.get("database", "dev_factory"), charset="utf8mb4",
                           cursorclass=pymysql.cursors.DictCursor)
    out: Dict[int, Dict[str, Any]] = {}
    try:
        with conn.cursor() as cur:
            marks = ",".join(["%s"] * len(ticket_ids))
            cur.execute(
                f"SELECT t.id, t.title, t.commit_hash, t.project_id, p.repository_url "
                f"FROM tickets t LEFT JOIN projects p ON p.id = t.project_id WHERE t.id IN ({marks})",
                ticket_ids,
            )
            for row in cur.fetchall():
                out[int(row["id"])] = row
    finally:
        conn.close()
    return out



def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tickets", nargs="+", type=int)
    ap.add_argument("--repo", required=True, help="bare repo or clone that has the tickets' commits")
    ap.add_argument("--commit", action="append", default=[], help="<ticket>=<sha>, skips the DB lookup for that ticket")
    ap.add_argument("--project-id", type=int, default=None,
                    help="project of the --commit tickets (their lessons are served to the reviewer; without it only global lessons)")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--guide", default=DEFAULT_GUIDE)
    ap.add_argument("--dry-run", action="store_true", help="print the prompt size and files, do not call the model")
    ap.add_argument("--out-dir", default=str(REVIEWS_DIR))
    args = ap.parse_args(argv)

    pinned = {}
    for item in args.commit:
        tid, _, sha = item.partition("=")
        pinned[int(tid)] = sha
    need_db = [t for t in args.tickets if t not in pinned]
    meta = load_commits_from_db(need_db) if need_db else {}
    for tid, sha in pinned.items():
        meta[tid] = {"id": tid, "title": meta.get(tid, {}).get("title", ""), "commit_hash": sha,
                     "project_id": args.project_id}

    rc = 0
    for tid in args.tickets:
        ticket = meta.get(tid)
        if not ticket or not ticket.get("commit_hash"):
            print(f"#{tid}: no commit hash (not completed, or not in the DB) — skipped")
            rc = 1
            continue
        rec = asyncio.run(review_ticket(ticket, args.repo, model=args.model, dry_run=args.dry_run, guide=args.guide))
        if args.dry_run:
            print(f"#{tid} {rec['commit'][:8]} prompt={rec['prompt_chars']:,} chars files={rec['files']}")
            continue
        path = save_review(rec, Path(args.out_dir))
        flag = "PARSE-FAIL " if not rec["parsed"] else ""
        print(f"#{tid} {rec['commit'][:8]} {flag}violations={rec['violations']} ok={rec['ok']} na={rec['na']} "
              f"reviewer_search={rec['reviewer_search_guide_calls']} cost=${rec['reviewer_cost_usd'] or 0:.3f} → {path.name}")
        for v in rec["verdicts"]:
            if v["status"] == "violated":
                print(f"    ✗ {v['rule'][:90]} — {v['evidence'][:140]}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
