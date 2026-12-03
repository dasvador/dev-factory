#!/usr/bin/env python3
"""
SQLite to MySQL migration script v2 - Using SQLAlchemy models directly
"""
import sqlite3
import asyncio
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy import text
from app.models.database import Base
from app.models.project import Project
from app.models.ticket import Ticket
from app.models.ticket_attachment import TicketAttachment
from app.models.related_ticket import RelatedTicket
import sys

# Database connections
SQLITE_DB = "data/dev_factory.db"
MYSQL_URL = "mysql+aiomysql://root@localhost/dev_factory"

async def create_all_tables(mysql_engine):
    """Create all tables using SQLAlchemy models"""
    print("\n=== Creating MySQL tables from models ===")
    async with mysql_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    print("✓ All tables created")

async def migrate_projects(mysql_session_maker):
    """Migrate projects table"""
    print("\n--- Migrating projects ---")
    conn = sqlite3.connect(SQLITE_DB)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM projects")
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        print("  No data to migrate")
        return

    print(f"  Found {len(rows)} rows")

    async with mysql_session_maker() as session:
        for row in rows:
            project = Project(
                id=row['id'],
                name=row['name'],
                project_type=row['project_type'],
                repository_url=row['repository_url'],
                repository_branch=row['repository_branch'],
                is_active=bool(row['is_active']),
                display_order=row['display_order'],
                created_time=row['created_time'],
                updated_time=row['updated_time'],
                connected_project_id=row['connected_project_id']
            )
            session.add(project)
        await session.commit()
        print(f"  ✓ Migrated {len(rows)} rows")

async def migrate_tickets(mysql_session_maker):
    """Migrate tickets table"""
    print("\n--- Migrating tickets ---")
    conn = sqlite3.connect(SQLITE_DB)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM tickets")
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        print("  No data to migrate")
        return

    print(f"  Found {len(rows)} rows")

    async with mysql_session_maker() as session:
        for row in rows:
            ticket = Ticket(
                id=row['id'],
                title=row['title'],
                description=row['description'],
                project_id=row['project_id'],
                category=row['category'],
                status=row['status'],
                commit_hash=row['commit_hash'],
                commit_url=row['commit_url'],
                solution=row['solution'],
                failure_reason=row['failure_reason'],
                created_time=row['created_time'],
                updated_time=row['updated_time']
            )
            session.add(ticket)
        await session.commit()
        print(f"  ✓ Migrated {len(rows)} rows")

async def migrate_ticket_attachments(mysql_session_maker):
    """Migrate ticket_attachments table"""
    print("\n--- Migrating ticket_attachments ---")
    conn = sqlite3.connect(SQLITE_DB)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM ticket_attachments")
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        print("  No data to migrate")
        return

    print(f"  Found {len(rows)} rows")

    async with mysql_session_maker() as session:
        for row in rows:
            attachment = TicketAttachment(
                id=row['id'],
                ticket_id=row['ticket_id'],
                original_filename=row['original_filename'],
                storage_path=row['storage_path'],
                file_size=row['file_size'],
                content_type=row['content_type'],
                checksum=row['checksum'],
                width=row['width'],
                height=row['height'],
                is_compressed=bool(row['is_compressed']),
                created_time=row['created_time']
            )
            session.add(attachment)
        await session.commit()
        print(f"  ✓ Migrated {len(rows)} rows")

async def migrate_related_tickets(mysql_session_maker):
    """Migrate related_tickets table"""
    print("\n--- Migrating related_tickets ---")
    conn = sqlite3.connect(SQLITE_DB)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM related_tickets")
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        print("  No data to migrate")
        return

    print(f"  Found {len(rows)} rows")

    async with mysql_session_maker() as session:
        for row in rows:
            related_ticket = RelatedTicket(
                id=row['id'],
                ticket_id=row['ticket_id'],
                related_ticket_id=row['related_ticket_id'],
                reason=row['reason'],
                created_time=row['created_time']
            )
            session.add(related_ticket)
        await session.commit()
        print(f"  ✓ Migrated {len(rows)} rows")

async def migrate_other_tables(mysql_session_maker):
    """Migrate remaining tables using raw SQL"""
    tables = [
        "admin_locks",
        "app_settings",
        "log_ignore_patterns",
        "log_file_offsets",
        "test_execution_reports",
        "test_results",
        "ci_test_request"
    ]

    for table_name in tables:
        print(f"\n--- Migrating {table_name} ---")

        conn = sqlite3.connect(SQLITE_DB)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(f"SELECT * FROM {table_name}")
        rows = cursor.fetchall()

        if not rows:
            print("  No data to migrate")
            conn.close()
            continue

        columns = [description[0] for description in cursor.description]
        conn.close()

        print(f"  Found {len(rows)} rows")

        async with mysql_session_maker() as session:
            for row in rows:
                col_names = ', '.join(f"`{col}`" for col in columns)
                placeholders = ', '.join([':' + col for col in columns])
                insert_sql = f"INSERT INTO {table_name} ({col_names}) VALUES ({placeholders})"

                row_dict = {col: row[col] for col in columns}

                try:
                    await session.execute(text(insert_sql), row_dict)
                except Exception as e:
                    print(f"  ✗ Error inserting row: {e}")
                    continue

            await session.commit()
            print(f"  ✓ Migrated {len(rows)} rows")

async def verify_migration():
    """Verify data counts match"""
    print("\n=== Verifying migration ===")

    tables = [
        "projects", "tickets", "ticket_attachments", "related_tickets",
        "admin_locks", "app_settings", "log_ignore_patterns", "log_file_offsets",
        "test_execution_reports", "test_results", "ci_test_request"
    ]

    sqlite_conn = sqlite3.connect(SQLITE_DB)
    sqlite_cursor = sqlite_conn.cursor()

    mysql_engine = create_async_engine(MYSQL_URL, echo=False)
    mysql_session_maker = async_sessionmaker(mysql_engine, class_=AsyncSession, expire_on_commit=False)

    all_match = True

    for table in tables:
        sqlite_cursor.execute(f"SELECT COUNT(*) FROM {table}")
        sqlite_count = sqlite_cursor.fetchone()[0]

        async with mysql_session_maker() as session:
            result = await session.execute(text(f"SELECT COUNT(*) FROM {table}"))
            mysql_count = result.scalar()

        match = "✓" if sqlite_count == mysql_count else "✗"
        print(f"{match} {table}: SQLite={sqlite_count}, MySQL={mysql_count}")

        if sqlite_count != mysql_count:
            all_match = False

    sqlite_conn.close()
    await mysql_engine.dispose()

    if all_match:
        print("\n✓ All data migrated successfully!")
        return True
    else:
        print("\n✗ Some data counts do not match")
        return False

async def main():
    """Main migration process"""
    print("=" * 60)
    print("SQLite to MySQL Migration v2")
    print("=" * 60)

    mysql_engine = create_async_engine(MYSQL_URL, echo=False)
    mysql_session_maker = async_sessionmaker(mysql_engine, class_=AsyncSession, expire_on_commit=False)

    try:
        # Step 1: Create tables
        await create_all_tables(mysql_engine)

        # Step 2: Migrate data (order matters for relationships)
        await migrate_projects(mysql_session_maker)
        await migrate_tickets(mysql_session_maker)
        await migrate_ticket_attachments(mysql_session_maker)
        await migrate_related_tickets(mysql_session_maker)
        await migrate_other_tables(mysql_session_maker)

        # Step 3: Verify
        success = await verify_migration()

        if success:
            print("\n" + "=" * 60)
            print("Migration completed successfully!")
            print("=" * 60)
        else:
            print("\n" + "=" * 60)
            print("Migration completed with warnings")
            print("=" * 60)

    except Exception as e:
        print(f"\n✗ Migration failed: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
    finally:
        await mysql_engine.dispose()

if __name__ == "__main__":
    asyncio.run(main())
