#!/usr/bin/env python3
"""
SQLite to MySQL migration script for Dev Factory
Migrates all data from SQLite to MySQL database
"""
import sqlite3
import asyncio
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy import text
import sys

# Database connections
SQLITE_DB = "data/dev_factory.db"
MYSQL_URL = "mysql+aiomysql://root@localhost/dev_factory"

# Tables to migrate in order (respecting foreign key dependencies)
TABLES = [
    "projects",
    "tickets",
    "ticket_attachments",
    "related_tickets",
    "admin_locks",
    "app_settings",
    "log_ignore_patterns",
    "log_file_offsets",
    "test_execution_reports",
    "test_results",
    "ci_test_request"
]

async def create_mysql_schema(mysql_engine):
    """Create MySQL tables from schema"""
    print("\n=== Creating MySQL schema ===")

    # Read SQLite schema
    conn = sqlite3.connect(SQLITE_DB)
    cursor = conn.cursor()
    cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND sql IS NOT NULL")
    schemas = cursor.fetchall()
    conn.close()

    async with mysql_engine.begin() as conn:
        for schema_tuple in schemas:
            schema_sql = schema_tuple[0]

            # Convert SQLite schema to MySQL
            mysql_schema = convert_sqlite_to_mysql_schema(schema_sql)

            try:
                await conn.execute(text(mysql_schema))
                table_name = extract_table_name(schema_sql)
                print(f"✓ Created table: {table_name}")
            except Exception as e:
                print(f"✗ Error creating table: {e}")
                print(f"  SQL: {mysql_schema}")

def convert_sqlite_to_mysql_schema(sqlite_schema: str) -> str:
    """Convert SQLite CREATE TABLE statement to MySQL syntax"""
    mysql_schema = sqlite_schema

    # Replace SQLite types with MySQL types
    replacements = [
        ("INTEGER NOT NULL,", "INTEGER NOT NULL AUTO_INCREMENT,"),
        ("INTEGER NOT NULL PRIMARY KEY", "INTEGER NOT NULL AUTO_INCREMENT PRIMARY KEY"),
        ("DATETIME", "DATETIME"),
        ("BOOLEAN", "TINYINT(1)"),
        ("BIGINT", "BIGINT"),
        ("TEXT", "TEXT"),
        ("VARCHAR", "VARCHAR"),
        ("CURRENT_TIMESTAMP", "CURRENT_TIMESTAMP"),
    ]

    for old, new in replacements:
        if old == "INTEGER NOT NULL," and "PRIMARY KEY" in mysql_schema:
            # Only apply AUTO_INCREMENT to primary keys
            lines = mysql_schema.split('\n')
            pk_column = None
            for line in lines:
                if 'PRIMARY KEY' in line and '(' in line:
                    # Extract PK column name from "PRIMARY KEY (id)"
                    pk_start = line.find('(') + 1
                    pk_end = line.find(')')
                    pk_column = line[pk_start:pk_end].strip()
                    break

            if pk_column:
                mysql_schema = mysql_schema.replace(
                    f"{pk_column} INTEGER NOT NULL,",
                    f"{pk_column} INTEGER NOT NULL AUTO_INCREMENT,"
                )

    # Remove SQLite-specific FOREIGN KEY constraints (we'll skip FK for now as per CLAUDE.md)
    lines = mysql_schema.split('\n')
    filtered_lines = []
    for line in lines:
        if 'FOREIGN KEY' not in line and 'REFERENCES' not in line.strip():
            filtered_lines.append(line)
    mysql_schema = '\n'.join(filtered_lines)

    # Add ENGINE and CHARSET
    if 'CREATE TABLE' in mysql_schema:
        mysql_schema = mysql_schema.rstrip().rstrip(';')
        mysql_schema += " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;"

    return mysql_schema

def extract_table_name(schema_sql: str) -> str:
    """Extract table name from CREATE TABLE statement"""
    import re
    match = re.search(r'CREATE TABLE (\w+)', schema_sql)
    return match.group(1) if match else "unknown"

async def migrate_table_data(table_name: str, mysql_session_maker):
    """Migrate data from SQLite table to MySQL table"""
    print(f"\n--- Migrating table: {table_name} ---")

    # Read from SQLite
    conn = sqlite3.connect(SQLITE_DB)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute(f"SELECT COUNT(*) FROM {table_name}")
    count = cursor.fetchone()[0]

    if count == 0:
        print(f"  No data to migrate")
        conn.close()
        return

    cursor.execute(f"SELECT * FROM {table_name}")
    rows = cursor.fetchall()
    columns = [description[0] for description in cursor.description]
    conn.close()

    print(f"  Found {count} rows")

    # Insert into MySQL
    async with mysql_session_maker() as session:
        for row in rows:
            # Build INSERT statement
            col_names = ', '.join(f"`{col}`" for col in columns)
            placeholders = ', '.join([':' + col for col in columns])
            insert_sql = f"INSERT INTO {table_name} ({col_names}) VALUES ({placeholders})"

            # Convert row to dict
            row_dict = {col: row[col] for col in columns}

            try:
                await session.execute(text(insert_sql), row_dict)
            except Exception as e:
                print(f"  ✗ Error inserting row: {e}")
                print(f"    Data: {row_dict}")
                continue

        await session.commit()
        print(f"  ✓ Migrated {count} rows")

async def verify_migration(mysql_session_maker):
    """Verify data counts match between SQLite and MySQL"""
    print("\n=== Verifying migration ===")

    conn = sqlite3.connect(SQLITE_DB)
    cursor = conn.cursor()

    all_match = True

    for table in TABLES:
        cursor.execute(f"SELECT COUNT(*) FROM {table}")
        sqlite_count = cursor.fetchone()[0]

        async with mysql_session_maker() as session:
            result = await session.execute(text(f"SELECT COUNT(*) FROM {table}"))
            mysql_count = result.scalar()

        match = "✓" if sqlite_count == mysql_count else "✗"
        print(f"{match} {table}: SQLite={sqlite_count}, MySQL={mysql_count}")

        if sqlite_count != mysql_count:
            all_match = False

    conn.close()

    if all_match:
        print("\n✓ All data migrated successfully!")
    else:
        print("\n✗ Data counts do not match. Please review.")

async def main():
    """Main migration process"""
    print("=" * 60)
    print("SQLite to MySQL Migration for Dev Factory")
    print("=" * 60)

    # Create MySQL engine
    mysql_engine = create_async_engine(MYSQL_URL, echo=False)
    mysql_session_maker = async_sessionmaker(mysql_engine, class_=AsyncSession, expire_on_commit=False)

    try:
        # Step 1: Create schema
        await create_mysql_schema(mysql_engine)

        # Step 2: Migrate data
        print("\n=== Migrating data ===")
        for table in TABLES:
            await migrate_table_data(table, mysql_session_maker)

        # Step 3: Verify
        await verify_migration(mysql_session_maker)

    except Exception as e:
        print(f"\n✗ Migration failed: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
    finally:
        await mysql_engine.dispose()

    print("\n" + "=" * 60)
    print("Migration complete!")
    print("=" * 60)

if __name__ == "__main__":
    asyncio.run(main())
