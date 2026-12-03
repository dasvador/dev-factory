"""
Fix MySQL ENUM columns for project_type migration
"""
import asyncio
from sqlalchemy import text
from app.models.database import async_session_maker


async def fix_mysql_enum():
    """Fix MySQL ENUM definition and update data"""
    async with async_session_maker() as db:
        try:
            print("=" * 60)
            print("Fixing MySQL ENUM columns for project_type")
            print("=" * 60)

            # 1. Check current column definition
            print("\n1. Checking current column definition...")
            result = await db.execute(text("""
                SELECT COLUMN_TYPE
                FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = 'dev_factory'
                AND TABLE_NAME = 'projects'
                AND COLUMN_NAME = 'project_type'
            """))
            current_def = result.scalar_one_or_none()
            print(f"   Current definition: {current_def}")

            # 2. Check current data
            print("\n2. Checking current project data...")
            result = await db.execute(text("SELECT id, name, project_type FROM projects"))
            projects = result.fetchall()
            print(f"   Found {len(projects)} projects:")
            for p in projects:
                print(f"     - ID {p.id}: {p.name} (type: '{p.project_type}')")

            # 3. Alter ENUM column definition
            print("\n3. Altering project_type column to new ENUM values...")
            await db.execute(text("""
                ALTER TABLE projects
                MODIFY COLUMN project_type ENUM('web', 'mobile', 'api') NOT NULL
            """))
            print("   ✅ Column altered successfully")

            # 4. Update empty/invalid values to 'mobile'
            print("\n4. Updating projects to 'mobile' type...")
            await db.execute(text("""
                UPDATE projects
                SET project_type = 'mobile'
                WHERE project_type = '' OR project_type IS NULL
            """))
            await db.commit()
            print("   ✅ Projects updated successfully")

            # 5. Verify final state
            print("\n5. Verifying final state...")
            result = await db.execute(text("SELECT id, name, project_type FROM projects"))
            projects = result.fetchall()
            print(f"   Updated {len(projects)} projects:")
            for p in projects:
                print(f"     - ID {p.id}: {p.name} (type: '{p.project_type}')")

            print("\n" + "=" * 60)
            print("✅ Migration completed successfully!")
            print("=" * 60)

        except Exception as e:
            print(f"\n❌ Migration failed: {e}")
            await db.rollback()
            raise


if __name__ == "__main__":
    asyncio.run(fix_mysql_enum())
