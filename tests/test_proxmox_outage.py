"""What the portal does while Proxmox drops every packet.

Only the network is replaced: each connection attempt costs its whole connect
timeout on a virtual clock and then fails, as it does against a server that is
powered off behind a firewall. The proxmoxer client, both kinds of login and
the portal's own code run unchanged.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import requests

from app import proxmox_service
from app.backends import proxmox as proxmox_backend
from app.models import AdminAlert, AlertOutbox, User, VMRecord, db
from tests.test_tasks import _run_one_expiry_pass

# A page may wait this long for a server that does not answer.
PAGE_SECONDS = 15


class DroppedPackets:
    """An HTTP transport whose server never answers."""

    def __init__(self):
        self.waited = 0.0
        self.attempts = 0

    def monotonic(self):
        return self.waited

    def send(self, _adapter, request, timeout=None, **_kwargs):
        connect = timeout[0] if isinstance(timeout, tuple) else timeout
        self.attempts += 1
        self.waited += connect
        raise requests.exceptions.ConnectTimeout(
            f'{request.url} timed out after {connect} s', request=request)


@pytest.fixture(params=['token', 'password'])
def outage(request, monkeypatch):
    token = request.param == 'token'
    monkeypatch.setattr(proxmox_service, 'PROXMOX_HOST', 'pve.example.test')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_USER', 'svc@pve')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_ID', 'portal' if token else '')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_SECRET', 'secret' if token else '')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_PASSWORD', 'password')
    network = DroppedPackets()
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send',
                        lambda adapter, req, **kwargs: network.send(adapter, req, **kwargs))
    monkeypatch.setattr(proxmox_backend, 'time',
                        SimpleNamespace(monotonic=network.monotonic), raising=False)
    proxmox_service.reset_cluster_vm_index()
    yield network
    proxmox_service.reset_cluster_vm_index()


def _lab(app, client, *, machines=3, admin=False, expired=False):
    """Sign in as the owner of a lab of `machines`; return the record ids."""
    with app.app_context():
        user = User(login_id='student', full_name='Student', is_admin=admin)
        user.set_password('studentpass')
        db.session.add(user)
        db.session.flush()
        records = [VMRecord(
            vmid=700 + index, vm_name=f'student-student-vm{index}', vm_type='qemu',
            node='pve', template_name=f'homework/vm{index}', student_name='student',
            created_by_user_id=user.id,
            expires_at=datetime.now() + timedelta(minutes=-5 if expired else 30),
        ) for index in range(machines)]
        db.session.add_all(records)
        db.session.commit()
        ids = [record.id for record in records]
    if client is not None:
        response = client.post('/auth/login', data={
            'login_id': 'student', 'password': 'studentpass'})
        assert response.status_code == 200
    return ids


def _live_records(app):
    with app.app_context():
        return VMRecord.query.filter_by(destroyed=False).count()


def test_my_labs_lists_every_lab_and_names_the_outage(app, client, outage):
    _lab(app, client)

    answer = client.get('/list').get_json()

    assert outage.waited <= PAGE_SECONDS
    (card,) = answer['students'][0]['deployment_groups']
    assert [vm['vmid'] for vm in card['vms']] == [700, 701, 702]
    assert {vm['status'] for vm in card['vms']} == {'unknown'}
    assert card['unreachable'] == 'The lab server'
    assert _live_records(app) == 3


def test_machine_details_come_from_the_record(app, client, outage):
    _lab(app, client, machines=1)

    answer = client.get('/api/vms/700').get_json()

    assert outage.waited <= PAGE_SECONDS
    assert answer['success'] is True
    assert (answer['vm']['name'], answer['vm']['status']) == ('student-student-vm0', 'unknown')


def test_destroy_fails_for_the_whole_lab_in_one_wait(app, client, outage):
    _lab(app, client)

    answer = client.post('/destroy', data={'deployment_group': 'homework'}).get_json()

    assert outage.waited <= PAGE_SECONDS
    assert answer['success'] is False
    assert answer['failed_count'] == 3
    assert 'the server does not answer' in answer['error']
    assert 'pve.example.test' not in answer['error']
    assert _live_records(app) == 3


def test_extend_stands_after_one_wait(app, client, outage):
    ids = _lab(app, client)

    answer = client.post('/extend', data={'deployment_group': 'homework'}).get_json()

    assert outage.waited <= PAGE_SECONDS
    assert answer['success'] is True
    with app.app_context():
        assert all(db.session.get(VMRecord, record_id).expires_at
                   > datetime.now() + timedelta(minutes=40) for record_id in ids)


def test_bulk_destroy_keeps_every_record_after_one_wait(app, client, outage):
    ids = _lab(app, client, admin=True)

    answer = client.post('/admin/bulk-destroy', json={'vm_ids': ids}).get_json()

    assert outage.waited <= PAGE_SECONDS
    assert answer['destroyed'] == 0 and len(answer['errors']) == 3
    assert _live_records(app) == 3


def test_node_resources_report_the_outage_instead_of_an_empty_cluster(app, client, outage):
    _lab(app, client, admin=True)

    answer = client.get('/nodes/resources').get_json()

    assert outage.waited <= PAGE_SECONDS
    assert answer['success'] is False


def test_an_outage_is_not_a_failed_delete(app, outage):
    ids = _lab(app, None, expired=True)

    for _ in range(6):
        _run_one_expiry_pass(app)
        # The next pass is a minute later, past every retry backoff.
        outage.waited += 60
        with app.app_context():
            VMRecord.query.update({'deletion_last_attempt_at': None})
            db.session.commit()

    with app.app_context():
        records = [db.session.get(VMRecord, record_id) for record_id in ids]
        assert [record.destroyed for record in records] == [False] * 3
        assert [record.deletion_retry_count for record in records] == [0] * 3
        assert AlertOutbox.query.count() == 0
        assert AdminAlert.query.count() == 0


def test_the_server_is_asked_again_soon_after_a_timeout(outage):
    backend = proxmox_backend.ProxmoxBackend()

    def attempts():
        before = outage.attempts
        with pytest.raises(proxmox_service.ProxmoxConnectionError):
            with backend.session():
                pytest.fail('a session opened without a server')
        return outage.attempts - before

    assert attempts() == 1
    assert attempts() == 0
    outage.waited += proxmox_backend.TIMEOUT_MEMORY_SECONDS
    assert attempts() == 1


def test_a_quick_refusal_is_asked_again_at_once(monkeypatch):
    """A restarting API refuses connections for a second or two."""
    backend = proxmox_backend.ProxmoxBackend()
    connection = object()
    answers = iter([proxmox_service.ProxmoxConnectionError('refused'), connection])

    def connect():
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(proxmox_service, 'get_proxmox_connection', connect)
    with pytest.raises(proxmox_service.ProxmoxConnectionError):
        backend.connect()
    assert backend.connect() is connection


@pytest.mark.parametrize('token', [True, False])
def test_long_calls_keep_their_read_timeout(monkeypatch, token):
    monkeypatch.setattr(proxmox_service, 'PROXMOX_HOST', 'pve.example.test')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_ID', 'portal' if token else '')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_SECRET', 'secret' if token else '')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_PASSWORD', 'password')
    timeouts = {}

    def answer(_adapter, request, timeout=None, **_kwargs):
        timeouts[request.method, request.path_url.rpartition('/')[2]] = timeout
        response = requests.Response()
        response.status_code = 200
        response.url = request.url
        response.request = request
        response._content = b'{"data": {"ticket": "t", "CSRFPreventionToken": "c"}}'
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', answer)
    proxmox = proxmox_service.get_proxmox_connection()
    proxmox.nodes('pve').qemu(700).clone.post(newid=701)
    proxmox.nodes('pve').qemu(701).delete()

    assert timeouts['POST', 'clone'] == timeouts['DELETE', '701'] == (10, 300)


class SilentAfterLogin(DroppedPackets):
    """Proxmox answers the login and the first reads, then nothing any more."""

    def __init__(self):
        super().__init__()
        self.silent = False

    def send(self, _adapter, request, timeout=None, **_kwargs):
        if self.silent or not request.path_url.endswith(('/version', '/access/ticket')):
            self.silent = True
            self.attempts += 1
            self.waited += timeout[1] if isinstance(timeout, tuple) else timeout
            raise requests.exceptions.ReadTimeout('no answer', request=request)
        response = requests.Response()
        response.status_code = 200
        response.url = request.url
        response.request = request
        response._content = b'{"data": {"ticket": "t", "CSRFPreventionToken": "c"}}'
        return response


def test_a_server_that_goes_silent_holds_the_pass_for_one_machine_only(
        app, outage, monkeypatch):
    ids = _lab(app, None, machines=8, expired=True)
    network = SilentAfterLogin()
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send',
                        lambda adapter, req, **kwargs: network.send(adapter, req, **kwargs))

    _run_one_expiry_pass(app)

    assert network.waited <= 60
    with app.app_context():
        assert [db.session.get(VMRecord, record_id).deletion_retry_count
                for record_id in ids] == [0] * 8
        assert AlertOutbox.query.count() == 0
