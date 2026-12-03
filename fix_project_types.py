"""
Fix project types: set all projects to 'mobile'
"""
import asyncio
from sqlalchemy import text
from app.models.database import async_session_maker


async def fix_project_types():
    """Update all projects to 'mobile' type"""
    async with async_session_maker() as db:
        try:
            # Check current state
            result = await db.execute(text("SELECT id, name, project_type FROM projects"))
            projects = result.fetchall()

            print(f"Current projects ({len(projects)}):")
            for project in projects:
                print(f"  - ID {project.id}: {project.name} (type: '{project.project_type}')")

            # Update all projects to 'mobile'
            print("\nUpdating all projects to 'mobile' type...")
            await db.execute(
                text("UPDATE projects SET project_type = :ptype"),
                {"ptype": "mobile"}
            )
            await db.commit()

            # Verify
            result = await db.execute(text("SELECT id, name, project_type FROM projects"))
            updated = result.fetchall()

            print("\nUpdated projects:")
            for project in updated:
                print(f"  - ID {project.id}: {project.name} (type: '{project.project_type}')")

            print("\n✅ Fix completed!")

        except Exception as e:
            print(f"❌ Error: {e}")
            await db.rollback()
            raise


if __name__ == "__main__":
    asyncio.run(fix_project_types())
