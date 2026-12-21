"""The lab-network migration (three vm_records columns and the
lab_network_activation table), the startup schema check, and the upgrade
loop that runs it."""

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / 'scripts' / 'migrate_add_vm_lab_network.py'


def load_migration():
    assert SCRIPT.exists(), 'migrate_add_vm_lab_network.py must ship with the columns'
    spec = importlib.util.spec_from_file_location(SCRIPT.stem, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Scalar:
    def __init__(self, value):
        self.value = value

    def fetchone(self):
        return (self.value,)


class FakeSchemaConnection:
    """Answers information_schema probes and records DDL, refusing repeats."""

    def __init__(self):
        self.columns = {}
        self.indexes = {}
        self.tables = {}
        self.statements = []

    def execute(self, statement, params=None):
        sql = ' '.join(str(statement).split())
        if 'information_schema' in sql:
            assert 'TABLE_SCHEMA = DATABASE()' in sql, sql
        if 'information_schema.COLUMNS' in sql:
            return _Scalar(int(params['column_name'] in self.columns))
        if 'information_schema.STATISTICS' in sql:
            return _Scalar(int(params['index_name'] in self.indexes))
        if 'information_schema.TABLES' in sql:
            return _Scalar(int(params['table_name'] in self.tables))
        self.statements.append(sql)
        match = re.fullmatch(r'ALTER TABLE vm_records ADD COLUMN (\w+) (.+)', sql)
        if match:
            assert match.group(1) not in self.columns, sql
            self.columns[match.group(1)] = match.group(2)
            return _Scalar(0)
        match = re.fullmatch(r'CREATE INDEX (\w+) ON vm_records \((\w+)\)', sql)
        if match:
            assert match.group(1) not in self.indexes, sql
            self.indexes[match.group(1)] = match.group(2)
            return _Scalar(0)
        match = re.fullmatch(r'CREATE TABLE (\w+) \((.+)\)', sql)
        if match:
            assert match.group(1) not in self.tables, sql
            self.tables[match.group(1)] = match.group(2)
            return _Scalar(0)
        raise AssertionError(f'unexpected migration statement: {sql}')


class FakeSchemaEngine:
    def __init__(self):
        self.connection = FakeSchemaConnection()

    def begin(self):
        engine = self

        class _Begin:
            def __enter__(self):
                return engine.connection

            def __exit__(self, *_args):
                return False

        return _Begin()


# Catches a second run re-issuing DDL, a NOT NULL column the previous
# release's inserts cannot satisfy, or a missing index or table.
def test_lab_network_migration_idempotent_and_ddl():
    module = load_migration()
    engine = FakeSchemaEngine()
    module.run_migration(engine=engine)
    first = list(engine.connection.statements)
    module.run_migration(engine=engine)
    assert engine.connection.statements == first
    assert engine.connection.columns == {
        'lab_address': 'VARCHAR(15) NULL',
        'start_wave': 'SMALLINT NULL',
        'ready_check': 'VARCHAR(64) NULL',
    }
    assert engine.connection.indexes == {'ix_vm_records_lab_address': 'lab_address'}
    assert engine.connection.tables == {
        'lab_network_activation': ('id INT NOT NULL PRIMARY KEY, '
                                   'fingerprint VARCHAR(64) NOT NULL, '
                                   'accepted_at DATETIME NOT NULL')}


# Catches startup staying silent about a missing column or table.
def test_init_db_names_the_lab_network_migration(app, capsys):
    from sqlalchemy import text

    from app.models import db
    from scripts.init_db import verify_schema

    with app.app_context():
        verify_schema()
        assert 'migrate_add_vm_lab_network.py' not in capsys.readouterr().out
        with db.engine.begin() as conn:
            conn.execute(text('DROP TABLE lab_network_activation'))
        verify_schema()
        assert 'migrate_add_vm_lab_network.py' in capsys.readouterr().out
        with db.engine.begin() as conn:
            conn.execute(text('ALTER TABLE vm_records DROP COLUMN ready_check'))
        db.metadata.tables['lab_network_activation'].create(db.engine)
        verify_schema()
    assert 'migrate_add_vm_lab_network.py' in capsys.readouterr().out


def _loops(text):
    return re.findall(r"^[ ]*for migration in (.*?); do$", text, re.MULTILINE | re.DOTALL)


# Catches an upgrade that starts the new code before its columns exist.
def test_upgrade_loops_run_the_lab_network_migration():
    production = (ROOT / 'docs' / 'PRODUCTION_DEPLOYMENT.md').read_text(encoding='utf-8')
    [loop] = _loops(production)
    assert loop.split()[-1] == 'migrate_add_vm_lab_network.py'
    assert '`migrate_add_vm_lab_network.py`' in production
    changelog = (ROOT / 'CHANGELOG.md').read_text(encoding='utf-8')
    # The newest section with content: [Unreleased] before a release, the
    # release's own section once the version is cut.
    newest = next(body for body in (section.split('\n', 1)[1]
                                    for section in re.split(r'(?m)^## \[', changelog)[1:])
                  if body.strip())
    [loop] = _loops(newest)
    assert 'migrate_add_vm_lab_network.py' in loop.split()
    release = (ROOT / 'docs' / 'DEPLOY-FROM-RELEASE.md').read_text(encoding='utf-8')
    assert 'migrate_add_vm_lab_network.py' in release
