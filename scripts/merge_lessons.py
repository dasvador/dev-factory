#!/usr/bin/env python3
"""Run the lessons merge batch now (the nightly job does the same at 04:47 KST).

    python scripts/merge_lessons.py --dry-run      # pairs and cached verdicts; no model call, no write
    python scripts/merge_lessons.py                # judge new pairs (haiku, ~$0.002 each) and merge
"""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-judge", type=int, default=None)
    args = ap.parse_args()
    from app.models.database import engine
    from app.services import lesson_merge
    url = engine.url
    print(f"target DB: {url.host}:{url.port}/{url.database}")
    try:
        rep = await lesson_merge.run(dry_run=args.dry_run,
                                     max_judge=lesson_merge.MAX_JUDGE_PER_RUN if args.max_judge is None else args.max_judge)
        print(rep.line())
        for keep, gone, why in rep.merges:
            print(f"  #{gone} → #{keep}: {why}")
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
