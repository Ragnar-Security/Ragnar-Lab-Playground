"""Deploying through a deploy_order, end to end through /create: which tier a
lab lands on, what is passed over, what stops the search, and what a student
whose lab is on a lost backend may do."""

import importlib
import json
import threading
from datetime import datetime, timedelta

import pytest

from app import backend_health, coordination, network_protection
from app.backends import register_backend_factory
from app.backends.base import (
    AdmissionRefused, BackendError, BackendUnreachable, InventoryUnavailable, VMRef,
)
from app.backends.cloud_admission import reserve_cloud_capacity
from app.backends.proxmox import ProxmoxBackend
from app.models import (
    AlertOutbox, DeployOrderEvent, NodeMemoryReservation, ProtectedVlanVerification, User,
    VMIDReservation, VMRecord, db,
)
from app.routes import vm_creation
from tests.backends.fake_backend import FakeBackend
from tests.backends.proxmox_case import forget_proxmox_caches
from tests.test_bundle_admission import Cluster

config = importlib.import_module('app.config')
TEMPLATE = 9000
ORDERS = [('proxmox', 'aws', 'gcp'), ('aws', 'gcp', 'proxmox')]


class Cloud(FakeBackend):
    """A cloud that admits through the real ledger and its real cap, and
    counts every request that could change something."""

    def __init__(self, name):
        super().__init__(name)
        self.creates = 0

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

    def create(self, spec, location, *, heartbeat):
        self.creates += 1
        return super().create(spec, location, heartbeat=heartbeat)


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
            self.cluster.cluster_error = self.cluster.nodes_error = ConnectionError('no route')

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
    monkeypatch.setattr(vm_creation, 'get_proxmox_connection', lambda: world.cluster)
    monkeypatch.setattr('app.routes.vm_listing.load_template_config', lambda: world.catalog)
    monkeypatch.setattr('app.template_manager.load_template_config', lambda: world.catalog)
    yield world
    forget_proxmox_caches()


def deploy(client, lab='Lab', **form):
    response = client.post('/create', data={'deployment_group': lab, **form})
    return response.status_code, response.get_json()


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
    status, answer = deploy(world.user('last'))
    assert (status, answer['error']) == (503, vm_creation.ALL_CAPACITY_IN_USE)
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
    status, answer = deploy(client)
    assert status == 200 and not answer['success']
    assert 'No suitable nodes available' in answer['error']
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
    status, answer = deploy(world.user('s'))
    assert (status, answer['error']) == (503, vm_creation.NOTHING_REACHABLE)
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
    status, answer = deploy(world.user('s'))
    assert (status, answer['error']) == (503, vm_creation.NOTHING_REACHABLE)
    admin = deploy(world.user('root', admin=True))[1]['error']
    assert 'proxmox is down: no route to host' in admin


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
        status, answer = deploy(world.user(name))
        assert (status, answer['error']) == (503, vm_creation.NEEDS_STAFF)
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
        assert deploy(world.user(name))[0] == 503
    assert world.gcp.creates == 0
    assert world.alerts() == ['deploy_order_stopped']


def test_an_unreadable_but_answering_inventory_stops(world):
    world.lab()
    world.order('aws', 'gcp')

    def broken():
        raise BackendError('malformed page')
    world.aws.list_managed = broken
    assert deploy(world.user('s'))[0] == 503
    assert world.gcp.creates == 0


def test_a_placement_nobody_could_work_out_does_not_buy_a_machine(world, monkeypatch):
    from app import proxmox_service
    monkeypatch.setattr(proxmox_service, 'PLACEMENT_SEARCH_STEPS', 1, raising=False)
    world.lab(machines=2)
    world.order('proxmox', 'aws', proxmox={'max_memory_percent': 17})
    status, answer = deploy(world.user('s'))
    assert status == 503 and 'could not be worked out' in answer['error']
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
    assert 'Proxmox is down' in answer['error']
    assert world.records() == [('s', 'proxmox', 1, False)]
    status, answer = deploy(stranded, replace_unreachable='true')
    assert answer['success']
    assert world.records() == [('s', 'proxmox', 1, True), ('s', 'aws', 2, False)]


def test_a_student_cannot_collect_machines(world, stranded, clock):
    """However often backends go away: one usable and one lost lab at most."""
    assert deploy(stranded, replace_unreachable='true')[1]['success']
    for lab in ('Lab', 'Second'):
        assert not deploy(stranded, lab, replace_unreachable='true')[1]['success']
    clock['now'] += 60
    world.down('aws')
    for lab in ('Lab', 'Second'):
        status, answer = deploy(stranded, lab, replace_unreachable='true')
        assert status == 409 and 'replacement_available' not in answer
        assert 'already replaced' in answer['error']
    assert world.gcp.creates == 0
    assert len(world.records()) == 2


def test_two_replacement_requests_at_once_start_one(world, stranded):
    barrier = threading.Barrier(2)
    answers = []

    def run():
        client = world.app.test_client()
        client.post('/auth/login', data={'login_id': 's', 'password': 'password123'})
        barrier.wait()
        answers.append(deploy(client, replace_unreachable='true')[1]['success'])
    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert sorted(answers) == [False, True]
    assert world.aws.creates == 1


def test_a_replacement_that_fails_leaves_the_old_lab_alone(world, stranded):
    world.aws.fail_next_create = True
    assert not deploy(stranded, replace_unreachable='true')[1]['success']
    assert world.records() == [('s', 'proxmox', 1, False)]


@pytest.mark.parametrize('case', ['back', 'stop', 'pinned'])
def test_no_replacement_without_a_reason_or_a_place(world, stranded, clock, case):
    if case == 'back':
        world.back('proxmox')
    elif case == 'stop':
        world.catalog['on_unavailable'] = 'stop'
    else:
        world.lab('Pinned', backend='aws')
    answer = deploy(stranded, 'Pinned' if case == 'pinned' else 'Lab',
                    replace_unreachable='true')[1]
    assert not answer['success'] and 'already have an active' in answer['error']
    assert world.aws.creates == 0


def test_the_replaced_lab_is_destroyed_when_its_backend_returns(
        app, world, stranded, clock, monkeypatch):
    from tests.test_backend_health import one_pass
    assert deploy(stranded, replace_unreachable='true')[1]['success']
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


def test_the_cards_show_the_lost_lab_and_its_replacement(world, stranded):
    deploy(stranded)
    [card] = cards(stranded)
    assert card['unreachable'] == 'Proxmox' and 'replaced' not in card
    deploy(stranded, replace_unreachable='true')
    lost, new = sorted(cards(stranded), key=lambda card: 'replaced' not in card)
    assert (lost['replaced'], lost['unreachable'], lost['vm_count']) == (True, 'Proxmox', 1)
    assert 'unreachable' not in new and new['vm_count'] == 1


# Catches the replaced machine, still there until the next expiry pass, being
# taken for a complete lab the student already has.
def test_a_returned_backend_starts_a_fresh_lab_not_the_replaced_one(world, stranded, clock):
    deploy(stranded, replace_unreachable='true')
    stranded.post('/destroy', data={'deployment_group': 'Lab'})
    world.back('proxmox')
    clock['now'] += 60
    answer = deploy(stranded)[1]
    assert answer['success'] and 'already_deployed' not in answer
    assert world.records() == [('s', 'proxmox', 1, False)]
    assert len(world.cluster.guests) == 2  # The template and the new machine.


def cards(client):
    [student] = client.get('/list').get_json()['students']
    return student['deployment_groups']


def test_extend_and_destroy_act_on_the_replacement_only(world, stranded):
    deploy(stranded, replace_unreachable='true')
    with world.app.app_context():
        VMRecord.query.filter_by(backend='aws').update(
            {'expires_at': datetime.now() + timedelta(minutes=5)})
        old = VMRecord.query.filter_by(backend='proxmox').one().expires_at
        db.session.commit()
    form = {'deployment_group': 'Lab', 'deployment_scope': 'individual'}
    assert stranded.post('/extend', data=form).get_json()['extended_count'] == 1
    with world.app.app_context():
        assert VMRecord.query.filter_by(backend='proxmox').one().expires_at == old
    assert stranded.post('/destroy', data=form).get_json()['destroyed_count'] == 1
    assert world.records() == [('s', 'proxmox', 1, True)]
    assert world.aws.instances == {}


def test_destroying_a_lost_lab_answers_at_once(world, stranded):
    deploy(stranded)
    answer = stranded.post('/destroy', data={'deployment_group': 'Lab'}).get_json()
    assert not answer['success'] and 'Proxmox cannot be reached' in answer['error']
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
    assert deploy(admin)[1]['already_deployed'] is True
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
