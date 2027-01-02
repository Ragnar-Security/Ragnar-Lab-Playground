"""The fixed-address check reads rows committed after its transaction began,
on MySQL.

MySQL's REPEATABLE READ keeps a transaction's first snapshot, so a check
that reads the records in the request's transaction misses a survivor row
that recovery committed after that transaction's first read, once the
survivor has left the pending file too. SQLite has no such snapshot, so this
can only be shown on MySQL. Skipped unless KOTH_TEST_MYSQL_URL names a
disposable MySQL 8 server account allowed to create and drop databases.
"""

import os
import threading
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

SERVER_URL = os.getenv('KOTH_TEST_MYSQL_URL')
pytestmark = pytest.mark.skipif(
    not SERVER_URL, reason='KOTH_TEST_MYSQL_URL not set (needs a disposable MySQL 8 server)')


@pytest.fixture
def mysql_url():
    name = 'labaddr_test_' + uuid.uuid4().hex[:12]
    server = create_engine(SERVER_URL)
    with server.begin() as conn:
        conn.execute(text(f'CREATE DATABASE {name}'))
    try:
        yield make_url(SERVER_URL).set(database=name).render_as_string(hide_password=False)
    finally:
        with server.begin() as conn:
            conn.execute(text(f'DROP DATABASE {name}'))
        server.dispose()


# Catches the check reading records in the request's snapshot: recovery
# moves the survivor from the pending file into a cleanup row between the
# request's first read and the check, so neither the files nor that
# snapshot show it.
def test_address_check_sees_a_survivor_recovered_after_the_snapshot(mysql_url, monkeypatch):
    from app import create_app
    from app.models import VMRecord, db
    from app.routes import vm_creation
    from app.untracked_survivors import record_untracked_survivors, recover_untracked_survivors

    app = create_app(testing=True, test_config={'SQLALCHEMY_DATABASE_URI': mysql_url})
    with app.app_context():
        db.create_all()
        record_untracked_survivors([{
            'vmid': 870, 'node': 'node-p', 'vm_name': 'student-old-dc', 'vm_type': 'qemu',
            'template_name': 'failed-deploy-leftover/Old Lab/dc', 'student_name': 'old',
            'lab_address': '10.101.1.10'}], reason='test')

        def recover():
            with app.app_context():
                recover_untracked_survivors()

        real = vm_creation.pending_survivors

        def recovered_just_before():
            worker = threading.Thread(target=recover)
            worker.start()
            worker.join()
            return real()

        monkeypatch.setattr(vm_creation, 'pending_survivors', recovered_just_before)
        try:
            # The request's transaction takes its snapshot here.
            assert VMRecord.query.count() == 0
            assert vm_creation._lab_address_refusal({'10.101.1.10'}) == (
                vm_creation.LAB_ADDRESS_CLEANUP, 'in_the_way')
            db.session.rollback()
            assert VMRecord.query.filter_by(lab_address='10.101.1.10').count() == 1
        finally:
            db.session.remove()
            db.engine.dispose()
