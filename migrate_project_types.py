"""
Migration script to update project types from fe/be to web/mobile/api.
This script updates all existing projects to 'mobile' type.
"""
import asyncio
from sqlalchemy import text
from app.models.database import async_session_maker


async def migrate_project_types():
    """Update all existing projects to 'mobile' type"""
    async with async_session_maker() as db:
        try:
            # First, check current project types
            result = await db.execute(text("SELECT id, name, project_type FROM projects"))
            projects = result.fetchall()

            print(f"Found {len(projects)} projects to migrate:")
            for project in projects:
                print(f"  - ID {project.id}: {project.name} (current type: {project.project_type})")

            if not projects:
                print("No projects found. Migration not needed.")
                return

            # Update all projects to 'mobile' type
            print("\nUpdating all projects to 'mobile' type...")
            await db.execute(
                text("UPDATE projects SET project_type = 'mobile' WHERE project_type IN ('fe', 'be')")
            )
            await db.commit()

            # Verify the update
            result = await db.execute(text("SELECT id, name, project_type FROM projects"))
            updated_projects = result.fetchall()

            print("\nMigration completed. Updated projects:")
            for project in updated_projects:
                print(f"  - ID {project.id}: {project.name} (new type: {project.project_type})")

            print("\n✅ Migration successful!")

        except Exception as e:
            print(f"❌ Migration failed: {e}")
            await db.rollback()
            raise


if __name__ == "__main__":
    print("=" * 60)
    print("Project Type Migration: fe/be → web/mobile/api")
    print("This will update all existing projects to 'mobile' type")
    print("=" * 60)
    print()

    asyncio.run(migrate_project_types())
