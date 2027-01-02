"""Lab assignment names are compared exactly, on MySQL.

MySQL's default collations ignore case, so a query that lets the database
compare or deduplicate assignment names can treat 'EXAM' and 'Exam' as one
name and report the restricted lab as unrestricted. SQLite compares them
exactly, so this can only be shown on MySQL. Skipped unless
KOTH_TEST_MYSQL_URL names a disposable MySQL 8 server account allowed to
create and drop databases, e.g.

    KOTH_TEST_MYSQL_URL=mysql+pymysql://root:<pw>@127.0.0.1:3407/ \
        python -m pytest tests/test_lab_access_mysql.py
"""

import os
import threading
import uuid

import pytest
import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

SERVER_URL = os.getenv('KOTH_TEST_MYSQL_URL')
pytestmark = pytest.mark.skipif(
    not SERVER_URL, reason='KOTH_TEST_MYSQL_URL not set (needs a disposable MySQL 8 server)')

CATALOG = {'deployment_groups': [{
    'display_name': 'Exam', 'enabled': True, 'uptime_minutes': 60,
    'templates': [{'name': 'box', 'type': 'qemu', 'entry_point': True,
                   'template_locations': {'node1': 9001}}],
}]}


@pytest.fixture
def mysql_url():
    name = 'access_test_' + uuid.uuid4().hex[:12]
    server = create_engine(SERVER_URL)
    with server.begin() as conn:
        conn.execute(text(f'CREATE DATABASE {name}'))
    try:
        yield make_url(SERVER_URL).set(database=name).render_as_string(hide_password=False)
    finally:
        with server.begin() as conn:
            conn.execute(text(f'DROP DATABASE {name}'))
        server.dispose()


# Catches a restricted lab looking unrestricted because another assignment
# row differs from its name only in case: 'Exam' is assigned to one student,
# so a third student must neither see nor deploy it.
def test_restriction_survives_case_variant_assignment(mysql_url, tmp_path, monkeypatch):
    from app import create_app
    from app.models import StudentLabAssignment, User, db
    from app.routes import vm_creation

    catalog_path = tmp_path / 'templates.yaml'
    catalog_path.write_text(yaml.safe_dump(CATALOG), encoding='utf-8')
    monkeypatch.setattr('app.template_manager.TEMPLATES_FILE', str(catalog_path))
    deploys = []
    monkeypatch.setattr(vm_creation, 'deploy_bundle',
                        lambda **kwargs: deploys.append(kwargs) or [])

    app = create_app(testing=True, test_config={'SQLALCHEMY_DATABASE_URI': mysql_url})
    with app.app_context():
        db.create_all()
        users = {}
        for index, login in enumerate(('stale', 'assigned', 'other'), start=1):
            users[login] = User(login_id=login, entry_vlan_tag=100 + index,
                                internal_vlan_tag=200 + index, session_version=1)
            users[login].set_password('Correct-Horse-9')
        db.session.add_all(users.values())
        db.session.commit()
        # The case variant is written first, so a deduplicating query that
        # keeps the first row it meets reports only 'EXAM'.
        db.session.add(StudentLabAssignment(user_id=users['stale'].id,
                                            deployment_group_name='EXAM'))
        db.session.commit()
        db.session.add(StudentLabAssignment(user_id=users['assigned'].id,
                                            deployment_group_name='Exam'))
        db.session.commit()
        other_id = users['other'].id

    try:
        client = app.test_client()
        with client.session_transaction() as session:
            session['user_id'] = other_id
            session['session_version'] = 1
        listed = client.get('/templates').get_json()['deployment_groups']
        assert [group['display_name'] for group in listed] == []
        response = client.post('/create', data={'deployment_group': 'Exam'})
        assert response.status_code == 403
        assert response.get_json() == {'success': False,
                                       'error': 'This lab is not available to you.'}
        assert deploys == []
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()


def _portal_with_staff(mysql_url, *logins):
    """A portal on the MySQL database, these students, and a client signed in as staff."""
    from app import create_app
    from app.models import User, db

    app = create_app(testing=True, test_config={'SQLALCHEMY_DATABASE_URI': mysql_url})
    with app.app_context():
        db.create_all()
        for login in ('staff', *logins):
            user = User(login_id=login, is_admin=login == 'staff', session_version=1)
            user.set_password('Correct-Horse-9')
            db.session.add(user)
        db.session.commit()
        staff_id = User.query.filter_by(login_id='staff').one().id
    client = app.test_client()
    with client.session_transaction() as session:
        session['user_id'] = staff_id
        session['session_version'] = 1
    return app, client


def _choose(app, login, lab):
    from app.models import StudentLabAssignment, User, db

    with app.app_context():
        user = User.query.filter_by(login_id=login).one()
        db.session.add(StudentLabAssignment(user_id=user.id, deployment_group_name=lab))
        db.session.commit()


def _chosen(app):
    from app.models import StudentLabAssignment

    with app.app_context():
        return sorted((one.deployment_group_name, one.user.login_id)
                      for one in StudentLabAssignment.query)


def _close(app):
    from app.models import db

    with app.app_context():
        db.session.remove()
        db.engine.dispose()


# Catches replacing the list of one lab changing the list of a lab whose name
# differs only in case, which MySQL's collation takes for the same name.
def test_replacing_a_list_leaves_a_case_variant_alone(mysql_url):
    app, client = _portal_with_staff(mysql_url, 'alice', 'bob')
    try:
        _choose(app, 'alice', 'Pivot')
        _choose(app, 'bob', 'pivot')

        # The database cannot hold bob under both names; he is named.
        refused = client.put('/admin/assignments/lab', json={
            'lab': 'Pivot', 'expected': ['alice'], 'assigned': ['alice', 'bob']})
        assert refused.status_code == 400
        assert refused.get_json()['error'] == 'bob: conflicts with another lab name in the database'

        opened = client.put('/admin/assignments/lab', json={
            'lab': 'Pivot', 'expected': ['alice'], 'assigned': [], 'open_to_everyone': True})
        assert opened.status_code == 200
        assert _chosen(app) == [('pivot', 'bob')]
    finally:
        _close(app)


# Catches two gunicorn workers changing one lab at a time: the second must wait
# for the first and then see what it has saved, not what there was before.
def test_a_change_waits_for_the_one_in_progress(mysql_url):
    from app import coordination

    app, client = _portal_with_staff(mysql_url, 'alice', 'bob')
    other_worker = create_engine(mysql_url)
    try:
        _choose(app, 'alice', 'Pivot')
        _choose(app, 'bob', 'Pivot')
        # The lock row exists once a change has been made.
        assert client.put('/admin/assignments/lab', json={
            'lab': 'Other', 'expected': [], 'assigned': ['alice']}).status_code == 200

        answers = []

        def keep_bob():
            answers.append(client.put('/admin/assignments/lab', json={
                'lab': 'Pivot', 'expected': ['alice', 'bob'], 'assigned': ['bob']}))

        with other_worker.begin() as conn:
            conn.execute(text('SELECT name FROM coordination_state WHERE name = :name FOR UPDATE'),
                         {'name': coordination.LAB_ASSIGNMENTS})
            thread = threading.Thread(target=keep_bob)
            thread.start()
            thread.join(timeout=2)
            assert thread.is_alive() and not answers
            conn.execute(text(
                "DELETE FROM student_lab_assignments WHERE deployment_group_name = 'Pivot' "
                "AND user_id = (SELECT id FROM users WHERE login_id = 'bob')"))
        thread.join(timeout=30)

        assert [answer.status_code for answer in answers] == [409]
        assert answers[0].get_json()['assigned'] == ['alice']
        assert ('Pivot', 'alice') in _chosen(app)
    finally:
        other_worker.dispose()
        _close(app)
