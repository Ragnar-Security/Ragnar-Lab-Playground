"""The lab-network migration on a live MySQL 8 server.

The previous release keeps running on the migrated schema during an upgrade
and after a rollback, and its inserts do not name the new columns. Skipped
unless KOTH_TEST_MYSQL_URL names a disposable MySQL 8 server account allowed
to create and drop databases. Each test works in its own throwaway database.
"""

import importlib.util
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from tests.test_staff_managed_migration_mysql import PREVIOUS_RELEASE_INSERT

SERVER_URL = os.getenv('KOTH_TEST_MYSQL_URL')
pytestmark = pytest.mark.skipif(
    not SERVER_URL, reason='KOTH_TEST_MYSQL_URL not set (needs a disposable MySQL 8 server)')


@pytest.fixture
def mysql_url():
    name = 'labnet_test_' + uuid.uuid4().hex[:12]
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
    path = Path(__file__).parents[1] / 'scripts' / 'migrate_add_vm_lab_network.py'
    spec = importlib.util.spec_from_file_location('migrate_add_vm_lab_network', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous_release_insert(conn, vmid):
    now = datetime.now()
    conn.execute(text(PREVIOUS_RELEASE_INSERT), {
        'vmid': vmid, 'vm_name': f'student-x-{vmid}', 'now': now,
        'expires': now + timedelta(hours=1)})


# Catches a migration the previous release's inserts cannot live with, that
# fails on a second run, or that disagrees with what the models create.
def test_mysql_lab_network_migration_and_previous_image_insert(mysql_url):
    from app import create_app
    from app.models import LabNetworkActivation, VMRecord, db

    app = create_app(testing=True, test_config={'SQLALCHEMY_DATABASE_URI': mysql_url})
    with app.app_context():
        db.create_all()
        db.session.remove()
        db.engine.dispose()
    engine = create_engine(mysql_url)
    try:
        # The schema of a portal that has not run the migration yet.
        with engine.begin() as conn:
            conn.execute(text('DROP INDEX ix_vm_records_lab_address ON vm_records'))
            for column in ('lab_address', 'start_wave', 'ready_check'):
                conn.execute(text(f'ALTER TABLE vm_records DROP COLUMN {column}'))
            conn.execute(text('DROP TABLE lab_network_activation'))
            _previous_release_insert(conn, 100)

        migration = _migration()
        migration.run_migration(engine=engine)
        migration.run_migration(engine=engine)

        with engine.begin() as conn:
            _previous_release_insert(conn, 101)
            columns = conn.execute(text(
                "SELECT COLUMN_NAME, IS_NULLABLE, DATA_TYPE FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'vm_records' "
                "AND COLUMN_NAME IN ('lab_address', 'start_wave', 'ready_check') "
                "ORDER BY COLUMN_NAME")).fetchall()
        assert [tuple(row) for row in columns] == [
            ('lab_address', 'YES', 'varchar'), ('ready_check', 'YES', 'varchar'),
            ('start_wave', 'YES', 'smallint')]

        with app.app_context():
            assert {r.vmid: r.lab_address for r in VMRecord.query.all()} == {100: None, 101: None}
            db.session.add(LabNetworkActivation(id=1, fingerprint='0' * 64,
                                                accepted_at=datetime.now()))
            db.session.commit()
            db.session.remove()
            db.engine.dispose()
    finally:
        engine.dispose()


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
        assert 'Added' not in capsys.readouterr().out
    finally:
        engine.dispose()
