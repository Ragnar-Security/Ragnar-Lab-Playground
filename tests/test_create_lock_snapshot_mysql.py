"""/create decides its slot on rows read after the deploy lock, on MySQL.

MySQL's REPEATABLE READ keeps a transaction's first snapshot, so a request
that read rows before waiting would keep deciding from them after it got the
lock. SQLite has no such snapshot, so this can only be shown on MySQL.
Skipped unless KOTH_TEST_MYSQL_URL names a disposable MySQL 8 server account
allowed to create and drop databases, e.g.

    KOTH_TEST_MYSQL_URL=mysql+pymysql://root:<pw>@127.0.0.1:3407/ \
        python -m pytest tests/test_create_lock_snapshot_mysql.py
"""

import os
import uuid
from datetime import datetime, timedelta

import pytest
import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

SERVER_URL = os.getenv('KOTH_TEST_MYSQL_URL')
pytestmark = pytest.mark.skipif(
    not SERVER_URL, reason='KOTH_TEST_MYSQL_URL not set (needs a disposable MySQL 8 server)')

CATALOG = {'deployment_groups': [{
    'display_name': 'Ordinary Lab', 'enabled': True, 'group_mode': True,
    'uptime_minutes': 60,
    'templates': [{'name': 'entry', 'type': 'qemu', 'entry_point': True,
                   'template_locations': {'node1': 9001}}],
}]}


@pytest.fixture
def mysql_url():
    name = 'lock_test_' + uuid.uuid4().hex[:12]
    server = create_engine(SERVER_URL)
    with server.begin() as conn:
        conn.execute(text(f'CREATE DATABASE {name}'))
    try:
        yield make_url(SERVER_URL).set(database=name).render_as_string(hide_password=False)
    finally:
        with server.begin() as conn:
            conn.execute(text(f'DROP DATABASE {name}'))
        server.dispose()


# Catches /create keeping the snapshot it read before waiting for the lock:
# request A has read the empty slot, B commits a deployment into it, and A,
# acquiring the lock only afterwards, must see B's row and refuse.
def test_delayed_acquire_sees_committed_competitor(mysql_url, tmp_path, monkeypatch):
    from app import create_app
    from tests.test_network_protection import record_verified_protection
    from app.backends import register_backend_factory, reset_backends_for_tests
    from app.backends.proxmox import ProxmoxBackend
    from app.models import StudentGroup, StudentGroupMember, User, VMRecord, db
    from app.routes import vm_creation
    from tests.test_live_contract_guards import FakeProxmox

    catalog_path = tmp_path / 'templates.yaml'
    catalog_path.write_text(yaml.safe_dump(CATALOG), encoding='utf-8')
    monkeypatch.setattr('app.template_manager.TEMPLATES_FILE', str(catalog_path))
    fake = FakeProxmox([{'vmid': 9001, 'name': 'lab-template', 'template': 1}])
    reset_backends_for_tests()
    register_backend_factory('proxmox', lambda: ProxmoxBackend(client=fake))
    monkeypatch.setattr('app.proxmox_service.ProxmoxAPI', lambda *args, **kwargs: fake)

    app = create_app(testing=True, test_config={'SQLALCHEMY_DATABASE_URI': mysql_url})
    competitor = create_engine(mysql_url)
    try:
        with app.app_context():
            db.create_all()
            member = User(login_id='member', entry_vlan_tag=101,
                          internal_vlan_tag=201, session_version=1)
            member.set_password('Correct-Horse-9')
            group = StudentGroup(name='team-a', display_name='Team A',
                                 entry_vlan_tag=300, internal_vlan_tag=400)
            db.session.add_all([member, group])
            db.session.commit()
            db.session.add(StudentGroupMember(group_id=group.id, user_id=member.id))
            db.session.commit()
            record_verified_protection([400])
            member_id, group_id = member.id, group.id

        def competitor_commits():
            now = datetime.now()
            with competitor.begin() as conn:
                conn.execute(VMRecord.__table__.insert().values(
                    vmid=870, vm_name='group-team-a-entry', vm_type='qemu',
                    node='node1', template_name='Ordinary Lab/entry',
                    student_name='team-a', owner_group_id=group_id,
                    created_at=now, expires_at=now + timedelta(hours=1),
                    destroyed=False, is_entry_point=True, backend='proxmox',
                    staff_managed=False, deletion_retry_count=0,
                    deletion_alert_sent=False))

        real_acquire = vm_creation._acquire_deploy_lock

        def delayed_acquire(prefix):
            competitor_commits()
            return real_acquire(prefix)

        deploys = []
        monkeypatch.setattr(vm_creation, '_acquire_deploy_lock', delayed_acquire)
        monkeypatch.setattr(vm_creation, 'deploy_bundle',
                            lambda **kwargs: deploys.append(kwargs) or [])

        client = app.test_client()
        with client.session_transaction() as session:
            session['user_id'] = member_id
            session['session_version'] = 1
        body = client.post('/create', data={'deployment_group': 'Ordinary Lab'}).get_json()

        assert body['success'] is False, body
        assert 'already has an active deployment' in body['error']
        assert deploys == []
        with app.app_context():
            assert [record.vmid for record in VMRecord.query.all()] == [870]
            db.session.remove()
            db.engine.dispose()
    finally:
        competitor.dispose()
        reset_backends_for_tests()
