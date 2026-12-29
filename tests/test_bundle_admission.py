"""Admission of a whole deployment: all machines or none, "full" only from an
inventory that was really read, and thresholds counted over everything the
portal holds."""

import importlib
import threading
import time
from datetime import datetime, timedelta

import pytest
import requests
from proxmoxer.core import ResourceException

from app import coordination, proxmox_service
from app.backends.base import (
    AdmissionRefused, CapacityExhausted, InventoryUnavailable, MachineNeed, TierLimits,
)
from app.backends.cloud_admission import reserve_cloud_capacity
from app.backends.proxmox import ProxmoxBackend
from app.models import NodeMemoryReservation, VMRecord, db
from tests.test_live_contract_guards import FakeProxmox

config = importlib.import_module('app.config')
GIB = 1024 ** 3
# Deterministic: no fixed node, the best score wins.
BEST = {'enabled': False, 'fixed_node': '', 'cpu_threshold': 80.0, 'memory_threshold': 85.0}


class Cluster(FakeProxmox):
    """FakeProxmox whose node reads can fail or report a node as down."""

    def __init__(self, **nodes):
        super().__init__()
        self.extra_nodes = list(nodes)
        self.node_memory = {
            name: {'total': total * GIB, 'used': used * GIB}
            for name, (total, used) in nodes.items()}
        self.offline = set()
        self.node_errors = {}
        self.nodes_error = None

    def handle(self, method, parts, kwargs):
        if parts == ('nodes',):
            if self.nodes_error is not None:
                raise self.nodes_error
            return [dict(row, status='offline' if row['node'] in self.offline else 'online')
                    for row in super().handle(method, parts, kwargs)]
        if len(parts) == 3 and parts[2] == 'status':
            if parts[1] in self.offline:
                raise ResourceException(595, 'No route to host', '')
            if parts[1] in self.node_errors:
                raise self.node_errors[parts[1]]
        return super().handle(method, parts, kwargs)


def machines(count, gib=2, *locations):
    return [MachineNeed(gib * 1024, 1, locations)] * count


def admit(cluster, needs, bundle='a' * 32, limits=TierLimits(), balancing=BEST):
    return ProxmoxBackend(client=cluster).admit_bundle(
        needs, reservation_ids=[f'{bundle}:{i}' for i in range(len(needs))],
        load_balancing_config=balancing, limits=limits)


def ledger():
    return NodeMemoryReservation.query.count()


@pytest.fixture(autouse=True)
def context(app):
    with app.app_context():
        yield


# --- full is only what was verified ----------------------------------------

def test_every_node_read_and_over_its_limit_is_full():
    cluster = Cluster(n1=(64, 60), n2=(64, 58))
    with pytest.raises(CapacityExhausted) as refused:
        admit(cluster, machines(1))
    assert 'n1' in refused.value.detail and 'n2' in refused.value.detail
    # A student sees the message, so it names no node.
    assert 'n1' not in str(refused.value)


def test_a_known_offline_node_does_not_hide_that_the_rest_is_full():
    cluster = Cluster(n1=(64, 60), n2=(64, 1))
    cluster.offline = {'n2'}
    with pytest.raises(CapacityExhausted):
        admit(cluster, machines(1))


DENIED = ResourceException(403, 'Forbidden', 'Permission check failed')
DOWN = requests.ConnectionError('refused')


def _nodes_unreadable(cluster):
    cluster.nodes_error = DOWN


def _node_unreadable(cluster):
    cluster.node_errors = {'n1': ResourceException(596, 'Broken pipe', '')}


def _all_offline(cluster):
    cluster.offline = {'n1', 'n2'}


def _no_nodes(cluster):
    cluster.extra_nodes = []


def _guests_unreadable(cluster):
    cluster.cluster_error = DOWN


@pytest.mark.parametrize('damage', [
    _nodes_unreadable, _node_unreadable, _all_offline, _no_nodes, _guests_unreadable])
def test_an_unusable_inventory_is_unavailable_never_full(damage):
    cluster = Cluster(n1=(64, 60), n2=(64, 60))
    damage(cluster)
    with pytest.raises(InventoryUnavailable):
        admit(cluster, machines(1))
    assert ledger() == 0


def _nodes_denied(cluster):
    cluster.nodes_error = DENIED


def _node_denied(cluster):
    cluster.node_errors = {'n1': DENIED, 'n2': DENIED}


def _guests_denied(cluster):
    cluster.cluster_error = DENIED


@pytest.mark.parametrize('damage, needs', [
    (_nodes_denied, machines(1)),
    (_node_denied, machines(1)),
    (_guests_denied, machines(1)),
    (lambda cluster: None, machines(1, 2, 'absent-node')),
    (lambda cluster: None, machines(1, 100)),
    (lambda cluster: None, [MachineNeed(1024, 99)]),
])
def test_a_mistake_is_neither_full_nor_unavailable(damage, needs):
    cluster = Cluster(n1=(64, 60), n2=(64, 60))
    damage(cluster)
    with pytest.raises(AdmissionRefused) as refused:
        admit(cluster, needs)
    assert type(refused.value) is AdmissionRefused
    assert ledger() == 0


def test_a_fixed_node_without_the_image_is_a_mistake():
    cluster = Cluster(n1=(64, 1), n2=(64, 1))
    with pytest.raises(AdmissionRefused) as refused:
        admit(cluster, machines(1, 2, 'n2'), balancing=dict(BEST, fixed_node='n1'))
    assert type(refused.value) is AdmissionRefused


def test_a_missing_cloud_cap_is_a_mistake():
    with pytest.raises(AdmissionRefused) as refused:
        reserve_cloud_capacity('aws', 'zone-a', None, ['x:0'], 5)
    assert type(refused.value) is AdmissionRefused


# --- all or none -------------------------------------------------------------

def test_a_deployment_that_only_partly_fits_reserves_nothing():
    cluster = Cluster(n1=(16, 8))
    with pytest.raises(CapacityExhausted):
        admit(cluster, machines(3, 3))
    assert ledger() == 0
    assert admit(cluster, machines(2, 3)) == ['n1', 'n1']
    assert ledger() == 2


def test_two_deployments_never_share_the_last_places():
    """Three places and two deployments of two: one lands whole, the other not
    at all, whichever comes first."""
    cluster = Cluster(n1=(20, 10))
    barrier = threading.Barrier(2)
    outcomes = {}

    def deploy(name):
        barrier.wait()
        try:
            outcomes[name] = admit(cluster, machines(2, 3), bundle=name * 32)
        except AdmissionRefused as refused:
            outcomes[name] = type(refused)

    run_in_threads(deploy, 'a', 'b')
    assert sorted(map(str, outcomes.values())) == sorted(
        map(str, [['n1', 'n1'], CapacityExhausted]))
    assert ledger() == 2


def run_in_threads(target, *names):
    from flask import current_app
    app = current_app._get_current_object()

    def run(name):
        with app.app_context():
            target(name)

    threads = [threading.Thread(target=run, args=(name,)) for name in names]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
        assert not thread.is_alive()


def test_the_most_constrained_machine_is_placed_first():
    # Template order would put the free machine on the roomier n1, the only
    # node that holds the other one's image.
    cluster = Cluster(n1=(16, 10), n2=(16, 11))
    needs = [MachineNeed(4096, 1), MachineNeed(4096, 1, ('n1',))]
    assert admit(cluster, needs) == ['n2', 'n1']


def packed(cluster, sizes, limits):
    return admit(cluster, [MachineNeed(int(gib * 1024), 1) for gib in sizes], limits=limits)


# Going by the best score, 6 and 4 land on different nodes and the last 3 has no
# place, although 6+4 and 4+3+3 fill two nodes of 10 GiB exactly.
def test_a_deployment_that_fits_is_never_called_full():
    cluster = Cluster(n1=(100, 70), n2=(100, 70))
    limits = TierLimits(max_memory_percent=80)
    nodes = packed(cluster, (6, 4, 4, 3, 3), limits)
    load = {name: sum(gib for gib, node in zip((6, 4, 4, 3, 3), nodes) if node == name)
            for name in ('n1', 'n2')}
    assert load == {'n1': 10, 'n2': 10}
    assert ledger() == 5


def test_a_deployment_that_really_does_not_fit_is_full():
    cluster = Cluster(n1=(100, 70), n2=(100, 70))
    with pytest.raises(CapacityExhausted):
        packed(cluster, (7, 7, 4), TierLimits(max_memory_percent=80))
    assert ledger() == 0


def test_a_search_that_runs_out_of_steps_does_not_claim_full(monkeypatch):
    monkeypatch.setattr(proxmox_service, 'PLACEMENT_SEARCH_STEPS', 3, raising=False)
    cluster = Cluster(n1=(100, 70), n2=(100, 70))
    with pytest.raises(AdmissionRefused) as refused:
        packed(cluster, (6, 4, 4, 3, 3), TierLimits(max_memory_percent=80))
    assert not isinstance(refused.value, (CapacityExhausted, InventoryUnavailable))
    assert 'could not be told' in refused.value.detail
    assert ledger() == 0


# The worst case for the search: many machines of different sizes that miss by
# a hair. It holds the admission lock, so it has to give up quickly.
def test_the_search_is_bounded_in_time():
    cluster = Cluster(**{f'n{i}': (100, 70) for i in range(6)})
    sizes = [2.5 + i / 64 for i in range(24)]
    began = time.monotonic()
    with pytest.raises(AdmissionRefused):
        packed(cluster, sizes, TierLimits(max_memory_percent=80))
    assert time.monotonic() - began < 5


# --- thresholds --------------------------------------------------------------

def test_memory_threshold_is_exact_and_counts_promised_memory():
    # 100 GiB, 70 in use. Two machines of 5 GiB end at exactly 80 %.
    cluster = Cluster(n1=(100, 70))
    limits = TierLimits(max_memory_percent=80)
    assert admit(cluster, machines(1, 5), 'a' * 32, limits) == ['n1']
    assert admit(cluster, machines(1, 5), 'b' * 32, limits) == ['n1']
    with pytest.raises(CapacityExhausted) as refused:
        admit(cluster, machines(1, 1), 'c' * 32, limits)
    assert '80%' in refused.value.detail
    # The site's own limit alone still has room: the tier is what is full.
    assert admit(cluster, machines(1, 1), 'c' * 32) == ['n1']


def test_memory_threshold_never_loosens_the_configured_one():
    cluster = Cluster(n1=(100, 90))
    with pytest.raises(CapacityExhausted):
        admit(cluster, machines(1, 1), limits=TierLimits(max_memory_percent=99))


@pytest.mark.parametrize('backend', ['proxmox', 'aws'])
def test_two_students_at_the_last_place_get_one(backend):
    cluster = Cluster(n1=(500, 10))
    add_records(backend, 29)
    barrier = threading.Barrier(2)
    outcomes = {}

    def deploy(name):
        barrier.wait()
        try:
            if backend == 'proxmox':
                admit(cluster, machines(1), name * 32, TierLimits(max_vms=30))
            else:
                reserve_cloud_capacity('aws', 'zone-a', 40, [f'{name * 32}:0'], 30)
            outcomes[name] = 'placed'
        except CapacityExhausted:
            outcomes[name] = 'full'

    run_in_threads(deploy, 'a', 'b')
    assert sorted(outcomes.values()) == ['full', 'placed']


def add_records(backend, count, deployment='r' * 32, destroyed=False, first=5000):
    db.session.add_all(VMRecord(
        vmid=first + i, vm_name=f'vm-{first + i}', vm_type='qemu', node='n1', memory=0,
        template_name='Lab/vm', student_name='someone', backend=backend,
        deployment_id=deployment, destroyed=destroyed,
        expires_at=datetime.now() + timedelta(hours=1)) for i in range(count))
    db.session.commit()


def test_machine_threshold_counts_only_its_own_backends_live_machines():
    cluster = Cluster(n1=(500, 10))
    add_records('proxmox', 2)
    add_records('aws', 5, first=6000)
    add_records('proxmox', 5, destroyed=True, first=7000)
    reserve_cloud_capacity('aws', 'zone-a', 40, ['c' * 32 + ':0'])
    limits = TierLimits(max_vms=4)
    assert admit(cluster, machines(2), 'a' * 32, limits) == ['n1', 'n1']
    with pytest.raises(CapacityExhausted, match='No suitable') as refused:
        admit(cluster, machines(1), 'b' * 32, limits)
    assert refused.value.detail == '4 of 4 machines in use'


@pytest.mark.parametrize('cap, tier, admitted', [(2, 30, 2), (30, 2, 2), (3, None, 3)])
def test_the_hard_cap_wins_over_the_catalog(cap, tier, admitted):
    for index in range(admitted):
        reserve_cloud_capacity('aws', 'zone-a', cap, [f'{index}:0'], tier)
    with pytest.raises(CapacityExhausted, match=f'cap of {admitted}'):
        reserve_cloud_capacity('aws', 'zone-a', cap, ['last:0'], tier)


def test_a_cloud_deployment_is_admitted_whole_or_not_at_all():
    reserve_cloud_capacity('aws', 'zone-a', 3, ['a:0', 'a:1'])
    with pytest.raises(CapacityExhausted, match='room for 1 of the 2'):
        reserve_cloud_capacity('aws', 'zone-a', 3, ['b:0', 'b:1'])
    assert ledger() == 2


# A deployment's records commit just before its reservations go. Counted
# twice in between, it would push the next student to the next tier too early.
def test_a_deployment_between_commit_and_release_counts_once():
    deployment = 'd' * 32
    reserve_cloud_capacity('aws', 'zone-a', 3, [f'{deployment}:0', f'{deployment}:1'])
    add_records('aws', 2, deployment=deployment)
    reserve_cloud_capacity('aws', 'zone-a', 3, ['e:0'])
    with pytest.raises(CapacityExhausted):
        reserve_cloud_capacity('aws', 'zone-a', 3, ['f:0'])


def test_an_expired_reservation_frees_its_place(monkeypatch):
    now = coordination.lease_clock()
    reserve_cloud_capacity('aws', 'zone-a', 1, ['a:0'])
    monkeypatch.setattr(coordination, 'lease_clock',
                        lambda: now + proxmox_service.RESERVATION_TTL_SECONDS + 5)
    reserve_cloud_capacity('aws', 'zone-a', 1, ['b:0'])
