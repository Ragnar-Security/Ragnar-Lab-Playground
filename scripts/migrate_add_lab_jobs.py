#!/usr/bin/env python3
"""Add what launching and destroying as jobs needs. Idempotent.

vm_records gains networks, which networks a machine has a card on. It is
nullable: existing rows and the previous release's inserts mean "not known".
lab_jobs holds each launch and destroy and lab_job_steps its steps. The
previous release ignores both tables, and their rows go with the account or
the group they belong to, so it can still delete those.

Every change is a statement of its own that MySQL commits at once. A run that
was interrupted is finished by the next one.
"""

import os

from sqlalchemy import create_engine, text


db_user = os.environ.get("MYSQL_USER", "proxmox_user")
db_password = os.environ.get("MYSQL_PASSWORD", "proxmox_password")
db_host = os.environ.get("MYSQL_HOST", "mysql")
db_name = os.environ.get("MYSQL_DATABASE", "proxmox_automation")
db_url = f"mysql+pymysql://{db_user}:{db_password}@{db_host}/{db_name}"

TABLE = "vm_records"
COLUMNS = (
    ("networks", "VARCHAR(255) NULL"),
)
# In this order: the steps refer to the jobs.
TABLES = (
    ("lab_jobs",
     "id VARCHAR(32) NOT NULL PRIMARY KEY, kind VARCHAR(16) NOT NULL, "
     "state VARCHAR(16) NOT NULL, lab_name VARCHAR(255) NOT NULL, "
     "launch_key VARCHAR(64) NULL, backend VARCHAR(32) NULL, "
     "created_by_user_id INT NOT NULL, owner_group_id INT NULL, "
     "owner_name VARCHAR(255) NOT NULL, staff_only BOOL NOT NULL DEFAULT 0, "
     "policy VARCHAR(16) NULL, machines MEDIUMTEXT NOT NULL, choice VARCHAR(8) NULL, "
     "runner VARCHAR(32) NOT NULL, recorded_at DATETIME NULL, reason VARCHAR(40) NULL, "
     "detail TEXT NULL, created_at DATETIME NOT NULL, finished_at DATETIME NULL, "
     "dismissed_at DATETIME NULL, INDEX ix_lab_jobs_launch_key (launch_key), "
     "INDEX ix_lab_jobs_created_by_user_id (created_by_user_id), "
     "INDEX ix_lab_jobs_owner_group_id (owner_group_id), "
     "INDEX ix_lab_jobs_created_at (created_at), "
     "FOREIGN KEY (created_by_user_id) REFERENCES users (id) ON DELETE CASCADE, "
     "FOREIGN KEY (owner_group_id) REFERENCES student_groups (id) ON DELETE CASCADE"),
    ("lab_job_steps",
     "id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, job_id VARCHAR(32) NOT NULL, "
     "position INT NOT NULL, code VARCHAR(32) NOT NULL, host VARCHAR(255) NULL, "
     "state VARCHAR(16) NOT NULL, reason VARCHAR(40) NULL, began_after FLOAT NULL, "
     "ended_after FLOAT NULL, UNIQUE INDEX uq_lab_job_steps_position (job_id, position), "
     "FOREIGN KEY (job_id) REFERENCES lab_jobs (id) ON DELETE CASCADE"),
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
