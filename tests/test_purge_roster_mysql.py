"""scripts/purge_roster.sql on a live MySQL 8 server.

A partial purge is only possible on MySQL (InnoDB transactions, the mysql
client's autocommit), so this cannot run on the default SQLite suite.
Skipped unless KOTH_TEST_MYSQL_URL names a disposable MySQL 8 server account
allowed to create and drop databases, e.g.

    KOTH_TEST_MYSQL_URL=mysql+pymysql://root:<pw>@127.0.0.1:3407/ \
        python -m pytest tests/test_purge_roster_mysql.py

Each test works in its own throwaway database.
"""

import os
import uuid
from datetime import datetime
from pathlib import Path

import pymysql
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

SERVER_URL = os.getenv('KOTH_TEST_MYSQL_URL')
pytestmark = pytest.mark.skipif(
    not SERVER_URL, reason='KOTH_TEST_MYSQL_URL not set (needs a disposable MySQL 8 server)')

PURGE_SQL = Path(__file__).resolve().parent.parent / 'scripts' / 'purge_roster.sql'


@pytest.fixture
def mysql_url():
    name = 'purge_test_' + uuid.uuid4().hex[:12]
    server = create_engine(SERVER_URL)
    with server.begin() as conn:
        conn.execute(text(f'CREATE DATABASE {name}'))
    try:
        yield make_url(SERVER_URL).set(database=name)
    finally:
        with server.begin() as conn:
            conn.execute(text(f'DROP DATABASE {name}'))
        server.dispose()


def _seed(url):
    from app.models import db
    engine = create_engine(url.render_as_string(hide_password=False))
    db.Model.metadata.create_all(engine)
    now = datetime.now()
    with engine.begin() as conn:
        for login, admin in (('admin', 1), ('student1', 0)):
            conn.execute(text(
                "INSERT INTO users (login_id, password_hash, is_admin, created_at, disabled, "
                "session_version) VALUES (:l, 'x', :a, :t, 0, 0)"), {'l': login, 'a': admin, 't': now})
        conn.execute(text("INSERT INTO student_whitelist (login_id, headscale_key, added_at) "
                          "VALUES ('student1', 'old-key', :t)"), {'t': now})
    return engine


def _run_like_the_mysql_client(url):
    """Run the file as `mysql --batch < purge_roster.sql` does: autocommit on,
    one statement after another, stop at the first error, then disconnect."""
    statements = [s.strip() for s in '\n'.join(
        line for line in PURGE_SQL.read_text().splitlines()
        if not line.lstrip().startswith('--')).split(';') if s.strip()]
    connection = pymysql.connect(host=url.host, port=url.port or 3306, user=url.username,
                                 password=url.password or '', database=url.database,
                                 autocommit=True)
    try:
        with connection.cursor() as cursor:
            for statement in statements:
                cursor.execute(statement)
                cursor.fetchall()
    finally:
        connection.close()


def _counts(engine):
    with engine.connect() as conn:
        return conn.execute(text(
            "SELECT (SELECT COUNT(*) FROM users WHERE is_admin = 0), "
            "(SELECT COUNT(*) FROM student_whitelist), "
            "(SELECT COUNT(*) FROM users WHERE is_admin = 1)")).one()


# Catches a purge that stops halfway committing what it had done: the
# accounts were gone while the whitelist, with its keys, still admitted them.
def test_a_purge_that_fails_partway_changes_nothing(mysql_url):
    engine = _seed(mysql_url)
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TRIGGER refuse_whitelist_delete BEFORE DELETE ON student_whitelist "
                "FOR EACH ROW SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'refused'"))
        with pytest.raises(pymysql.err.OperationalError):
            _run_like_the_mysql_client(mysql_url)
        assert tuple(_counts(engine)) == (1, 1, 1)
    finally:
        engine.dispose()


def test_a_purge_that_completes_removes_every_student_row(mysql_url):
    engine = _seed(mysql_url)
    try:
        _run_like_the_mysql_client(mysql_url)
        assert tuple(_counts(engine)) == (0, 0, 1)
    finally:
        engine.dispose()
