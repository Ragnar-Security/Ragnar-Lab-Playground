"""A portal of its own for browser tests: the real application with an empty
database, served from the test process.

Tests that change accounts, games or settings use it instead of the shared test
stack. Import the fixtures into a test module:

    from tests.integration.live_portal import no_test_stack, portal

serving() serves an application that a test has prepared itself.
"""

import threading
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
from werkzeug.serving import make_server

from app.models import StudentGroup, StudentGroupMember, StudentWhitelist, User, VMRecord, db

STAFF = ('staff', 'staff-pass-1')
STUDENT = ('student01', 'student-pass-1')


class Portal:
    """A running portal: its address, and what a test prepares in it."""

    def __init__(self, app, url):
        self.app = app
        self.url = url

    def account(self, login, password, **values):
        with self.app.app_context():
            user = User(login_id=login, session_version=1, **values)
            user.set_password(password)
            db.session.add(user)
            db.session.commit()
            return user.id

    def roster(self, login, sis_user_id):
        with self.app.app_context():
            db.session.add(StudentWhitelist(login_id=login, sis_user_id=sis_user_id, full_name=login))
            db.session.commit()

    def group(self, slug, display_name=None, members=(), machines=0, vlan=350):
        """A group with the accounts `members` and `machines` running ones."""
        with self.app.app_context():
            group = StudentGroup(name=slug, display_name=display_name or slug,
                                 entry_vlan_tag=vlan, internal_vlan_tag=vlan + 100)
            db.session.add(group)
            db.session.flush()
            for login in members:
                user = User.query.filter_by(login_id=login).one()
                db.session.add(StudentGroupMember(group_id=group.id, user_id=user.id))
            for number in range(machines):
                db.session.add(VMRecord(
                    vmid=vlan * 100 + number, vm_name=f'group-{slug}-{number}', vm_type='qemu',
                    node='node1', template_name='lab/attacker', student_name=slug,
                    owner_group_id=group.id, created_by_user_id=User.query.first().id,
                    expires_at=datetime.now() + timedelta(days=1)))
            db.session.commit()
            return group.id

    def machine(self, record_id, owner, template='Pivot Lab/attacker', **values):
        """A running machine with the number `record_id`."""
        with self.app.app_context():
            db.session.add(VMRecord(
                id=record_id, vmid=9000 + record_id, vm_name=f'student-{owner}-{record_id}',
                vm_type='qemu', node='node1', template_name=template, student_name=owner,
                created_by_user_id=User.query.first().id,
                expires_at=datetime.now() + timedelta(hours=5), **values))
            db.session.commit()

    def sign_in(self, page, account=STAFF):
        login, password = account
        answer = page.context.request.post(f'{self.url}/auth/login',
                                           form={'login_id': login, 'password': password})
        assert answer.json()['success'], answer.text()

    def open(self, page, path, account=STAFF):
        """Sign in as `account` and open the page at `path`."""
        self.sign_in(page, account)
        page.goto(self.url + path)


@contextmanager
def serving(app):
    """Serve `app` from this process, over HTTP. Yields its address."""
    app.config['SESSION_COOKIE_SECURE'] = False
    server = make_server('127.0.0.1', 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}'
    finally:
        server.shutdown()
        thread.join()


@pytest.fixture(name='ensure_server')
def no_test_stack():
    """Replaces the check for the shared test stack in conftest.py."""


@pytest.fixture
def portal(app):
    app.config.update(SELF_SERVICE_PASSWORD_RESET=True, SITE_NAME='Lab Playground')
    with serving(app) as url:
        running = Portal(app, url)
        running.account(*STAFF, is_admin=True)
        running.account(*STUDENT, full_name='Sam Sample')
        yield running
