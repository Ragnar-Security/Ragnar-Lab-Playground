"""The lab job migration: what it adds, that it repeats safely, and that
startup names it when it is missing."""

import importlib.util
import re
from pathlib import Path

import pytest
from sqlalchemy import text

from tests.test_vm_lab_network_migration import FakeSchemaEngine

SCRIPT = Path(__file__).parents[1] / 'scripts' / 'migrate_add_lab_jobs.py'


def load_migration():
    spec = importlib.util.spec_from_file_location(SCRIPT.stem, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Catches a second run re-issuing DDL, or a column the previous release's
# inserts cannot satisfy.
def test_migration_is_idempotent_and_additive():
    module = load_migration()
    engine = FakeSchemaEngine()
    module.run_migration(engine=engine)
    first = list(engine.connection.statements)
    module.run_migration(engine=engine)
    assert engine.connection.statements == first
    assert engine.connection.columns == {'networks': 'VARCHAR(255) NULL'}
    # The steps refer to the jobs, which have to be there first.
    assert list(engine.connection.tables) == ['lab_jobs', 'lab_job_steps']


# Catches the script and the models naming different columns.
def test_migration_creates_the_tables_the_models_describe():
    from app.models import LabJob, LabJobStep
    tables = dict(load_migration().TABLES)
    for model in (LabJob, LabJobStep):
        ddl = tables[model.__tablename__]
        for column in model.__table__.columns:
            definition = re.search(rf'(?:^|, ){column.name} ([^,]+)', ddl).group(1)
            assert ('NOT NULL' in definition) is not column.nullable, column.name


@pytest.mark.parametrize('damage, named', [
    ('ALTER TABLE vm_records DROP COLUMN networks', 'networks'),
    ('DROP TABLE lab_jobs', 'the lab_jobs table'),
    ('DROP TABLE lab_job_steps', 'the lab_job_steps table'),
])
def test_startup_names_what_is_missing_and_the_migration(app, capsys, damage, named):
    from app.models import db
    from scripts.init_db import verify_schema

    with app.app_context():
        verify_schema()
        assert 'migrate_add_lab_jobs.py' not in capsys.readouterr().out
        with db.engine.begin() as conn:
            conn.execute(text(damage))
        verify_schema()
    out = capsys.readouterr().out
    assert f'lab job schema missing {named}\n' in out
    assert 'python scripts/migrate_add_lab_jobs.py' in out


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
