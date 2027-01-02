"""Failed-deploy survivors must stay tracked through a database outage.

When cleanup cannot confirm a guest's deletion the deploy path commits a
promptly-expiring VMRecord so the expiry loop destroys it. If that commit
fails because the database is down, the only other trace is an in-process
lease that expires; afterwards nothing would ever delete the guest. These
tests drive the real deploy path with the database failing, then bring the
database back and check that the guest becomes tracked (and destroyed).
"""

import json
import os
import stat
from contextlib import nullcontext
from datetime import datetime
from unittest.mock import patch

import pytest
from sqlalchemy.exc import OperationalError

from app.models import VMRecord, db
from app.proxmox_service import (
    _clear_node_reservations, _clear_vmid_reservations, guest_description)
from app.routes.vm_creation import deploy_bundle
from app.tasks import initialize_vm_monitoring
from tests.test_admission_control import LB_ON, _proxmox
from tests.test_vm_destroy_safety import (
    _proxmox_with_qemu_endpoints, _run_one_expiry_cycle, _set_task_results)


def recover_untracked_survivors():
    from app.untracked_survivors import recover_untracked_survivors as recover
    return recover()


SURVIVOR_NAME = 'student-alice-windows-0'


@pytest.fixture(autouse=True)
def _clean_ledgers():
    _clear_node_reservations()
    _clear_vmid_reservations()
    yield
    _clear_node_reservations()
    _clear_vmid_reservations()


@pytest.fixture
def survivors_file():
    return os.environ['UNTRACKED_SURVIVORS_FILE']


def _templates():
    return [
        {
            'name': f'windows-{index}',
            'type': 'qemu',
            'memory': 3072,
            'cores': 1,
            'storage': 20,
            'template_locations': {'pve': 9706},
        }
        for index in range(2)
    ]


def _create_result(index, template, vmid, *args, **kwargs):
    if index == 2:
        return {
            'success': False,
            'template_name': template['name'],
            'error': 'clone failed',
            'vm_index': index,
        }
    return {
        'success': True,
        'vm_index': index,
        'vmid': vmid,
        'vm_name': SURVIVOR_NAME,
        'vm_display_name': template['name'],
        'vm_type': 'qemu',
        'node': 'pve',
        'memory': 3072,
        'cores': 1,
        'storage': 20,
        'is_entry_point': False,
        'deployment_id': args[9],
    }


def _deploy_with_database_down(app, *, database_down=True, staff_managed=False):
    """Run a bundle whose second clone fails, cleanup cannot delete the
    first, and every commit fails. Returns the reservation ids released."""
    released = []
    outage = OperationalError('COMMIT', {}, Exception('server has gone away'))
    commit = (patch.object(db.session, 'commit', side_effect=outage)
              if database_down else nullcontext())
    with app.app_context():
        with patch('app.proxmox_service.ProxmoxAPI',
                   return_value=_proxmox(available_gib=8)), \
             patch('app.routes.vm_creation.create_single_vm_task',
                   side_effect=_create_result), \
             patch('app.routes.vm_creation._cleanup_with_sweep',
                   return_value=set()), \
             patch('app.proxmox_service.release_node_reservation',
                   side_effect=lambda rid: released.append(rid) or True), \
             commit:
            with pytest.raises(Exception):
                deploy_bundle(
                    deployment_group_name='windows-lab',
                    templates=_templates(),
                    owning_identifier='alice',
                    entry_vlan=101,
                    internal_vlan=201,
                    uptime_minutes=60,
                    user_id=None,
                    load_balancing_config=LB_ON,
                    staff_managed=staff_managed,
                )
    return released


def _lines(path):
    with open(path) as handle:
        return [json.loads(line) for line in handle if line.strip()]


def test_database_outage_records_survivor_in_durable_fallback_file(
        app, survivors_file):
    released = _deploy_with_database_down(app)

    assert os.path.exists(survivors_file), (
        'a survivor that could not be committed must be written to disk')
    entries = _lines(survivors_file)
    assert len(entries) == 1
    entry = entries[0]
    assert isinstance(entry['vmid'], int)
    assert entry['node'] == 'pve'
    assert entry['vm_name'] == SURVIVOR_NAME
    assert entry['vm_type'] == 'qemu'
    assert entry['reason']
    # A Proxmox result names its backend, so the import knows where to look.
    assert entry['backend'] == 'proxmox'
    assert stat.S_IMODE(os.stat(survivors_file).st_mode) == 0o600
    # The lease stays held exactly as before: capacity is only released
    # once tracking is durable in the database.
    assert released == []
    with app.app_context():
        assert VMRecord.query.count() == 0


def test_startup_recovery_imports_survivor_exactly_once(app, survivors_file):
    _deploy_with_database_down(app)

    initialize_vm_monitoring(app)

    with app.app_context():
        record = VMRecord.query.one()
        assert record.vm_name == SURVIVOR_NAME
        assert record.node == 'pve'
        assert record.vm_type == 'qemu'
        assert record.memory == 3072
        assert record.student_name == 'alice'
        assert record.template_name.startswith('failed-deploy-leftover/')
        assert record.expires_at <= datetime.now()
        assert record.destroyed is False
    assert not os.path.exists(survivors_file) or not _lines(survivors_file)

    initialize_vm_monitoring(app)
    with app.app_context():
        report = recover_untracked_survivors()
        assert VMRecord.query.count() == 1
    assert report['imported'] == 0
    assert report['corrupt'] == []


def test_recovery_leaves_file_when_database_is_still_down(app, survivors_file):
    _deploy_with_database_down(app)
    outage = OperationalError('COMMIT', {}, Exception('server has gone away'))

    with app.app_context():
        with patch.object(db.session, 'commit', side_effect=outage):
            recover_untracked_survivors()
        assert VMRecord.query.count() == 0

        report = recover_untracked_survivors()
        assert report['imported'] == 1
        assert VMRecord.query.count() == 1


def test_recovery_skips_survivor_already_tracked(app, survivors_file):
    _deploy_with_database_down(app)
    entry = _lines(survivors_file)[0]
    with app.app_context():
        db.session.add(VMRecord(
            vmid=entry['vmid'], vm_name=SURVIVOR_NAME, vm_type='qemu',
            node='pve', template_name='windows-lab/windows-0',
            student_name='alice', expires_at=datetime(2030, 1, 1)))
        db.session.commit()

        report = recover_untracked_survivors()

        record = VMRecord.query.one()
        assert record.expires_at == datetime(2030, 1, 1), (
            'recovery must never rewrite a live record it did not create')
    assert report['imported'] == 0
    assert report['already_tracked'] == 1


def test_corrupt_line_is_skipped_and_reported_not_fatal(app, survivors_file):
    good = {
        'vmid': 4321, 'node': 'pve', 'vm_name': 'student-bob-web',
        'vm_type': 'lxc', 'reason': 'test', 'student_name': 'bob',
        'template_name': 'failed-deploy-leftover/lab/web',
    }
    with open(survivors_file, 'w') as handle:
        handle.write('{"vmid": 99, "node": "pv\n')        # torn write
        handle.write(json.dumps({'vmid': 'x', 'node': 'pve'}) + '\n')
        handle.write(json.dumps(good) + '\n')

    with app.app_context():
        report = recover_untracked_survivors()
        record = VMRecord.query.one()

    assert record.vmid == 4321
    assert record.vm_type == 'lxc'
    assert report['imported'] == 1
    assert report['corrupt'] == [1, 2]
    rejected = survivors_file + '.corrupt'
    assert os.path.exists(rejected), 'corrupt lines are kept for the operator'
    with open(rejected) as handle:
        assert len(handle.read().splitlines()) == 2
    assert stat.S_IMODE(os.stat(rejected).st_mode) == 0o600


# Catches a cloud survivor imported after a restart without the identity
# that lets expiry find and destroy it on its own backend.
def test_cloud_line_round_trips_its_backend_identity(app, survivors_file):
    line = {
        'vmid': 4400, 'node': 'zone-a', 'vm_name': 'student-bob-web',
        'vm_type': 'aws', 'backend': 'aws', 'provider_id': 'i-placeholder',
        'deployment_id': 'b' * 32, 'network_slot': 101, 'reason': 'test',
        'student_name': 'bob', 'template_name': 'failed-deploy-leftover/lab/web',
    }
    with open(survivors_file, 'w') as handle:
        handle.write(json.dumps(line) + '\n')

    with app.app_context():
        report = recover_untracked_survivors()
        record = VMRecord.query.one()
        assert (record.backend, record.provider_id, record.deployment_id,
                record.network_slot) == ('aws', 'i-placeholder', 'b' * 32, 101)
        assert (record.vm_type, record.node) == ('aws', 'zone-a')
    assert report['imported'] == 1


# Catches a line written before backends existed being refused or imported as
# anything but a Proxmox guest.
def test_legacy_line_imports_as_proxmox_without_cloud_identity(
        app, survivors_file):
    legacy = {
        'vmid': 4401, 'node': 'pve', 'vm_name': 'student-bob-db',
        'vm_type': 'qemu', 'reason': 'test', 'student_name': 'bob',
    }
    with open(survivors_file, 'w') as handle:
        handle.write(json.dumps(legacy) + '\n')

    with app.app_context():
        recover_untracked_survivors()
        record = VMRecord.query.one()
        assert record.backend == 'proxmox'
        assert (record.provider_id, record.deployment_id,
                record.network_slot) == (None, None, None)
        # A line written before staff-managed labs existed is an ordinary lab.
        assert record.staff_managed is False


# Catches a leftover that loses its fixed lab address on the way through the
# fallback file, so a new lab could take the address the guest may still
# hold; a line written before lab addresses existed has none, and a line
# whose address is not a string is quarantined.
def test_survivor_lines_round_trip_lab_address_and_old_lines_parse(app, survivors_file):
    from app.untracked_survivors import pending_survivors, record_untracked_survivors

    entry = {'vmid': 4402, 'node': 'pve', 'vm_name': 'group-team-a-dc', 'vm_type': 'qemu',
             'student_name': 'team-a', 'template_name': 'failed-deploy-leftover/lab/dc',
             'lab_address': '10.100.4.10'}
    old = {'vmid': 4403, 'node': 'pve', 'vm_name': 'group-team-a-ws', 'vm_type': 'qemu',
           'reason': 'test'}
    bad = dict(old, vmid=4404, lab_address=10)
    with app.app_context():
        record_untracked_survivors([entry], reason='test')
        with open(survivors_file, 'a') as handle:
            handle.write(json.dumps(old) + '\n' + json.dumps(bad) + '\n')
        assert {e['vmid']: e.get('lab_address') for e in pending_survivors()
                if 'node' in e} == {4402: '10.100.4.10', 4403: None}
        report = recover_untracked_survivors()
        assert {r.vmid: r.lab_address for r in VMRecord.query.all()} == {
            4402: '10.100.4.10', 4403: None}
    assert report['imported'] == 2 and len(report['corrupt']) == 1


# Catches a staff lab's failed-deploy leftover becoming an ordinary record a
# member could destroy, whether it is committed at once or imported from the
# fallback file after a database outage.
@pytest.mark.parametrize('database_down', [False, True])
def test_staff_managed_leftover_keeps_its_bit(app, survivors_file, database_down):
    _deploy_with_database_down(app, database_down=database_down, staff_managed=True)
    if database_down:
        assert [entry['staff_managed'] for entry in _lines(survivors_file)] == [True]
        with app.app_context():
            recover_untracked_survivors()
    with app.app_context():
        record = VMRecord.query.one()
        assert record.template_name.startswith('failed-deploy-leftover/')
        assert record.staff_managed is True


# Catches a cloud line whose vm_type or backend could send expiry to the wrong
# provider being imported instead of quarantined.
@pytest.mark.parametrize('fields', [
    {'backend': 'aws', 'vm_type': 'qemu'},
    {'backend': 'azure', 'vm_type': 'azure'},
    {'backend': 'aws', 'vm_type': 'aws', 'network_slot': '101'},
    {'backend': 'aws', 'vm_type': 'aws', 'provider_id': 7},
])
def test_line_with_inconsistent_backend_identity_is_corrupt(
        app, survivors_file, fields):
    line = {'vmid': 4402, 'node': 'zone-a', 'vm_name': 'student-bob-web',
            'reason': 'test', **fields}
    with open(survivors_file, 'w') as handle:
        handle.write(json.dumps(line) + '\n')

    with app.app_context():
        report = recover_untracked_survivors()
        assert VMRecord.query.count() == 0
    assert report['corrupt'] == [1]


@patch('app.proxmox_service.ProxmoxAPI')
def test_expiry_loop_destroys_survivor_recorded_during_outage(
        mock_api, app, survivors_file):
    _deploy_with_database_down(app)
    vmid = _lines(survivors_file)[0]['vmid']
    proxmox, endpoints = _proxmox_with_qemu_endpoints(
        mock_api, [vmid], names={vmid: SURVIVOR_NAME})
    endpoints[vmid].config.get.return_value = {
        'name': SURVIVOR_NAME, 'vmgenid': 'g1', 'description': guest_description(
            datetime.now(), _lines(survivors_file)[0]['deployment_id'], 'g1')}
    endpoints[vmid].delete.return_value = f'delete-{vmid}'
    _set_task_results(proxmox, {})

    _run_one_expiry_cycle(app)

    endpoints[vmid].delete.assert_called_once_with()
    with app.app_context():
        assert VMRecord.query.filter_by(vmid=vmid).count() == 0


_SECOND_WORKER = r'''
import sys
from app.untracked_survivors import record_untracked_survivors
print('ready', flush=True)
sys.stdin.readline()
record_untracked_survivors(
    [{'vmid': 702, 'node': 'pve', 'vm_name': 'student-bob-vm',
      'vm_type': 'qemu'}], 'second worker')
'''


def test_append_from_another_process_during_import_is_not_lost(
        app, survivors_file):
    """A second worker process appends between recovery's read of the file
    and its unlink. The line must be imported, now or on the next pass."""
    import subprocess
    import sys
    from pathlib import Path
    import app.untracked_survivors as survivors

    survivors.record_untracked_survivors(
        [{'vmid': 701, 'node': 'pve', 'vm_name': 'student-alice-vm',
          'vm_type': 'qemu'}], 'first worker')
    worker = subprocess.Popen(
        [sys.executable, '-X', 'utf8', '-c', _SECOND_WORKER],
        cwd=Path(__file__).parents[1], env=dict(os.environ),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding='utf-8')
    real_unlink = os.unlink

    def unlink_after_racing_append(path, *args, **kwargs):
        if path == survivors_file and worker.poll() is None:
            worker.stdin.write('go\n')
            worker.stdin.flush()
            try:
                # Done at once without a cross-process lock; blocked with one.
                worker.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        return real_unlink(path, *args, **kwargs)

    try:
        assert worker.stdout.readline().strip() == 'ready'
        with app.app_context(), \
             patch.object(survivors.os, 'unlink',
                          side_effect=unlink_after_racing_append):
            recover_untracked_survivors()
        assert worker.wait(timeout=10) == 0
        with app.app_context():
            recover_untracked_survivors()
            imported = {vmid for (vmid,) in db.session.query(VMRecord.vmid)}
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait()

    assert imported == {701, 702}


def test_import_is_skipped_while_another_process_imports(app, survivors_file):
    """Two importers would each read `.importing` and unlink it, dropping lines
    the other handed over meanwhile; only one may import at a time."""
    import fcntl
    import app.untracked_survivors as survivors

    survivors.record_untracked_survivors(
        [{'vmid': 701, 'node': 'pve', 'vm_name': 'student-alice-vm',
          'vm_type': 'qemu'}], 'first worker')
    # flock() conflicts between open file descriptions, so a second
    # descriptor stands in for another worker process mid-import.
    other = os.open(survivors_file + '.import.lock', os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(other, fcntl.LOCK_EX)
        with app.app_context():
            report = recover_untracked_survivors()
            assert VMRecord.query.count() == 0
        assert report == {'imported': 0, 'already_tracked': 0, 'corrupt': []}
        assert _lines(survivors_file), 'the line waits for the next pass'
    finally:
        os.close(other)

    with app.app_context():
        recover_untracked_survivors()
        assert [r.vmid for r in VMRecord.query.all()] == [701]
