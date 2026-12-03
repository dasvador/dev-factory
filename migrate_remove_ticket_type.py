"""
Migration script to remove 'type' column from tickets table.
Tickets will now derive their type from the associated project's project_type.
"""
import asyncio
from sqlalchemy import text
from app.models.database import async_session_maker


async def migrate_remove_ticket_type():
    """Remove type column from tickets table"""
    async with async_session_maker() as db:
        try:
            # Check if type column exists
            result = await db.execute(text("""
                SELECT COLUMN_NAME
                FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = 'dev_factory'
                AND TABLE_NAME = 'tickets'
                AND COLUMN_NAME = 'type'
            """))
            column_exists = result.fetchone()

            if not column_exists:
                print("✅ 'type' column does not exist in tickets table. Migration not needed.")
                return

            print("Found 'type' column in tickets table. Removing...")

            # Drop the type column
            await db.execute(text("ALTER TABLE tickets DROP COLUMN type"))
            await db.commit()

            print("✅ Successfully removed 'type' column from tickets table!")
            print("Tickets will now derive their type from project.project_type (web/mobile/api)")

        except Exception as e:
            print(f"❌ Migration failed: {e}")
            await db.rollback()
            raise


if __name__ == "__main__":
    print("=" * 60)
    print("Tickets Table Migration: Remove 'type' column")
    print("Tickets will now use project.project_type instead")
    print("=" * 60)
    print()

    asyncio.run(migrate_remove_ticket_type())
