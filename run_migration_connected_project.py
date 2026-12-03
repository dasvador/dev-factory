#!/usr/bin/env python3
"""Run database migration for connected_project_id"""
import asyncio
import aiosqlite
import pymysql
from pathlib import Path
from app.core.config import settings


async def run_mysql_migration():
    """Run migration for MySQL database"""
    # Parse database URL
    db_url = settings.database_url.replace("mysql+aiomysql://", "")
    user_pass, host_port_db = db_url.split("@")
    user, password = user_pass.split(":")
    host_port, database = host_port_db.split("/")
    host, port = host_port.split(":")

    print(f"[MySQL] Connecting to {host}:{port} as {user}...")

    connection = pymysql.connect(
        host=host,
        port=int(port),
        user=user,
        password=password,
        database=database,
        charset='utf8mb4',
        cursorclass=pymysql.cursors.DictCursor
    )

    try:
        with connection.cursor() as cursor:
            # Read migration SQL file
            sql_file = Path(__file__).parent / 'migration_connected_project_mysql.sql'
            with open(sql_file, 'r') as f:
                sql_script = f.read()

            # Remove comments
            lines = sql_script.split('\n')
            cleaned_lines = [line for line in lines if not line.strip().startswith('--')]
            sql_script = '\n'.join(cleaned_lines)

            # Split by semicolon
            statements = [stmt.strip() for stmt in sql_script.split(';') if stmt.strip()]

            for i, stmt in enumerate(statements, 1):
                print(f"\n[{i}/{len(statements)}] Executing:")
                print(f"  {stmt[:120]}...")
                try:
                    cursor.execute(stmt)
                    connection.commit()
                    print(f"  ✓ Success")
                except Exception as e:
                    # Ignore "Duplicate column" error (column already exists)
                    if "Duplicate column name" in str(e):
                        print(f"  ⚠ Column already exists, skipping")
                    else:
                        print(f"  ✗ Error: {e}")
                        connection.rollback()
                        raise

            print("\n✓ MySQL migration completed successfully!")

    finally:
        connection.close()


async def run_sqlite_migration():
    """Run migration for SQLite database"""
    # Extract database file path from URL
    # Format: sqlite+aiosqlite:///absolute/path/to/db.db
    db_url = settings.database_url.replace("sqlite+aiosqlite:///", "")
    db_path = Path(db_url)

    print(f"[SQLite] Connecting to {db_path}...")

    async with aiosqlite.connect(db_path) as db:
        # Enable foreign keys
        await db.execute("PRAGMA foreign_keys=ON")

        # Read migration SQL file
        sql_file = Path(__file__).parent / 'migration_connected_project_sqlite.sql'
        with open(sql_file, 'r') as f:
            sql_script = f.read()

        # Remove comments
        lines = sql_script.split('\n')
        cleaned_lines = [line for line in lines if not line.strip().startswith('--')]
        sql_script = '\n'.join(cleaned_lines)

        # Split by semicolon
        statements = [stmt.strip() for stmt in sql_script.split(';') if stmt.strip()]

        for i, stmt in enumerate(statements, 1):
            print(f"\n[{i}/{len(statements)}] Executing:")
            print(f"  {stmt[:120]}...")
            try:
                await db.execute(stmt)
                await db.commit()
                print(f"  ✓ Success")
            except Exception as e:
                # Ignore "duplicate column" error
                if "duplicate column name" in str(e).lower():
                    print(f"  ⚠ Column already exists, skipping")
                else:
                    print(f"  ✗ Error: {e}")
                    raise

        print("\n✓ SQLite migration completed successfully!")


async def main():
    """Main migration function - detects DB type and runs appropriate migration"""
    print("=" * 60)
    print("Migration: Add connected_project_id to projects table")
    print("=" * 60)
    print(f"\nDatabase type: {settings.db_type}")
    print(f"Database URL: {settings.database_url}")
    print()

    # MySQL only - SQLite support removed
    await run_mysql_migration()

    print("\n" + "=" * 60)
    print("Migration completed! Please restart the server.")
    print("=" * 60)


if __name__ == "__main__":
    asyncio.run(main())
