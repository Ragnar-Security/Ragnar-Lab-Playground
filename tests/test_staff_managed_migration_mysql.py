"""The vm_records.staff_managed migration on a live MySQL 8 server.

The previous release keeps running on the migrated schema during an upgrade
and after a rollback, and its inserts do not name the new column. Skipped
unless KOTH_TEST_MYSQL_URL names a disposable MySQL 8 server account allowed
to create and drop databases, e.g.

    KOTH_TEST_MYSQL_URL=mysql+pymysql://root:<pw>@127.0.0.1:3407/ \
        python -m pytest tests/test_staff_managed_migration_mysql.py

Each test works in its own throwaway database.
"""

import importlib.util
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

SERVER_URL = os.getenv('KOTH_TEST_MYSQL_URL')
pytestmark = pytest.mark.skipif(
    not SERVER_URL, reason='KOTH_TEST_MYSQL_URL not set (needs a disposable MySQL 8 server)')

# Every column the previous release's VMRecord inserts, in its order.
PREVIOUS_RELEASE_INSERT = """
INSERT INTO vm_records (
  vmid, vm_name, vm_type, node, backend, provider_id, deployment_id,
  network_slot, template_name, student_name, created_by_user_id, memory,
  cores, storage, ip_address, is_entry_point, owner_group_id, koth_game_id,
  created_at, expires_at, destroyed, destroyed_at, deletion_retry_count,
  deletion_last_attempt_at, deletion_alert_sent
) VALUES (
  :vmid, :vm_name, 'qemu', 'node1', 'proxmox', NULL, NULL,
  NULL, 'Lab/vm', 'student', NULL, 1024,
  1, 10, NULL, 1, NULL, NULL,
  :now, :expires, 0, NULL, 0,
  NULL, 0
)
"""


@pytest.fixture
def mysql_url():
    name = 'staff_test_' + uuid.uuid4().hex[:12]
    server = create_engine(SERVER_URL)
    with server.begin() as conn:
        conn.execute(text(f'CREATE DATABASE {name}'))
    try:
        yield make_url(SERVER_URL).set(database=name).render_as_string(hide_password=False)
    finally:
        with server.begin() as conn:
            conn.execute(text(f'DROP DATABASE {name}'))
        server.dispose()


def _migration():
    path = Path(__file__).parents[1] / 'scripts' / 'migrate_add_staff_managed.py'
    spec = importlib.util.spec_from_file_location('migrate_add_staff_managed', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous_release_insert(conn, vmid):
    now = datetime.now()
    conn.execute(text(PREVIOUS_RELEASE_INSERT), {
        'vmid': vmid, 'vm_name': f'student-x-{vmid}', 'now': now,
        'expires': now + timedelta(hours=1)})


# Catches a migration that leaves existing rows without a value, that the
# previous release's inserts cannot satisfy, or that fails on a second run.
def test_v110_shaped_insert_succeeds_after_migration(mysql_url):
    from app import create_app
    from app.models import VMRecord, db

    app = create_app(testing=True, test_config={'SQLALCHEMY_DATABASE_URI': mysql_url})
    with app.app_context():
        db.create_all()
        db.session.remove()
        db.engine.dispose()
    engine = create_engine(mysql_url)
    try:
        # The schema of a portal that has not run the migration yet.
        with engine.begin() as conn:
            conn.execute(text('ALTER TABLE vm_records DROP COLUMN staff_managed'))
            _previous_release_insert(conn, 100)

        migration = _migration()
        migration.run_migration(engine=engine)
        migration.run_migration(engine=engine)

        with engine.begin() as conn:
            _previous_release_insert(conn, 101)
            column = conn.execute(text(
                "SELECT IS_NULLABLE, COLUMN_DEFAULT, DATA_TYPE "
                "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'vm_records' AND COLUMN_NAME = 'staff_managed'"
            )).one()
            rows = conn.execute(text(
                'SELECT vmid, staff_managed FROM vm_records ORDER BY vmid')).fetchall()
        assert (column[0], str(column[1]), column[2]) == ('NO', '0', 'tinyint')
        assert [tuple(row) for row in rows] == [(100, 0), (101, 0)]

        with app.app_context():
            assert {record.vmid: record.staff_managed
                    for record in VMRecord.query.all()} == {100: False, 101: False}
            db.session.remove()
            db.engine.dispose()
    finally:
        engine.dispose()


# Catches a fresh install (db.create_all) and the migration disagreeing on
# the column, which would make the migration alter a correct schema.
def test_migration_is_a_no_op_on_a_create_all_schema(mysql_url, capsys):
    from app import create_app
    from app.models import db

    app = create_app(testing=True, test_config={'SQLALCHEMY_DATABASE_URI': mysql_url})
    with app.app_context():
        db.create_all()
        db.session.remove()
        db.engine.dispose()
    engine = create_engine(mysql_url)
    try:
        _migration().run_migration(engine=engine)
        assert 'already exists' in capsys.readouterr().out
        with engine.begin() as conn:
            _previous_release_insert(conn, 102)
            assert conn.execute(text(
                'SELECT staff_managed FROM vm_records WHERE vmid = 102')).scalar() == 0
    finally:
        engine.dispose()
