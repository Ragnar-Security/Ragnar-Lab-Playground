"""Safety guards of the opt-in live Proxmox contract run (tests/live).

The live run creates and destroys real guests. Every guard that keeps it
away from guests it does not own is verified here against an in-memory
Proxmox double, so CI proves the safety logic without a cluster.
"""

from datetime import datetime, timedelta
import itertools
import json
import uuid

import pytest
from proxmoxer.core import ResourceException

from app.orphan_reaper import _parse_expiration
from tests.live.harness import (
    NAME_PREFIX,
    NAME_SETTLE_SECONDS,
    VMID_REUSE_COOLDOWN,
    ContractRun,
    Guest,
    LiveConfig,
    UnsafeLiveRun,
    live_skip_reason,
    parse_vmid_range,
    read_portal_vmid_mark,
)


FIXED_NOW = datetime(2026, 10, 27, 9, 0, 0)


def _missing(node, vmid):
    # Proxmox answers a read of a missing guest with HTTP 500 and this text.
    return ResourceException(
        500, 'Internal Server Error',
        f"Configuration file 'nodes/{node}/qemu-server/{vmid}.conf' does not exist")


class _FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.content = json.dumps(body).encode()


class _FakeSession:
    """The HTTP session proxmoxer keeps in a resource's `_store`, for code
    that calls the session itself (the guest agent transport). Answers what
    the double's handle() answers: a ResourceException as its status."""

    def __init__(self, api):
        self._api = api

    def request(self, method, url, **kwargs):
        self._api.session_requests.append((method, url, kwargs))
        parts = tuple(url[len(_FAKE_BASE):].split('/'))
        try:
            body = self._api.handle(method, parts, {})
        except ResourceException as error:
            return _FakeResponse(error.status_code, {'data': None})
        return _FakeResponse(200, {'data': body})


_FAKE_BASE = 'https://fake.invalid/api2/json/'


class _Path:
    def __init__(self, api, parts):
        self._api = api
        self._parts = parts

    @property
    def _store(self):
        return {'base_url': _FAKE_BASE + '/'.join(self._parts),
                'session': _FakeSession(self._api)}

    def __getattr__(self, name):
        if name.startswith('__'):
            raise AttributeError(name)
        return _Path(self._api, self._parts + (name,))

    def __call__(self, *args):
        return _Path(self._api, self._parts + tuple(str(a) for a in args))

    def get(self, **kwargs):
        return self._api.handle('GET', self._parts, kwargs)

    def post(self, **kwargs):
        return self._api.handle('POST', self._parts, kwargs)

    def put(self, **kwargs):
        return self._api.handle('PUT', self._parts, kwargs)

    def delete(self, **kwargs):
        return self._api.handle('DELETE', self._parts, kwargs)

    def create(self, **kwargs):
        # proxmoxer's alias for POST, which create_lxc_container uses.
        return self._api.handle('POST', self._parts, kwargs)


class FakeProxmox(_Path):
    """Just enough of the proxmoxer surface for one clone/start/stop/delete,
    plus the node and guest-agent reads ProxmoxBackend makes."""

    def __init__(self, guests=()):
        super().__init__(self, ())
        self.guests = {}
        for guest in guests:
            self.add_guest(**guest)
        self.tasks = {}
        self.calls = []
        self.fail_delete = set()
        self.reject_linked = False
        self.before_clone = None
        self.fail_config_put = False
        # Failure knobs and node state for ProxmoxBackend tests.
        self.fail_stop = set()
        self.delete_kwargs = {}
        self.cluster_error = None
        self.corrupt_config = set()
        self.extra_nodes = []
        self.node_memory = {}
        # (reads, listed_as): a new clone is listed under `listed_as` for its
        # first `reads` cluster/resources reads, as pvestatd lags a clone.
        self.clone_name_lag = None
        # What GET cluster/options answers (the datacenter settings), and
        # the credential's privileges by ACL path for GET access/permissions.
        self.cluster_options = {}
        self.permissions = {}
        # The node's own clock, and whether its task log still holds a task
        # from before everything a test does.
        self.node_time = 2_000_000_000
        self.old_task_listed = True
        # Finished tasks whose own log is still there but no longer listed.
        self.unlisted_tasks = set()
        # Start knobs: guests whose start task fails, and a hook told each
        # started vmid. Guest agent knobs: per-vmid answers to agent/ping (an
        # HTTP status to raise, or a body to return) and vmids whose agent
        # never answers; a guest's 'interfaces' list is what
        # network-get-interfaces returns for it.
        self.fail_start = lambda guest: False
        self.on_start = None
        self.ping_answers = {}
        self.agent_down = set()
        # Requests made through a resource's session (method, url, kwargs).
        self.session_requests = []
        self._upids = itertools.count(1)

    def add_guest(self, vmid, name, node='node1', template=0, status='stopped',
                  description='', vm_type='qemu', ips=()):
        self.guests[int(vmid)] = {
            'vmid': int(vmid), 'name': name, 'node': node, 'type': vm_type,
            'status': status, 'template': template, 'ips': list(ips),
            'config': {'hostname' if vm_type == 'lxc' else 'name': name,
                       'memory': '1024', 'cores': 1,
                       'template': template, 'description': description},
        }

    def _task(self, exitstatus='OK', kind='qmtask', about='', node='node1'):
        upid = (f'UPID:{node}:{next(self._upids):08X}:00000001:{self.node_time:08X}:'
                f'{kind}:{about}:portal@pve:')
        self.tasks[upid] = {'status': 'stopped', 'exitstatus': exitstatus}
        return upid

    def _task_list(self, node, kwargs):
        """GET nodes/<node>/tasks: an entry has an end and the exit status as
        its `status` once it is over, and only 'RUNNING' before that."""
        rows = [{'upid': 'UPID:old', 'node': node, 'type': 'aptupdate', 'id': '',
                 'status': 'OK', 'starttime': 1, 'endtime': 2}] if self.old_task_listed else []
        for upid, task in self.tasks.items():
            if upid in self.unlisted_tasks:
                continue
            _upid, where, _pid, _pstart, _start, kind, about = (upid.split(':') + [''] * 7)[:7]
            rows.append({'upid': upid, 'node': where, 'type': kind, 'id': about,
                         'starttime': self.node_time,
                         **({'status': 'RUNNING'} if task['status'] == 'running' else
                            {'status': task['exitstatus'], 'endtime': self.node_time})})
        return [row for row in rows if row['node'] == node
                and kwargs.get('typefilter') in (None, row['type'])
                and str(kwargs.get('vmid', row['id'])) == row['id']
                and row['starttime'] <= kwargs.get('until', self.node_time)]

    @staticmethod
    def _digest(guest):
        return str(sorted((key, str(value)) for key, value in guest['config'].items()))

    def mutations(self, vmid):
        return [call for call in self.calls
                if call[0] in ('POST', 'PUT', 'DELETE')
                and len(call[1]) > 3 and call[1][3] == str(vmid)]

    def _node_read(self, parts):
        """Answer the node-level GETs, or None when `parts` is not one."""
        if parts == ('nodes',):
            names = sorted({g['node'] for g in self.guests.values()}
                           | set(self.extra_nodes))
            return [{'node': name, 'status': 'online'} for name in names]
        if len(parts) == 3 and parts[0] == 'nodes' and parts[2] == 'status':
            memory = self.node_memory.get(
                parts[1], {'total': 64 * 1024 ** 3, 'used': 8 * 1024 ** 3})
            # Admission skips a node without uptime as offline.
            return {'memory': dict(memory), 'cpu': 0.1, 'uptime': 1000,
                    'cpuinfo': {'cpus': 8}}
        if len(parts) == 3 and parts[0] == 'nodes' and parts[2] in ('qemu', 'lxc'):
            return [{'vmid': g['vmid'], 'name': g['name'],
                     'status': g['status'], 'template': g['template']}
                    for g in self.guests.values()
                    if g['node'] == parts[1] and g['type'] == parts[2]]
        return None

    def handle(self, method, parts, kwargs):
        self.calls.append((method, parts, kwargs))
        if parts == ('cluster', 'resources'):
            if self.cluster_error is not None:
                raise self.cluster_error
            rows = []
            for g in self.guests.values():
                row = {k: g[k] for k in ('vmid', 'name', 'node', 'type',
                                         'status', 'template')}
                if g.get('lag_reads', 0) > 0:
                    g['lag_reads'] -= 1
                    row['name'] = g['listed_as']
                rows.append(row)
            return rows
        if parts == ('cluster', 'options') and method == 'GET':
            return dict(self.cluster_options)
        if parts == ('access', 'permissions') and method == 'GET':
            path = kwargs.get('path', '/')
            # One guest or one node: what the portal needs for its own work.
            usual = ({'VM.Audit': 1} if path.startswith('/vms/') else
                     {'Sys.Audit': 1} if path.startswith('/nodes/') else {})
            return {path: dict(self.permissions.get(path, usual))}
        if method == 'GET':
            answer = self._node_read(parts)
            if answer is not None:
                return answer
        if parts[0] == 'nodes' and parts[2:] == ('time',):
            return {'time': self.node_time, 'localtime': self.node_time, 'timezone': 'UTC'}
        if parts[0] == 'nodes' and parts[2:] == ('tasks',):
            return self._task_list(parts[1], kwargs)
        if parts[0] == 'nodes' and parts[2] == 'tasks':
            return dict(self.tasks[parts[3]])
        if method == 'POST' and parts[0] == 'nodes' and parts[2:] == ('lxc',):
            vmid = int(kwargs['vmid'])
            if vmid in self.guests:
                raise ResourceException(500, 'Internal Server Error',
                                        f'CT {vmid} already exists')
            self.add_guest(vmid, kwargs['hostname'], node=parts[1], vm_type='lxc')
            self.guests[vmid]['config'].update(kwargs)
            return self._task(kind='vzcreate', about=vmid, node=parts[1])
        node, vmid, rest = parts[1], int(parts[3]), parts[4:]
        guest = self.guests.get(vmid)
        if method == 'POST' and rest == ('clone',):
            if guest is None:
                raise _missing(node, vmid)
            newid = int(kwargs['newid'])
            if self.reject_linked and not kwargs['full']:
                # Proxmox checks storage features before it forks the task.
                raise ResourceException(
                    500, 'Internal Server Error',
                    'Linked clone feature is not supported for drive scsi0')
            if self.before_clone:
                self.before_clone(newid)
            if newid in self.guests:
                raise ResourceException(500, 'Internal Server Error',
                                        f'VM {newid} already exists')
            self.add_guest(newid, kwargs['name'], node=node,
                           description=kwargs.get('description', ''))
            self.guests[newid]['config']['vmgenid'] = str(uuid.uuid4())
            if self.clone_name_lag:
                reads, listed_as = self.clone_name_lag
                self.guests[newid].update(lag_reads=reads, listed_as=listed_as)
            # Proxmox lists a clone under the template's VMID.
            return self._task(kind='qmclone', about=vmid, node=node)
        if guest is None or guest['node'] != node:
            raise _missing(node, vmid)
        if rest == ('pending',) and method == 'GET':
            # Each key with its current value and, when an edit waits, the
            # pending one (a guest's 'pending' dict).
            pending = guest.get('pending', {})
            rows = []
            for key in sorted(set(guest['config']) | set(pending)):
                row = {'key': key}
                if key in guest['config']:
                    row['value'] = guest['config'][key]
                if key in pending:
                    row['pending'] = pending[key]
                rows.append(row)
            return rows
        if rest == ('config',):
            if method == 'GET':
                if vmid in self.corrupt_config:
                    # The cluster still lists the guest; only its config
                    # read fails, with the same text as a missing guest.
                    raise _missing(node, vmid)
                return dict(guest['config'], digest=self._digest(guest))
            if self.fail_config_put:
                raise ResourceException(400, 'Parameter verification failed',
                                        'net0: invalid bridge')
            digest = kwargs.pop('digest', None)
            if digest is not None and digest != self._digest(guest):
                raise ResourceException(500, 'Internal Server Error',
                                        'detected modified configuration')
            guest['config'].update(kwargs)
            return None
        if rest == ('status', 'start'):
            if self.fail_start(guest):
                return self._task(exitstatus='start failed')
            guest['status'] = 'running'
            if self.on_start:
                self.on_start(vmid)
            return self._task()
        if rest == ('agent', 'ping') and method == 'POST':
            answer = self.ping_answers.get(vmid)
            if isinstance(answer, int):
                raise ResourceException(answer, 'agent ping', 'agent ping failed')
            if answer is not None:
                return answer
            if guest['status'] != 'running' or vmid in self.agent_down:
                raise ResourceException(500, 'Internal Server Error',
                                        'QEMU guest agent is not running')
            return {'result': {}}
        if rest == ('status', 'stop'):
            if vmid in self.fail_stop:
                raise ResourceException(500, 'Internal Server Error',
                                        'VM is locked')
            guest['status'] = 'stopped'
            return self._task()
        if rest == ('status', 'current'):
            return {'status': guest['status'], 'vmid': vmid,
                    'uptime': guest.get('uptime', 0)}
        if rest == ('agent', 'network-get-interfaces') and method == 'GET':
            if 'interfaces' in guest:
                if guest['status'] != 'running' or vmid in self.agent_down:
                    raise ResourceException(500, 'Internal Server Error',
                                            'QEMU guest agent is not running')
                return {'result': guest['interfaces']}
            if not guest['ips']:
                raise ResourceException(500, 'Internal Server Error',
                                        'QEMU guest agent is not running')
            return {'result': [
                {'name': 'lo', 'ip-addresses': [
                    {'ip-address': '127.0.0.1', 'ip-address-type': 'ipv4'}]},
                {'name': 'eth0', 'ip-addresses': [
                    {'ip-address': ip, 'ip-address-type': 'ipv4'}
                    for ip in guest['ips']]},
            ]}
        if method == 'DELETE' and rest == ():
            self.delete_kwargs[vmid] = dict(kwargs)
            if vmid in self.fail_delete:
                raise ResourceException(500, 'Internal Server Error',
                                        'storage is locked')
            del self.guests[vmid]
            return self._task(kind='vzdestroy' if guest['type'] == 'lxc' else 'qmdestroy',
                              about=vmid, node=node)
        raise AssertionError(f'unexpected call {method} {parts}')


TEMPLATE = {'vmid': 9000, 'name': 'contract-template', 'template': 1}


class _Clock:
    """A monotonic clock that only moves when the harness sleeps."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _run(api, vmids='99000-99009', **guards):
    # Most tests exercise other guards, on a cluster the portal never uses.
    if not {'portal_vmid_mark', 'separate_cluster'} & guards.keys():
        guards['separate_cluster'] = True
    clock = _Clock()
    return ContractRun(api, parse_vmid_range(vmids), now=lambda: FIXED_NOW,
                       clock=clock, sleep=clock.sleep, recently_freed={},
                       **guards)


# --- VMID range -------------------------------------------------------------

@pytest.mark.parametrize('text', [
    '', 'abc', '99000', '99099-99000', '0-10', '99-150', '99000-1000000000',
    '99000 - x',
])
def test_malformed_or_out_of_bounds_range_is_rejected(text):
    with pytest.raises(ValueError):
        parse_vmid_range(text)


def test_range_includes_both_bounds():
    vmids = parse_vmid_range('99000-99099')
    assert vmids[0] == 99000 and vmids[-1] == 99099 and len(vmids) == 100


# --- preflight ---------------------------------------------------------------

def test_preflight_refuses_when_a_foreign_guest_occupies_the_range():
    api = FakeProxmox([TEMPLATE, {'vmid': 99004, 'name': 'student-alice-web'}])
    run = _run(api)

    with pytest.raises(UnsafeLiveRun, match='99004'):
        run.preflight()

    assert api.mutations(99004) == []


def test_preflight_refuses_a_nameless_guest_in_range():
    api = FakeProxmox([TEMPLATE, {'vmid': 99001, 'name': None}])

    with pytest.raises(UnsafeLiveRun, match='99001'):
        _run(api).preflight()


def test_preflight_accepts_leftover_contract_guests_and_guests_outside_range():
    api = FakeProxmox([
        TEMPLATE,
        {'vmid': 99000, 'name': f'{NAME_PREFIX}deadbeef'},
        {'vmid': 98999, 'name': 'student-bob'},
        {'vmid': 99010, 'name': 'student-carol'},
    ])

    _run(api).preflight()


# --- the portal's VMID high-water mark ----------------------------------------
# The portal allocates above max(cluster VMIDs, its database mark), and the
# mark never goes down. A contract guest above it would raise every later
# student allocation for good.

def test_preflight_refuses_a_range_above_the_portal_vmid_mark():
    api = FakeProxmox([TEMPLATE, {'vmid': 5000, 'name': 'student-alice-web'}])

    with pytest.raises(UnsafeLiveRun, match='high-water mark 5000'):
        _run(api, portal_vmid_mark=5000).preflight()


def test_preflight_accepts_a_range_below_the_portal_vmid_mark():
    api = FakeProxmox([TEMPLATE])

    _run(api, portal_vmid_mark=120_000).preflight()


def test_without_the_mark_preflight_refuses_a_range_above_every_cluster_guest():
    """The highest guest outside the range is a lower bound on the mark."""
    api = FakeProxmox([TEMPLATE, {'vmid': 5000, 'name': 'student-alice-web'}])

    with pytest.raises(UnsafeLiveRun, match='LIVE_PORTAL_DATABASE_URL'):
        _run(api, portal_vmid_mark=None).preflight()


def test_without_the_mark_a_range_below_the_highest_cluster_guest_is_accepted():
    api = FakeProxmox([TEMPLATE, {'vmid': 120_000, 'name': 'student-alice-web'}])

    _run(api, portal_vmid_mark=None).preflight()


def test_a_separate_cluster_needs_no_mark():
    api = FakeProxmox([TEMPLATE])

    _run(api, separate_cluster=True).preflight()


def test_portal_vmid_mark_is_the_larger_of_the_stored_mark_and_vm_records(tmp_path):
    from sqlalchemy import create_engine, insert
    from app.models import CoordinationState, VMRecord, db

    url = f'sqlite:///{tmp_path / "portal.db"}'
    engine = create_engine(url)
    db.metadata.create_all(
        engine, tables=[CoordinationState.__table__, VMRecord.__table__])
    with engine.begin() as conn:
        conn.execute(insert(CoordinationState.__table__).values(
            name='vmid_allocator', value=1234))
        conn.execute(insert(VMRecord.__table__), [
            {'vmid': vmid, 'vm_name': f'student-{vmid}', 'vm_type': 'qemu',
             'node': 'node1', 'template_name': 't', 'student_name': 's',
             'expires_at': FIXED_NOW}
            for vmid in (1200, 1300)])
    engine.dispose()

    assert read_portal_vmid_mark(url) == 1300


def test_portal_vmid_mark_refuses_a_database_without_portal_tables(tmp_path):
    with pytest.raises(ValueError, match='portal'):
        read_portal_vmid_mark(f'sqlite:///{tmp_path / "empty.db"}')


# --- allocation ----------------------------------------------------------------

def test_allocation_skips_occupied_vmids_and_stays_inside_the_range():
    api = FakeProxmox([
        TEMPLATE,
        {'vmid': 99000, 'name': f'{NAME_PREFIX}leftover'},
        {'vmid': 99001, 'name': f'{NAME_PREFIX}leftover2'},
    ])
    run = _run(api, '99000-99002')

    guest = run.clone_template('node1', 9000)

    assert guest.vmid == 99002
    with pytest.raises(UnsafeLiveRun, match='free VMID'):
        run.clone_template('node1', 9000)
    assert set(api.guests) == {9000, 99000, 99001, 99002}


def test_allocation_refuses_when_a_foreign_guest_appears_after_preflight():
    api = FakeProxmox([TEMPLATE])
    run = _run(api)
    run.preflight()
    api.add_guest(99007, 'student-dave')

    with pytest.raises(UnsafeLiveRun, match='99007'):
        run.clone_template('node1', 9000)

    assert [vmid for vmid in api.guests if vmid != 9000] == [99007]


# --- naming and expiry ------------------------------------------------------------

def test_each_guest_gets_a_unique_prefixed_name_and_a_reaper_readable_expiry():
    api = FakeProxmox([TEMPLATE])
    run = _run(api)

    first = run.clone_template('node1', 9000)
    second = run.clone_template('node1', 9000)

    assert first.name != second.name
    for guest in (first, second):
        assert guest.name.startswith(NAME_PREFIX)
        assert len(guest.name) > len(NAME_PREFIX) + 4
        config = api.guests[guest.vmid]['config']
        assert config['name'] == guest.name
        assert _parse_expiration(config['description']) == (
            FIXED_NOW + timedelta(minutes=30))


def test_linked_clone_is_used_when_the_source_is_a_template():
    api = FakeProxmox([TEMPLATE])

    _run(api).clone_template('node1', 9000)

    clone = [c for c in api.calls if c[1][-1] == 'clone']
    assert clone[0][2]['full'] == 0
    assert 'storage' not in clone[0][2]


def test_configured_storage_forces_a_full_clone_onto_it():
    api = FakeProxmox([TEMPLATE])

    _run(api).clone_template('node1', 9000, storage='fast-zfs')

    clone = [c for c in api.calls if c[1][-1] == 'clone']
    assert clone[0][2]['full'] == 1
    assert clone[0][2]['storage'] == 'fast-zfs'


# --- destroy ownership --------------------------------------------------------------

def test_destroy_refuses_a_vmid_this_run_did_not_create():
    api = FakeProxmox([TEMPLATE, {'vmid': 99003, 'name': f'{NAME_PREFIX}other-run'}])
    run = _run(api)

    with pytest.raises(UnsafeLiveRun, match='did not create'):
        run.destroy(99003)

    assert 99003 in api.guests
    assert api.mutations(99003) == []


def test_destroy_refuses_when_the_vmid_now_names_a_different_guest():
    api = FakeProxmox([TEMPLATE])
    run = _run(api)
    guest = run.clone_template('node1', 9000)
    # Someone removed our guest and reused the VMID before cleanup ran.
    del api.guests[guest.vmid]
    api.add_guest(guest.vmid, 'student-erin')
    api.calls.clear()

    with pytest.raises(UnsafeLiveRun, match='student-erin'):
        run.destroy(guest.vmid)

    assert api.guests[guest.vmid]['name'] == 'student-erin'
    assert api.mutations(guest.vmid) == []


def test_rejected_linked_clone_falls_back_to_a_full_clone():
    api = FakeProxmox([TEMPLATE])
    api.reject_linked = True

    guest = _run(api).clone_template('node1', 9000)

    fulls = [c[2]['full'] for c in api.calls if c[1][-1] == 'clone']
    assert fulls == [0, 1]
    assert api.guests[guest.vmid]['name'] == guest.name


def test_a_clone_that_lost_its_vmid_to_another_creator_is_not_claimed():
    api = FakeProxmox([TEMPLATE])
    other = f'{NAME_PREFIX}other-run'
    api.before_clone = lambda newid: api.add_guest(newid, other)
    run = _run(api)

    with pytest.raises(ResourceException, match='already exists'):
        run.clone_template('node1', 9000)
    api.calls.clear()

    assert run.owned_vmids() == []
    assert run.cleanup() == []
    assert api.guests[99000]['name'] == other
    assert api.mutations(99000) == []


def test_a_failure_after_the_linked_clone_landed_is_reported_not_retried():
    api = FakeProxmox([TEMPLATE])
    api.fail_config_put = True
    run = _run(api)

    with pytest.raises(ResourceException, match='invalid bridge'):
        run.clone_template('node1', 9000)

    fulls = [c[2]['full'] for c in api.calls if c[1][-1] == 'clone']
    assert fulls == [0]
    # The half-configured guest is ours and stays owned for cleanup.
    assert run.owned_vmids() == [99000]
    assert run.cleanup() == []
    assert 99000 not in api.guests


def test_power_actions_refuse_a_guest_this_run_did_not_create():
    api = FakeProxmox([TEMPLATE, {'vmid': 99003, 'name': f'{NAME_PREFIX}other-run',
                                  'status': 'running'}])
    run = _run(api)
    foreign = Guest(99003, 'node1', f'{NAME_PREFIX}other-run')

    with pytest.raises(UnsafeLiveRun, match='did not create'):
        run.stop(foreign)
    with pytest.raises(UnsafeLiveRun, match='did not create'):
        run.start(foreign)

    assert api.mutations(99003) == []


def test_power_actions_refuse_when_the_vmid_now_names_a_different_guest():
    api = FakeProxmox([TEMPLATE])
    run = _run(api)
    guest = run.clone_template('node1', 9000)
    del api.guests[guest.vmid]
    api.add_guest(guest.vmid, 'student-gina', status='running')
    api.calls.clear()

    with pytest.raises(UnsafeLiveRun, match='student-gina'):
        run.stop(guest)

    assert api.guests[guest.vmid]['status'] == 'running'
    assert api.mutations(guest.vmid) == []


def test_power_actions_return_the_task_result_and_its_upid():
    api = FakeProxmox([TEMPLATE])
    run = _run(api)
    guest = run.clone_template('node1', 9000)

    started = run.start(guest)

    assert started['success'] is True
    assert started['upid'] in api.tasks
    assert api.guests[guest.vmid]['status'] == 'running'


def test_destroy_stops_deletes_and_confirms_absence():
    api = FakeProxmox([TEMPLATE])
    run = _run(api)
    guest = run.clone_template('node1', 9000)
    run.start(guest)

    run.destroy(guest.vmid)

    assert guest.vmid not in api.guests
    assert run.owned_vmids() == []


# --- the listed name lags a clone (measured live) --------------------------------
# /cluster/resources reports a fresh clone's name empty for ~10 s, or as the
# previous guest's at a reused VMID. Every guard used to read it at once and
# refused (and so leaked) the run's own guests.

@pytest.mark.parametrize('listed_as', [None, f'{NAME_PREFIX}previous'],
                         ids=['empty', 'previous-guest'])
def test_clone_waits_out_a_lagging_listed_name_then_runs_the_lifecycle(listed_as):
    api = FakeProxmox([TEMPLATE])
    api.clone_name_lag = (10, listed_as)
    run = _run(api)
    started_at = run.clock()

    guest = run.clone_template('node1', 9000)

    waited = run.clock() - started_at
    assert 0 < waited < NAME_SETTLE_SECONDS
    assert run.start(guest)['success']
    run.destroy(guest.vmid)
    assert guest.vmid not in api.guests
    assert run.owned_vmids() == []


def test_a_listed_name_that_never_becomes_ours_is_refused_and_left_alone():
    api = FakeProxmox([TEMPLATE])
    api.clone_name_lag = (10_000, 'student-zed')
    run = _run(api)
    started_at = run.clock()

    with pytest.raises(UnsafeLiveRun, match='student-zed'):
        run.clone_template('node1', 9000)
    assert run.clock() - started_at >= NAME_SETTLE_SECONDS
    api.calls.clear()

    failures = run.cleanup()

    assert 99000 in api.guests
    assert api.mutations(99000) == []
    assert len(failures) == 1 and 'left alone' in failures[0]


def test_a_vmid_freed_moments_ago_is_not_reused_until_the_cooldown_passes():
    api = FakeProxmox([TEMPLATE])
    run = _run(api, '99000-99001')
    first = run.clone_template('node1', 9000)
    run.destroy(first.vmid)

    second = run.clone_template('node1', 9000)
    assert second.vmid == 99001
    run.destroy(second.vmid)
    with pytest.raises(UnsafeLiveRun, match='free VMID'):
        run.clone_template('node1', 9000)

    run.sleep(VMID_REUSE_COOLDOWN)
    assert run.clone_template('node1', 9000).vmid == 99000


# --- LIVE_VLAN ---------------------------------------------------------------------

def test_a_configured_vlan_tags_the_single_nic_of_every_clone():
    api = FakeProxmox([TEMPLATE])

    guest = _run(api, vlan=20).clone_template('node1', 9000)

    config = api.guests[guest.vmid]['config']
    assert config['net0'] == 'virtio,bridge=vmbr0,tag=20'
    puts = [c[2] for c in api.calls if c[0] == 'PUT']
    assert {'delete': 'net1'} in puts


def test_without_a_vlan_the_clone_stays_untagged():
    api = FakeProxmox([TEMPLATE])

    guest = _run(api).clone_template('node1', 9000)

    assert 'tag=' not in api.guests[guest.vmid]['config']['net0']


# --- cleanup ---------------------------------------------------------------------------

def test_failure_inside_the_run_still_destroys_every_guest_it_created():
    api = FakeProxmox([TEMPLATE, {'vmid': 99009, 'name': f'{NAME_PREFIX}keep'}])

    with pytest.raises(RuntimeError, match='injected'):
        with _run(api) as run:
            run.clone_template('node1', 9000)
            run.start(run.clone_template('node1', 9000))
            raise RuntimeError('injected failure')

    assert set(api.guests) == {9000, 99009}
    deleted = [c[1][3] for c in api.calls if c[0] == 'DELETE']
    assert sorted(deleted) == ['99000', '99001']


def test_cleanup_reports_a_copy_paste_command_for_a_guest_it_could_not_delete(capsys):
    api = FakeProxmox([TEMPLATE])
    run = _run(api)
    kept = run.clone_template('node1', 9000)
    gone = run.clone_template('node1', 9000)
    api.fail_delete.add(kept.vmid)

    failures = run.cleanup()

    assert gone.vmid not in api.guests
    assert kept.vmid in api.guests
    assert len(failures) == 1
    report = failures[0]
    assert f'qm destroy {kept.vmid} --purge' in report
    assert f'pvesh delete /nodes/node1/qemu/{kept.vmid}' in report
    assert kept.name in report
    assert f'qm destroy {kept.vmid} --purge' in capsys.readouterr().err


def test_cleanup_never_touches_a_guest_that_failed_the_identity_check():
    api = FakeProxmox([TEMPLATE])
    run = _run(api)
    guest = run.clone_template('node1', 9000)
    del api.guests[guest.vmid]
    api.add_guest(guest.vmid, 'student-frank')
    api.calls.clear()

    failures = run.cleanup()

    assert api.guests[guest.vmid]['name'] == 'student-frank'
    assert api.mutations(guest.vmid) == []
    assert len(failures) == 1 and 'student-frank' in failures[0]
    # Never hand an operator a destroy command for a guest this run does not own.
    assert 'qm destroy' not in failures[0]
    assert 'pvesh delete' not in failures[0]


# --- opt-in gate -------------------------------------------------------------------------

LIVE_ENV = {
    'LIVE_PROXMOX': '1',
    'PROXMOX_HOST': 'lab.example.edu',
    'PROXMOX_TOKEN_ID': 'contract',
    'PROXMOX_TOKEN_SECRET': 'secret',
    'LIVE_TEMPLATE_VMID': '9000',
    'LIVE_NODE': 'node1',
    'LIVE_VMID_RANGE': '99000-99099',
}


def test_live_run_is_skipped_unless_explicitly_enabled():
    env = dict(LIVE_ENV, LIVE_PROXMOX='')
    assert 'LIVE_PROXMOX=1' in live_skip_reason(env)
    assert 'LIVE_PROXMOX=1' in live_skip_reason({})


@pytest.mark.parametrize('name', [
    'PROXMOX_HOST', 'LIVE_TEMPLATE_VMID', 'LIVE_NODE', 'LIVE_VMID_RANGE'])
def test_live_run_is_skipped_when_required_env_is_missing(name):
    env = dict(LIVE_ENV)
    del env[name]
    assert name in live_skip_reason(env)


def test_live_run_is_skipped_without_credentials():
    env = {k: v for k, v in LIVE_ENV.items() if not k.startswith('PROXMOX_TOKEN')}
    assert 'credentials' in live_skip_reason(env)
    assert live_skip_reason(dict(env, PROXMOX_PASSWORD='pw')) is None
    assert live_skip_reason(LIVE_ENV) is None


def test_config_maps_templates_and_storage_per_node():
    config = LiveConfig.from_env(dict(
        LIVE_ENV, LIVE_NODE='node1, node2',
        LIVE_TEMPLATE_VMID='node1:9000,node2:9001',
        LIVE_CLONE_STORAGE='node2:fast-zfs'))

    assert config.nodes == ['node1', 'node2']
    assert config.template_for('node1') == 9000
    assert config.template_for('node2') == 9001
    assert config.storage_for('node1') is None
    assert config.storage_for('node2') == 'fast-zfs'
    assert list(config.vmid_range) == list(range(99000, 99100))


def test_config_rejects_a_node_without_a_template():
    with pytest.raises(ValueError, match='node2'):
        LiveConfig.from_env(dict(LIVE_ENV, LIVE_NODE='node1,node2',
                                 LIVE_TEMPLATE_VMID='node1:9000'))


def test_config_reads_the_portal_mark_source():
    config = LiveConfig.from_env(dict(
        LIVE_ENV, LIVE_PORTAL_DATABASE_URL='mysql+pymysql://ro@db/portal'))
    assert config.portal_database_url == 'mysql+pymysql://ro@db/portal'
    assert not config.separate_cluster

    assert LiveConfig.from_env(
        dict(LIVE_ENV, LIVE_SEPARATE_CLUSTER='1')).separate_cluster


def test_config_rejects_a_portal_mark_on_a_separate_cluster():
    with pytest.raises(ValueError, match='LIVE_SEPARATE_CLUSTER'):
        LiveConfig.from_env(dict(
            LIVE_ENV, LIVE_SEPARATE_CLUSTER='1',
            LIVE_PORTAL_DATABASE_URL='mysql+pymysql://ro@db/portal'))


def test_config_reads_an_optional_vlan():
    assert LiveConfig.from_env(LIVE_ENV).vlan is None
    assert LiveConfig.from_env(dict(LIVE_ENV, LIVE_VLAN=' 20 ')).vlan == 20


@pytest.mark.parametrize('text', ['0', '4095', 'x', '20,30', '-1'])
def test_config_rejects_a_vlan_outside_1_to_4094(text):
    with pytest.raises(ValueError, match='LIVE_VLAN'):
        LiveConfig.from_env(dict(LIVE_ENV, LIVE_VLAN=text))
