"""Attempt limits on sign-in and registration: what a password guesser, the
classmates behind the same address, and a mistaken student each observe."""

import importlib
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from functools import partial

import pytest
from sqlalchemy import update
from sqlalchemy.pool import QueuePool

from app import coordination, create_app
from app.models import CoordinationState, PasswordResetFailure, StudentWhitelist, User, db

PASSWORD = 'Correct-Horse-9'
SIS = '100000001'
CAMPUS = '203.0.113.7'
HOME = '198.51.100.20'
WINDOW = 15 * 60


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 1_000_000.0

        def __call__(self):
            return self.now

    fake = Clock()
    monkeypatch.setattr(coordination, 'lease_clock', fake)
    return fake


@pytest.fixture
def students(app, clock):
    """Three accounts, one of them disabled, and one unregistered student."""
    app.config['SELF_SERVICE_PASSWORD_RESET'] = True
    with app.app_context():
        for login in ('victim', 'classmate', 'gone'):
            user = User(login_id=login, full_name=login, disabled=login == 'gone')
            user.set_password(PASSWORD)
            db.session.add(user)
        for login in ('victim', 'classmate', 'newcomer'):
            db.session.add(StudentWhitelist(login_id=login, sis_user_id=SIS, full_name=login))
        db.session.commit()
    return app


def _sign_in(app, login_id, password=PASSWORD, address=CAMPUS):
    return app.test_client().post(
        '/auth/login', json={'login_id': login_id, 'password': password},
        environ_base={'REMOTE_ADDR': address})


def _register(app, login_id, sis=SIS, address=CAMPUS):
    return app.test_client().post(
        '/auth/register',
        json={'login_id': login_id, 'sis_user_id': sis, 'password': PASSWORD},
        environ_base={'REMOTE_ADDR': address})


def _signed_in(response):
    return response.get_json()['success']


def test_guessing_one_login_from_one_address_is_stopped(students, clock, monkeypatch):
    for _ in range(10):
        assert _sign_in(students, 'victim', 'wrong-guess').status_code == 200

    hashed = []
    monkeypatch.setattr('app.auth.check_password_hash',
                        lambda password_hash, password: hashed.append(1) or True)
    blocked = _sign_in(students, 'victim')
    assert blocked.status_code == 429
    assert blocked.get_json()['success'] is False and blocked.get_json()['error']
    assert hashed == [], 'a blocked attempt must not cost a password hash'
    monkeypatch.undo()
    monkeypatch.setattr(coordination, 'lease_clock', clock)

    clock.now += WINDOW + 1
    assert _signed_in(_sign_in(students, 'victim'))


def test_one_address_cannot_lock_a_classmate_out_elsewhere(students):
    for _ in range(60):
        _sign_in(students, 'victim', 'wrong-guess', address=CAMPUS)

    assert _sign_in(students, 'victim', address=CAMPUS).status_code == 429
    assert _signed_in(_sign_in(students, 'victim', address=HOME))


def _at_once(requests):
    """Start every request at the same time; returns the futures."""
    pool = ThreadPoolExecutor(max_workers=len(requests))
    futures = [pool.submit(request) for request in requests]
    pool.shutdown(wait=False)
    return futures


# Catches simultaneous guesses all passing the limit before one is recorded.
def test_simultaneous_guesses_do_not_exceed_the_limit(students, monkeypatch):
    checked = []
    release = threading.Event()

    def slow_check(password_hash, password):
        checked.append(password)
        release.wait(60)
        return False

    monkeypatch.setattr('app.auth.check_password_hash', slow_check)
    guesses = _at_once([partial(_sign_in, students, 'victim', f'guess-{n}') for n in range(30)])
    finished = as_completed(guesses, timeout=30)
    try:
        refused = [next(finished).result().status_code for _ in range(20)]
    except TimeoutError:
        refused = []
    finally:
        release.set()
    wait(guesses)
    monkeypatch.undo()

    assert len(checked) == 10
    assert refused == [429] * 20
    assert _signed_in(_sign_in(students, 'victim', address=HOME))


def sign_in_a_class(app, monkeypatch, size=60):
    """`size` students sign in from one address, and no password check ends
    until all have begun. Returns the responses."""
    with app.app_context():
        for number in range(size):
            db.session.add(User(login_id=f'class-{number}', password_hash='stored'))
        db.session.commit()
    everyone_checking = threading.Barrier(size, timeout=60)

    def check(password_hash, password):
        everyone_checking.wait()
        return True

    monkeypatch.setattr('app.auth.check_password_hash', check)
    return [future.result() for future in _at_once(
        [partial(_sign_in, app, f'class-{number}') for number in range(size)])]


# Far fewer connections than students: none may be held during the check.
def test_a_class_can_sign_in_at_once_from_one_address(tmp_path, monkeypatch):
    app = create_app(testing=True, test_config={
        'SQLALCHEMY_DATABASE_URI': f"sqlite:///{tmp_path / 'class.db'}",
        'SQLALCHEMY_ENGINE_OPTIONS': {
            'poolclass': QueuePool, 'pool_size': 5, 'max_overflow': 0, 'pool_timeout': 30}})
    with app.app_context():
        db.create_all()

    assert all(map(_signed_in, sign_in_a_class(app, monkeypatch)))
    # Every attempt was given back: a second class has the whole allowance.
    with app.app_context():
        assert PasswordResetFailure.query.count() == 0


# Catches guessing going unlimited while failures cannot be recorded. The
# failure table itself still answers reads here.
def test_nothing_is_checked_while_the_counts_cannot_be_written(students, monkeypatch):
    checked = []
    monkeypatch.setattr('app.auth.check_password_hash',
                        lambda password_hash, password: checked.append(1) or True)
    with students.app_context():
        CoordinationState.__table__.drop(db.engine)

    for response in (_sign_in(students, 'victim'), _register(students, 'newcomer')):
        assert response.status_code == 503
        assert response.get_json()['success'] is False
        assert 'temporarily unavailable' in response.get_json()['error']
    assert checked == []
    with students.app_context():
        assert User.query.filter_by(login_id='newcomer').first() is None


def test_a_verified_sign_in_survives_a_failure_to_give_the_attempt_back(students, monkeypatch):
    def outage_during_check(password_hash, password):
        CoordinationState.__table__.drop(db.engine)
        return True

    monkeypatch.setattr('app.auth.check_password_hash', outage_during_check)

    assert _signed_in(_sign_in(students, 'victim'))


# Catches the old password opening a session that outlives the reset.
def test_a_reset_during_the_password_check_retires_the_session(students, monkeypatch):
    def reset_during_check(password_hash, password):
        with db.engine.begin() as conn:
            conn.execute(update(User.__table__).values(session_version=User.session_version + 1))
        return True

    monkeypatch.setattr('app.auth.check_password_hash', reset_during_check)
    client = students.test_client()
    client.post('/auth/login', json={'login_id': 'victim', 'password': PASSWORD})

    assert client.get('/auth/me').status_code == 401


# Catches a failed attempt holding one connection while it waits for another:
# a burst of them would leave every request without one.
def test_a_failed_attempt_needs_one_database_connection(tmp_path):
    app = create_app(testing=True, test_config={
        'SQLALCHEMY_DATABASE_URI': f"sqlite:///{tmp_path / 'one.db'}",
        'SQLALCHEMY_ENGINE_OPTIONS': {
            'poolclass': QueuePool, 'pool_size': 1, 'max_overflow': 0, 'pool_timeout': 1}})
    with app.app_context():
        db.create_all()
        db.session.add(StudentWhitelist(login_id='newcomer', sis_user_id=SIS))
        db.session.commit()

    for attempt in (_sign_in, _register):
        for _ in range(10):
            attempt(app, 'newcomer', 'wrong-guess')
        assert attempt(app, 'newcomer').status_code == 429


def test_a_class_behind_one_address_can_mistype(students):
    for number in range(30):
        assert _sign_in(students, f'student-{number}', 'typo').status_code == 200

    assert _signed_in(_sign_in(students, 'classmate'))


def test_sweeping_logins_from_one_address_is_stopped(students):
    for number in range(100):
        _sign_in(students, f'guess-{number}', 'wrong-guess')

    assert _sign_in(students, 'classmate').status_code == 429
    assert _signed_in(_sign_in(students, 'classmate', address=HOME))


def test_guessing_one_login_from_many_addresses_is_stopped(students):
    for host in range(5):
        for _ in range(10):
            _sign_in(students, 'victim', 'wrong-guess', address=f'192.0.2.{host + 1}')

    assert _sign_in(students, 'victim', address=HOME).status_code == 429
    assert _signed_in(_sign_in(students, 'classmate', address=HOME))


def test_successful_attempts_use_no_allowance(students):
    for _ in range(12):
        assert _signed_in(_sign_in(students, 'classmate'))
        assert _sign_in(students, 'gone').status_code == 403
    assert _signed_in(_register(students, 'newcomer'))

    with students.app_context():
        assert PasswordResetFailure.query.count() == 0


def test_each_form_has_its_own_allowance(students):
    for number in range(100):
        _sign_in(students, f'guess-{number}', 'wrong-guess')
    for _ in range(10):
        _sign_in(students, 'newcomer', 'wrong-guess', address=HOME)

    reset = students.test_client().post(
        '/auth/reset-password',
        json={'login_id': 'victim', 'sis_user_id': SIS, 'password': 'replacement-pass-2'},
        environ_base={'REMOTE_ADDR': CAMPUS})
    assert reset.get_json()['success'] is True
    assert _signed_in(_register(students, 'newcomer', address=HOME))


def test_registration_failures_are_indistinguishable(students):
    """Distinct messages let anyone test who is on the roster, whose ID they
    hold, and who has registered."""
    responses = [
        _register(students, 'stranger'),
        _register(students, 'newcomer', sis='100000002'),
        _register(students, 'classmate'),
        _register(students, 'classmate', sis='100000002'),
    ]

    assert {response.status_code for response in responses} == {200}
    assert len({response.get_data() for response in responses}) == 1
    assert responses[0].get_json()['success'] is False


# The limit must not reveal what the message hides: every kind counts alike.
@pytest.mark.parametrize('login_id, sis', [
    ('stranger', SIS), ('newcomer', '100000002'), ('classmate', SIS)])
def test_registration_guesses_are_limited_whatever_they_hit(students, login_id, sis):
    for _ in range(10):
        assert _register(students, login_id, sis).status_code == 200

    blocked = _register(students, login_id)
    assert blocked.status_code == 429
    assert blocked.get_json()['success'] is False
    if login_id == 'newcomer':
        assert _signed_in(_register(students, login_id, address=HOME))


@pytest.mark.parametrize('flask_env, hops, warned', [
    ('production', None, True), ('production', '0', True),
    ('production', '1', False), ('development', None, False)])
def test_production_without_a_trusted_proxy_warns_at_startup(
        monkeypatch, caplog, flask_env, hops, warned):
    """Behind a proxy, 0 makes every client share one address and one limit."""
    import app as app_package
    monkeypatch.setattr(importlib.import_module('app'), 'validate_config', lambda: None)
    monkeypatch.setattr(app_package.config, 'SQLALCHEMY_DATABASE_URI', 'sqlite://')
    monkeypatch.setattr(app_package.config, 'SQLALCHEMY_ENGINE_OPTIONS', {}, raising=False)
    monkeypatch.setenv('FLASK_ENV', flask_env)
    monkeypatch.setenv('SECRET_KEY', 'a3f1' * 16)
    if hops is None:
        monkeypatch.delenv('TRUSTED_PROXY_HOPS', raising=False)
    else:
        monkeypatch.setenv('TRUSTED_PROXY_HOPS', hops)

    with caplog.at_level('WARNING'):
        app_package.create_app(start_background_tasks=False, check_vlan_layout=False)

    assert any('TRUSTED_PROXY_HOPS' in record.getMessage()
               for record in caplog.records) is warned
