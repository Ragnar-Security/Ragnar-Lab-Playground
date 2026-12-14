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
