"""The lab job migration: what it adds, that it repeats safely, and that
startup names it when it is missing."""

import importlib.util
import re
from pathlib import Path

import pytest
from sqlalchemy import text

from tests.test_vm_lab_network_migration import (
    FakeSchemaConnection, FakeSchemaEngine, _Scalar)

SCRIPT = Path(__file__).parents[1] / 'scripts' / 'migrate_add_lab_jobs.py'


class _Connection(FakeSchemaConnection):
    """Also keeps how long a change may wait for a table, and knows what the
    tables that were created have."""

    lock_wait = None

    def execute(self, statement, params=None):
        found = re.fullmatch(r'SET SESSION lock_wait_timeout = (\d+)', str(statement))
        if found:
            self.lock_wait = int(found.group(1))
            return None
        if 'information_schema' not in str(statement):
            assert self.lock_wait is not None and self.lock_wait <= 10, statement
        elif params['table_name'] in self.tables and len(params) == 2:
            name = params.get('column_name') or params['index_name']
            return _Scalar(int(re.search(
                rf'(?:^|, |INDEX ){name} ', self.tables[params['table_name']]) is not None))
        return super().execute(statement, params)


def _engine():
    engine = FakeSchemaEngine()
    engine.connection = _Connection()
    return engine


def load_migration():
    spec = importlib.util.spec_from_file_location(SCRIPT.stem, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Catches a second run re-issuing DDL, a column the previous release's inserts
# cannot satisfy, or a change that copies or blocks a table in use.
def test_migration_is_idempotent_and_additive():
    module = load_migration()
    engine = _engine()
    module.run_migration(engine=engine)
    first = list(engine.connection.statements)
    module.run_migration(engine=engine)
    assert engine.connection.statements == first
    assert engine.connection.columns == {
        'networks': 'VARCHAR(255) NULL, ALGORITHM=INSTANT',
        'address_hidden': 'BOOL NULL, ALGORITHM=INSTANT',
        'catalog_name': 'VARCHAR(255) NULL, ALGORITHM=INSTANT'}
    # The steps refer to the jobs, which have to be there first.
    assert list(engine.connection.tables) == ['lab_jobs', 'lab_job_steps']


# Catches the script and the models naming different columns.
def test_migration_creates_the_tables_the_models_describe():
    from app.models import LabJob, LabJobStep
    from scripts.init_db import INDEXES
    tables = {table: (dict(columns), {name for name, _kind, _of in indexes})
              for table, columns, indexes, _keys in load_migration().TABLES}
    for model in (LabJob, LabJobStep):
        columns, indexes = tables[model.__tablename__]
        assert list(columns) == list(model.__table__.columns.keys())
        for column in model.__table__.columns:
            assert ('NOT NULL' in columns[column.name]) is not column.nullable, column.name
        assert indexes == set(INDEXES[SCRIPT.name][model.__tablename__])


@pytest.mark.parametrize('damage, named', [
    ('ALTER TABLE vm_records DROP COLUMN networks', 'vm_records.networks'),
    ('ALTER TABLE vm_records DROP COLUMN address_hidden', 'vm_records.address_hidden'),
    ('ALTER TABLE vm_records DROP COLUMN catalog_name', 'vm_records.catalog_name'),
    ('DROP TABLE lab_jobs', 'the lab_jobs table'),
    ('DROP TABLE lab_job_steps', 'the lab_job_steps table'),
    ('ALTER TABLE lab_jobs DROP COLUMN ran_for', 'lab_jobs.ran_for'),
    ('ALTER TABLE lab_job_steps DROP COLUMN reason', 'lab_job_steps.reason'),
    ('DROP INDEX ix_lab_jobs_launch_key', 'the index ix_lab_jobs_launch_key of lab_jobs'),
])
def test_startup_names_what_is_missing_and_the_migration(app, capsys, damage, named):
    from app.models import db
    from scripts.init_db import verify_schema

    with app.app_context():
        assert not verify_schema()
        assert 'migrate_add_lab_jobs.py' not in capsys.readouterr().out
        with db.engine.begin() as conn:
            conn.execute(text(damage))
        message = verify_schema()
    assert f' - {named}\n' in message
    assert 'python scripts/migrate_add_lab_jobs.py' in message
    assert message in capsys.readouterr().out


# Catches a portal that starts, calls itself healthy and then fails on every
# request, and one that waits 30 seconds for a column to appear.
def test_the_portal_does_not_start_without_a_column_it_reads(app, monkeypatch):
    from app.models import User, db
    from scripts import init_db

    monkeypatch.setattr(init_db, 'create_app', lambda **_: app)
    monkeypatch.setattr(init_db.time, 'sleep', lambda _seconds: pytest.fail('it tried again'))
    monkeypatch.setattr(init_db, 'import_student_whitelist', lambda: None)
    monkeypatch.setenv('ADMIN_PASSWORD', 'operator-supplied-strong-password')
    with app.app_context(), db.engine.begin() as conn:
        conn.execute(text('ALTER TABLE vm_records DROP COLUMN networks'))
        conn.execute(text('ALTER TABLE vm_records DROP COLUMN deploy_tier'))
    with pytest.raises(init_db.SchemaOutOfDate) as refused:
        init_db.init_database()
    order = [str(refused.value).index(name) for name in (
        'migrate_add_deploy_order.py', 'migrate_add_lab_jobs.py')]
    assert order == sorted(order)
    with app.app_context():
        assert User.query.count() == 0

    with app.app_context(), db.engine.begin() as conn:
        conn.execute(text('ALTER TABLE vm_records ADD COLUMN networks VARCHAR(255)'))
        conn.execute(text('ALTER TABLE vm_records ADD COLUMN deploy_tier SMALLINT'))
    init_db.init_database()
    with app.app_context():
        assert User.query.count() == 1


# Catches a list of needed columns that the models have left behind.
def test_what_startup_looks_for_exists_in_the_models(app):
    from app.models import db
    from scripts.init_db import MIGRATIONS

    for migration, needed in MIGRATIONS:
        assert (SCRIPT.parent / migration).exists()
        for table, columns in needed.items():
            assert set(columns) <= set(db.metadata.tables[table].columns.keys())


# Catches a job that loses the order of its work, or leaves its steps behind.
def test_steps_come_in_the_order_of_the_work_and_go_with_their_job(app):
    from app.models import LabJob, LabJobStep, User, db

    with app.app_context():
        user = User(login_id='student01', password_hash='unused')
        db.session.add(user)
        db.session.flush()
        job = LabJob(id='j' * 32, kind='launch', state='running', lab_name='Pivot Lab',
                     created_by_user_id=user.id, owner_name='student01', machines='[]',
                     runner='r' * 32)
        job.steps = [LabJobStep(position=20, code='reserve', state='waiting'),
                     LabJobStep(position=10, code='check', state='running')]
        db.session.add(job)
        db.session.commit()
        db.session.expire_all()
        assert [step.code for step in job.steps] == ['check', 'reserve']
        assert job.staff_only is False and job.created_at is not None
        db.session.delete(job)
        db.session.commit()
        assert LabJobStep.query.count() == 0
