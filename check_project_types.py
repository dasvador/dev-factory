"""
Check current project types in database
"""
import asyncio
from sqlalchemy import text
from app.models.database import async_session_maker


async def check_project_types():
    """Check current project types"""
    async with async_session_maker() as db:
        try:
            # Check current project types
            result = await db.execute(text("SELECT id, name, project_type FROM projects"))
            projects = result.fetchall()

            print(f"Found {len(projects)} projects:")
            print()
            for project in projects:
                print(f"ID {project.id}: {project.name}")
                print(f"  Type: '{project.project_type}'")
                print()

        except Exception as e:
            print(f"❌ Error: {e}")
            raise


if __name__ == "__main__":
    asyncio.run(check_project_types())
