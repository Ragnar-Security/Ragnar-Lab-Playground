"""The vm_records.staff_managed migration and the startup schema check."""

import importlib.util
import re
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / 'scripts' / 'migrate_add_staff_managed.py'


def load_migration():
    assert SCRIPT.exists(), 'migrate_add_staff_managed.py must ship with the column'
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
        self.columns = set()
        self.column_ddl = {}
        self.ddl_count = 0

    def execute(self, statement, params=None):
        sql = ' '.join(str(statement).split())
        if 'information_schema.COLUMNS' in sql:
            assert params['table_name'] == 'vm_records', params
            # The current database, not a name from the environment, so the
            # migration checks the database its engine is connected to.
            assert 'TABLE_SCHEMA = DATABASE()' in sql, sql
            return _Scalar(int(params['column_name'] in self.columns))
        add_column = re.fullmatch(
            r'ALTER TABLE vm_records ADD COLUMN (\w+) (.+)', sql, re.IGNORECASE)
        if add_column:
            column, ddl = add_column.groups()
            if column in self.columns:
                raise AssertionError(f'duplicate ALTER for {column}')
            self.columns.add(column)
            self.column_ddl[column] = ddl
            self.ddl_count += 1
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


# Catches a restart or a second operator run re-issuing the ALTER.
def test_staff_managed_migration_is_idempotent():
    module = load_migration()
    engine = FakeSchemaEngine()
    module.run_migration(engine=engine)
    module.run_migration(engine=engine)
    assert engine.connection.columns == {'staff_managed'}
    assert engine.connection.ddl_count == 1


# Catches a nullable or default-less column: the previous release inserts
# rows without it, and existing rows must read as not staff-managed.
def test_staff_managed_column_ddl():
    module = load_migration()
    engine = FakeSchemaEngine()
    module.run_migration(engine=engine)
    assert engine.connection.column_ddl == {
        'staff_managed': 'BOOLEAN NOT NULL DEFAULT FALSE'}


# Catches startup staying silent about the missing column.
def test_verify_schema_names_the_staff_managed_migration(app, capsys):
    from sqlalchemy import text

    from app.models import db
    from scripts.init_db import verify_schema

    with app.app_context():
        verify_schema()
        assert 'migrate_add_staff_managed.py' not in capsys.readouterr().out
        with db.engine.begin() as conn:
            conn.execute(text('ALTER TABLE vm_records DROP COLUMN staff_managed'))
        verify_schema()
    assert 'migrate_add_staff_managed.py' in capsys.readouterr().out
