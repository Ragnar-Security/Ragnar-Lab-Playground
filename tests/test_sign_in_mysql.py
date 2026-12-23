"""Sign-in on MySQL: which spellings of a login ID reach an account, and a
whole class signing in at once.

The production collation ignores accents and zero-width characters, so
'v\\u00edctim' finds the account 'victim'. Each spelling is a different key to
the attempt limits, so an accepted one is a fresh set of guesses. SQLite
compares exactly, and has neither row locks nor MySQL's snapshots, so this can
only be shown on MySQL. Skipped unless
KOTH_TEST_MYSQL_URL names a disposable MySQL 8 server account allowed to
create and drop databases, e.g.

    KOTH_TEST_MYSQL_URL=mysql+pymysql://root:<pw>@127.0.0.1:3407/ \\
        python -m pytest tests/test_sign_in_mysql.py
"""

import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from tests.test_sign_in_limits import sign_in_a_class

SERVER_URL = os.getenv('KOTH_TEST_MYSQL_URL')
pytestmark = pytest.mark.skipif(
    not SERVER_URL, reason='KOTH_TEST_MYSQL_URL not set (needs a disposable MySQL 8 server)')

PASSWORD = 'Correct-Horse-9'
SIS = '100000001'
SPELLINGS = ('v\u00edctim', 'victim\u200b')


@pytest.fixture
def app():
    from app import create_app
    from app.models import StudentWhitelist, User, db

    name = 'sign_in_test_' + uuid.uuid4().hex[:12]
    server = create_engine(SERVER_URL)
    with server.begin() as conn:
        # The collation docker-compose.prod.yml sets. MySQL 8's own default
        # does not ignore trailing spaces.
        conn.execute(text(f'CREATE DATABASE {name} CHARACTER SET utf8mb4 '
                          'COLLATE utf8mb4_unicode_ci'))
    url = make_url(SERVER_URL).set(database=name).render_as_string(hide_password=False)
    application = create_app(testing=True, test_config={'SQLALCHEMY_DATABASE_URI': url})
    application.config['SELF_SERVICE_PASSWORD_RESET'] = True
    try:
        with application.app_context():
            db.create_all()
            # ADMIN_LOGIN_ID is stored as written; sign-in strips and lowercases.
            for login in ('victim', 'Boss '):
                user = User(login_id=login, full_name=login)
                user.set_password(PASSWORD)
                db.session.add(user)
            for login in ('victim', 'newcomer', 'Boss '):
                db.session.add(StudentWhitelist(login_id=login, sis_user_id=SIS))
            db.session.commit()
        yield application
    finally:
        with application.app_context():
            db.session.remove()
            db.engine.dispose()
        with server.begin() as conn:
            conn.execute(text(f'DROP DATABASE {name}'))
        server.dispose()


def _post(app, path, **body):
    return app.test_client().post(path, json=body).get_json()['success']


# Catches a guesser getting ten more attempts at an account per spelling.
def test_only_the_stored_spelling_reaches_an_account(app):
    for login in SPELLINGS:
        assert not _post(app, '/auth/login', login_id=login, password=PASSWORD)
        assert not _post(app, '/auth/reset-password', login_id=login, sis_user_id=SIS,
                         password='replacement-pass-2')
        assert not _post(app, '/auth/register', login_id=login.replace('victim', 'newcomer')
                         .replace('v\u00edctim', 'newc\u00f3mer'), sis_user_id=SIS, password=PASSWORD)

    assert _post(app, '/auth/login', login_id='VICTIM', password=PASSWORD)
    for submitted in ('boss', 'Boss '):
        assert _post(app, '/auth/login', login_id=submitted, password=PASSWORD)
    assert _post(app, '/auth/reset-password', login_id='boss', sis_user_id=SIS,
                 password='replacement-pass-2')
    assert _post(app, '/auth/login', login_id='boss', password='replacement-pass-2')
    assert _post(app, '/auth/register', login_id='newcomer', sis_user_id=SIS, password=PASSWORD)


def test_a_class_can_sign_in_at_once_from_one_address(app, monkeypatch):
    responses = sign_in_a_class(app, monkeypatch)

    assert all(response.get_json()['success'] for response in responses)
