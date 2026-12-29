"""The circuit breaker: an outage is found with short probes, shared by every
worker, told apart from a refusal, and announced once."""

import importlib
import threading
from datetime import datetime, timedelta

import botocore.exceptions as boto_errors
import pytest
import requests
from proxmoxer.core import AuthenticationError, ResourceException

from app import backend_health, coordination, network_protection, proxmox_service, tasks
from app.backends import register_backend_factory
from app.backends.aws import AWSBackend
from app.backends.base import PROBE_TIMEOUT_SECONDS, BackendError, BackendUnreachable
from app.backends.gcp import GCPBackend
from app.backends.proxmox import ProxmoxBackend
from app.models import (
    AdminAlert, AlertOutbox, BackendHealth, NodeMemoryReservation, ProtectedVlanVerification,
    VMRecord, db,
)
from tests.backends.fake_backend import FakeBackend

config = importlib.import_module('app.config')


@pytest.fixture
def clock(monkeypatch):
    now = {'now': 1_000_000.0}
    for module in (coordination, network_protection):
        monkeypatch.setattr(module, 'lease_clock', lambda: now['now'])
    return now


@pytest.fixture
def cloud(app, clock, monkeypatch):
    """An enabled 'proxmox' and 'aws', both fakes."""
    monkeypatch.setattr(config, 'ENABLED_BACKENDS', ('proxmox', 'aws'))
    backends = {name: FakeBackend(name) for name in ('proxmox', 'aws')}
    for name, backend in backends.items():
        register_backend_factory(name, lambda backend=backend: backend)
    with app.app_context():
        yield backends


def alerts():
    return [row.alert_type for row in AlertOutbox.query.order_by(AlertOutbox.id)]


# --- states -------------------------------------------------------------------

def test_an_outage_is_found_once_and_shared(cloud, clock):
    aws = cloud['aws']
    aws.probe_error = BackendUnreachable('timed out')
    first = backend_health.check('aws')
    assert (first.state, first.reachable) == ('down', False)
    assert aws.probes == backend_health.PROBE_ATTEMPTS
    for _ in range(20):
        assert backend_health.check('aws').state == 'down'
    assert aws.probes == backend_health.PROBE_ATTEMPTS
    assert backend_health.known_unreachable('aws')


def test_a_backend_is_used_again_soon_after_it_returns(cloud, clock):
    aws = cloud['aws']
    aws.probe_error = BackendUnreachable('timed out')
    backend_health.check('aws')
    aws.probe_error = None
    clock['now'] += backend_health.DOWN_RETRY_SECONDS + 1
    assert backend_health.check('aws').state == 'up'
    assert not backend_health.known_unreachable('aws')


def test_one_lost_answer_is_not_an_outage(cloud):
    aws = cloud['aws']
    answers = [BackendUnreachable('lost'), None]

    def probe():
        error = answers.pop(0)
        if error:
            raise error
    aws.probe = probe
    assert backend_health.check('aws').state == 'up'
    assert alerts() == []


def test_a_refusal_is_not_an_outage(cloud):
    cloud['aws'].probe_error = BackendError('AuthFailure')
    health = backend_health.check('aws')
    assert (health.state, health.reachable) == ('refused', True)
    assert not backend_health.known_unreachable('aws')
    assert alerts() == ['backend_refused']


def test_one_alert_per_change_not_per_deployment(cloud, clock):
    aws = cloud['aws']
    backend_health.check('aws')
    assert alerts() == []  # A first good answer is no news.
    clock['now'] += 60
    aws.probe_error = BackendUnreachable('timed out')
    for _ in range(5):
        backend_health.check('aws')
        clock['now'] += 60
    assert alerts() == ['backend_down']
    aws.probe_error = None
    for _ in range(3):
        backend_health.check('aws')
        clock['now'] += 60
    assert alerts() == ['backend_down', 'backend_recovered']


def test_an_old_answer_means_nothing(cloud, clock):
    cloud['aws'].probe_error = BackendUnreachable('timed out')
    backend_health.check('aws')
    clock['now'] += backend_health.STALE_SECONDS + 1
    assert not backend_health.known_unreachable('aws')


def test_an_outage_met_between_two_probes_is_recorded(cloud):
    backend_health.check('aws')
    backend_health.report_unreachable('aws', 'connection reset')
    assert backend_health.check('aws').state == 'down'
    assert cloud['aws'].probes == 1
    assert alerts() == ['backend_down']


# --- one probe at a time --------------------------------------------------------

def test_students_do_not_each_wait_for_the_timeout(app, cloud, clock):
    aws = cloud['aws']
    aws.probe_error = BackendUnreachable('timed out')
    backend_health.check('aws')
    clock['now'] += backend_health.DOWN_RETRY_SECONDS + 1
    probing, finish = threading.Event(), threading.Event()

    def slow_probe():
        probing.set()
        assert finish.wait(timeout=10)
        raise BackendUnreachable('timed out')
    aws.probe = slow_probe

    def check():
        with app.app_context():
            backend_health.check('aws')

    prober = threading.Thread(target=check)
    prober.start()
    try:
        assert probing.wait(timeout=5)
        # Answered from the last result while the other request still waits.
        assert backend_health.check('aws').state == 'down'
    finally:
        finish.set()
        prober.join(timeout=10)


def test_another_workers_probe_is_not_repeated(cloud, clock):
    aws = cloud['aws']
    aws.probe_error = BackendUnreachable('timed out')
    backend_health.check('aws')
    asked = aws.probes
    clock['now'] += backend_health.DOWN_RETRY_SECONDS + 1
    BackendHealth.query.update({'probing_until': clock['now'] + 30})
    db.session.commit()
    assert backend_health.check('aws').state == 'down'
    assert aws.probes == asked
    # A worker that died while probing blocks nobody for longer than its lease.
    clock['now'] += 31
    aws.probe_error = None
    assert backend_health.check('aws').state == 'up'


# --- the lab network belongs to the site ------------------------------------------

@pytest.mark.parametrize('status, age, state', [
    ('unreachable', 60, 'down'),
    ('verified', 60, 'up'),
    ('table_changed', 60, 'up'),
    # A watchdog that stopped reporting proves nothing about the site.
    ('unreachable', 3600, 'up'),
])
def test_an_unreachable_jumpbox_takes_proxmox_down(cloud, clock, status, age, state):
    db.session.add(ProtectedVlanVerification(
        id=1, revision='r', status=status, observed_at=clock['now'] - age))
    db.session.commit()
    health = backend_health.check('proxmox')
    assert (health.state, health.reachable) == (state, True)
    # The API answers, so machines there can still be read and destroyed.
    assert not backend_health.known_unreachable('proxmox')
    assert backend_health.check('aws').state == 'up'


# --- what each adapter calls an outage --------------------------------------------

def http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f'HTTP {status}', response=response)


PROXMOX_ERRORS = [
    (requests.ConnectionError('refused'), True),
    (requests.ConnectTimeout('timed out'), True),
    (requests.ReadTimeout('timed out'), True),
    (ResourceException(500, 'Internal Server Error', ''), True),
    (ResourceException(401, 'Unauthorized', ''), False),
    (ResourceException(403, 'Forbidden', ''), False),
    (AuthenticationError("Couldn't authenticate user"), False),
    (requests.exceptions.SSLError('[SSL: CERTIFICATE_VERIFY_FAILED] self-signed'), False),
]


@pytest.mark.parametrize('error, unreachable', PROXMOX_ERRORS)
def test_proxmox_outage_or_refusal(monkeypatch, error, unreachable):
    timeouts = []

    def client(*_args, timeout, **_kwargs):
        timeouts.append(timeout)
        raise error
    monkeypatch.setattr(proxmox_service, 'ProxmoxAPI', client)
    with pytest.raises(BackendError) as raised:
        ProxmoxBackend().probe()
    assert isinstance(raised.value, BackendUnreachable) is unreachable
    assert timeouts == [(PROBE_TIMEOUT_SECONDS, PROBE_TIMEOUT_SECONDS)]


@pytest.mark.parametrize('statuses, usable', [
    (['online', 'offline'], True), (['offline', 'offline'], False), ([], False)])
def test_proxmox_without_an_online_node_is_down(statuses, usable):
    class Api:
        class nodes:
            @staticmethod
            def get():
                return [{'node': f'n{i}', 'status': s} for i, s in enumerate(statuses)]
    if usable:
        ProxmoxBackend(client=Api).probe()
    else:
        with pytest.raises(BackendUnreachable, match='no node is online'):
            ProxmoxBackend(client=Api).probe()


def client_error(code, status):
    return boto_errors.ClientError(
        {'Error': {'Code': code, 'Message': ''},
         'ResponseMetadata': {'HTTPStatusCode': status}}, 'DescribeInstances')


@pytest.mark.parametrize('error, unreachable', [
    (boto_errors.EndpointConnectionError(endpoint_url='https://ec2'), True),
    (boto_errors.ConnectTimeoutError(endpoint_url='https://ec2'), True),
    (boto_errors.ReadTimeoutError(endpoint_url='https://ec2'), True),
    (client_error('InternalError', 500), True),
    (client_error('Unavailable', 503), True),
    (client_error('RequestLimitExceeded', 503), False),
    (client_error('AuthFailure', 401), False),
    (client_error('UnauthorizedOperation', 403), False),
    (boto_errors.NoCredentialsError(), False),
])
def test_aws_outage_or_refusal(error, unreachable):
    class Client:
        def describe_instances(self, **_kwargs):
            raise error
    with pytest.raises(BackendError) as raised:
        AWSBackend(ec2_client=Client()).probe()
    assert isinstance(raised.value, BackendUnreachable) is unreachable


@pytest.mark.parametrize('error, unreachable', [
    (requests.ConnectionError('refused'), True),
    (requests.ReadTimeout('timed out'), True),
    (http_error(503), True),
    (http_error(401), False),
    (http_error(403), False),
    (http_error(404), False),
    (http_error(429), False),
])
def test_gcp_outage_or_refusal(monkeypatch, error, unreachable):
    monkeypatch.setattr(config, 'GCP_PROJECT', 'example')
    monkeypatch.setattr(config, 'GCP_ZONE', 'zone-a')
    timeouts = []

    class Session:
        def request(self, _method, _url, timeout, **_kwargs):
            timeouts.append(timeout)
            raise error
    with pytest.raises(BackendError) as raised:
        GCPBackend(session=Session()).probe()
    assert isinstance(raised.value, BackendUnreachable) is unreachable
    assert timeouts == [(PROBE_TIMEOUT_SECONDS, PROBE_TIMEOUT_SECONDS)]


@pytest.mark.parametrize('name, unreachable', [('TransportError', True), ('RefreshError', False)])
def test_gcp_credential_endpoint_outage_or_refusal(monkeypatch, name, unreachable):
    from google.auth import exceptions
    monkeypatch.setattr(config, 'GCP_PROJECT', 'example')
    monkeypatch.setattr(config, 'GCP_ZONE', 'zone-a')

    class Session:
        def request(self, *_args, **_kwargs):
            raise getattr(exceptions, name)('token')
    with pytest.raises(BackendError) as raised:
        GCPBackend(session=Session()).probe()
    assert isinstance(raised.value, BackendUnreachable) is unreachable


# --- the expiry loop during an outage ----------------------------------------------

ORDERED = {
    'deploy_order': [{'backend': 'proxmox'}, {'backend': 'aws'}],
    'deployment_groups': [{'display_name': 'Lab', 'templates': [{
        'name': 'box', 'type': 'qemu', 'template_locations': {'node1': 9000},
        'aws': {'image_id': 'ami', 'instance_type': 't3.small'}}]}]}


class _StopLoop(BaseException):
    pass


def one_pass(app, monkeypatch, catalog):
    sleeps = []

    def sleep(seconds):
        if seconds == 60:
            sleeps.append(seconds)
            if len(sleeps) == 2:
                raise _StopLoop
    monkeypatch.setattr(tasks.time, 'sleep', sleep)
    monkeypatch.setattr(tasks, 'load_template_config', lambda: catalog)
    monkeypatch.setattr(tasks, 'maybe_reap_orphaned_vms', lambda _proxmox: None)
    monkeypatch.setattr(config, 'VPN_MODE', 'headscale')
    with pytest.raises(_StopLoop):
        tasks.check_and_destroy_expired_vms(app)


def expired(vmid, backend, **fields):
    values = dict(
        vmid=vmid, vm_name=f'vm-{vmid}', vm_type=backend, node='x', backend=backend,
        template_name='Lab/box', student_name='s', provider_id=f'provider-{vmid}',
        expires_at=datetime.now() - timedelta(minutes=1))
    return VMRecord(**{**values, **fields})


# Catches an unreachable site holding up the clouds' expiry, or its machines
# being given up on or alerted for one by one.
def test_an_outage_delays_only_its_own_machines(app, cloud, monkeypatch):
    from app.backends.base import LaunchedVM
    proxmox, aws = cloud['proxmox'], cloud['aws']
    proxmox.probe_error = BackendUnreachable('no route')
    calls = []
    proxmox.inspect = lambda ref: calls.append(ref)
    proxmox.list_managed = lambda: calls.append('list')
    aws.instances[2] = LaunchedVM(2, 'aws', 'x', 1, 'provider-2')
    aws._instance_tags[2] = {'vm_name': 'vm-2', 'deployment_id': None}
    db.session.add_all([expired(1, 'proxmox'), expired(2, 'aws')])
    db.session.commit()
    one_pass(app, monkeypatch, ORDERED)
    db.session.rollback()
    [left] = VMRecord.query.all()
    assert (left.vmid, left.deletion_retry_count) == (1, 0)
    assert calls == []
    assert [a.alert_type for a in AdminAlert.query] == ['backend_down']

    proxmox.probe_error = None
    del proxmox.inspect, proxmox.list_managed
    monkeypatch.setattr(backend_health, 'DOWN_RETRY_SECONDS', 0)
    one_pass(app, monkeypatch, ORDERED)
    db.session.rollback()
    assert VMRecord.query.count() == 0
    assert [a.alert_type for a in AdminAlert.query] == ['backend_down', 'backend_recovered']


def test_a_catalog_without_an_order_probes_nothing(app, cloud, monkeypatch):
    one_pass(app, monkeypatch, {'deployment_groups': ORDERED['deployment_groups']})
    assert [backend.probes for backend in cloud.values()] == [0, 0]
    assert BackendHealth.query.count() == 0


# --- alerts about no particular machine ---------------------------------------------

@pytest.mark.parametrize('kind', ['slack', 'discord'])
def test_an_outage_alert_reaches_every_channel(cloud, monkeypatch, tmp_path, kind):
    from app.alert_outbox import dispatch_pending_alerts
    sent, mails = [], []
    monkeypatch.setenv('ALERT_WEBHOOK_URL', 'https://hooks.example.edu/x')
    monkeypatch.setenv('ALERT_WEBHOOK_TYPE', kind)
    for key, value in {'SMTP_SERVER': 'mail', 'SMTP_PORT': '25', 'SMTP_USERNAME': 'u',
                       'SMTP_PASSWORD': 'p', 'SMTP_FROM_EMAIL': 'a@example.edu',
                       'ADMIN_ALERT_EMAILS': 'b@example.edu'}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(tasks, 'ALERT_LOG_FILE', str(tmp_path / 'alerts.log'))
    monkeypatch.setattr(tasks, 'post_alert_webhook',
                        lambda payload: sent.append(payload) or tasks.ALERT_SENT)

    class Smtp:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def starttls(self):
            pass

        def login(self, *_args):
            pass

        def send_message(self, message):
            mails.append(message)
            return {}
    monkeypatch.setattr(tasks.smtplib, 'SMTP', Smtp)
    cloud['aws'].probe_error = BackendUnreachable('timed out')
    backend_health.check('aws')
    assert dispatch_pending_alerts() == 1
    assert 'AWS is down' in str(sent[0]) and 'timed out' in str(sent[0])
    assert mails[0]['Subject'] == '[CRITICAL] AWS is down'
    assert 'CRITICAL: AWS is down' in (tmp_path / 'alerts.log').read_text()
    assert AdminAlert.query.one().alert_type == 'backend_down'
    assert NodeMemoryReservation.query.count() == 0
