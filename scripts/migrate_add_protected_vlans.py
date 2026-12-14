#!/usr/bin/env python3
"""Add the protected_vlans table: the group and KOTH internal VLANs the
jumpbox and the Headscale policy were verified to keep from the VPN.

Also creates the companion verification table, without trusting any existing
records. Run it before the new code starts. Each table is created only if
missing.
"""

import os
import sys

from sqlalchemy import Column, DateTime, Double, Integer, MetaData, String, Table, create_engine


# Match the deployment defaults used by the other standalone migrations.
db_user = os.environ.get('MYSQL_USER', 'proxmox_user')
db_password = os.environ.get('MYSQL_PASSWORD', 'proxmox_password')
db_host = os.environ.get('MYSQL_HOST', 'mysql')
db_name = os.environ.get('MYSQL_DATABASE', 'proxmox_automation')
db_url = f"mysql+pymysql://{db_user}:{db_password}@{db_host}/{db_name}"


def _table():
    """The table as app.models.ProtectedVlan declares it. Declared here so the
    script runs without the app's configuration; tests/test_network_protection.py
    checks the two stay identical."""
    return Table(
        'protected_vlans', MetaData(),
        Column('tag', Integer, primary_key=True, autoincrement=False),
        Column('verified_at', DateTime, nullable=False),
    )


def _verification_table():
    return Table(
        'protected_vlan_verification', MetaData(),
        Column('id', Integer, primary_key=True, autoincrement=False),
        Column('revision', String(32), nullable=False),
        Column('status', String(24), nullable=False),
        Column('file_sha256', String(64)),
        Column('table_sha256', String(64)),
        Column('ssh_sha256', String(64)),
        Column('observed_at', Double),
    )


def run_migration(database_url=None):
    engine = create_engine(database_url or db_url)
    print("Starting migration: protected VLANs and verification...")
    with engine.begin() as conn:
        _table().create(conn, checkfirst=True)
        _verification_table().create(conn, checkfirst=True)
    print("\n✓ Migration completed successfully!")


if __name__ == '__main__':
    try:
        run_migration()
    except Exception as e:
        print(f"❌ Migration failed: {str(e)}", file=sys.stderr)
        sys.exit(1)
