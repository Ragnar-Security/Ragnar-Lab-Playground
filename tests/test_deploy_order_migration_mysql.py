"""The deploy-order migration on a live MySQL 8 server.

Skipped unless KOTH_TEST_MYSQL_URL names a disposable MySQL 8 server account
allowed to create and drop databases. Each test works in its own database.
"""

import importlib.util
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from tests.test_vm_lab_network_migration_mysql import (  # noqa: F401
    _previous_release_insert, mysql_url)

pytestmark = pytest.mark.skipif(
    not os.getenv('KOTH_TEST_MYSQL_URL'),
    reason='KOTH_TEST_MYSQL_URL not set (needs a disposable MySQL 8 server)')


CLAIM = {'vmid': 102, 'backend': 'aws', 'deployment_id': 'd' * 32, 'student_name': 's',
         'template_name': 'failed-deploy-leftover/Lab/vm', 'vm_name': 'student-s-vm',
         'vm_type': 'aws', 'node': 'aws'}


def _migration():
    path = Path(__file__).parents[1] / 'scripts' / 'migrate_add_deploy_order.py'
    spec = importlib.util.spec_from_file_location('migrate_add_deploy_order', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Catches a migration the previous release's inserts cannot live with, that
# fails on a second run, or whose tables the models cannot use.
def test_mysql_deploy_order_migration_and_previous_image_insert(mysql_url):  # noqa: F811
    from app import backend_health, create_app, deploy_order_log, launch_claims
    from app.models import DeployOrderEvent, LaunchClaim, VMRecord, db

    app = create_app(testing=True, test_config={'SQLALCHEMY_DATABASE_URI': mysql_url})
    engine = create_engine(mysql_url)
    try:
        with app.app_context():
            db.create_all()
            db.session.remove()
        # The schema of a portal that has not run the migration yet.
        with engine.begin() as conn:
            for column in ('deploy_tier', 'replaced_at'):
                conn.execute(text(f'ALTER TABLE vm_records DROP COLUMN {column}'))
            conn.execute(text('DROP TABLE backend_health'))
            conn.execute(text('DROP TABLE deploy_order_events'))
            conn.execute(text('DROP TABLE launch_claims'))
            _previous_release_insert(conn, 100)

        _migration().run_migration(engine=engine)
        _migration().run_migration(engine=engine)

        with engine.begin() as conn:
            _previous_release_insert(conn, 101)
        with app.app_context():
            assert {(r.vmid, r.deploy_tier, r.replaced_at) for r in VMRecord.query} == {
                (100, None, None), (101, None, None)}
            backend_health.report_unreachable('proxmox', 'no route to host')
            assert backend_health.known_unreachable('proxmox')
            launch_claims.record(CLAIM, 'r' * 64)
            launch_claims.record(CLAIM, 's' * 64)
            # This session still reads the snapshot of the query above.
            assert launch_claims.of_deployment('d' * 32)
            assert launch_claims.of_owner('s', None) == [CLAIM['template_name']]
            db.session.rollback()
            [claim] = LaunchClaim.query
            assert claim.request_id == 's' * 64
            # By the server's clock, as seconds since 1970 like the portal's own.
            assert abs(time.time() - claim.sent_at) < 60
            deploy_order_log.stage(deployment_group_name='Lab', owner='s',
                                   outcome=deploy_order_log.NO_ROOM)
            db.session.commit()
            # MySQL rounds a DATETIME to the nearest second, so up as well.
            assert (DeployOrderEvent.query.one().created_at
                    <= datetime.now() + timedelta(seconds=1))
            db.session.remove()
            db.engine.dispose()
    finally:
        engine.dispose()


# Catches launches at the same moment locking each other out of the claims,
# which would fail a machine of every lab that has several.
def test_mysql_labs_are_claimed_and_recorded_at_the_same_time(mysql_url):  # noqa: F811
    from app import create_app, launch_claims
    from app.models import LaunchClaim, VMRecord, db

    app = create_app(testing=True, test_config={'SQLALCHEMY_DATABASE_URI': mysql_url})
    barrier = threading.Barrier(5)
    failures = []

    def launch(vmid):
        deployment = f'{vmid:032d}'
        launch_claims.record(dict(CLAIM, vmid=vmid, deployment_id=deployment), 'r')
        launch_claims.accepted(vmid, deployment, 'UPID:')
        if vmid % 2:
            launch_claims.release(vmid, deployment)
            return
        db.session.add(VMRecord(
            vmid=vmid, vm_name='vm', vm_type='qemu', node='n1', template_name='Lab/vm',
            student_name='s', deployment_id=deployment, expires_at=datetime.now()))
        assert launch_claims.drop_recorded(deployment, [vmid]) == 1
        db.session.commit()

    def run(first):
        for vmid in range(first, 200, 5):
            barrier.wait(timeout=20)
            try:
                with app.app_context():
                    launch(vmid)
            except Exception as error:
                failures.append((vmid, str(error)))
    with app.app_context():
        db.create_all()
        db.session.remove()
    threads = [threading.Thread(target=run, args=(100 + index,)) for index in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    with app.app_context():
        assert failures == []
        assert (LaunchClaim.query.count(), VMRecord.query.count()) == (0, 50)
        db.session.remove()
        db.engine.dispose()


# Catches a commit whose answer was lost being read as absent while the server
# is still working on it: the cleanup would then delete a recorded lab.
def test_mysql_a_commit_in_progress_is_waited_for(mysql_url):  # noqa: F811
    from app import create_app
    from app.models import db
    from app.routes.vm_creation import _commit_outcome

    app = create_app(testing=True, test_config={'SQLALCHEMY_DATABASE_URI': mysql_url})
    engine = create_engine(mysql_url)
    outcomes = []

    def read_back():
        with app.app_context():
            outcomes.append(_commit_outcome('d' * 32, 1))
    try:
        with app.app_context():
            db.create_all()
            db.session.remove()
        reader = threading.Thread(target=read_back)
        with engine.begin() as conn:
            _previous_release_insert(conn, 100)
            conn.execute(text("UPDATE vm_records SET deployment_id = :d"), {'d': 'd' * 32})
            reader.start()
            reader.join(timeout=1)
            assert outcomes == []
        reader.join(timeout=20)
        assert outcomes == [True]
        with app.app_context():
            assert _commit_outcome('e' * 32, 1) is False
            db.engine.dispose()
    finally:
        engine.dispose()
