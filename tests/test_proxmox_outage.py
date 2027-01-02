"""What the portal does while Proxmox does not answer.

Only the network is replaced, on a virtual clock. Without a server, each
connection attempt costs its whole connect timeout and then fails, as it does
against a host that is powered off behind a firewall. A silent server accepts
the connection and then costs the whole read timeout. The proxmoxer client,
both kinds of login and the portal's own code run unchanged.
"""

import errno
import importlib
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import requests

from app import proxmox_service
from app.backends import proxmox as proxmox_backend
from app.backends import register_backend_factory
from app.models import AdminAlert, AlertOutbox, KothBox, KothGame, User, VMRecord, db
from tests.backends.fake_backend import FakeBackend
from tests.launches import chosen, destroy, extend, job_of, reason_of
from tests.test_tasks import _run_one_expiry_pass

# A page may wait this long for a server that does not answer.
PAGE_SECONDS = 15


LOGIN = {'ticket': 'ticket', 'CSRFPreventionToken': 'csrf'}
REFUSED = 'The lab server cannot be reached right now'
NO_ANSWER = 'no answer from the server it runs on'
TELL_STAFF = 'staff have to fix a problem first; please tell them'


class Network:
    """An HTTP transport in front of a Proxmox that `answers` some paths."""

    def __init__(self):
        self.waited = 0.0
        self.attempts = 0
        # Whether the server accepts connections it does not answer.
        self.accepts = False
        self.answers = {}
        self.requests = []
        # Raised instead of any answer or timeout.
        self.error = None

    def log_in(self):
        """Only the opening of a connection succeeds."""
        self.accepts = True
        self.answers = {'/version': {'version': '9'}, '/access/ticket': LOGIN}

    def monotonic(self):
        return self.waited

    def send(self, _adapter, request, timeout=None, **_kwargs):
        connect, read = timeout if isinstance(timeout, tuple) else (timeout, timeout)
        path = request.path_url.partition('?')[0].removeprefix('/api2/json')
        self.attempts += 1
        self.requests.append((request.method, path))
        if self.error is not None:
            raise self.error
        if path in self.answers:
            response = requests.Response()
            response.status_code = 200
            response.request = request
            response._content = json.dumps({'data': self.answers[path]}).encode()
            return response
        self.waited += read if self.accepts else connect
        failure = (requests.exceptions.ReadTimeout if self.accepts
                   else requests.exceptions.ConnectTimeout)
        raise failure(f'{request.url} timed out', request=request)


@pytest.fixture(params=['token', 'password'])
def outage(request, monkeypatch):
    token = request.param == 'token'
    monkeypatch.setattr(proxmox_service, 'PROXMOX_HOST', 'pve.example.test')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_USER', 'svc@pve')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_ID', 'portal' if token else '')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_SECRET', 'secret' if token else '')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_PASSWORD', 'password')
    network = Network()
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send',
                        lambda adapter, req, **kwargs: network.send(adapter, req, **kwargs))
    monkeypatch.setattr(proxmox_backend, 'time',
                        SimpleNamespace(monotonic=network.monotonic), raising=False)
    proxmox_service.reset_cluster_vm_index()
    yield network
    proxmox_service.reset_cluster_vm_index()


@pytest.fixture(params=['no server', 'silent server'])
def no_answer(request, outage):
    outage.accepts = request.param == 'silent server'
    return outage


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
            created_by_user_id=user.id, deployment_id='d' * 32,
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


def test_my_labs_lists_every_lab_and_names_the_outage(app, client, no_answer):
    _lab(app, client)

    [lab, *others] = client.get('/api/labs').get_json()['labs']

    assert no_answer.waited <= PAGE_SECONDS
    assert others == []
    assert [(host['name'], host['state']) for host in lab['hosts']] == [
        ('vm0', 'unknown'), ('vm1', 'unknown'), ('vm2', 'unknown')]
    assert [notice['kind'] for notice in lab['notices']] == ['unreachable']
    assert _live_records(app) == 3


def test_machine_details_come_from_the_record(app, client, no_answer):
    _lab(app, client, machines=1)

    answer = client.get('/api/vms/700').get_json()

    assert no_answer.waited <= PAGE_SECONDS
    assert answer['success'] is True
    assert (answer['vm']['name'], answer['vm']['status']) == ('student-student-vm0', 'unknown')


def test_destroy_fails_for_the_whole_lab_in_one_wait(app, client, no_answer):
    _lab(app, client)

    answer = destroy(client, 'homework').get_json()

    assert no_answer.waited <= PAGE_SECONDS
    assert reason_of(app, answer) == 'unreachable'
    assert NO_ANSWER in answer['error']
    assert 'pve.example.test' not in json.dumps(answer)
    assert _live_records(app) == 3


def test_extend_stands_after_one_wait(app, client, no_answer):
    ids = _lab(app, client)

    answer = extend(client, 'homework').get_json()

    assert no_answer.waited <= PAGE_SECONDS
    assert answer['success'] is True
    with app.app_context():
        assert all(db.session.get(VMRecord, record_id).expires_at
                   > datetime.now() + timedelta(minutes=40) for record_id in ids)


def test_bulk_destroy_keeps_every_record_after_one_wait(app, client, no_answer):
    ids = _lab(app, client, admin=True)

    answer = client.post('/admin/bulk-destroy', json=chosen(app, *ids)).get_json()

    assert no_answer.waited <= PAGE_SECONDS
    assert reason_of(app, answer) == 'unreachable'
    assert job_of(app, answer).detail.count('VM 70') == 3
    assert _live_records(app) == 3


def test_node_resources_report_the_outage_instead_of_an_empty_cluster(app, client, no_answer):
    _lab(app, client, admin=True)

    answer = client.get('/nodes/resources').get_json()

    assert no_answer.waited <= PAGE_SECONDS
    assert answer['success'] is False


def test_refreshing_koth_addresses_reports_the_outage(app, client, no_answer):
    _lab(app, client, admin=True)
    with app.app_context():
        game = KothGame(name='game', deployment_group_name='arena',
                        entry_vlan_tag=550, internal_vlan_tag=551, status='active')
        db.session.add(game)
        db.session.flush()
        db.session.add_all([
            KothBox(game_id=game.id, vm_record_id=record.id, name=record.vm_name,
                    ips=[], services=[]) for record in VMRecord.query.all()])
        db.session.commit()
        game_id = game.id

    response = client.post(f'/koth/api/games/{game_id}/refresh-ips')

    assert no_answer.waited <= PAGE_SECONDS
    assert response.status_code == 503
    assert REFUSED in response.get_json()['error']


def test_an_outage_is_not_a_failed_delete(app, no_answer):
    ids = _lab(app, None, expired=True)

    for _ in range(6):
        _run_one_expiry_pass(app)
        # The next pass is a minute later, past every retry backoff.
        no_answer.waited += 60
        with app.app_context():
            VMRecord.query.update({'deletion_last_attempt_at': None})
            db.session.commit()

    with app.app_context():
        records = [db.session.get(VMRecord, record_id) for record_id in ids]
        assert [record.destroyed for record in records] == [False] * 3
        assert [record.deletion_retry_count for record in records] == [0] * 3
        assert AlertOutbox.query.count() == 0
        assert AdminAlert.query.count() == 0


def test_my_labs_stops_asking_a_server_that_goes_silent(app, client, outage):
    """The connection opens, and nothing after it is answered."""
    _lab(app, client, machines=5)
    outage.log_in()

    [lab, *others] = client.get('/api/labs').get_json()['labs']

    assert outage.waited <= PAGE_SECONDS
    assert others == [] and len(lab['hosts']) == 5
    assert [notice['kind'] for notice in lab['notices']] == ['unreachable']


def test_an_outage_during_the_expiry_pass_is_not_a_failed_delete(app, outage, monkeypatch):
    ids = _lab(app, None, machines=5, expired=True)
    outage.log_in()
    monkeypatch.setattr(importlib.import_module('app.config'), 'ENABLED_BACKENDS',
                        ('proxmox', 'aws'))
    cloud = FakeBackend('aws')
    register_backend_factory('aws', lambda: cloud)
    with app.app_context():
        # Listed last, so it is due after Proxmox stopped answering.
        record = VMRecord(
            vmid=900, vm_name='cloud', vm_type='instance', node='zone', backend='aws',
            provider_id='i-900', template_name='cloud/vm', student_name='student',
            expires_at=datetime.now() - timedelta(minutes=5))
        db.session.add(record)
        db.session.commit()
        cloud_id = record.id
        assert cloud_id > max(ids)

    for _ in range(6):
        reads = outage.requests.count(('GET', '/cluster/resources'))
        _run_one_expiry_pass(app)
        assert outage.requests.count(('GET', '/cluster/resources')) == reads + 1
        outage.waited += 60

    with app.app_context():
        records = [db.session.get(VMRecord, record_id) for record_id in ids]
        assert [record.deletion_retry_count for record in records] == [0] * 5
        assert [record.destroyed for record in records] == [False] * 5
        assert db.session.get(VMRecord, cloud_id) is None
        assert AlertOutbox.query.count() == 0


def test_one_silent_node_counts_and_does_not_stop_the_expiry_pass(app, outage):
    """Proxmox answers for the cluster; the machine's node does not."""
    first, second = _lab(app, None, machines=2, expired=True)
    outage.log_in()
    outage.answers['/cluster/resources'] = [
        {'vmid': 700, 'name': 'student-student-vm0', 'node': 'pve', 'type': 'qemu',
         'status': 'running'}]
    outage.answers['/access/permissions'] = {'/vms/701': {'VM.Audit': 1}}

    _run_one_expiry_pass(app)

    with app.app_context():
        assert db.session.get(VMRecord, first).deletion_retry_count == 1
        assert db.session.get(VMRecord, second) is None


@pytest.mark.parametrize('error, told', [
    (requests.exceptions.SSLError(
        'https://pve.example.test:8006/ CERTIFICATE_VERIFY_FAILED password=password'), TELL_STAFF),
    (requests.exceptions.ConnectionError('https://pve.example.test:8006/ password=password'),
     NO_ANSWER),
    (RuntimeError(
        "Couldn't authenticate user: svc@pve to https://pve.example.test:8006/ password"),
     TELL_STAFF),
], ids=['certificate', 'connection', 'login'])
def test_no_connection_failure_tells_students_about_the_server(
        app, client, outage, caplog, error, told):
    _lab(app, client, machines=1)
    outage.error = error

    text = destroy(client, 'homework').get_data(as_text=True)

    assert told in text
    assert 'example.test' not in text and 'svc@pve' not in text
    logged = [record.getMessage() for record in caplog.records
              if record.name == 'app.proxmox_service']
    assert any('https://pve.example.test:8006/' in line for line in logged)
    assert not any('=password' in line for line in logged)


# ---- the memory of a timeout ----------------------------------------------


def _attempts(backend, outage):
    before = outage.attempts
    with pytest.raises(proxmox_service.ProxmoxConnectionError):
        with backend.session():
            pytest.fail('a session opened without a server')
    return outage.attempts - before


def test_the_server_is_asked_again_soon_after_a_timeout(no_answer):
    backend = proxmox_backend.ProxmoxBackend()

    assert _attempts(backend, no_answer) == 1
    assert _attempts(backend, no_answer) == 0
    no_answer.waited += proxmox_backend.TIMEOUT_MEMORY_SECONDS
    assert _attempts(backend, no_answer) == 1


@pytest.fixture
def connects(monkeypatch):
    """A backend whose connects run the queued steps on a virtual clock."""
    clock = SimpleNamespace(now=100.0, steps=[])
    monkeypatch.setattr(proxmox_backend, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(proxmox_service, 'get_proxmox_connection', lambda: clock.steps.pop(0)())
    clock.backend = proxmox_backend.ProxmoxBackend()

    def fails_after(seconds, error):
        def step():
            clock.now += seconds
            raise error
        return step

    clock.fails_after = fails_after
    return clock


@pytest.mark.parametrize('seconds, error', [
    # Proxmox delays the answer to a wrong password by a few seconds.
    (3, proxmox_service.ProxmoxConnectionError(status_code=401)),
    # A restarting API refuses connections.
    (0, proxmox_service.ProxmoxUnreachable(timed_out=False)),
])
def test_an_answer_is_not_remembered_as_a_timeout(connects, seconds, error):
    connection = object()
    connects.steps = [connects.fails_after(seconds, error), lambda: connection]

    with pytest.raises(proxmox_service.ProxmoxConnectionError):
        connects.backend.connect()

    assert connects.backend.connect() is connection


def test_a_newer_answer_outweighs_an_older_timeout(connects):
    first, second = object(), object()

    def times_out_while_another_connect_succeeds():
        connects.now += 5
        assert connects.backend.connect() is first
        connects.now += 5
        raise proxmox_service.ProxmoxUnreachable(timed_out=True)

    connects.steps = [times_out_while_another_connect_succeeds, lambda: first, lambda: second]
    with pytest.raises(proxmox_service.ProxmoxUnreachable):
        connects.backend.connect()

    assert connects.backend.connect() is second


def test_one_caller_asks_again_when_the_memory_ends(connects):
    connection = object()

    def answers_while_another_caller_arrives():
        connects.now += 5
        with pytest.raises(proxmox_service.ProxmoxUnreachable):
            connects.backend.connect()
        return connection

    connects.steps = [
        connects.fails_after(10, proxmox_service.ProxmoxUnreachable(timed_out=True)),
        answers_while_another_caller_arrives, lambda: connection]
    with pytest.raises(proxmox_service.ProxmoxUnreachable):
        connects.backend.connect()
    connects.now += proxmox_backend.TIMEOUT_MEMORY_SECONDS

    assert connects.backend.connect() is connection
    assert connects.backend.connect() is connection
    assert connects.steps == []


@pytest.mark.parametrize('number, timed_out', [
    (errno.EHOSTUNREACH, True), (errno.ETIMEDOUT, True), (errno.ECONNREFUSED, False)])
def test_the_kernels_own_timeouts_count_as_timeouts(monkeypatch, number, timed_out):
    def connect(*_args, **_kwargs):
        raise OSError(number, 'no connection')

    monkeypatch.setattr(proxmox_service, 'PROXMOX_HOST', '192.0.2.1')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_ID', '')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_SECRET', '')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_PASSWORD', 'password')
    monkeypatch.setattr('urllib3.util.connection.create_connection', connect)

    with pytest.raises(proxmox_service.ProxmoxUnreachable) as caught:
        proxmox_service.get_proxmox_connection()

    assert caught.value.timed_out is timed_out


@pytest.mark.parametrize('token', [True, False])
def test_each_kind_of_call_has_its_own_deadline(monkeypatch, token):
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
    proxmox.nodes('pve').qemu(701).config.get()

    assert timeouts['POST', 'clone'] == timeouts['DELETE', '701'] == (10, 300)
    assert timeouts['GET', 'config'] == (10, 15)
    login = ('GET', 'version') if token else ('POST', 'ticket')
    assert timeouts[login] == (10, 10)

    proxmox_service.get_proxmox_connection(timeout=5).nodes('pve').qemu(701).config.get()
    assert timeouts[login] == timeouts['GET', 'config'] == (5, 5)
