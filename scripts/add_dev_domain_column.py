#!/usr/bin/env python3
"""Idempotent migration: add `dev_domain` column to `projects`.

`init_db()` only runs `Base.metadata.create_all`, which never ALTERs existing
tables — so a new model column does not reach an already-created MySQL table.
This script adds the column if (and only if) it is missing.

Usage:
    python3 scripts/add_dev_domain_column.py
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from app.models.database import engine  # noqa: E402


async def main():
    async with engine.begin() as conn:
        exists = await conn.execute(text(
            """
            SELECT COUNT(*) FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'projects'
              AND COLUMN_NAME = 'dev_domain'
            """
        ))
        if exists.scalar() > 0:
            print("✓ projects.dev_domain already exists — nothing to do")
            return

        await conn.execute(text(
            "ALTER TABLE projects ADD COLUMN dev_domain VARCHAR(255) NULL "
            "AFTER prod_coolify_app_uuid"
        ))
        print("✓ Added column projects.dev_domain VARCHAR(255) NULL")

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
