#!/usr/bin/env python3
"""Run database migration for project_id consolidation"""
import asyncio
import pymysql
import re
from app.core.config import settings

async def run_migration():
    # Parse database URL to get connection details
    # Format: mysql+aiomysql://user:password@host:port/database
    db_url = settings.database_url
    db_url = db_url.replace("mysql+aiomysql://", "")

    # Split user:password@host:port/database
    user_pass, host_port_db = db_url.split("@")
    user, password = user_pass.split(":")
    host_port, database = host_port_db.split("/")
    host, port = host_port.split(":")

    print(f"Connecting to MySQL at {host}:{port} as {user}...")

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
            with open('migration_project_id_consolidation.sql', 'r') as f:
                sql_script = f.read()

            # Remove comments (lines starting with --)
            lines = sql_script.split('\n')
            cleaned_lines = [line for line in lines if not line.strip().startswith('--')]
            sql_script = '\n'.join(cleaned_lines)

            # Split by semicolon
            statements = [stmt.strip() for stmt in sql_script.split(';') if stmt.strip()]

            for i, stmt in enumerate(statements, 1):
                # Skip SELECT statements (verification only)
                if stmt.upper().startswith('SELECT'):
                    continue

                print(f"\n[{i}/{len(statements)}] Executing:")
                print(f"  {stmt[:120]}...")
                try:
                    cursor.execute(stmt)
                    connection.commit()
                    print(f"  ✓ Success (affected rows: {cursor.rowcount})")
                except Exception as e:
                    print(f"  ✗ Error: {e}")
                    connection.rollback()
                    raise

            print("\n✓ Migration completed successfully!")

            # Show verification results
            cursor.execute("""
                SELECT
                    type,
                    COUNT(*) as count,
                    COUNT(project_id) as with_project,
                    COUNT(*) - COUNT(project_id) as without_project
                FROM tickets
                GROUP BY type
            """)
            results = cursor.fetchall()

            print("\nVerification:")
            if results:
                for row in results:
                    print(f"  {row['type']}: {row['count']} total, {row['with_project']} with project, {row['without_project']} without project")
            else:
                print("  No tickets in database")

    finally:
        connection.close()

if __name__ == "__main__":
    asyncio.run(run_migration())
