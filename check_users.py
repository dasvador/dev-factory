#!/usr/bin/env python3
"""Check user count in factory_alpha database"""

import asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

async def check_user_count():
    # factory_alpha database connection
    database_url = "mysql+aiomysql://user:1234@factory-alpha.cdo62e0eaar7.ap-northeast-1.rds.amazonaws.com:3306/dev_factory"

    engine = create_async_engine(database_url, echo=False)

    try:
        async with engine.begin() as conn:
            # Check if user table exists
            result = await conn.execute(text("SHOW TABLES;"))
            tables = [row[0] for row in result.fetchall()]
            print(f"Available tables: {tables}")

            # If user table exists, count records
            if 'user' in tables:
                result = await conn.execute(text("SELECT COUNT(*) as user_count FROM user;"))
                count = result.scalar()
                print(f"\nUser count: {count}")
            else:
                print("\n'user' table does not exist in the database.")
    finally:
        await engine.dispose()

if __name__ == "__main__":
    asyncio.run(check_user_count())
