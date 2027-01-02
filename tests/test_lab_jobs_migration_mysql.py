"""The lab job migration on a live MySQL 8 server: with live labs, when a run
was interrupted, and with the previous release running on the result.

Skipped unless KOTH_TEST_MYSQL_URL names a disposable MySQL 8 server account
allowed to create and drop databases. Each test works in its own database.
"""

import importlib.util
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pymysql
import pytest
from sqlalchemy import create_engine, event, insert, text
from sqlalchemy.engine import make_url

from tests.test_purge_roster_mysql import _run_like_the_mysql_client
from tests.test_vm_lab_network_migration_mysql import mysql_url  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.getenv('KOTH_TEST_MYSQL_URL'),
    reason='KOTH_TEST_MYSQL_URL not set (needs a disposable MySQL 8 server)')

NOW = datetime(2027, 1, 1, 10, 0)
# Of vm_records
NEW_COLUMNS = ('networks', 'address_hidden', 'catalog_name')
# In the order in which they can be dropped
NEW_TABLES = ('lab_job_steps', 'lab_jobs', 'lab_terminal_hides', 'lab_terminal_lines',
              'lab_terminals')
# The tables of jobs as they were first made
EARLIER_TABLES = (
    ("lab_jobs",
     "id VARCHAR(32) NOT NULL PRIMARY KEY, kind VARCHAR(16) NOT NULL, "
     "state VARCHAR(16) NOT NULL, lab_name VARCHAR(255) NOT NULL, "
     "launch_key VARCHAR(64) NULL, backend VARCHAR(32) NULL, "
     "created_by_user_id INT NOT NULL, owner_group_id INT NULL, "
     "owner_name VARCHAR(255) NOT NULL, staff_only BOOL NOT NULL DEFAULT 0, "
     "policy VARCHAR(16) NULL, machines MEDIUMTEXT NOT NULL, choice VARCHAR(8) NULL, "
     "runner VARCHAR(32) NOT NULL, recorded_at DATETIME NULL, reason VARCHAR(40) NULL, "
     "detail TEXT NULL, created_at DATETIME NOT NULL, finished_at DATETIME NULL, "
     "INDEX ix_lab_jobs_launch_key (launch_key), "
     "INDEX ix_lab_jobs_created_by_user_id (created_by_user_id), "
     "INDEX ix_lab_jobs_owner_group_id (owner_group_id), "
     "INDEX ix_lab_jobs_created_at (created_at), "
     "FOREIGN KEY (created_by_user_id) REFERENCES users (id) ON DELETE CASCADE, "
     "FOREIGN KEY (owner_group_id) REFERENCES student_groups (id) ON DELETE CASCADE"),
    ("lab_job_steps",
     "id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, job_id VARCHAR(32) NOT NULL, "
     "position INT NOT NULL, code VARCHAR(32) NOT NULL, host VARCHAR(255) NULL, "
     "state VARCHAR(16) NOT NULL, reason VARCHAR(40) NULL, began_after FLOAT NULL, "
     "ended_after FLOAT NULL, UNIQUE INDEX uq_lab_job_steps_position (job_id, position), "
     "FOREIGN KEY (job_id) REFERENCES lab_jobs (id) ON DELETE CASCADE"),
)


SCRIPTS = Path(__file__).parents[1] / 'scripts'


def _migration():
    path = SCRIPTS / 'migrate_add_lab_jobs.py'
    spec = importlib.util.spec_from_file_location('migrate_add_lab_jobs', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _migrate(engine):
    _migration().run_migration(engine=engine)


@pytest.fixture
def engine(mysql_url):  # noqa: F811
    """A database as this release creates it from nothing."""
    from app.models import db
    engine = create_engine(mysql_url)
    db.Model.metadata.create_all(engine)
    yield engine
    engine.dispose()


def _back_to_the_previous_release(engine):
    with engine.begin() as conn:
        for table in NEW_TABLES:
            conn.execute(text(f'DROP TABLE {table}'))
        for column in NEW_COLUMNS:
            conn.execute(text(f'ALTER TABLE vm_records DROP COLUMN {column}'))


def _schema(engine):
    """Everything the migration is about, as MySQL describes it."""
    ours = f"TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN {NEW_TABLES}"
    queries = (
        "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT, EXTRA "
        f"FROM information_schema.COLUMNS WHERE {ours} "
        "OR (TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'vm_records' "
        f"AND COLUMN_NAME IN {NEW_COLUMNS})",
        "SELECT TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX, COLUMN_NAME, NON_UNIQUE "
        f"FROM information_schema.STATISTICS WHERE {ours}",
        "SELECT k.TABLE_NAME, k.COLUMN_NAME, k.REFERENCED_TABLE_NAME, r.DELETE_RULE "
        "FROM information_schema.KEY_COLUMN_USAGE k "
        "JOIN information_schema.REFERENTIAL_CONSTRAINTS r "
        "ON r.CONSTRAINT_SCHEMA = k.TABLE_SCHEMA AND r.CONSTRAINT_NAME = k.CONSTRAINT_NAME "
        f"WHERE k.TABLE_SCHEMA = DATABASE() AND k.TABLE_NAME IN {NEW_TABLES}",
    )
    with engine.connect() as conn:
        return [sorted(map(tuple, conn.execute(text(query)))) for query in queries]


def _insert_like_the_previous_release(engine, vmid, **values):
    """Its insert names every column it knows, so all but the new ones."""
    from app.models import VMRecord
    row = {column.name: None for column in VMRecord.__table__.columns
           if column.name not in ('id', *NEW_COLUMNS)}
    row.update(vmid=vmid, vm_name=f'student-student01-{vmid}', vm_type='qemu', node='node1',
               backend='proxmox', template_name='Pivot Lab/attacker', student_name='student01',
               is_entry_point=True, staff_managed=False, created_at=NOW,
               expires_at=NOW + timedelta(hours=4), destroyed=False, deletion_retry_count=0,
               deletion_alert_sent=False, **values)
    with engine.begin() as conn:
        conn.execute(insert(VMRecord.__table__).values(**row))


def _add_people(engine):
    with engine.begin() as conn:
        for user_id, login, admin in ((1, 'staff01', 1), (2, 'student01', 0), (3, 'student02', 0)):
            conn.execute(text(
                "INSERT INTO users (id, login_id, password_hash, is_admin, created_at, disabled, "
                "session_version) VALUES (:id, :login, 'x', :admin, :now, 0, 0)"),
                {'id': user_id, 'login': login, 'admin': admin, 'now': NOW})
        for group_id, name in ((1, 'team-1'), (2, 'team-2')):
            conn.execute(text(
                "INSERT INTO student_groups (id, name, display_name, created_at) "
                "VALUES (:id, :name, :name, :now)"), {'id': group_id, 'name': name, 'now': NOW})


def _add_job(engine, job_id, *, user, group=None, state='done'):
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO lab_jobs (id, kind, state, lab_name, created_by_user_id, owner_group_id, "
            "owner_name, machines, runner, created_at) VALUES (:id, 'launch', :state, "
            "'Pivot Lab', :user, :group, 'x', '[]', 'r', :now)"),
            {'id': job_id, 'user': user, 'group': group, 'state': state, 'now': NOW})
        conn.execute(text(
            "INSERT INTO lab_job_steps (job_id, position, code, state) "
            "VALUES (:id, 10, 'check', 'running')"), {'id': job_id})


def _jobs(engine):
    """The jobs that are left, which have to be those whose steps are left."""
    with engine.connect() as conn:
        jobs, steps = (list(conn.execute(text(query)).scalars()) for query in (
            'SELECT id FROM lab_jobs ORDER BY id',
            'SELECT job_id FROM lab_job_steps ORDER BY job_id'))
    assert jobs == steps
    return jobs


# Catches a migration that disagrees with the models, touches a live record,
# fails on a second run, or that the previous release cannot live with.
def test_mysql_upgrade_with_live_labs_and_back_to_the_previous_release(engine):
    fresh = _schema(engine)
    _back_to_the_previous_release(engine)
    _insert_like_the_previous_release(engine, 100)

    _migrate(engine)
    assert _schema(engine) == fresh
    _migrate(engine)
    assert _schema(engine) == fresh

    _insert_like_the_previous_release(engine, 101)
    with engine.connect() as conn:
        rows = conn.execute(text(
            'SELECT vmid, networks, address_hidden, destroyed, expires_at FROM vm_records '
            'ORDER BY vmid')).fetchall()
    assert [tuple(row) for row in rows] == [
        (vmid, None, None, 0, NOW + timedelta(hours=4)) for vmid in (100, 101)]


# Catches a half-done migration that the next run cannot finish, or that stops
# the release that still serves while it is half done.
@pytest.mark.parametrize('done', range(1, 8))
def test_mysql_an_interrupted_run_is_finished_by_the_next(engine, done):
    fresh = _schema(engine)
    _back_to_the_previous_release(engine)

    changes = []

    def stop_after(_conn, _cursor, statement, *_rest):
        if statement.startswith(('ALTER', 'CREATE')):
            if len(changes) == done:
                raise ConnectionError('the run ends here')
            changes.append(statement)

    event.listen(engine, 'before_cursor_execute', stop_after)
    with pytest.raises(ConnectionError):
        _migrate(engine)
    event.remove(engine, 'before_cursor_execute', stop_after)
    assert _schema(engine) != fresh
    _insert_like_the_previous_release(engine, 100)

    _migrate(engine)
    assert _schema(engine) == fresh


# The new image creates missing tables at its start, also before anybody has
# run the migration; only the columns are missing then.
def test_mysql_the_new_image_started_before_the_migration(engine, capsys):
    from app.models import db

    fresh = _schema(engine)
    _back_to_the_previous_release(engine)
    db.Model.metadata.create_all(engine)
    _migrate(engine)
    assert _schema(engine) == fresh
    out = capsys.readouterr().out
    assert all(f'Added vm_records.{column}' in out for column in NEW_COLUMNS)
    assert 'Added table' not in out


# Catches a table that is taken for complete because it is there: an earlier state
# of this release made lab_jobs without all of its columns.
@pytest.mark.parametrize('lacks', ['everything new', 'the index', 'a column'])
def test_mysql_a_table_that_lacks_something_gets_it(engine, mysql_url, lacks):  # noqa: F811
    from app import create_app
    from app.models import db
    from scripts.init_db import verify_schema

    fresh = _schema(engine)
    with engine.begin() as conn:
        if lacks == 'everything new':
            conn.execute(text('DROP TABLE lab_job_steps'))
            conn.execute(text('DROP TABLE lab_jobs'))
            for table, ddl in EARLIER_TABLES:
                conn.execute(text(f'CREATE TABLE {table} ({ddl})'))
        elif lacks == 'the index':
            # Its foreign key has an index of its own.
            conn.execute(text('ALTER TABLE lab_jobs DROP INDEX uq_lab_jobs_request'))
        else:
            conn.execute(text('ALTER TABLE lab_jobs DROP COLUMN begun_at'))
    _add_people(engine)
    _add_job(engine, 'a-old', user=2)
    app = create_app(testing=True, test_config={'SQLALCHEMY_DATABASE_URI': mysql_url})
    with app.app_context():
        named = verify_schema()
        for name in {'everything new': ('request_key', 'begun_at', 'ran_for', 'uq_lab_jobs_request'),
                     'the index': ('uq_lab_jobs_request',), 'a column': ('begun_at',)}[lacks]:
            assert name in named
        _migrate(engine)
        assert _schema(engine) == fresh
        assert not verify_schema()
        db.engine.dispose()
    assert _jobs(engine) == ['a-old']


def test_mysql_migration_changes_nothing_on_a_fresh_database(engine, capsys):
    fresh = _schema(engine)
    _migrate(engine)
    assert _schema(engine) == fresh
    assert 'Added' not in capsys.readouterr().out


# The previous release does not know the tables, so the database itself has to
# let it delete people and groups.
def test_mysql_jobs_go_with_their_person_and_their_group(engine):
    _back_to_the_previous_release(engine)
    _migrate(engine)
    _add_people(engine)
    _add_job(engine, 'a-own', user=2)
    _add_job(engine, 'b-for-group', user=1, group=1)
    _add_job(engine, 'c-other', user=3, group=2)

    with engine.begin() as conn:
        conn.execute(text('DELETE FROM student_groups WHERE id = 1'))
    assert _jobs(engine) == ['a-own', 'c-other']
    with engine.begin() as conn:
        conn.execute(text('DELETE FROM users WHERE id = 2'))
    assert _jobs(engine) == ['c-other']


def test_mysql_a_purge_leaves_no_job_behind(engine, mysql_url):  # noqa: F811
    _add_people(engine)
    _add_job(engine, 'a-student', user=2)
    _add_job(engine, 'b-staff', user=1)
    _run_like_the_mysql_client(make_url(mysql_url))
    assert _jobs(engine) == []
    with engine.connect() as conn:
        assert conn.execute(text('SELECT login_id FROM users')).scalars().all() == ['staff01']


# Catches a purge that deletes what leads to machines nobody has settled yet.
@pytest.mark.parametrize('under_way', ['running', 'unconfirmed', 'claim'])
def test_mysql_a_purge_refuses_while_something_is_under_way(engine, mysql_url, under_way):  # noqa: F811
    _add_people(engine)
    _add_job(engine, 'a-ended', user=2)
    if under_way == 'claim':
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO launch_claims (vmid, backend, deployment_id, request_id, student_name, "
                "template_name, entry, sent_at) VALUES (100, 'proxmox', 'd', 'r', 's', 't', '{}', 0)"))
    else:
        _add_job(engine, 'b-under-way', user=1, state=under_way)
    with pytest.raises(pymysql.err.IntegrityError, match='PURGE REFUSED, nothing was changed'):
        _run_like_the_mysql_client(make_url(mysql_url))
    with engine.begin() as conn:
        assert conn.execute(text('SELECT COUNT(*) FROM users')).scalar() == 3
        assert conn.execute(text('SELECT COUNT(*) FROM lab_jobs')).scalar() >= 1
        conn.execute(text("UPDATE lab_jobs SET state = 'failed'"))
        conn.execute(text('DELETE FROM launch_claims'))
    _run_like_the_mysql_client(make_url(mysql_url))
    with engine.connect() as conn:
        assert conn.execute(text('SELECT COUNT(*) FROM users')).scalar() == 1


# Catches a migration that waits for a transaction as long as MySQL allows, which
# is a year, with every other request of the portal waiting behind it.
@pytest.mark.parametrize('table', ['vm_records', 'users'])
def test_mysql_a_table_in_use_ends_the_run_and_blocks_nobody(engine, mysql_url, table):  # noqa: F811
    fresh = _schema(engine)
    _back_to_the_previous_release(engine)
    _insert_like_the_previous_release(engine, 100)
    other = create_engine(mysql_url)
    migration = _migration()
    migration.LOCK_WAIT_SECONDS = 2
    try:
        with other.connect() as busy:
            # A request that has read the table and now waits for a server.
            busy.execute(text(f'SELECT COUNT(*) FROM {table}'))
            began = time.monotonic()
            with pytest.raises(migration.CannotRunNow, match='Run this migration again'):
                migration.run_migration(engine=engine)
            assert time.monotonic() - began < 10
            # The portal goes on, and so does the previous release.
            _insert_like_the_previous_release(other, 101)
            busy.rollback()
        migration.run_migration(engine=engine)
        assert _schema(engine) == fresh
    finally:
        other.dispose()


# Catches a change that quietly copies the table instead.
def test_mysql_a_table_that_cannot_change_instantly_is_left_alone(engine):
    fresh = _schema(engine)
    _back_to_the_previous_release(engine)
    with engine.begin() as conn:
        conn.execute(text('ALTER TABLE vm_records ROW_FORMAT=COMPRESSED'))
    before = _schema(engine)
    migration = _migration()
    with pytest.raises(migration.CannotRunNow) as refused:
        migration.run_migration(engine=engine)
    assert _schema(engine) == before
    # The statement it names is the one to run by hand, one for each column.
    for _column in NEW_COLUMNS:
        [by_hand] = [line.strip() for line in str(refused.value).splitlines()
                     if 'ALTER TABLE' in line]
        with engine.begin() as conn:
            conn.execute(text(by_hand.rstrip(';')))
        if _column != NEW_COLUMNS[-1]:
            with pytest.raises(migration.CannotRunNow) as refused:
                migration.run_migration(engine=engine)
    _migrate(engine)
    assert _schema(engine) == fresh


# The documented order: the migration first, in a container of the new image that
# does not start the portal. And what somebody sees who forgets it.
def test_mysql_the_scripts_as_an_operator_runs_them(engine, mysql_url):  # noqa: F811
    url = make_url(mysql_url)
    environment = {
        **os.environ, 'MYSQL_USER': url.username, 'MYSQL_PASSWORD': url.password,
        'MYSQL_HOST': f'{url.host}:{url.port or 3306}', 'MYSQL_DATABASE': url.database,
        'DATABASE_URL': mysql_url, 'FLASK_ENV': 'development', 'PYTHON_DOTENV_DISABLED': 'true',
        'PROXMOX_HOST': 'unused', 'PROXMOX_PASSWORD': 'unused', 'ADMIN_PASSWORD': 'only-for-this-test',
        'PYTHONIOENCODING': 'utf-8'}

    def run(script):
        return subprocess.run([sys.executable, str(SCRIPTS / script)], env=environment,
                              capture_output=True, text=True, encoding='utf-8', timeout=60)

    _back_to_the_previous_release(engine)
    _insert_like_the_previous_release(engine, 100)
    forgotten = run('init_db.py')
    assert forgotten.returncode == 1, forgotten.stderr
    assert 'python scripts/migrate_add_lab_jobs.py' in forgotten.stdout
    assert 'Traceback' not in forgotten.stderr
    with engine.connect() as conn:
        assert conn.execute(text('SELECT COUNT(*) FROM users')).scalar() == 0

    # The refused start has made the new tables. Without them it is the order of
    # the upgrade instructions.
    with engine.begin() as conn:
        for table in NEW_TABLES:
            conn.execute(text(f'DROP TABLE {table}'))
    for script in ('migrate_add_lab_jobs.py', 'init_db.py', 'migrate_add_lab_jobs.py', 'init_db.py',
                   'list_unsettled.py'):
        done = run(script)
        assert done.returncode == 0, done.stdout + done.stderr
