"""Deploying through a deploy_order, end to end through /create: which tier a
lab lands on, what is passed over, what stops the search, and what a student
whose lab is on a lost backend may do."""

import importlib
import json
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import requests
from sqlalchemy import text as sql
from sqlalchemy.exc import OperationalError

from app import backend_health, coordination, network_protection, vm_provisioning
from app.backends import register_backend_factory
from app.backends.base import (
    GUEST_ABSENT, AdmissionRefused, BackendError, BackendUnreachable,
    InventoryUnavailable, VMRef,
)
from app.backends.cloud_admission import reserve_cloud_capacity
from app.backends.proxmox import ProxmoxBackend
from app.models import (
    AlertOutbox, DeployOrderEvent, NodeMemoryReservation, ProtectedVlanVerification, User,
    VMIDReservation, VMRecord, db,
)
from app.proxmox_service import ProxmoxConnectionError, ProxmoxUnreachable
from app.routes import vm_creation
from tests.backends.fake_backend import FakeBackend
from tests.backends.proxmox_case import forget_proxmox_caches
from tests.launches import chosen, destroy, extend, job_of, key_of_lab, reason_of
from tests.test_bundle_admission import Cluster
from tests.test_proxmox_outage import PAGE_SECONDS, outage  # noqa: F401

config = importlib.import_module('app.config')
TEMPLATE = 9000
ORDERS = [('proxmox', 'aws', 'gcp'), ('aws', 'gcp', 'proxmox')]


class Cloud(FakeBackend):
    """A cloud that admits through the real ledger and its real cap, and
    counts every request that could change something."""

    def __init__(self, name):
        super().__init__(name)
        self.creates = 0
        # Accepted launches the inventory does not list yet.
        self.lagging = False
        self.worker_dies = False

    def admit_bundle(self, needs, *, reservation_ids, load_balancing_config, limits):
        if self.admission_error is not None:
            raise self.admission_error
        cap = getattr(config, f'{self.name.upper()}_MAX_VMS')
        return reserve_cloud_capacity(
            self.name, f'{self.name}-zone', cap, reservation_ids, limits.max_vms)

    def renew_admission(self, reservation_id):
        from app import proxmox_service
        return proxmox_service.renew_node_reservation(reservation_id)

    def release_admission(self, reservation_id):
        from app import proxmox_service
        return proxmox_service.release_node_reservation(reservation_id)

    def create(self, spec, location, **options):
        self.creates += 1
        launched = super().create(spec, location, **options)
        if self.worker_dies:
            raise SystemExit('killed')
        return launched

    def inspect(self, ref):
        return GUEST_ABSENT if self.lagging else super().inspect(ref)

    def list_managed(self):
        return [r for r in super().list_managed()
                if not (self.lagging and r.kind == 'instance')]


class Site(ProxmoxBackend):
    """The real Proxmox adapter on a cluster double that can go away."""

    def __init__(self, cluster):
        super().__init__(client=cluster)
        self.probe_error = None
        self.probes = 0

    def probe(self):
        self.probes += 1
        if self.probe_error is not None:
            raise self.probe_error
        super().probe()


class World:
    def __init__(self, app):
        self.app = app
        self.cluster = Cluster(n1=(64, 8))
        self.cluster.add_guest(TEMPLATE, 'template', node='n1', template=1)
        self.proxmox = Site(self.cluster)
        self.aws, self.gcp = Cloud('aws'), Cloud('gcp')
        self.catalog = {'deployment_groups': []}
        self.deaths = []
        app.extensions['lab_job_spawn'] = self.in_a_thread

    def in_a_thread(self, target):
        """What ends the thread of a job does not reach the request."""
        try:
            target()
        except BaseException as death:  # noqa: B036 - as a thread does
            self.deaths.append(type(death))

    def why(self, answer):
        return reason_of(self.app, answer)

    def backend(self, name):
        return getattr(self, name)

    def lab(self, name='Lab', machines=1, **keys):
        group = {'display_name': name, 'enabled': True, 'uptime_minutes': 60, 'templates': [{
            'name': f'{name.lower()}{i}', 'type': 'qemu', 'memory': 2048, 'cores': 1,
            'entry_point': i == 0, 'template_locations': {'n1': TEMPLATE},
            'aws': {'image_id': 'ami', 'instance_type': 't3.small'},
            'gcp': {'image': 'projects/p/global/images/i', 'machine_type': 'e2-small'},
        } for i in range(machines)], **keys}
        self.catalog['deployment_groups'].append(group)
        return group

    def order(self, *names, on_unavailable=None, **limits):
        self.catalog['deploy_order'] = [
            {'backend': name, **limits.get(name, {})} for name in names]
        self.catalog.pop('on_unavailable', None)
        if on_unavailable:
            self.catalog['on_unavailable'] = on_unavailable

    def user(self, login, admin=False):
        with self.app.app_context():
            tag = 100 + User.query.count()
            user = User(login_id=login, is_admin=admin, entry_vlan_tag=tag,
                        internal_vlan_tag=tag + 100)
            user.set_password('password123')
            db.session.add(user)
            db.session.commit()
        client = self.app.test_client()
        signed_in = client.post(
            '/auth/login', data={'login_id': login, 'password': 'password123'})
        assert signed_in.get_json()['success'], signed_in.data
        return client

    def fill(self, name, count, first=20000):
        """`count` live machines of other people on `name`."""
        with self.app.app_context():
            db.session.add_all(VMRecord(
                vmid=first + i, vm_name=f'other-{first + i}', vm_type='qemu', node='n1',
                memory=0, template_name='Other/vm', student_name='other', backend=name,
                deployment_id=f'{first}', expires_at=datetime.now() + timedelta(hours=1))
                for i in range(count))
            db.session.commit()

    def down(self, name):
        backend = self.backend(name)
        backend.probe_error = BackendUnreachable('no route to host')
        if name == 'proxmox':
            self.cluster.cluster_error = self.cluster.nodes_error = (
                requests.ConnectionError('no route'))

    def back(self, name):
        self.backend(name).probe_error = None
        self.cluster.cluster_error = self.cluster.nodes_error = None

    def records(self, **filters):
        with self.app.app_context():
            return [(r.student_name, r.backend, r.deploy_tier, r.replaced_at is not None)
                    for r in VMRecord.query.filter_by(destroyed=False, **filters)
                    .filter(VMRecord.student_name != 'other').order_by(VMRecord.id)]

    def places(self):
        return [backend for _who, backend, _tier, _replaced in self.records()]

    def events(self):
        with self.app.app_context():
            return [(e.outcome, e.backend, [(s['backend'], s['state'])
                                            for s in json.loads(e.skipped)])
                    for e in DeployOrderEvent.query.order_by(DeployOrderEvent.id)]

    def alerts(self):
        with self.app.app_context():
            return [a.alert_type for a in AlertOutbox.query.order_by(AlertOutbox.id)]


@pytest.fixture
def clock(monkeypatch):
    now = {'now': 1_000_000.0}
    for module in (coordination, network_protection):
        monkeypatch.setattr(module, 'lease_clock', lambda: now['now'])
    return now


@pytest.fixture
def world(app, clock, monkeypatch):
    forget_proxmox_caches()
    world = World(app)
    for key, value in {'ENABLED_BACKENDS': ('proxmox', 'aws', 'gcp'), 'VPN_MODE': 'headscale',
                       'AWS_MAX_VMS': 50, 'GCP_MAX_VMS': 50, 'FIXED_NODE': ''}.items():
        monkeypatch.setattr(config, key, value)
    for name in ('proxmox', 'aws', 'gcp'):
        register_backend_factory(name, lambda name=name: world.backend(name))
    monkeypatch.setattr(vm_creation, 'load_template_config', lambda: world.catalog)
    for module in ('app.routes.vm_listing', 'app.lab_view', 'app.lab_job_view'):
        monkeypatch.setattr(f'{module}.load_template_config', lambda: world.catalog)
    monkeypatch.setattr('app.template_manager.load_template_config', lambda: world.catalog)
    yield world
    forget_proxmox_caches()


def deploy(client, lab='Lab', **form):
    response = client.post('/create', data={'deployment_group': lab, **form})
    return response.status_code, response.get_json()


def confirm(client, offer, lab='Lab'):
    """Click the button of an offer."""
    return deploy(client, lab, replace_unreachable='true',
                  replacement_confirmation=offer.get('replacement_confirmation', ''))


def replace_lab(client, lab='Lab'):
    """Ask for the lab and, when a replacement is offered, take it."""
    status, answer = deploy(client, lab)
    return confirm(client, answer, lab) if answer.get('replacement_available') else (
        status, answer)


def mutations(cluster):
    return [call for call in cluster.calls if call[0] in ('POST', 'PUT', 'DELETE')]


# --- the order -------------------------------------------------------------------

@pytest.mark.parametrize('order', ORDERS)
def test_labs_fill_the_tiers_in_the_written_order(world, order):
    world.lab()
    world.order(*order, **{name: {'max_vms': 1} for name in order})
    for index in range(3):
        assert deploy(world.user(f's{index}'))[1]['success']
    assert world.records() == [
        (f's{index}', name, index + 1, False) for index, name in enumerate(order)]
    answer = deploy(world.user('last'))[1]
    assert world.why(answer) == 'no_place'
    assert answer['error'] == ('Lab did not start: all lab capacity is in use right now. Nothing '
                               'was changed. Try again later.')
    assert [outcome for outcome, _b, _s in world.events()] == ['placed', 'placed', 'no_room']
    assert world.events()[-1][2] == [(name, 'full') for name in order]


@pytest.mark.parametrize('order', ORDERS)
def test_a_free_first_tier_touches_no_other(world, order):
    world.lab()
    world.order(*order)
    assert deploy(world.user('s'))[1]['success']
    assert world.places() == [order[0]]
    touched = {name for name in ('aws', 'gcp') if world.backend(name).creates}
    assert touched == {order[0]} - {'proxmox'}
    assert world.events() == []
    # Later tiers are not even asked whether they answer.
    assert world.backend(order[1]).probes == 0


def test_the_change_happens_exactly_at_the_threshold(world):
    world.lab()
    world.order('proxmox', 'aws', proxmox={'max_vms': 30}, aws={'max_vms': 30})
    world.fill('proxmox', 29)
    assert deploy(world.user('s30'))[1]['success']
    assert deploy(world.user('s31'))[1]['success']
    assert world.records() == [('s30', 'proxmox', 1, False), ('s31', 'aws', 2, False)]


def test_the_memory_threshold_moves_labs_on(world):
    world.lab()
    # 64 GiB with 8 in use: 2 GiB machines fit up to 20 %, 12.8 GiB.
    world.order('proxmox', 'aws', proxmox={'max_memory_percent': 20})
    for index in range(3):
        assert deploy(world.user(f's{index}'))[1]['success']
    assert world.places() == ['proxmox', 'proxmox', 'aws']


def test_two_students_at_the_last_place_land_on_two_tiers(world):
    world.lab()
    world.order('aws', 'gcp', aws={'max_vms': 1})
    clients = [world.user('a'), world.user('b')]
    barrier = threading.Barrier(2)
    answers = []

    def run(client):
        barrier.wait()
        answers.append(deploy(client)[1])
    threads = [threading.Thread(target=run, args=(client,)) for client in clients]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert [answer['success'] for answer in answers] == [True, True], answers
    assert sorted(world.places()) == ['aws', 'gcp']


def test_a_lab_is_never_split(world):
    world.lab(machines=3)
    world.order('proxmox', 'aws', proxmox={'max_vms': 10})
    world.fill('proxmox', 8)  # Room for two of the three.
    assert deploy(world.user('s'))[1]['success']
    assert world.places() == ['aws'] * 3
    assert mutations(world.cluster) == []
    with world.app.app_context():
        assert NodeMemoryReservation.query.count() == VMIDReservation.query.count() == 0


def test_the_hard_cap_wins_over_the_catalog(world, monkeypatch):
    monkeypatch.setattr(config, 'AWS_MAX_VMS', 1)
    world.lab()
    world.order('aws', 'gcp', aws={'max_vms': 30})
    for name in ('a', 'b'):
        assert deploy(world.user(name))[1]['success']
    assert world.places() == ['aws', 'gcp']


# --- without the key --------------------------------------------------------------

def test_without_an_order_a_full_or_lost_backend_stays_the_only_one(world):
    world.lab()
    world.lab('Cloud', backend='aws')
    client = world.user('s')
    world.cluster.node_memory['n1'] = {'total': 64 * 1024 ** 3, 'used': 63 * 1024 ** 3}
    assert world.why(deploy(client)[1]) == 'no_place'
    world.down('proxmox')
    assert not deploy(client)[1]['success']
    assert world.aws.creates == world.gcp.creates == 0
    assert world.proxmox.probes == 0 and world.events() == [] and world.alerts() == []


def test_a_pinned_lab_ignores_the_site_order(world):
    world.lab('Cloud', backend='gcp')
    world.order('proxmox', 'aws')
    assert deploy(world.user('s'), 'Cloud')[1]['success']
    assert world.records() == [('s', 'gcp', None, False)]


# --- a tier that is down ------------------------------------------------------------

@pytest.mark.parametrize('order', ORDERS)
def test_a_lab_goes_past_a_tier_that_is_down(world, order):
    world.lab()
    world.order(*order)
    world.down(order[0])
    assert deploy(world.user('s'))[1]['success']
    assert world.places() == [order[1]]
    assert world.events() == [('placed', order[1], [(order[0], 'down')])]
    assert world.alerts() == ['backend_down']


def test_a_class_deploying_during_an_outage_probes_and_alerts_once(world):
    world.lab()
    world.order('proxmox', 'aws')
    world.down('proxmox')
    for index in range(6):
        assert deploy(world.user(f's{index}'))[1]['success']
    assert world.places() == ['aws'] * 6
    assert world.proxmox.probes == backend_health.PROBE_ATTEMPTS
    assert world.alerts() == ['backend_down']


def test_a_returned_tier_is_used_again(world, clock):
    world.lab()
    world.order('proxmox', 'aws')
    world.down('proxmox')
    deploy(world.user('a'))
    world.back('proxmox')
    clock['now'] += backend_health.DOWN_RETRY_SECONDS + 1
    deploy(world.user('b'))
    assert world.places() == ['aws', 'proxmox']
    # The lab that is running stays where it is.
    assert world.alerts() == ['backend_down', 'backend_recovered']


def test_on_unavailable_stop_keeps_labs_off_the_next_tier(world):
    world.lab()
    world.order('proxmox', 'aws', on_unavailable='stop')
    world.down('proxmox')
    assert world.why(deploy(world.user('s'))[1]) == 'unreachable'
    assert world.aws.creates == 0 and world.records() == []


def test_stop_still_passes_a_full_tier(world):
    world.lab()
    world.order('proxmox', 'aws', on_unavailable='stop', proxmox={'max_vms': 1})
    world.fill('proxmox', 1)
    assert deploy(world.user('s'))[1]['success']
    assert world.places() == ['aws']


def test_a_later_tier_that_is_down_does_not_matter(world):
    world.lab()
    world.order('aws', 'gcp', 'proxmox', on_unavailable='stop')
    world.down('proxmox')
    world.down('gcp')
    assert deploy(world.user('s'))[1]['success']
    assert world.places() == ['aws']


def test_a_backend_lost_between_probe_and_inventory_is_down(world):
    world.lab()
    world.order('aws', 'gcp')

    def lost():
        raise BackendUnreachable('connection reset')
    world.aws.list_managed = lost
    assert deploy(world.user('s'))[1]['success']
    assert world.places() == ['gcp']
    assert world.alerts() == ['backend_down']


def test_an_inventory_that_admission_cannot_use_is_down(world):
    world.lab()
    world.order('aws', 'gcp')
    world.aws.admission_error = InventoryUnavailable('no')
    assert deploy(world.user('s'))[1]['success']
    assert world.events() == [('placed', 'gcp', [('aws', 'down')])]


def test_everything_down_is_said_to_the_student(world):
    world.lab()
    world.order('proxmox', 'aws')
    world.down('proxmox')
    world.down('aws')
    answer = deploy(world.user('s'))[1]
    assert world.why(answer) == 'unreachable'
    assert 'no route' not in json.dumps(answer) and 'Proxmox' not in json.dumps(answer)
    staff = deploy(world.user('root', admin=True))[1]['job']['staff']
    assert 'Proxmox: down, no route to host' in staff['detail']


def test_an_unreachable_jumpbox_sends_labs_to_the_cloud(world, clock):
    world.lab()
    world.order('proxmox', 'aws')
    with world.app.app_context():
        db.session.add(ProtectedVlanVerification(
            id=1, revision='r', status='unreachable', observed_at=clock['now'] - 60))
        db.session.commit()
    assert deploy(world.user('s'))[1]['success']
    assert world.places() == ['aws']


# --- what never goes on ----------------------------------------------------------------

def test_a_refused_credential_stops_and_alerts_once(world):
    world.lab()
    world.order('proxmox', 'aws')
    world.proxmox.probe_error = BackendError('401 Unauthorized')
    for name in ('a', 'b'):
        assert world.why(deploy(world.user(name))[1]) == 'needs_staff'
    assert world.aws.creates == 0
    assert world.alerts() == ['backend_refused']
    assert [event[:2] for event in world.events()] == [('stopped', 'proxmox')] * 2


@pytest.mark.parametrize('refusal', [
    AdmissionRefused('aws has no positive machine cap configured'),
    AdmissionRefused('the layout differs')])
def test_a_refusal_an_operator_must_fix_stops_and_alerts_once(world, refusal):
    world.lab()
    world.order('aws', 'gcp')
    world.aws.admission_error = refusal
    for name in ('a', 'b'):
        assert world.why(deploy(world.user(name))[1]) == 'needs_staff'
    assert world.gcp.creates == 0
    assert world.alerts() == ['deploy_order_stopped']


# The probe may list instances although the inventory's other reads are denied.
def test_a_refused_inventory_stops_and_tells_staff_why(world):
    world.lab()
    world.order('aws', 'gcp')

    def denied():
        raise BackendError('could not look up slot subnets: UnauthorizedOperation')
    world.aws.list_managed = denied
    assert world.why(deploy(world.user('s'))[1]) == 'needs_staff'
    assert world.gcp.creates == 0
    assert world.alerts() == ['deploy_order_stopped']
    with world.app.app_context():
        assert 'UnauthorizedOperation' in DeployOrderEvent.query.one().detail


# --- losing Proxmox between its last check and the first create -------------------

@pytest.fixture
def login_fails(monkeypatch):
    """The probe and the inventory read pass; then the login for admission fails."""
    def install(world, error):
        real = vm_provisioning.provider_session

        def provider_session(backend, **options):
            if backend is world.proxmox:
                raise error
            return real(backend, **options)
        monkeypatch.setattr(vm_provisioning, 'provider_session', provider_session)
    return install


@pytest.mark.parametrize('on_unavailable', ['next', 'stop'])
def test_a_login_that_times_out_before_any_create_is_an_outage(
        world, login_fails, on_unavailable):
    world.lab()
    world.order('proxmox', 'aws', on_unavailable=on_unavailable)
    login_fails(world, ProxmoxUnreachable('timed out', timed_out=True))
    answer = deploy(world.user('s'))[1]
    if on_unavailable == 'next':
        assert answer['success'] and world.places() == ['aws']
    else:
        assert world.why(answer) == 'unreachable'
        assert world.aws.creates == 0
    assert world.alerts() == ['backend_down']


def test_a_rejected_login_before_any_create_stops_and_alerts(world, login_fails):
    world.lab()
    world.order('proxmox', 'aws')
    login_fails(world, ProxmoxConnectionError('401 Unauthorized', 401))
    assert world.why(deploy(world.user('s'))[1]) == 'needs_staff'
    assert world.aws.creates == 0 and world.alerts() == ['deploy_order_stopped']


def test_a_placement_nobody_could_work_out_does_not_buy_a_machine(world, monkeypatch):
    from app import proxmox_service
    monkeypatch.setattr(proxmox_service, 'PLACEMENT_SEARCH_STEPS', 1, raising=False)
    world.lab(machines=2)
    world.order('proxmox', 'aws', proxmox={'max_memory_percent': 17})
    assert world.why(deploy(world.user('s'))[1]) == 'undecided'
    assert world.aws.creates == 0 and world.records() == []
    assert world.alerts() == ['deploy_order_stopped']


def test_a_mistake_in_the_catalog_does_not_buy_a_machine_elsewhere(world):
    del world.lab()['templates'][0]['aws']['image_id']
    world.order('aws', 'gcp')
    answer = deploy(world.user('s'))[1]
    assert not answer['success'] and 'image_id' in answer['error']
    assert world.gcp.creates == 0


# A missing image and a refused quota are only known once a create was sent.
@pytest.mark.parametrize('after_launch', [False, True])
def test_a_failed_create_never_starts_a_second_machine_elsewhere(world, after_launch):
    world.lab()
    world.order('aws', 'gcp')
    world.aws.fail_next_create = not after_launch
    world.aws.fail_create_after_launch = after_launch
    client = world.user('s')
    assert not deploy(client)[1]['success']
    assert world.gcp.creates == 0 and world.aws.instances == {}
    assert world.alerts() == ['deploy_order_stopped']
    assert [event[:2] for event in world.events()] == [('failed', 'aws')]


def test_a_backend_lost_during_a_create_leaves_a_tracked_machine_not_a_twin(world):
    world.lab()
    world.order('aws', 'gcp')
    world.aws.fail_create_after_launch = True

    def lost(ref):
        raise BackendUnreachable('gone')
    world.aws.inspect = lost
    client = world.user('s')
    assert not deploy(client)[1]['success']
    assert world.gcp.creates == 0
    with world.app.app_context():
        [record] = VMRecord.query.all()
        assert record.template_name.startswith('failed-deploy-leftover/')
        assert record.backend == 'aws'
    # The next attempt does not walk past that machine on its own either.
    world.down('aws')
    status, answer = deploy(client)
    assert status == 409 and world.gcp.creates == 0


# --- a launch nobody can account for -----------------------------------------------

@pytest.fixture
def one_place(world, clock, monkeypatch):
    """A lab whose only backend may run one machine."""
    monkeypatch.setattr(config, 'AWS_MAX_VMS', 1)
    world.lab()
    world.order('aws')
    return world


def expiry_pass(world, monkeypatch):
    from tests.test_backend_health import one_pass
    one_pass(world.app, monkeypatch, world.catalog)


# The provider accepted the launch, then the worker died before any record.
def test_a_worker_that_dies_after_a_launch_does_not_free_the_place(
        one_place, clock, monkeypatch):
    world = one_place
    world.aws.worker_dies = True
    deploy(world.user('a'))
    assert world.deaths == [SystemExit]
    world.aws.worker_dies = False
    assert len(world.aws.instances) == 1 and world.records() == []
    clock['now'] += 16 * 60  # Every lease of the dead deployment is gone.
    second = world.user('b')
    assert world.why(deploy(second)[1]) == 'no_place'
    assert len(world.aws.instances) == 1
    # One pass finds the machine, the next removes it, and only then is there room.
    for _ in range(2):
        assert world.why(deploy(second)[1]) == 'no_place'
        expiry_pass(world, monkeypatch)
    assert world.aws.instances == {} and 'launch_recovered' in world.alerts()
    assert deploy(second)[1]['success']


# The launch was accepted, its answer was lost and the inventory lags behind.
def test_an_empty_inventory_after_a_lost_answer_does_not_free_the_place(
        one_place, clock, monkeypatch):
    world = one_place
    world.aws.fail_create_after_launch = world.aws.lagging = True
    first, second = world.user('a'), world.user('b')
    assert not deploy(first)[1]['success']
    world.aws.fail_create_after_launch = False
    for client in (first, second):
        assert not deploy(client)[1]['success']
    expiry_pass(world, monkeypatch)
    assert not deploy(second)[1]['success']
    assert world.aws.creates == 1 and len(world.aws.instances) == 1
    world.aws.lagging = False
    for _ in range(2):
        expiry_pass(world, monkeypatch)
    assert world.aws.instances == {}
    assert deploy(second)[1]['success']


def test_the_owner_of_an_unsettled_launch_starts_no_second_one(world):
    world.lab()
    world.order('aws', 'gcp')
    world.aws.fail_create_after_launch = world.aws.lagging = True
    client = world.user('a')
    deploy(client)
    world.aws.fail_create_after_launch = False
    status, answer = deploy(client)
    assert (status, answer['error']) == (409, vm_creation.LAUNCH_UNSETTLED)
    assert (world.aws.creates, world.gcp.creates) == (1, 0)


# A launch that really never happened: its place comes back, but not after one read.
def test_a_place_comes_back_once_the_launch_is_known_not_to_exist(
        one_place, clock, monkeypatch):
    world = one_place
    world.aws.fail_create_after_launch = world.aws.lagging = True
    deploy(world.user('a'))
    world.aws.fail_create_after_launch = False
    world.aws.instances.clear()
    client = world.user('b')
    for minutes in (0, 14):
        clock['now'] += minutes * 60
        expiry_pass(world, monkeypatch)
        assert not deploy(client)[1]['success']
    clock['now'] += 2 * 60
    # A read that fails is no evidence either.
    real = world.aws.list_managed

    def broken():
        raise BackendUnreachable('no answer')
    world.aws.list_managed = broken
    expiry_pass(world, monkeypatch)
    world.aws.list_managed = real
    assert not deploy(client)[1]['success']
    expiry_pass(world, monkeypatch)
    assert deploy(client)[1]['success']


def test_a_refused_launch_frees_its_place_at_once(one_place):
    world = one_place
    world.aws.fail_next_create = True
    client = world.user('a')
    assert not deploy(client)[1]['success']
    assert deploy(client)[1]['success']


def test_nothing_is_launched_that_could_not_be_claimed(one_place, monkeypatch):
    from app import launch_claims

    def unwritable(entry, request_id):
        raise RuntimeError('the database is gone')
    monkeypatch.setattr(launch_claims, 'record', unwritable)
    assert not deploy(one_place.user('a'))[1]['success']
    assert one_place.aws.instances == {}


# --- VMIDs without the cluster ------------------------------------------------------------

def test_a_cloud_lab_gets_a_fresh_vmid_while_proxmox_is_down(world):
    world.lab()
    world.order('proxmox', 'aws')
    assert deploy(world.user('a'))[1]['success']
    world.down('proxmox')
    with world.app.app_context():
        backend_health.report_unreachable('proxmox', 'no route')
    assert deploy(world.user('b'))[1]['success']
    with world.app.app_context():
        first, second = [r.vmid for r in VMRecord.query.order_by(VMRecord.id)]
    assert second > first > TEMPLATE


# --- a student whose lab is on a lost backend -----------------------------------------------

@pytest.fixture
def stranded(world, clock):
    """A student whose Proxmox lab can no longer be reached."""
    world.lab()
    world.lab('Second')
    world.order('proxmox', 'aws', 'gcp')
    client = world.user('s')
    assert deploy(client)[1]['success']
    clock['now'] += 60
    world.down('proxmox')
    return client


def test_a_replacement_needs_an_explicit_yes(world, stranded):
    status, answer = deploy(stranded)
    assert status == 409 and answer['replacement_available'] is True
    # It says what happens to the old lab, and not where that one is.
    assert 'the place it runs on is down' in answer['error']
    assert 'any work on it are deleted when that place is back' in answer['error']
    assert 'Proxmox' not in answer['error'] and 'AWS' not in answer['error']
    assert world.records() == [('s', 'proxmox', 1, False)]
    status, answer = replace_lab(stranded)
    assert answer['success']
    assert world.records() == [('s', 'proxmox', 1, True), ('s', 'aws', 2, False)]


def test_a_student_cannot_collect_machines(world, stranded, clock):
    """However often backends go away: one usable and one lost lab at most."""
    assert replace_lab(stranded)[1]['success']
    for lab in ('Lab', 'Second'):
        assert not replace_lab(stranded, lab)[1]['success']
    clock['now'] += 60
    world.down('aws')
    for lab in ('Lab', 'Second'):
        status, answer = replace_lab(stranded, lab)
        assert status == 409 and 'replacement_available' not in answer
        assert 'already replaced' in answer['error'] and 'AWS' not in answer['error']
    assert world.gcp.creates == 0
    assert len(world.records()) == 2


def test_two_replacement_requests_at_once_start_one(world, stranded):
    barrier = threading.Barrier(2)
    answers = []

    def run():
        client = world.app.test_client()
        client.post('/auth/login', data={'login_id': 's', 'password': 'password123'})
        barrier.wait()
        answers.append(replace_lab(client)[1]['success'])
    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert sorted(answers) == [False, True]
    assert world.aws.creates == 1


def test_a_replacement_that_fails_leaves_the_old_lab_alone(world, stranded):
    world.aws.fail_next_create = True
    assert not replace_lab(stranded)[1]['success']
    assert world.records() == [('s', 'proxmox', 1, False)]


@pytest.mark.parametrize('case', ['back', 'stop', 'pinned'])
def test_no_replacement_without_a_reason_or_a_place(world, stranded, clock, case):
    if case == 'back':
        world.back('proxmox')
    elif case == 'stop':
        world.catalog['on_unavailable'] = 'stop'
    else:
        world.lab('Pinned', backend='aws')
    answer = replace_lab(stranded, 'Pinned' if case == 'pinned' else 'Lab')[1]
    assert not answer['success'] and 'already have an active' in answer['error']
    assert world.aws.creates == 0


def test_the_replaced_lab_is_destroyed_when_its_backend_returns(
        app, world, stranded, clock, monkeypatch):
    from tests.test_backend_health import one_pass
    assert replace_lab(stranded)[1]['success']
    one_pass(app, monkeypatch, world.catalog)
    assert len(world.records()) == 2  # Still down: kept on record.
    world.back('proxmox')
    clock['now'] += 60
    one_pass(app, monkeypatch, world.catalog)
    assert world.records() == [('s', 'aws', 2, False)]
    assert set(world.cluster.guests) == {TEMPLATE}
    # With the old lab gone, the student has a free replacement again.
    clock['now'] += 60
    world.down('aws')
    assert deploy(stranded)[1]['replacement_available'] is True


def notices(client):
    """What is said about each of the labs of a person, the oldest first."""
    return [[notice['kind'] for notice in lab['notices']]
            for lab in client.get('/api/labs').get_json()['labs']]


def test_the_list_shows_the_lost_lab_and_its_replacement(world, stranded):
    deploy(stranded)
    assert notices(stranded) == [['unreachable']]
    replace_lab(stranded)
    assert notices(stranded) == [['unreachable', 'replaced'], []]
    lost, new = stranded.get('/api/labs').get_json()['labs']
    assert 'Proxmox' not in json.dumps([lost, new])
    assert (lost['can_destroy'], new['can_destroy']) == (False, True)
    # Each of them is told about in a terminal of its own.
    boxes = {box['id']: box for box in stranded.get('/api/jobs').get_json()['terminals']}
    assert lost['terminal'] != new['terminal'] and set(boxes) == {lost['terminal'], new['terminal']}
    assert [boxes[lab['terminal']]['launch'] for lab in (lost, new)] == [
        lost['launch'], new['launch']]


# The other tests here fail a probe at once. This one goes through the real
# client, whose timeouts are what a student waits for.
@pytest.mark.parametrize('server', ['absent', 'silent', 'silent after login'])
def test_a_proxmox_that_never_answers_keeps_nobody_waiting(world, outage, server):  # noqa: F811
    world.lab()
    world.order('proxmox', 'aws')
    world.proxmox = ProxmoxBackend()
    client = world.user('s')
    with world.app.app_context():
        db.session.add(VMRecord(
            vmid=700, vm_name='student-s-lab0', vm_type='qemu', node='n1', memory=2048,
            template_name='Lab/lab0', student_name='s', deployment_id='old',
            created_by_user_id=User.query.filter_by(login_id='s').one().id,
            expires_at=datetime.now() + timedelta(hours=1)))
        db.session.commit()
    if server == 'silent after login':
        outage.log_in()
    outage.accepts = server != 'absent'

    def within_a_page(request):
        before = outage.waited
        answer = request()
        assert outage.waited - before <= PAGE_SECONDS
        assert 'pve.example.test' not in str(answer)
        return answer

    assert within_a_page(lambda: notices(client)) == [['unreachable']]
    status, offer = within_a_page(lambda: deploy(client))
    assert status == 409 and offer['replacement_available'] is True
    assert within_a_page(lambda: confirm(client, offer))[1]['success']
    assert world.records() == [('s', 'proxmox', None, True), ('s', 'aws', 2, False)]
    assert within_a_page(lambda: notices(client)) == [['unreachable', 'replaced'], []]

    # Somebody without a lab: the known outage costs no further wait.
    waited = outage.waited
    assert deploy(world.user('t'))[1]['success']
    assert world.places()[-1] == 'aws' and outage.waited == waited
    assert world.alerts() == ['backend_down']


# Catches the replaced machine, still there until the next expiry pass, being
# taken for a complete lab the student already has.
def test_a_returned_backend_starts_a_fresh_lab_not_the_replaced_one(
        world, stranded, clock, monkeypatch):
    replace_lab(stranded)
    assert destroy(stranded, 'Lab').get_json()['success']
    world.back('proxmox')
    clock['now'] += 60
    answer = deploy(stranded)[1]
    assert answer['success']
    assert ('s', 'proxmox', 1, False) in world.records()
    # Only the expiry pass, which proves what it deletes, removes the old one.
    assert len(world.cluster.guests) == 3
    expiry_pass(world, monkeypatch)
    assert world.records() == [('s', 'proxmox', 1, False)]
    assert len(world.cluster.guests) == 2  # The template and the new machine.


# --- what a replacement may delete --------------------------------------------------

def lose_commit_answer(monkeypatch, landed=True, error=None):
    """The database connection drops, or `error` strikes, while the
    deployment's records commit."""
    real, write_record = db.session.commit, vm_creation.log_vm_to_database
    armed = []

    def record(*args, **kwargs):
        armed.append(True)
        return write_record(*args, **kwargs)

    def commit():
        if not armed:
            return real()
        armed.clear()
        monkeypatch.setattr(vm_creation, 'log_vm_to_database', write_record)
        if landed:
            real()
        raise error or OperationalError('COMMIT', {}, Exception('server has gone away'))
    monkeypatch.setattr(vm_creation, 'log_vm_to_database', record)
    monkeypatch.setattr(db.session, 'commit', commit)


def test_a_commit_that_landed_without_an_answer_keeps_the_new_lab(
        world, stranded, monkeypatch):
    offer = deploy(stranded)[1]
    lose_commit_answer(monkeypatch)
    assert confirm(stranded, offer)[1]['success']
    assert len(world.aws.instances) == 1
    assert world.records() == [('s', 'proxmox', 1, True), ('s', 'aws', 2, False)]


def test_a_commit_that_did_not_land_cleans_up_and_keeps_the_old_lab(
        world, stranded, monkeypatch):
    offer = deploy(stranded)[1]
    lose_commit_answer(monkeypatch, landed=False)
    assert not confirm(stranded, offer)[1]['success']
    assert world.aws.instances == {}
    assert world.records() == [('s', 'proxmox', 1, False)]


def test_a_commit_nobody_can_confirm_deletes_nothing(world, monkeypatch, clock):
    monkeypatch.setattr(config, 'AWS_MAX_VMS', 1)
    world.lab()
    world.order('aws')
    client, other = world.user('s'), world.user('other-student')
    lose_commit_answer(monkeypatch, landed=False)
    monkeypatch.setattr(vm_creation, '_commit_outcome', lambda *_args: None, raising=False)
    answer = deploy(client)[1]
    assert world.why(answer) == 'not_recorded' and answer['job']['state'] == 'unconfirmed'
    assert len(world.aws.instances) == 1
    clock['now'] += 16 * 60
    assert not deploy(other)[1]['success'] and world.aws.creates == 1
    # The records never arrived, so the expiry pass finds and removes it.
    for _ in range(2):
        expiry_pass(world, monkeypatch)
    assert world.aws.instances == {} and deploy(other)[1]['success']


def _another_guest(config_):
    return {'description': 'Expires: 2030-01-01T00:00:00', 'vmgenid': 'other'}


def _a_restored_copy(config_):
    return dict(config_, vmgenid='new after the restore')


def _made_before_the_upgrade(config_):
    return dict(config_, description=config_['description'].split('\n')[0])


@pytest.mark.parametrize('config_of', [
    _another_guest, _a_restored_copy, _made_before_the_upgrade])
def test_recovery_deletes_only_the_guest_that_was_replaced(
        world, stranded, clock, monkeypatch, config_of):
    assert replace_lab(stranded)[1]['success']
    [vmid] = set(world.cluster.guests) - {TEMPLATE}
    old = world.cluster.guests.pop(vmid)
    world.cluster.add_guest(vmid, old['name'], node=old['node'], status='running')
    world.cluster.guests[vmid]['config'].update(config_of(old['config']))
    world.back('proxmox')
    for _ in range(2):
        clock['now'] += 60
        expiry_pass(world, monkeypatch)
    assert world.cluster.guests[vmid]['status'] == 'running'
    assert world.records() == [('s', 'proxmox', 1, True), ('s', 'aws', 2, False)]
    assert world.alerts().count('replaced_lab_unproven') == 1
    # Staff can still remove it, and the record with it.
    admin = world.user('root', admin=True)
    with world.app.app_context():
        record_id = VMRecord.query.filter_by(vmid=vmid).one().id
    assert admin.post('/admin/bulk-destroy',
                      json=chosen(world.app, record_id)).get_json()['success']
    assert vmid not in world.cluster.guests


def test_an_extension_keeps_the_proof_of_what_the_guest_is(world, stranded, clock, monkeypatch):
    world.back('proxmox')
    with world.app.app_context():
        VMRecord.query.update({'expires_at': datetime.now() + timedelta(minutes=5)})
        db.session.commit()
    assert extend(stranded, 'Lab').get_json()['extended_count'] == 1
    world.down('proxmox')
    assert replace_lab(stranded)[1]['success']
    world.back('proxmox')
    clock['now'] += 60
    expiry_pass(world, monkeypatch)
    assert set(world.cluster.guests) == {TEMPLATE}


# Catches a new lab that is marked as the old one and destroyed: the old record
# went meanwhile, and SQLite gives its number away again.
def test_a_replacement_never_marks_itself(world, stranded, monkeypatch):
    offer, create = deploy(stranded)[1], world.aws.create

    def while_the_old_one_goes(*arguments, **options):
        with world.app.app_context():
            VMRecord.query.filter_by(backend='proxmox').delete()
            db.session.commit()
        return create(*arguments, **options)
    monkeypatch.setattr(world.aws, 'create', while_the_old_one_goes)
    assert confirm(stranded, offer)[1]['success']
    assert world.records() == [('s', 'aws', 2, False)]


# An offer for one lab stays open in a tab while the student moves on to another.
def test_an_old_offer_does_not_confirm_the_loss_of_another_lab(
        world, stranded, clock, monkeypatch):
    offer = deploy(stranded)[1]
    world.back('proxmox')
    clock['now'] += 60
    expiry_pass(world, monkeypatch)
    assert destroy(stranded, 'Lab').get_json()['success']
    assert deploy(stranded, 'Second')[1]['success']
    clock['now'] += 60
    world.down('proxmox')
    status, answer = confirm(stranded, offer)
    assert status == 409 and answer['replacement_available'] is True
    assert 'Your labs changed' in answer['error'] and 'Second' in answer['error']
    assert world.aws.creates == 0
    assert world.records() == [('s', 'proxmox', 1, False)]


def test_an_offer_confirms_only_the_lab_it_was_made_for(world, stranded):
    offer = deploy(stranded)[1]
    assert confirm(stranded, offer, 'Second')[0] == 409
    assert world.aws.creates == 0


@pytest.mark.parametrize('order', [('proxmox', 'aws'), ('aws', 'proxmox')])
def test_a_source_that_returns_keeps_its_lab(world, stranded, clock, monkeypatch, order):
    world.order(*order)
    offer = deploy(stranded, 'Second')[1]
    real = vm_creation._replacement

    def returns_right_after(*args, **kwargs):
        decision = real(*args, **kwargs)
        world.back('proxmox')
        clock['now'] += backend_health.DOWN_RETRY_SECONDS + 1
        return decision
    monkeypatch.setattr(vm_creation, '_replacement', returns_right_after)
    status, answer = confirm(stranded, offer, 'Second')
    assert world.why(answer) == 'old_lab_back'
    assert 'Proxmox' not in json.dumps(answer)
    assert world.records() == [('s', 'proxmox', 1, False)] and world.aws.creates == 0
    assert len(world.cluster.guests) == 2


def test_a_lost_jumpbox_offers_a_replacement_too(world, clock, monkeypatch):
    world.lab()
    world.order('proxmox', 'aws')
    client = world.user('s')
    assert deploy(client)[1]['success']
    clock['now'] += 60
    with world.app.app_context():
        db.session.add(ProtectedVlanVerification(
            id=1, revision='r', status='unreachable', observed_at=clock['now']))
        db.session.commit()
    answer = deploy(client)[1]
    assert answer['replacement_available'] is True
    assert 'deleted within a few minutes' in answer['error']
    assert notices(client) == [['unreachable']]
    assert confirm(client, answer)[1]['success']
    assert world.places() == ['proxmox', 'aws']
    # The API still answers, so the old lab does not have to wait.
    expiry_pass(world, monkeypatch)
    assert world.places() == ['aws'] and set(world.cluster.guests) == {TEMPLATE}


def test_a_lab_on_a_backend_the_order_dropped_gets_no_twin(world):
    world.lab()
    world.order('aws', 'gcp')
    admin = world.user('root', admin=True)
    assert deploy(admin)[1]['success']
    world.order('gcp')
    status, answer = deploy(admin)
    assert world.why(answer) == 'runs_already'
    assert 'already runs on AWS' in job_of(world.app, answer).detail
    assert world.gcp.creates == 0 and world.places() == ['aws']


# Staff can use the name of the place; a student is not told it.
def test_only_staff_read_where_a_lost_lab_is(world, clock):
    world.lab()
    world.order('proxmox', 'aws')
    admin = world.user('root', admin=True)
    assert deploy(admin)[1]['success']
    clock['now'] += 60
    world.down('proxmox')
    answer = deploy(admin)[1]
    assert answer['replacement_available'] and 'Proxmox is down' in answer['error']


def test_a_lost_lab_on_a_backend_the_order_dropped_can_be_replaced(world, stranded):
    world.order('aws')
    assert replace_lab(stranded)[1]['success']
    assert world.records() == [('s', 'proxmox', 1, True), ('s', 'aws', 1, False)]


# --- a backend that goes away while the expiry pass runs ----------------------------

def test_an_outage_during_the_pass_costs_one_read_and_no_retry(world, monkeypatch):
    world.lab()
    world.fill('proxmox', 5)
    world.fill('aws', 1, first=30000)
    with world.app.app_context():
        VMRecord.query.update({'expires_at': datetime.now() - timedelta(hours=1)})
        db.session.commit()
    for index in range(5):
        world.cluster.add_guest(20000 + index, f'other-{20000 + index}', node='n1')
    reads = []

    def gone():
        reads.append(True)
        raise requests.ConnectTimeout('timed out')
    real = world.cluster.handle

    def handle(method, parts, kwargs):
        if parts == ('cluster', 'resources'):
            gone()
        return real(method, parts, kwargs)
    monkeypatch.setattr(world.cluster, 'handle', handle)
    world.proxmox.probe_error = BackendUnreachable('timed out')
    expiry_pass(world, monkeypatch)
    assert len(reads) == 1
    with world.app.app_context():
        assert VMRecord.query.filter_by(backend='aws').count() == 0
        assert [r.deletion_retry_count for r in VMRecord.query] == [0] * 5
    assert len(world.cluster.guests) == 6


# The release before deploy_order extends a replaced lab together with its
# replacement, so no such lab may be left when it takes over.
@pytest.mark.parametrize('document', ['CLOUD_BACKENDS.md', 'DEPLOY-FROM-RELEASE.md'])
def test_the_documented_rollback_query_finds_what_must_go_first(
        world, stranded, clock, monkeypatch, document):
    text = (Path(__file__).parents[1] / 'docs' / document).read_text(encoding='utf-8')
    found = re.search(r"SELECT 'replaced lab'.*?;", text, flags=re.S)
    assert found, 'the rollback instructions have no gate'

    def blocking():
        with world.app.app_context():
            return [(row[0], row[3], row[4]) for row in db.session.execute(sql(found[0]))]
    assert replace_lab(stranded)[1]['success']
    world.aws.fail_create_after_launch = world.aws.lagging = True
    deploy(world.user('t'))
    assert blocking() == [('replaced lab', 's', 'proxmox'), ('unsettled launch', 't', 'aws')]
    world.aws.lagging = False
    world.back('proxmox')
    clock['now'] += 60
    expiry_pass(world, monkeypatch)
    assert blocking() == []


def test_extend_and_destroy_act_on_the_replacement_only(world, stranded):
    replace_lab(stranded)
    with world.app.app_context():
        VMRecord.query.filter_by(backend='aws').update(
            {'expires_at': datetime.now() + timedelta(minutes=5)})
        old = VMRecord.query.filter_by(backend='proxmox').one().expires_at
        db.session.commit()
    assert extend(stranded, 'Lab').get_json()['extended_count'] == 1
    with world.app.app_context():
        assert VMRecord.query.filter_by(backend='proxmox').one().expires_at == old
    assert destroy(stranded, 'Lab').get_json()['success']
    assert world.records() == [('s', 'proxmox', 1, True)]
    assert world.aws.instances == {}


def test_destroying_a_lost_lab_answers_at_once(world, stranded):
    deploy(stranded)
    answer = destroy(stranded, 'Lab').get_json()
    assert world.why(answer) == 'unreachable' and answer['job']['state'] == 'unconfirmed'
    assert world.records() == [('s', 'proxmox', 1, False)]


def test_an_administrator_does_not_get_a_twin_either(world, clock):
    world.lab()
    world.order('proxmox', 'aws')
    admin = world.user('root', admin=True)
    assert deploy(admin)[1]['success']
    clock['now'] += 60
    world.down('proxmox')
    assert deploy(admin)[1]['replacement_available'] is True
    assert world.aws.creates == 0


def test_a_second_click_finds_the_lab_on_a_later_tier(world):
    world.lab()
    world.order('proxmox', 'aws', proxmox={'max_vms': 1})
    world.fill('proxmox', 1)
    admin = world.user('root', admin=True)
    assert deploy(admin)[1]['success']
    with world.app.app_context():
        VMRecord.query.filter_by(student_name='other').delete()
        db.session.commit()
    answer = deploy(admin)[1]
    assert answer['success'] and answer['job']['launch'] == key_of_lab(world.app, 'Lab')
    assert world.places() == ['aws']


# --- afterwards the record decides ----------------------------------------------------------

def test_expiry_acts_on_the_backend_in_the_record(app, world, clock, monkeypatch):
    from tests.test_backend_health import one_pass
    world.lab()
    world.order('proxmox', 'aws')
    world.down('proxmox')
    deploy(world.user('s'))
    # The order changes; the running lab does not.
    world.order('gcp', 'proxmox')
    with app.app_context():
        record = VMRecord.query.one()
        assert VMRef.from_record(record).backend == 'aws'
        record.expires_at = datetime.now() - timedelta(minutes=1)
        db.session.commit()
    one_pass(app, monkeypatch, world.catalog)
    assert world.records() == [] and world.aws.instances == {}
