#!/usr/bin/env python3
"""Add vm_records.staff_managed. Idempotent.

The column marks a deployment staff made from an admin_only group; only
admins may extend or destroy it. Existing rows, and rows the previous release
inserts without naming the column, read as not staff-managed through the
server default, so the previous release keeps running on the migrated schema.
"""

import os

from sqlalchemy import create_engine, text


db_user = os.environ.get("MYSQL_USER", "proxmox_user")
db_password = os.environ.get("MYSQL_PASSWORD", "proxmox_password")
db_host = os.environ.get("MYSQL_HOST", "mysql")
db_name = os.environ.get("MYSQL_DATABASE", "proxmox_automation")
db_url = f"mysql+pymysql://{db_user}:{db_password}@{db_host}/{db_name}"

TABLE = "vm_records"
COLUMN = "staff_managed"
DDL = "BOOLEAN NOT NULL DEFAULT FALSE"


def check_column_exists(conn, table_name, column_name):
    # DATABASE() is the schema the engine is connected to, whichever URL
    # it was built from.
    result = conn.execute(text("""
        SELECT COUNT(*)
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = :table_name
          AND COLUMN_NAME = :column_name
    """), {
        "table_name": table_name,
        "column_name": column_name,
    })
    return result.fetchone()[0] > 0


def run_migration(engine=None):
    engine = engine or create_engine(db_url)
    with engine.begin() as conn:
        if check_column_exists(conn, TABLE, COLUMN):
            print(f"{TABLE}.{COLUMN} already exists")
            return
        conn.execute(text(f"ALTER TABLE {TABLE} ADD COLUMN {COLUMN} {DDL}"))
        print(f"Added {TABLE}.{COLUMN}")


if __name__ == "__main__":
    run_migration()
