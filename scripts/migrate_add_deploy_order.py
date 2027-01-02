#!/usr/bin/env python3
"""Add what `deploy_order` in the catalog needs. Idempotent.

vm_records gains deploy_tier (the tier a machine landed on) and replaced_at
(its owner started a replacement while its backend was down), both nullable,
so existing rows and the previous release's inserts mean "neither".
backend_health holds the last probe of each backend and deploy_order_events
the deployments that went past the first tier. launch_claims holds cloud
launches whose outcome is not known yet. The previous release ignores all
three.
"""

import os

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


db_user = os.environ.get("MYSQL_USER", "proxmox_user")
db_password = os.environ.get("MYSQL_PASSWORD", "proxmox_password")
db_host = os.environ.get("MYSQL_HOST", "mysql")
db_name = os.environ.get("MYSQL_DATABASE", "proxmox_automation")
# db_host may have a port. The rest is set as it is: a password may have an @.
db_url = make_url(f"mysql+pymysql://{db_host}").set(
    username=db_user, password=db_password, database=db_name)

TABLE = "vm_records"
COLUMNS = (
    ("deploy_tier", "SMALLINT NULL"),
    ("replaced_at", "DATETIME NULL"),
)
TABLES = (
    ("backend_health",
     "backend VARCHAR(32) NOT NULL PRIMARY KEY, state VARCHAR(16) NOT NULL, "
     "reachable BOOL NOT NULL, reason VARCHAR(500) NOT NULL, since DATETIME NOT NULL, "
     "checked_at DOUBLE NOT NULL, probing_until DOUBLE NOT NULL"),
    ("deploy_order_events",
     "id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, created_at DATETIME NOT NULL, "
     "deployment_group_name VARCHAR(255) NOT NULL, owner VARCHAR(255) NOT NULL, "
     "outcome VARCHAR(16) NOT NULL, backend VARCHAR(32) NULL, tier SMALLINT NULL, "
     "skipped TEXT NOT NULL, detail TEXT NULL, deployment_id VARCHAR(64) NULL, "
     "INDEX ix_deploy_order_events_created_at (created_at)"),
    ("launch_claims",
     "vmid INT NOT NULL PRIMARY KEY, backend VARCHAR(32) NOT NULL, "
     "deployment_id VARCHAR(64) NOT NULL, request_id VARCHAR(128) NOT NULL, "
     "student_name VARCHAR(255) NOT NULL, owner_group_id INT NULL, "
     "template_name VARCHAR(255) NOT NULL, entry TEXT NOT NULL, sent_at DOUBLE NOT NULL, "
     "unseen_since DOUBLE NULL, INDEX ix_launch_claims_deployment_id (deployment_id)"),
)


# DATABASE() is the schema the engine is connected to, whichever URL it was built from.
def _exists(conn, view, **names):
    where = " AND ".join(f"{column.upper()} = :{column}" for column in names)
    result = conn.execute(text(
        f"SELECT COUNT(*) FROM information_schema.{view} "
        f"WHERE TABLE_SCHEMA = DATABASE() AND {where}"), names)
    return result.fetchone()[0] > 0


def run_migration(engine=None):
    engine = engine or create_engine(db_url)
    with engine.begin() as conn:
        for column, ddl in COLUMNS:
            if _exists(conn, "COLUMNS", table_name=TABLE, column_name=column):
                print(f"{TABLE}.{column} already exists")
                continue
            conn.execute(text(f"ALTER TABLE {TABLE} ADD COLUMN {column} {ddl}"))
            print(f"Added {TABLE}.{column}")
        for table, ddl in TABLES:
            if _exists(conn, "TABLES", table_name=table):
                print(f"{table} already exists")
                continue
            conn.execute(text(f"CREATE TABLE {table} ({ddl})"))
            print(f"Added table {table}")


if __name__ == "__main__":
    run_migration()
