"""The deploy-order migration on a live MySQL 8 server.

Skipped unless KOTH_TEST_MYSQL_URL names a disposable MySQL 8 server account
allowed to create and drop databases. Each test works in its own database.
"""

import importlib.util
import os
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from tests.test_vm_lab_network_migration_mysql import (  # noqa: F401
    _previous_release_insert, mysql_url)

pytestmark = pytest.mark.skipif(
    not os.getenv('KOTH_TEST_MYSQL_URL'),
    reason='KOTH_TEST_MYSQL_URL not set (needs a disposable MySQL 8 server)')


def _migration():
    path = Path(__file__).parents[1] / 'scripts' / 'migrate_add_deploy_order.py'
    spec = importlib.util.spec_from_file_location('migrate_add_deploy_order', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Catches a migration the previous release's inserts cannot live with, that
# fails on a second run, or whose tables the models cannot use.
def test_mysql_deploy_order_migration_and_previous_image_insert(mysql_url):  # noqa: F811
    from app import backend_health, create_app, deploy_order_log
    from app.models import DeployOrderEvent, VMRecord, db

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
            deploy_order_log.stage(deployment_group_name='Lab', owner='s',
                                   outcome=deploy_order_log.NO_ROOM)
            db.session.commit()
            assert DeployOrderEvent.query.one().created_at <= datetime.now()
            db.session.remove()
            db.engine.dispose()
    finally:
        engine.dispose()
