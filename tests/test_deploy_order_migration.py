"""The deploy_order migration: what it adds, that it repeats safely, and that
startup names it when it is missing."""

import importlib.util
import re
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from tests.test_vm_lab_network_migration import FakeSchemaEngine

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / 'scripts' / 'migrate_add_deploy_order.py'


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
    assert engine.connection.columns == {
        'deploy_tier': 'SMALLINT NULL', 'replaced_at': 'DATETIME NULL'}
    assert set(engine.connection.tables) == {
        'backend_health', 'deploy_order_events', 'launch_claims'}


# Catches a password with an @ that makes the script look for another server.
@pytest.mark.parametrize('script', ['migrate_add_deploy_order', 'migrate_add_lab_jobs'])
def test_any_password_reaches_the_database_as_it_is(monkeypatch, script):
    monkeypatch.setenv('MYSQL_HOST', 'db:3307')
    monkeypatch.setenv('MYSQL_USER', 'vm@user')
    monkeypatch.setenv('MYSQL_PASSWORD', 'p@ss:w/rd#%40')
    monkeypatch.setenv('MYSQL_DATABASE', 'portal')
    spec = importlib.util.spec_from_file_location(script, ROOT / 'scripts' / f'{script}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    url = create_engine(module.db_url).url
    assert (url.host, url.port, url.username, url.password, url.database) == (
        'db', 3307, 'vm@user', 'p@ss:w/rd#%40', 'portal')


# Catches the script and the models naming different columns.
def test_migration_creates_the_tables_the_models_describe():
    from app.models import BackendHealth, DeployOrderEvent, LaunchClaim
    tables = dict(load_migration().TABLES)
    for model in (BackendHealth, DeployOrderEvent, LaunchClaim):
        ddl = tables[model.__tablename__]
        for column in model.__table__.columns:
            definition = re.search(rf'(?:^|, ){column.name} ([^,]+)', ddl).group(1)
            assert ('NOT NULL' in definition) is not column.nullable, column.name


def test_init_db_names_the_migration(app, capsys):
    from sqlalchemy import text

    from app.models import db
    from scripts.init_db import verify_schema

    with app.app_context():
        verify_schema()
        assert 'migrate_add_deploy_order.py' not in capsys.readouterr().out
        with db.engine.begin() as conn:
            conn.execute(text('ALTER TABLE vm_records DROP COLUMN replaced_at'))
        verify_schema()
    out = capsys.readouterr().out
    assert 'replaced_at' in out and 'migrate_add_deploy_order.py' in out


def test_upgrade_instructions_run_the_migration():
    production = (ROOT / 'docs' / 'PRODUCTION_DEPLOYMENT.md').read_text(encoding='utf-8')
    [loop] = re.findall(r'^[ ]*for migration in (.*?); do$', production, re.MULTILINE | re.DOTALL)
    assert loop.split()[-2:] == ['migrate_add_deploy_order.py', 'migrate_add_lab_jobs.py']
    release = (ROOT / 'docs' / 'DEPLOY-FROM-RELEASE.md').read_text(encoding='utf-8')
    assert 'migrate_add_deploy_order.py' in release
