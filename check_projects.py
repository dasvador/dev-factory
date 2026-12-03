import asyncio
import sys
sys.path.append('/path/to/dev-factory')

from app.models import async_session_maker, Project
from sqlalchemy import select


async def check_projects():
    async with async_session_maker() as db:
        result = await db.execute(
            select(Project).order_by(Project.display_order, Project.created_time)
        )
        projects = result.scalars().all()

        print(f"\nTotal projects in DB: {len(projects)}")
        print("=" * 80)

        for p in projects:
            print(f"ID: {p.id}")
            print(f"  Name: {p.name}")
            print(f"  Type: {p.project_type}")
            print(f"  Active: {p.is_active}")
            print(f"  Repository: {p.repository_url}")
            print(f"  Branch: {p.repository_branch}")
            print("-" * 80)

        # Check active projects
        active_result = await db.execute(
            select(Project).where(Project.is_active == True)
        )
        active_projects = active_result.scalars().all()
        print(f"\nActive projects: {len(active_projects)}")


if __name__ == "__main__":
    asyncio.run(check_projects())
