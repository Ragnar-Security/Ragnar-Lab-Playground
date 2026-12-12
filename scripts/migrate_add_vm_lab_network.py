#!/usr/bin/env python3
"""Add the multi-machine lab columns and the lab-network activation table. Idempotent.

vm_records gains lab_address (a guest's fixed lab address, indexed),
start_wave and ready_check (how an ordered lab starts), all nullable, so
existing rows and the previous release's inserts, which do not name them,
mean "an ordinary lab". lab_network_activation holds the one row
scripts/accept_lab_network.py records; the previous release ignores it.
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
    ("lab_address", "VARCHAR(15) NULL"),
    ("start_wave", "SMALLINT NULL"),
    ("ready_check", "VARCHAR(64) NULL"),
)
LAB_ADDRESS_INDEX = "ix_vm_records_lab_address"
ACTIVATION_TABLE = "lab_network_activation"
ACTIVATION_DDL = ("id INT NOT NULL PRIMARY KEY, fingerprint VARCHAR(64) NOT NULL, "
                  "accepted_at DATETIME NOT NULL")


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
        if _exists(conn, "STATISTICS", table_name=TABLE, index_name=LAB_ADDRESS_INDEX):
            print(f"{TABLE}.{LAB_ADDRESS_INDEX} already exists")
        else:
            conn.execute(text(f"CREATE INDEX {LAB_ADDRESS_INDEX} ON {TABLE} (lab_address)"))
            print(f"Added index {TABLE}.{LAB_ADDRESS_INDEX}")
        if _exists(conn, "TABLES", table_name=ACTIVATION_TABLE):
            print(f"{ACTIVATION_TABLE} already exists")
        else:
            conn.execute(text(f"CREATE TABLE {ACTIVATION_TABLE} ({ACTIVATION_DDL})"))
            print(f"Added table {ACTIVATION_TABLE}")


if __name__ == "__main__":
    run_migration()
