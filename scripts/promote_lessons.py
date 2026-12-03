#!/usr/bin/env python3
"""Lessons step 3c by hand (the nightly job runs `promote` at 05:37 KST when switched on).

    python scripts/promote_lessons.py --dry-run         # proposals + the file and PR body; models are
                                                         # called (judge, writer), nothing is written
    python scripts/promote_lessons.py                   # open the PR (needs FACTORY_LESSON_PROMOTE_REPO)
    python scripts/promote_lessons.py --sync            # apply the checkout's promotion file to the DB now
"""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--sync", action="store_true")
    args = ap.parse_args()
    from app.models.database import engine
    from app.services import lesson_promote
    url = engine.url
    print(f"target DB: {url.host}:{url.port}/{url.database}")
    try:
        if args.sync:
            print((await lesson_promote.sync()).line())
            return 0
        cfg = lesson_promote.PromoteConfig.from_env()
        rep = await lesson_promote.run(cfg=cfg, dry_run=args.dry_run)
        print(rep.line())
        for d in rep.dropped:
            print("  dropped:", d)
        if args.dry_run and rep.pr_body:
            print("\n--- PR body ---\n" + rep.pr_body)
            print("\n--- file ---\n" + rep.new_file)
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
