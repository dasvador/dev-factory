#!/usr/bin/env python3
"""Run the lessons archive batch now (the nightly job does the same at 05:17 KST).

    python scripts/archive_lessons.py --dry-run    # which lessons would be archived; no write
    python scripts/archive_lessons.py              # archive them (status archived, reason "unused")
"""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    from app.models.database import engine
    from app.services import lesson_archive
    url = engine.url
    print(f"target DB: {url.host}:{url.port}/{url.database}")
    try:
        rep = await lesson_archive.run(dry_run=args.dry_run)
        print(rep.line())
        if rep.ids:
            print("  ids:", ", ".join(f"#{i}" for i in rep.ids[:50]) + (" …" if len(rep.ids) > 50 else ""))
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
