"""Lab MACs on the clone's existing NICs, the records that keep a lab's
address, wave and readiness, and the deploy-time refusals: an unactivated
site, an address another lab holds, a network outside the internal bands.

NIC order is a contract: images find their internal adapter by PCI slot
(net0 at device 18, net1 at device 19), so a lab MAC is only ever appended
to a NIC string the clone already gets.
"""

import copy
import importlib
import threading
from datetime import datetime
from pathlib import Path

import pytest
from proxmoxer.core import ResourceException

from app import lab_network, launch_claims
from app.backends.base import LabNic
from app.config import untracked_survivors_file
from app.models import LabNetworkActivation, LaunchClaim, VMIDReservation, VMRecord, db
from app.routes import vm_creation
from app.routes.vm_creation import DeployFailed, deploy_bundle
from app.untracked_survivors import record_untracked_survivors, recover_untracked_survivors
from tests.backends.test_vm_provisioning import _qemu, proxmox_portal  # noqa: F401
from tests.launches import job_of, reason_of
from tests.test_admin_only_groups import (  # noqa: F401  (portal is a fixture)
    _post, catalog, machine, portal, solo_lab, staff_lab,
)
from tests.test_live_contract_guards import FakeProxmox

config = importlib.import_module('app.config')
BRIDGE = 'vmbr0'
# The internal VLAN of deploy_bundle calls here (internal band) and its fixed MAC at host 10.
INTERNAL, ENTRY = 201, 101
DC_MAC = '02:4c:00:00:c9:0a'


def _activate(app):
    with app.app_context():
        row = db.session.get(LabNetworkActivation, 1) or LabNetworkActivation(id=1)
        row.fingerprint = lab_network.site_fingerprint()
        row.accepted_at = datetime.now()
        db.session.add(row)
        db.session.commit()


@pytest.fixture
def enabled(app, monkeypatch):
    """LAB_FIXED_HOSTS=10-29 on an activated site."""
    monkeypatch.setattr(config, 'LAB_FIXED_HOSTS', '10-29')
    _activate(app)


def _deploy(app, templates, *, dns=None, entry=ENTRY, internal=INTERNAL, koth=None):
    with app.app_context():
        records = deploy_bundle(
            deployment_group_name='Lab', templates=copy.deepcopy(templates),
            owning_identifier='student-a', entry_vlan=entry, internal_vlan=internal,
            uptime_minutes=60, user_id=None, lab_dns=dns, koth_game_id=koth)
        for record in records:
            db.session.refresh(record)
            db.session.expunge(record)
        return {record.template_name.rsplit('/', 1)[-1]: record for record in records}


def _nic_puts(api, vmid):
    """The NIC changes made to one guest, in order."""
    return [kwargs for method, parts, kwargs in api.calls
            if method == 'PUT' and parts[3:] == (str(vmid), 'config')
            and {'net0', 'net1', 'delete'} & set(kwargs)]


def _clones(api):
    return [call for call in api.calls if call[0] == 'POST' and call[1][-1:] == ('clone',)]


def _reservations(app):
    with app.app_context():
        return VMIDReservation.query.count()


def _nic(tag, mac=None):
    return f'virtio,bridge={BRIDGE},tag={tag}' + (f',macaddr={mac}' if mac else '')


# The strings main writes for each layout, net0/net1 in the order main puts them.
GOLDEN = {
    'entry_and_internal': (_qemu('vm', entry_point=True),
                           [{'net0': _nic(ENTRY)}, {'net1': _nic(INTERNAL)}]),
    'entry_only': (_qemu('vm', entry_point=True, internal_nic=False),
                   [{'net0': _nic(ENTRY)}, {'delete': 'net1'}]),
    'internal_only': (_qemu('vm'), [{'delete': 'net1'}, {'net0': _nic(INTERNAL)}]),
    'static_mac': (_qemu('vm', entry_point=True, static_mac='02:00:00:00:00:01'),
                   [{'net0': _nic(ENTRY, '02:00:00:00:00:01')}, {'net1': _nic(INTERNAL)}]),
}


# Catches an ordinary lab's NICs changing on any site.
@pytest.mark.parametrize('site', ['disabled', 'enabled_and_activated'])
@pytest.mark.parametrize('layout', sorted(GOLDEN))
def test_no_lab_keys_nic_strings_byte_identical(app, proxmox_portal, request, site, layout):
    if site == 'enabled_and_activated':
        request.getfixturevalue('enabled')
    template, expected = GOLDEN[layout]
    record = _deploy(app, [template])['vm']
    assert _nic_puts(proxmox_portal, record.vmid) == expected
    assert (record.lab_address, record.start_wave, record.ready_check) == (None, None, None)


def test_fixed_mac_on_net1_of_entry_point_order_and_count_unchanged(app, proxmox_portal, enabled):
    record = _deploy(app, [_qemu('dc', entry_point=True, address=10)])['dc']
    assert _nic_puts(proxmox_portal, record.vmid) == [
        {'net0': _nic(ENTRY)}, {'net1': _nic(INTERNAL, DC_MAC)}]
    assert record.lab_address == '10.101.1.10'


def test_non_entry_machine_fixed_mac_on_net0(app, proxmox_portal, enabled):
    records = _deploy(app, [_qemu('jump', entry_point=True), _qemu('dc', address=10)])
    assert _nic_puts(proxmox_portal, records['dc'].vmid) == [
        {'delete': 'net1'}, {'net0': _nic(INTERNAL, DC_MAC)}]
    # A machine without lab keys in a lab without dns keeps main's strings.
    assert _nic_puts(proxmox_portal, records['jump'].vmid) == GOLDEN['entry_and_internal'][1]
    assert records['jump'].lab_address is None


def _direct_clone(config_entry, *, entry_vlan, plan):
    api = FakeProxmox([{'vmid': 9000, 'name': 'template', 'node': 'n1', 'template': 1}])
    config_entry = vm_creation.extract_template_config(config_entry)
    vm_creation.create_qemu_vm(api, 'n1', 'n1', 700, 'lab-vm', 9000, config_entry,
                               datetime.now(), internal_vlan_tag=INTERNAL,
                               entry_vlan_tag=entry_vlan, lab_nic=LabNic(plan))
    return api


# Catches the NIC chosen from the catalog flag: an entry point deployed
# without an entry VLAN has one NIC, net0, on the internal network.
def test_nic_choice_follows_actual_entry_slot_not_catalog_flag():
    plan = lab_network.LabNicPlan(internal_tag=INTERNAL, host=10, dns_host=None)
    api = _direct_clone(_qemu('dc', entry_point=True, address=10), entry_vlan=None, plan=plan)
    assert _nic_puts(api, 700) == [{'delete': 'net1'}, {'net0': _nic(INTERNAL, DC_MAC)}]


# Catches a static_mac overwritten by a generated MAC, or the other way
# round: refused before the clone exists or any config is written.
@pytest.mark.parametrize('entry_vlan, plan', [
    (None, lab_network.LabNicPlan(INTERNAL, 10, None)),
    (ENTRY, lab_network.LabNicPlan(INTERNAL, 10, 10, entry_nic=True)),
])
def test_runtime_static_mac_conflict_raises_before_any_config_put(entry_vlan, plan):
    api = FakeProxmox([{'vmid': 9000, 'name': 'template', 'node': 'n1', 'template': 1}])
    entry = vm_creation.extract_template_config(
        _qemu('dc', entry_point=True, address=10, static_mac='02:00:00:00:00:01'))
    with pytest.raises(ValueError, match='static_mac'):
        vm_creation.create_qemu_vm(api, 'n1', 'n1', 700, 'lab-vm', 9000, entry,
                                   datetime.now(), internal_vlan_tag=INTERNAL,
                                   entry_vlan_tag=entry_vlan, lab_nic=LabNic(plan))
    assert [c for c in api.calls if c[0] in ('POST', 'PUT')] == []


def test_entry_point_without_internal_nic_raises_before_any_config_put():
    api = FakeProxmox([{'vmid': 9000, 'name': 'template', 'node': 'n1', 'template': 1}])
    entry = vm_creation.extract_template_config(
        _qemu('dc', entry_point=True, internal_nic=False, address=10))
    with pytest.raises(ValueError, match='internal network NIC'):
        vm_creation.create_qemu_vm(api, 'n1', 'n1', 700, 'lab-vm', 9000, entry,
                                   datetime.now(), internal_vlan_tag=INTERNAL, entry_vlan_tag=ENTRY,
                                   lab_nic=LabNic(lab_network.LabNicPlan(INTERNAL, 10, None)))
    assert [c for c in api.calls if c[0] in ('POST', 'PUT')] == []


def _squat_first_clone(api):
    """The first clone finds its VMID taken, as a foreign guest would."""
    def squat(newid):
        if not api.squatted:
            api.squatted = True
            api.add_guest(newid, 'squatter')
    api.squatted = False
    api.before_clone = squat


# Catches a VMID-derived MAC built from the VMID the clone was first given
# instead of the one it ended up with after a collision retry.
def test_dns_lab_member_and_entry_macs_use_the_final_vmid_after_collision_retry(
        app, proxmox_portal, enabled):
    _squat_first_clone(proxmox_portal)
    records = _deploy(app, [_qemu('ws', entry_point=True), _qemu('dc', address=10)], dns='dc')
    ng = config.jumpbox_netgen()
    ws, dc = records['ws'], records['dc']
    assert len(_clones(proxmox_portal)) == 3
    assert _nic_puts(proxmox_portal, ws.vmid) == [
        {'net0': _nic(ENTRY, ng.entry_mac(ws.vmid))},
        {'net1': _nic(INTERNAL, ng.member_mac(ws.vmid, 10))}]
    assert _nic_puts(proxmox_portal, dc.vmid) == [
        {'delete': 'net1'}, {'net0': _nic(INTERNAL, ng.fixed_mac(INTERNAL, 10, 10))}]
    assert (ws.lab_address, dc.lab_address) == (None, '10.101.1.10')


# Catches a wrapped MAC: the fresh VMID of a retry is checked before it is cloned.
def test_retry_vmid_above_24_bits_refused_before_the_retry_clone(
        app, proxmox_portal, enabled, monkeypatch):
    monkeypatch.setattr(config, 'VMID_RANGE', (2 ** 24 - 1, 2 ** 24 + 100))
    _squat_first_clone(proxmox_portal)
    with pytest.raises(DeployFailed, match='lab MAC'):
        _deploy(app, [_qemu('ws', entry_point=True, address=10)], dns='ws')
    assert len(_clones(proxmox_portal)) == 1
    assert _reservations(app) == 0


def test_vmid_above_24_bits_refused_and_reservation_released(
        app, proxmox_portal, enabled, monkeypatch):
    monkeypatch.setattr(config, 'VMID_RANGE', (2 ** 24 - 1, 2 ** 24 + 100))
    # dc (a fixed MAC) takes 2^24 - 1; ws, whose MACs come from its VMID, would get 2^24.
    with pytest.raises(DeployFailed, match='lab MAC'):
        _deploy(app, [_qemu('dc', address=10), _qemu('ws', entry_point=True)], dns='dc')
    assert _clones(proxmox_portal) == []
    assert _reservations(app) == 0


def test_explicit_vlan_outside_internal_bands_refused(app, proxmox_portal, enabled):
    with pytest.raises(DeployFailed, match='internal'):
        _deploy(app, [_qemu('dc', entry_point=True, address=10)], internal=600)
    assert _clones(proxmox_portal) == [] and _reservations(app) == 0


def test_koth_deploy_bundle_cannot_bypass_lab_checks(app, proxmox_portal, enabled):
    with pytest.raises(DeployFailed, match='koth'):
        _deploy(app, [_qemu('hill', entry_point=True, address=10)], koth=1)
    assert _clones(proxmox_portal) == [] and _reservations(app) == 0


def test_records_carry_wave_and_ready_check(app, proxmox_portal):
    records = _deploy(app, [_qemu('dc', entry_point=True, ready={'agent': True}),
                            _qemu('m', start_after=['dc'])])
    assert (records['dc'].start_wave, records['dc'].ready_check) == (0, 'agent;t=600')
    assert (records['m'].start_wave, records['m'].ready_check) == (1, None)
    assert records['dc'].lab_address is None


# --- through /create, on a group network ---------------------------------------

GROUP_INTERNAL_ADDRESS = '10.100.4.10'  # team-a's internal VLAN 400, host 10


def _directory_lab(name='Directory Lab'):
    return {'display_name': name, 'enabled': True, 'group_mode': True,
            'uptime_minutes': 60, 'extend_time_minutes': 30,
            'templates': [machine('jump', entry_point=True), dict(machine('dc'), address=10)]}


def _create(portal, lab='Directory Lab'):
    return _post(portal.client('admin'), '/create', deployment_group=lab, group_slug='team-a')


# Catches a lab using fixed addresses deploying where the jumpbox may not
# serve them, or the partial-deploy cleanup running before that refusal.
@pytest.mark.parametrize('row', [None, '0' * 64])
def test_unactivated_or_mismatched_site_refuses_lab_keys(portal, monkeypatch, row):
    monkeypatch.setattr(config, 'LAB_FIXED_HOSTS', '10-29')
    portal.set_catalog(catalog(_directory_lab()))
    if row is not None:
        with portal.app.app_context():
            db.session.add(LabNetworkActivation(id=1, fingerprint=row, accepted_at=datetime.now()))
            db.session.commit()
    # A straggler of an earlier deploy of this lab: /create would clean it up.
    portal.add_record(vmid=850, vm_name='group-team-a-dc', template_name='Directory Lab/dc',
                      created_by='admin', student_name='team-a', owner_group='team-a')
    status, body = _create(portal)
    assert (status, body.get('error')) == (409, lab_network.NOT_ACTIVATED)
    assert portal.clones() == [] and portal.deletes() == []
    assert 850 in portal.fake.guests
    assert _reservations(portal.app) == 0
    # deploy_bundle refuses on its own too.
    with portal.app.app_context():
        with pytest.raises(DeployFailed, match='not activated'):
            deploy_bundle(deployment_group_name='Directory Lab',
                          templates=_directory_lab()['templates'], owning_identifier='team-a',
                          entry_vlan=300, internal_vlan=400, uptime_minutes=60, user_id=None)
    assert portal.clones() == [] and _reservations(portal.app) == 0


def _live_record_with_address(portal, address, *, template_name='Staff Lab/srv', vmid=802):
    portal.add_record(vmid=vmid, vm_name='group-team-a-srv', template_name=template_name,
                      created_by='admin', student_name='team-a', owner_group='team-a',
                      staff_managed=True)
    with portal.app.app_context():
        VMRecord.query.filter_by(vmid=vmid).one().lab_address = address
        db.session.commit()


# Catches two labs on one network holding one fixed address, for example a
# staff lab beside the group's own lab.
def test_address_held_by_another_live_lab_refused(portal, monkeypatch):
    monkeypatch.setattr(config, 'LAB_FIXED_HOSTS', '10-29')
    _activate(portal.app)
    portal.set_catalog(catalog(_directory_lab()))
    _live_record_with_address(portal, GROUP_INTERNAL_ADDRESS)
    body = _create(portal)[1]
    assert reason_of(portal.app, body) == 'address_taken'
    assert '10.100.4.10' in job_of(portal.app, body).detail
    assert portal.clones() == [] and _reservations(portal.app) == 0


def test_pending_survivor_address_refused(portal, monkeypatch):
    monkeypatch.setattr(config, 'LAB_FIXED_HOSTS', '10-29')
    _activate(portal.app)
    portal.set_catalog(catalog(_directory_lab()))
    with portal.app.app_context():
        record_untracked_survivors([{
            'vmid': 870, 'node': 'node1', 'vm_name': 'group-team-a-old', 'vm_type': 'qemu',
            'template_name': 'failed-deploy-leftover/Old Lab/old', 'student_name': 'team-a',
            'lab_address': GROUP_INTERNAL_ADDRESS}], reason='test')
    assert reason_of(portal.app, _create(portal)[1]) == 'in_the_way'
    assert portal.clones() == [] and _reservations(portal.app) == 0


# Catches the address of a guest nobody tracks being given to a new lab: its
# survivor line does not parse, so recovery sets it aside and imports nothing.
@pytest.mark.parametrize('recovered', [False, True], ids=['pending', 'set-aside'])
@pytest.mark.parametrize('line', [
    '{"lab_address": "%s", "memory": "many", "node": "node1", "vm_name": "old", '
    '"vm_type": "qemu", "vmid": 870}',
    '{"lab_address": "%s", "memory": 1024, "nod',
], ids=['bad-field', 'torn'])
def test_an_unparsable_survivor_line_keeps_its_address(portal, monkeypatch, line, recovered):
    monkeypatch.setattr(config, 'LAB_FIXED_HOSTS', '10-29')
    _activate(portal.app)
    portal.set_catalog(catalog(_directory_lab()))
    path = Path(untracked_survivors_file())
    path.write_text(line % GROUP_INTERNAL_ADDRESS + '\n')
    if recovered:
        with portal.app.app_context():
            assert recover_untracked_survivors()['corrupt'] == [1]
        assert not path.exists()
    body = _create(portal)[1]
    assert reason_of(portal.app, body) == 'tell_staff'
    assert job_of(portal.app, body).detail == vm_creation.LAB_ADDRESS_UNRESOLVED.format(
        address=GROUP_INTERNAL_ADDRESS)
    assert portal.clones() == [] and _reservations(portal.app) == 0

    # The operator checked the guest and removed its line.
    (Path(f'{path}.corrupt') if recovered else path).unlink()
    assert _create(portal)[1]['success'] is True


REST_OF_LINE = '"memory": 1024, "node": "node1", "vm_name": "old", "vm_type": "qemu", "vmid": 870}'


# Catches a line torn inside its address counting as a guest without one.
@pytest.mark.parametrize('line, blocks', [
    ('{"backend": "proxmox", "lab_addr', True),
    ('{"backend": "proxmox", "lab_address": "10.1', True),
    ('{"lab_address": 10, ' + REST_OF_LINE, True),
    # The next entry was appended to what is left of a torn one.
    ('{"backend": "proxmox", "lab_add{"lab_address": "10.9.9.9", ' + REST_OF_LINE, True),
    ('{"lab_address": "10.1{"lab_address": "10.9.9.9", ' + REST_OF_LINE, True),
    # Whole, but wrong elsewhere: this guest had no fixed address.
    ('{' + REST_OF_LINE.replace('1024', '"many"'), False),
], ids=['torn-key', 'torn-value', 'not-text', 'run-together', 'run-together-value', 'no-address'])
def test_a_line_without_a_readable_address_stops_only_labs_with_fixed_ones(
        portal, monkeypatch, line, blocks):
    monkeypatch.setattr(config, 'LAB_FIXED_HOSTS', '10-29')
    _activate(portal.app)
    portal.set_catalog(catalog(_directory_lab(), solo_lab()))
    path = Path(untracked_survivors_file())
    path.write_text(line + '\n')
    with portal.app.app_context():
        assert recover_untracked_survivors()['corrupt'] == [1]

    assert _post(portal.client('loner'), '/create',
                 deployment_group='Solo Lab')[1]['success'] is True
    body = _create(portal)[1]
    if not blocks:
        assert body['success'] is True, body
        return
    assert reason_of(portal.app, body) == 'tell_staff'
    assert job_of(portal.app, body).detail == vm_creation.LAB_ADDRESS_UNREADABLE
    Path(f'{path}.corrupt').unlink()
    assert _create(portal)[1]['success'] is True


class _Everything:
    def __contains__(self, item):
        return True


# Catches a failed deploy's leftover losing its address, so a later lab on
# the network takes the address while the old guest may still hold it.
def test_cleanup_row_keeps_lab_address_and_blocks_redeploy_with_cleanup_message(
        portal, monkeypatch):
    monkeypatch.setattr(config, 'LAB_FIXED_HOSTS', '10-29')
    _activate(portal.app)
    lab = _directory_lab()
    srv = dict(machine('srv', entry_point=True), address=10)
    portal.set_catalog(catalog(lab, staff_lab(machines=[srv])))
    portal.fake.fail_delete = _Everything()
    clone = portal.fake.handle

    def refuse_jump(method, parts, kwargs):
        if parts[4:] == ('clone',) and kwargs['name'].endswith('jump'):
            raise ResourceException(400, 'Bad Request', 'no')
        return clone(method, parts, kwargs)
    monkeypatch.setattr(portal.fake, 'handle', refuse_jump)
    status, body = _create(portal)
    assert body['success'] is False
    with portal.app.app_context():
        [leftover] = VMRecord.query.filter_by(destroyed=False).all()
        assert leftover.template_name.startswith(vm_creation.FAILED_DEPLOY_MARKER)
        assert leftover.lab_address == GROUP_INTERNAL_ADDRESS
    clones = len(portal.clones())
    assert reason_of(portal.app, _create(portal, 'Staff Lab')[1]) == 'in_the_way'
    assert len(portal.clones()) == clones
    # The same lab again: the leftover is cleanup, not the group's active
    # deployment, so the owner is told to wait rather than to destroy it.
    status, body = _create(portal)
    assert status == 409
    assert body['error'] == vm_creation.LAB_ADDRESS_CLEANUP
    assert len(portal.clones()) == clones



# --- exclusive addresses while deploys and recovery run at once ----------------

def _recover_in_another_thread(app):
    def recover():
        with app.app_context():
            recover_untracked_survivors()
    worker = threading.Thread(target=recover)
    worker.start()
    worker.join()


# Catches an address slipping past both reads while recovery imports a
# survivor: it leaves the pending file after the deploy read the records,
# and reaches the records after the deploy began reading them.
def test_survivor_recovered_during_the_address_check_still_refuses(
        app, proxmox_portal, enabled, monkeypatch):
    with app.app_context():
        record_untracked_survivors([{
            'vmid': 870, 'node': 'node-p', 'vm_name': 'student-old-dc', 'vm_type': 'qemu',
            'template_name': 'failed-deploy-leftover/Old Lab/dc', 'student_name': 'old',
            'lab_address': '10.101.1.10'}], reason='test')
    real = vm_creation.pending_survivors

    def recovered_just_before():
        _recover_in_another_thread(app)
        return real()

    monkeypatch.setattr(vm_creation, 'pending_survivors', recovered_just_before)
    with pytest.raises(vm_creation.LabAddressInUse, match='still being cleaned up'):
        _deploy(app, [_qemu('dc', entry_point=True, address=10)])
    assert _clones(proxmox_portal) == [] and _reservations(app) == 0


# Catches the address of a launch being given to another lab because the portal
# stopped after the clone was accepted: no record and no survivor entry has it.
def test_a_launch_nobody_confirmed_keeps_its_fixed_address(
        app, proxmox_portal, enabled, monkeypatch):
    class Stopped(BaseException):
        pass

    real_handle = proxmox_portal.handle

    def stops_after_the_clone(method, parts, kwargs):
        answer = real_handle(method, parts, kwargs)
        if parts[-1:] == ('clone',):
            raise Stopped()
        return answer

    def second_lab():
        with app.app_context():
            return len(deploy_bundle(
                deployment_group_name='Lab', templates=[_qemu('dc', entry_point=True, address=10)],
                owning_identifier='student-b', entry_vlan=102, internal_vlan=INTERNAL,
                uptime_minutes=60, user_id=None))

    with monkeypatch.context() as patch:
        patch.setattr(proxmox_portal, 'handle', stops_after_the_clone)
        with pytest.raises(Stopped):
            _deploy(app, [_qemu('dc', entry_point=True, address=10)])
    with app.app_context():
        assert LaunchClaim.query.count() == 1 and VMRecord.query.count() == 0
    with pytest.raises(vm_creation.LabAddressInUse) as refused:
        second_lab()
    assert str(refused.value) == vm_creation.LAB_ADDRESS_CLEANUP
    assert len(_clones(proxmox_portal)) == 1
    with app.app_context():
        LaunchClaim.query.delete()
        db.session.commit()
    assert second_lab() == 1


# Catches two owners claiming one address on one network while neither has
# committed: an admin moved a group's VLAN to the network another owner's
# deploy is still cloning on, and that owner's lock does not cover it.
def test_deploys_of_two_owners_on_one_network_are_serialized(app, proxmox_portal, enabled):
    cloning, release = threading.Event(), threading.Event()
    real_handle = proxmox_portal.handle

    def handle(method, parts, kwargs):
        if parts[-1:] == ('clone',) and not cloning.is_set():
            cloning.set()
            release.wait(10)
        return real_handle(method, parts, kwargs)

    proxmox_portal.handle = handle
    outcome = {}

    def first():
        with app.app_context():
            outcome['first'] = [record.vmid for record in deploy_bundle(
                deployment_group_name='Lab', templates=[_qemu('dc', entry_point=True, address=10)],
                owning_identifier='student-a', entry_vlan=ENTRY, internal_vlan=INTERNAL,
                uptime_minutes=60, user_id=None)]

    worker = threading.Thread(target=first)
    worker.start()
    try:
        assert cloning.wait(10)
        with app.app_context():
            with pytest.raises(vm_creation.LabAddressInUse, match='in progress'):
                deploy_bundle(
                    deployment_group_name='Lab', templates=[_qemu('dc', entry_point=True,
                                                                  address=10)],
                    owning_identifier='student-b', entry_vlan=102, internal_vlan=INTERNAL,
                    uptime_minutes=60, user_id=None)
    finally:
        release.set()
        worker.join()
    assert len(outcome['first']) == 1 and len(_clones(proxmox_portal)) == 1
    with app.app_context():
        with pytest.raises(vm_creation.LabAddressInUse, match='already uses 10.101.1.10'):
            deploy_bundle(
                deployment_group_name='Lab', templates=[_qemu('dc', entry_point=True, address=10)],
                owning_identifier='student-b', entry_vlan=102, internal_vlan=INTERNAL,
                uptime_minutes=60, user_id=None)


# --- failed deploys say nothing of the database and never pass as deployed -----

# Catches the durable fallback re-raising the database error, whose text
# carries the SQL and the lab's addresses, and holding the bundle's VMID
# lease although the survivors are tracked.
def test_failed_tracking_commit_reports_fixed_text_and_releases_the_bundle_lease(
        portal, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from app.untracked_survivors import pending_survivors

    monkeypatch.setattr(config, 'LAB_FIXED_HOSTS', '10-29')
    _activate(portal.app)
    portal.set_catalog(catalog(_directory_lab()))
    portal.fake.fail_delete = _Everything()
    real_commit = db.session.commit

    def commit():
        if any(isinstance(row, VMRecord)
               for row in [*db.session.new, *db.session.identity_map.values()]):
            raise OperationalError(
                f"INSERT INTO vm_records (lab_address) VALUES ('{GROUP_INTERNAL_ADDRESS}')",
                {'lab_address': GROUP_INTERNAL_ADDRESS}, Exception('server has gone away'))
        return real_commit()

    monkeypatch.setattr(db.session, 'commit', commit)
    status, body = _create(portal)
    monkeypatch.setattr(db.session, 'commit', real_commit)
    assert body['success'] is False
    assert GROUP_INTERNAL_ADDRESS not in body['error']
    assert 'INSERT' not in body['error'] and 'vm_records' not in body['error']
    assert _reservations(portal.app) == 0
    with portal.app.app_context():
        # No cleanup record could be written, so the claims still stand.
        assert sorted(entry.get('lab_address') or '' for entry in
                      pending_survivors() + launch_claims.entries()) == ['', GROUP_INTERNAL_ADDRESS]


# Catches a retry reporting a failed lab as deployed: every deletion of the
# failed deploy failed, so a cleanup row tracks each of its machine names. A
# staff lab's own-slot check does not count cleanup rows, so only the
# pre-flight stands between the retry and "already deployed".
def test_retry_after_every_deletion_failed_is_not_already_deployed(portal, monkeypatch):
    monkeypatch.setattr(config, 'LAB_FIXED_HOSTS', '10-29')
    _activate(portal.app)
    srv = dict(machine('srv', entry_point=True), address=10)
    portal.set_catalog(catalog(staff_lab(machines=[srv, machine('ws')])))
    portal.fake.fail_delete = _Everything()
    real_log = vm_creation.log_vm_to_database
    calls = []

    def log_fails_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError('records refused')
        return real_log(*args, **kwargs)

    monkeypatch.setattr(vm_creation, 'log_vm_to_database', log_fails_once)
    status, body = _create(portal, 'Staff Lab')
    assert body['success'] is False
    with portal.app.app_context():
        rows = VMRecord.query.filter_by(destroyed=False).all()
        assert len(rows) == 2
        assert all(row.template_name.startswith(vm_creation.FAILED_DEPLOY_MARKER) for row in rows)
    status, body = _create(portal, 'Staff Lab')
    assert body['success'] is False and not body.get('already_deployed')
