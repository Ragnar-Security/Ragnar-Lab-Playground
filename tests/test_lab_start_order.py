"""Ordered labs: clones in parallel, then each wave started with a confirmed
start once the machines it waits for are ready, inside one fail-closed lease
window. A check that fails or times out fails the deploy and cleans up every
machine; nothing is committed as a live lab. Labs without start_after start
inside create exactly as before.
"""

import copy
import importlib
import time
from types import SimpleNamespace
import pytest

from app import koth_scanner, lab_order, lab_readiness
from app.models import VMIDReservation, VMRecord, db
from app.routes import vm_creation
from app.routes.vm_creation import DeployFailed, LabAddressInUse, deploy_bundle
from tests.backends.test_vm_provisioning import TEMPLATE_VMID, _qemu, proxmox_portal  # noqa: F401
from tests.test_lab_nics import _activate

config = importlib.import_module('app.config')
DC_ADDRESS = '10.101.1.10'


class FakeClock:
    """A monotonic clock that moves only when readiness sleeps."""

    def __init__(self):
        self.now = 1000.0
        self.real_sleep = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.real_sleep:
            time.sleep(self.real_sleep)


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(lab_readiness, 'CLOCK', SimpleNamespace(now=fake, sleep=fake.sleep))
    return fake


@pytest.fixture
def enabled(app, monkeypatch):
    monkeypatch.setattr(config, 'LAB_FIXED_HOSTS', '10-29')
    _activate(app)


class Lab:
    """The cluster double plus an event log of starts and probes."""

    def __init__(self, api, clock, monkeypatch):
        self.api, self.clock, self.events = api, clock, []
        # (host, port) -> list of (open_from, open_until) on the fake clock.
        self.ports = {}
        api.on_start = lambda vmid: self.events.append(('start', self.name(vmid)))
        monkeypatch.setattr(koth_scanner, 'probe_port', self.probe)

    def name(self, vmid):
        return self.api.guests[vmid]['name'].rsplit('-', 1)[-1]

    def open_port(self, port, *, at=0, until=float('inf'), host=DC_ADDRESS):
        self.ports.setdefault((host, port), []).append(
            (self.clock.now + at, self.clock.now + until))

    def probe(self, host, port, timeout=2.0):
        now = self.clock.now
        is_open = any(start <= now < end for start, end in self.ports.get((host, port), []))
        self.events.append(('probe_open' if is_open else 'probe_closed', host, port, now))
        return 'open' if is_open else 'closed'

    def starts(self):
        return [event[1] for event in self.events if event[0] == 'start']

    def deploy(self, app, templates, **kwargs):
        with app.app_context():
            records = deploy_bundle(
                deployment_group_name='Lab', templates=copy.deepcopy(templates),
                owning_identifier='student-a', entry_vlan=101, internal_vlan=201,
                uptime_minutes=60, user_id=None, **kwargs)
            for record in records:
                db.session.refresh(record)
                db.session.expunge(record)
            return {record.template_name.rsplit('/', 1)[-1]: record for record in records}


@pytest.fixture
def lab(proxmox_portal, clock, monkeypatch):
    return Lab(proxmox_portal, clock, monkeypatch)


def _calls(api, *, vmid=None):
    return [(method, parts) for method, parts, _kwargs in api.calls
            if vmid is None or parts[3:4] == (str(vmid),)]


def _live(app):
    with app.app_context():
        return VMRecord.query.filter_by(destroyed=False).count()


def _guests(api):
    return sorted(vmid for vmid in api.guests if vmid != TEMPLATE_VMID)


def dc(**keys):
    return _qemu('dc', entry_point=True, address=10, **keys)


def member(**keys):
    return _qemu('m', address=11, start_after=['dc'], **keys)


TCP_389 = {'tcp': [389], 'timeout_seconds': 60}


# --- unchanged without start_after -------------------------------------------

def _normalized(api):
    vmids = {}
    out = []
    for method, parts in _calls(api):
        if len(parts) > 3 and parts[2] in ('qemu', 'lxc') and parts[3].isdigit():
            parts = parts[:3] + (vmids.setdefault(parts[3], f'vm{len(vmids)}'),) + parts[4:]
        if parts[:1] == ('nodes',) and len(parts) > 3 and parts[2] == 'tasks':
            parts = parts[:3] + ('upid',) + parts[4:]
        out.append((method, parts))
    return out


# Catches an unordered lab gaining a readiness call, a task wait for its
# start or a status read, on any site.
@pytest.mark.parametrize('site', ['disabled', 'enabled_and_activated'])
def test_unordered_lab_starts_inside_create_as_today(app, lab, request, site):
    if site == 'enabled_and_activated':
        request.getfixturevalue('enabled')
    lab.deploy(app, [_qemu('web', entry_point=True), _qemu('db')])
    calls = _calls(lab.api)
    assert not any('agent' in parts or parts[-2:] == ('status', 'current') for _m, parts in calls)
    task_reads = [parts for _m, parts in calls if 'tasks' in parts]
    assert len(task_reads) == 2  # the two clones, as before
    assert sorted(lab.starts()) == ['db', 'web']
    assert not [e for e in lab.events if e[0].startswith('probe')]


def test_unordered_call_log_is_the_same_on_a_disabled_and_an_enabled_site(
        app, proxmox_portal, clock, monkeypatch):
    lab = Lab(proxmox_portal, clock, monkeypatch)
    lab.deploy(app, [_qemu('web', entry_point=True)])
    disabled = _normalized(lab.api)
    lab.api.calls.clear()
    with app.app_context():
        VMRecord.query.delete()
        db.session.commit()
    monkeypatch.setattr(config, 'LAB_FIXED_HOSTS', '10-29')
    _activate(app)
    for vmid in _guests(lab.api):
        del lab.api.guests[vmid]
    lab.deploy(app, [_qemu('web', entry_point=True)])
    assert _normalized(lab.api) == disabled


def test_address_only_lab_starts_inside_create_as_today(app, lab, enabled):
    records = lab.deploy(app, [dc()])
    calls = _calls(lab.api)
    assert lab.starts() == ['dc']
    assert not any('agent' in parts or parts[-2:] == ('status', 'current') for _m, parts in calls)
    assert records['dc'].lab_address == DC_ADDRESS and records['dc'].start_wave is None


# --- order --------------------------------------------------------------------

def test_member_started_only_after_dependency_ready(app, lab, enabled, clock):
    lab.open_port(389, at=90)
    records = lab.deploy(app, [dc(ready={'tcp': [389], 'timeout_seconds': 120}), member()])
    opened = next(i for i, e in enumerate(lab.events) if e[0] == 'probe_open')
    assert lab.events.index(('start', 'm')) > opened
    assert lab.starts() == ['dc', 'm']
    assert clock.now >= 1090
    assert (records['dc'].start_wave, records['m'].start_wave) == (0, 1)


# Catches a start whose task failed, or a guest that never reached running,
# counting as started, in any wave.
def test_every_wave_start_is_a_confirmed_task_including_wave_zero(app, lab, enabled):
    lab.open_port(389)
    records = lab.deploy(app, [dc(ready=TCP_389), member()])
    for name in ('dc', 'm'):
        calls = _calls(lab.api, vmid=records[name].vmid)
        start = calls.index(('POST', ('nodes', 'node-p', 'qemu', str(records[name].vmid),
                                      'status', 'start')))
        assert calls[start + 1] == ('GET', ('nodes', 'node-p', 'qemu',
                                            str(records[name].vmid), 'status', 'current'))
    task_reads = [parts for _m, parts in _calls(lab.api) if 'tasks' in parts]
    assert len(task_reads) == 4  # two clones and two starts


def test_clones_still_run_in_parallel(app, lab, enabled):
    lab.open_port(389)
    lab.deploy(app, [dc(ready=TCP_389), member()])
    calls = _calls(lab.api)
    clones = [i for i, (m, parts) in enumerate(calls) if parts[-1:] == ('clone',)]
    starts = [i for i, (m, parts) in enumerate(calls) if parts[-2:] == ('status', 'start')]
    assert len(clones) == 2 and max(clones) < min(starts)


def test_three_waves_start_in_order(app, lab, enabled):
    lab.open_port(22, at=30)
    lab.open_port(22, at=70, host='10.101.1.11')
    lab.deploy(app, [dc(ready={'tcp': [22], 'timeout_seconds': 60}),
                     member(ready={'tcp': [22], 'timeout_seconds': 60}),
                     _qemu('c', start_after=['m'])])
    assert lab.starts() == ['dc', 'm', 'c']
    first_open = next(e for e in lab.events if e[0] == 'probe_open')
    assert first_open[1] == DC_ADDRESS
    assert lab.events.index(('start', 'c')) > max(
        i for i, e in enumerate(lab.events) if e[0] == 'probe_open')


# Catches ports counted ready across rounds: every port must accept in one round.
def test_tcp_ready_needs_every_port_in_one_round(app, lab, enabled):
    lab.open_port(53, until=12)
    lab.open_port(389, at=15)
    with pytest.raises(DeployFailed, match=r'machine dc was not ready within 60 s \(tcp 53\)'):
        lab.deploy(app, [dc(ready={'tcp': [53, 389], 'timeout_seconds': 60}), member()])
    assert lab.starts() == ['dc'] and _live(app) == 0


def _interfaces(mac, address):
    return [
        {'name': 'Ethernet 2', 'hardware-address': mac, 'ip-addresses': [
            {'ip-address': 'fe80::aa:bb%12', 'ip-address-type': 'ipv6', 'prefix': 64},
            {'ip-address': address, 'ip-address-type': 'ipv4', 'prefix': 24}]},
        {'name': 'Loopback Pseudo-Interface 1', 'ip-addresses': [
            {'ip-address': '127.0.0.1', 'ip-address-type': 'ipv4', 'prefix': 8}]},
    ]


def _serve_interfaces(lab, address):
    """dc's agent reports `address` on its lab NIC once it has started."""
    previous = lab.api.on_start

    def started(vmid):
        previous(vmid)
        if lab.name(vmid) == 'dc':
            ng = config.jumpbox_netgen()
            lab.api.guests[vmid]['interfaces'] = _interfaces(ng.fixed_mac(201, 10), address)
    lab.api.on_start = started


def test_agent_ready_confirms_fixed_address_on_the_lab_nic(app, lab, enabled):
    _serve_interfaces(lab, DC_ADDRESS)
    lab.deploy(app, [dc(ready={'agent': True, 'timeout_seconds': 60}), member()])
    assert lab.starts() == ['dc', 'm']


# Catches a stranded host passing: the agent answers, but the lab NIC holds a
# pool address (an old lease kept the fixed one, or the jumpbox does not
# serve it), with an infinite lease it never renews off.
def test_stranded_host_on_a_pool_address_fails_with_reason_address(app, lab, enabled):
    _serve_interfaces(lab, '10.101.1.77')
    with pytest.raises(DeployFailed, match=r'machine dc was not ready within 60 s \(address\)'):
        lab.deploy(app, [dc(ready={'agent': True, 'timeout_seconds': 60}), member()])
    assert lab.starts() == ['dc'] and _live(app) == 0 and _guests(lab.api) == []


def test_in_guest_static_address_elsewhere_fails_tcp_check(app, lab, enabled):
    lab.open_port(389, host='10.101.1.200')
    with pytest.raises(DeployFailed, match=r'\(tcp 389\)'):
        lab.deploy(app, [dc(ready=TCP_389), member()])
    assert _live(app) == 0


# --- failure leaves nothing live ----------------------------------------------

def test_failed_final_wave_start_task_commits_nothing(app, lab, enabled):
    lab.open_port(389)
    lab.api.fail_start = lambda guest: guest['name'].endswith('-m')
    with pytest.raises(DeployFailed, match='machine m failed to start'):
        lab.deploy(app, [dc(ready=TCP_389), member()])
    assert _live(app) == 0 and _guests(lab.api) == []


def test_failed_probe_next_to_successful_probe_commits_nothing(app, lab, enabled):
    lab.open_port(22)
    with pytest.raises(DeployFailed, match=r'machine m was not ready within 60 s \(tcp 22\)'):
        lab.deploy(app, [dc(ready={'tcp': [22], 'timeout_seconds': 60}),
                         _qemu('m', address=11, ready={'tcp': [22], 'timeout_seconds': 60}),
                         _qemu('c', start_after=['dc', 'm'])])
    assert sorted(lab.starts()) == ['dc', 'm'] and _live(app) == 0 and _guests(lab.api) == []


def test_readiness_timeout_fails_deploy_and_cleans_up_all(app, lab, enabled, clock):
    with app.app_context():
        with pytest.raises(DeployFailed,
                           match=r'machine dc was not ready within 60 s \(tcp 389\)') as err:
            deploy_bundle(deployment_group_name='Lab',
                          templates=[dc(ready=TCP_389), member()],
                          owning_identifier='student-a', entry_vlan=101, internal_vlan=201,
                          uptime_minutes=60, user_id=None)
        assert VMRecord.query.filter_by(template_name='Lab/dc').count() == 0
        assert VMIDReservation.query.count() == 0
    assert DC_ADDRESS not in str(err.value)
    assert _guests(lab.api) == []
    assert 1060 <= clock.now <= 1066


class _Everything:
    def __contains__(self, item):
        return True


# Catches a never-started guest whose deletion failed losing its address, so
# a redeploy could take an address the leftover holds.
def test_failed_delete_of_never_started_guest_keeps_lab_address(app, lab, enabled):
    lab.api.fail_delete = _Everything()
    with pytest.raises(DeployFailed):
        lab.deploy(app, [dc(ready=TCP_389), member()])
    with app.app_context():
        rows = {r.vm_name.rsplit('-', 1)[-1]: r.lab_address
                for r in VMRecord.query.filter_by(destroyed=False)}
    assert rows == {'dc': DC_ADDRESS, 'm': '10.101.1.11'}
    assert lab.starts() == ['dc']
    with pytest.raises(LabAddressInUse, match='still being cleaned up'):
        lab.deploy(app, [dc(ready=TCP_389), member()])


def test_lost_lease_fails_closed(app, lab, enabled, monkeypatch):
    lab.open_port(389, at=20)
    monkeypatch.setattr(vm_creation, 'renew_vmid_reservation', lambda reservation_id: False)
    with pytest.raises(DeployFailed, match='reservation'):
        lab.deploy(app, [dc(ready=TCP_389), member()])
    assert 'm' not in lab.starts() and _live(app) == 0 and _guests(lab.api) == []


# Catches a gap between the stage's leases and cleanup's: the keeper is still
# open when cleanup takes the leases over.
def test_lease_kept_until_cleanup_takes_over(app, lab, enabled, monkeypatch):
    keepers, seen = [], []
    real_finalize = vm_creation._finalize_failed_deployment

    class Recording(vm_creation._BundleLeaseKeeper):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            keepers.append(self)

    def finalize(*args, **kwargs):
        seen.append([keeper.active for keeper in keepers])
        return real_finalize(*args, **kwargs)

    monkeypatch.setattr(vm_creation, '_BundleLeaseKeeper', Recording)
    monkeypatch.setattr(vm_creation, '_finalize_failed_deployment', finalize)
    with pytest.raises(DeployFailed):
        lab.deploy(app, [dc(ready=TCP_389), member()])
    assert seen == [[True]]
    assert [keeper.active for keeper in keepers] == [False]


# Catches a wave given its full timeout after the stage spent most of its
# 900 s: each start takes 10 s here, so m starts waiting at 1610 and its own
# 300 s would end at 1910, after the stage's end at 1900.
def test_stage_deadline_caps_every_wait(app, lab, enabled, clock):
    started = lab.api.on_start

    def slow_start(vmid):
        started(vmid)
        clock.now += 10
    lab.api.on_start = slow_start
    lab.open_port(22, at=600)
    with pytest.raises(DeployFailed, match=r'machine m was not ready within 290 s \(tcp 22\)'):
        lab.deploy(app, [dc(ready={'tcp': [22], 'timeout_seconds': 600}),
                         member(ready={'tcp': [22], 'timeout_seconds': 300}),
                         _qemu('c', start_after=['m'])])
    assert clock.now <= 1000 + lab_order.LAB_START_STAGE_SECONDS


def test_leases_renewed_while_waiting(app, lab, enabled, clock, monkeypatch):
    renewals = []
    real = vm_creation.renew_vmid_reservation
    monkeypatch.setattr(vm_creation, 'renew_vmid_reservation',
                        lambda rid: renewals.append(rid) or real(rid))
    monkeypatch.setattr(vm_creation, 'RESERVATION_HEARTBEAT_SECONDS', 0.01)
    clock.real_sleep = 0.01
    lab.open_port(389, at=300)
    records = lab.deploy(app, [dc(ready={'tcp': [389], 'timeout_seconds': 600}), member()])
    assert len(renewals) > 10
    assert set(records) == {'dc', 'm'}


def test_records_carry_wave_and_ready_check_through_the_ordered_start(app, lab, enabled):
    lab.open_port(389)
    records = lab.deploy(app, [dc(ready=TCP_389), member()])
    assert (records['dc'].ready_check, records['m'].ready_check) == ('tcp=389;t=60', None)
    assert (records['dc'].start_wave, records['m'].start_wave) == (0, 1)


# --- the ordered stage fails closed whatever goes wrong ------------------------

# Catches an error the stage did not expect (a refused connection, a bug)
# leaving every clone and its leases behind with no cleanup.
def test_unexpected_start_error_cleans_up_every_clone(app, lab, enabled, monkeypatch):
    from app.backends.proxmox import ProxmoxBackend

    def broken(self, ref, *, deadline, heartbeat):
        raise RuntimeError('canary-provider-text')

    monkeypatch.setattr(ProxmoxBackend, 'start_new', broken)
    with pytest.raises(DeployFailed) as error:
        lab.deploy(app, [dc(ready=TCP_389), member()])
    assert 'canary' not in str(error.value)
    assert _live(app) == 0 and _guests(lab.api) == []
    with app.app_context():
        assert VMIDReservation.query.count() == 0


def test_lease_keeper_setup_failure_cleans_up_every_clone(app, lab, enabled, monkeypatch):
    def broken(self, *args, **kwargs):
        raise RuntimeError('canary-keeper')

    monkeypatch.setattr(vm_creation._BundleLeaseKeeper, '__init__', broken)
    with pytest.raises(DeployFailed) as error:
        lab.deploy(app, [dc(ready=TCP_389), member()])
    assert 'canary' not in str(error.value)
    assert lab.starts() == [] and _live(app) == 0 and _guests(lab.api) == []


# Catches the last wave's start confirmed after the stage ended still
# committing the lab.
def test_final_wave_start_confirmed_late_commits_nothing(app, lab, enabled, clock):
    lab.open_port(389)
    started = lab.api.on_start

    def late(vmid):
        started(vmid)
        if lab.name(vmid) == 'm':
            clock.now += lab_order.LAB_START_STAGE_SECONDS + 1
    lab.api.on_start = late
    with pytest.raises(DeployFailed, match=r'machine m failed to start \(deadline\)'):
        lab.deploy(app, [dc(ready=TCP_389), member()])
    assert _live(app) == 0 and _guests(lab.api) == []


# Catches a TCP-only check opening a provider connection, which no deadline
# bounds, for a check that never uses one.
def test_tcp_only_readiness_opens_no_provider_connection(app, lab, enabled, monkeypatch):
    from app.backends.proxmox import ProxmoxBackend

    lab.open_port(389)
    opened = []
    real = ProxmoxBackend.connect
    monkeypatch.setattr(ProxmoxBackend, 'connect',
                        lambda self: opened.append(list(lab.starts())) or real(self))
    lab.deploy(app, [dc(ready=TCP_389), member()])
    assert [starts for starts in opened if starts] == []


# Catches a renewal that raises stopping the keeper without counting as a
# lost lease, so the lab commits on reservations nobody renewed.
def test_renewal_exception_is_a_lost_lease(app, lab, enabled, clock, monkeypatch):
    real = vm_creation.renew_vmid_reservation
    raised = []

    def renew(reservation_id):
        if lab.starts() and not raised:
            raised.append(reservation_id)
            raise RuntimeError('database gone')
        return real(reservation_id)

    monkeypatch.setattr(vm_creation, 'renew_vmid_reservation', renew)
    monkeypatch.setattr(vm_creation, 'RESERVATION_HEARTBEAT_SECONDS', 0.01)
    clock.real_sleep = 0.01
    lab.open_port(389, at=60)
    with pytest.raises(DeployFailed, match='reservations'):
        lab.deploy(app, [dc(ready={'tcp': [389], 'timeout_seconds': 120}), member()])
    assert 'm' not in lab.starts() and _live(app) == 0 and _guests(lab.api) == []


# Catches a lease lost after the last readiness check but before the
# records commit.
def test_lease_lost_between_staging_records_and_commit_commits_nothing(
        app, lab, enabled, monkeypatch):
    keepers = []

    class Recording(vm_creation._BundleLeaseKeeper):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            keepers.append(self)

    real_log = vm_creation.log_vm_to_database

    def log_then_lapse(*args, **kwargs):
        record = real_log(*args, **kwargs)
        monkeypatch.setattr(vm_creation, 'renew_vmid_reservation', lambda rid: False)
        keepers[0]._renew()
        return record

    monkeypatch.setattr(vm_creation, '_BundleLeaseKeeper', Recording)
    monkeypatch.setattr(vm_creation, 'log_vm_to_database', log_then_lapse)
    lab.open_port(389)
    with pytest.raises(DeployFailed, match='reservations'):
        lab.deploy(app, [dc(ready=TCP_389), member()])
    assert _live(app) == 0 and _guests(lab.api) == []
