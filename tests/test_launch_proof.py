"""What may be deleted, given up or reported on the strength of what evidence:
a guest only when it is provably the one a launch of this portal made, a launch
only when it is known to have ended, and a lab only while the portal still owns
every machine of it."""

from datetime import datetime

import pytest
from proxmoxer.core import ResourceException

from app import launch_claims, orphan_reaper, proxmox_service, vm_provisioning
from app.backends.base import LAUNCH_GONE, BackendError, ManagedResource
from app.backends.proxmox import ProxmoxBackend
from app.models import KothGame, LaunchClaim, VMRecord, db
from app.proxmox_service import get_next_available_vmid, guest_description
from app.routes import koth_admin, vm_creation
from tests.test_bundle_admission import GIB
from tests.launches import job_of
from tests.test_deploy_order_deploy import (  # noqa: F401 - clock and world are fixtures
    clock, config, deploy, expiry_pass, world,
)
from tests.test_proxmox_launch_claims import (  # noqa: F401 - site is a fixture
    KINDS, NO_ANSWER, TEMPLATE, UNSETTLED, Killed, a_new_launch_works, add_lab, claims,
    deploy_game, guests, killed, launched, records, site,
)

OTHER = guest_description(datetime.now(), 'e' * 32)


def passes(site, clock, monkeypatch, count=4, minutes=16):  # noqa: F811
    for _ in range(count):
        clock['now'] += minutes * 60
        expiry_pass(site, monkeypatch)


def reads(site, *tail):
    return [call for call in site.cluster.calls if call[0] == 'GET' and call[1][-len(tail):] == tail]


# --- whose guest it is ------------------------------------------------------------------

@pytest.mark.parametrize('kind', KINDS)
def test_a_config_that_cannot_be_read_once_does_not_cost_a_stranger_his_guest(
        site, clock, monkeypatch, kind):  # noqa: F811
    add_lab(site, kind)

    def somebody_is_faster(vmid):
        site.cluster.add_guest(vmid, 'student-s-lab0', node='n1', vm_type=kind,
                               status='running', description=OTHER)
        site.cluster.happens['config'] = ResourceException(596, 'Broken pipe', '')
        return NO_ANSWER
    site.cluster.happens['sent'] = somebody_is_faster
    assert not deploy(site.user('s'))[1]['success']
    [vmid] = guests(site)
    passes(site, clock, monkeypatch)
    assert site.cluster.guests[vmid]['status'] == 'running'
    assert [claim.vmid for claim in claims(site.app)] == [vmid] and records(site) == []


@pytest.mark.parametrize('kind', KINDS)
def test_a_copy_under_another_number_is_not_the_machine_its_notes_speak_of(site, kind):
    add_lab(site, kind, count=2)
    admin = site.user('root', admin=True)
    assert deploy(admin)[1]['success']
    vmid = guests(site)[1]
    original = site.cluster.guests.pop(vmid)
    site.cluster.guests[vmid + 50] = dict(original, vmid=vmid + 50)
    with site.app.app_context():
        VMRecord.query.filter_by(vmid=vmid).delete()
        db.session.commit()
    assert site.why(deploy(admin)[1]) == 'name_taken'
    assert vmid + 50 in site.cluster.guests
    assert site.alerts() == ['unknown_guest']


@pytest.mark.parametrize('change', ['template', 'type'])
def test_a_guest_that_became_something_else_is_left_to_staff(
        site, clock, monkeypatch, change):  # noqa: F811
    add_lab(site)
    site.cluster.happens['accepted'] = Killed()
    killed(site, site.user('s'))
    [vmid] = guests(site)
    site.cluster.guests[vmid].update(
        {'template': {'template': 1}, 'type': {'type': 'lxc'}}[change])
    passes(site, clock, monkeypatch)
    assert vmid in site.cluster.guests and records(site) == []
    assert [claim.vmid for claim in claims(site.app)] == [vmid]
    assert site.alerts() == ['launch_unsettled']


def test_a_guest_that_was_migrated_is_found_on_its_new_node(
        site, clock, monkeypatch):  # noqa: F811
    add_lab(site)
    client = site.user('s')
    site.cluster.happens['accepted'] = Killed()
    killed(site, client)
    [vmid] = guests(site)
    site.cluster.guests[vmid]['node'] = 'n2'
    passes(site, clock, monkeypatch, count=2)
    a_new_launch_works(site, client)


@pytest.mark.parametrize('kind', KINDS)
def test_a_renamed_guest_of_a_lost_launch_is_still_removed(
        site, clock, monkeypatch, kind):  # noqa: F811
    add_lab(site, kind)
    client = site.user('s')
    site.cluster.happens['accepted'] = Killed()
    killed(site, client)
    [vmid] = guests(site)
    site.cluster.guests[vmid]['name'] = 'renamed'
    site.cluster.guests[vmid]['config']['hostname' if kind == 'lxc' else 'name'] = 'renamed'
    passes(site, clock, monkeypatch, count=2)
    a_new_launch_works(site, client)


def a_cleanup_record(site, clock, monkeypatch, kind='qemu'):  # noqa: F811
    """The VMID of a lost machine that could not be deleted so far."""
    add_lab(site, kind)
    site.cluster.happens['accepted'] = Killed()
    killed(site, site.user('s'))
    [vmid] = guests(site)
    site.cluster.fail_delete.add(vmid)
    passes(site, clock, monkeypatch, count=2)
    site.cluster.fail_delete.clear()
    with site.app.app_context():
        VMRecord.query.update({'deletion_last_attempt_at': None})
        db.session.commit()
    assert [found for found, _name in records(site)] == [vmid]
    return vmid


def a_strangers_guest(guest):
    guest['config'] = {'name': 'theirs', 'vmgenid': 'x'}


def another_launchs_guest(guest):
    guest['config'] = dict(guest['config'], description=OTHER)


def another_type(guest):
    guest['type'] = 'lxc' if guest['type'] == 'qemu' else 'qemu'


def a_later_copy(guest):
    guest['config'] = dict(guest['config'], vmgenid='after the restore',
                           description=guest['config']['description'] + ' g1')


@pytest.mark.parametrize('kind, change', [
    *((kind, change) for kind in KINDS
      for change in (a_strangers_guest, another_launchs_guest, another_type)),
    ('qemu', a_later_copy)])
def test_a_cleanup_ends_when_its_number_is_somebody_elses(
        site, clock, monkeypatch, kind, change):  # noqa: F811
    """That guest stays, staff hear of it once, and nothing waits any longer."""
    vmid = a_cleanup_record(site, clock, monkeypatch, kind)
    change(site.cluster.guests[vmid])
    site.cluster.guests[vmid].update(name='theirs', status='running')
    passes(site, clock, monkeypatch)
    assert site.cluster.guests[vmid]['status'] == 'running' and records(site) == []
    assert site.alerts() == ['launch_recovered', 'cleanup_superseded']
    client = site.app.test_client()
    client.post('/auth/login', data={'login_id': 's', 'password': 'password123'})
    assert deploy(client)[1]['success']


def unreadable(site, vmid):
    site.cluster.corrupt_config.add(vmid)


def being_made(site, vmid):
    site.cluster.guests[vmid]['config'] = {'lock': 'create'}


def moved(site, vmid):
    site.cluster.guests[vmid]['node'] = 'n2'


def hidden(site, vmid):
    """The portal lost VM.Audit, so the inventory leaves the guest out."""
    site.cluster.permissions[f'/vms/{vmid}'] = {}


@pytest.mark.parametrize('doubt', [unreadable, being_made, moved, hidden])
def test_a_cleanup_record_stays_while_nobody_can_tell(
        site, clock, monkeypatch, doubt):  # noqa: F811
    vmid = a_cleanup_record(site, clock, monkeypatch)
    doubt(site, vmid)
    passes(site, clock, monkeypatch)
    assert vmid in site.cluster.guests
    assert [found for found, _name in records(site)] == [vmid]
    assert 'cleanup_superseded' not in site.alerts()


def test_a_live_record_stays_while_its_guest_is_only_hidden(
        site, clock, monkeypatch):  # noqa: F811
    """The pass that retires the records of machines deleted by hand."""
    add_lab(site)
    assert deploy(site.user('s'))[1]['success']
    [vmid] = guests(site)
    hidden(site, vmid)
    monkeypatch.setattr('app.routes.utils.ORPHAN_CONFIRM_SECONDS', 0)
    passes(site, clock, monkeypatch)
    assert [found for found, _name in records(site)] == [vmid]
    site.cluster.permissions.clear()
    del site.cluster.guests[vmid]
    passes(site, clock, monkeypatch)
    assert records(site) == []


# --- whether a launch has ended ---------------------------------------------------------

@pytest.mark.parametrize('kind', KINDS)
def test_an_internal_error_does_not_say_that_nothing_was_created(
        site, clock, monkeypatch, kind):  # noqa: F811
    """Proxmox starts the worker before it writes its list of tasks, and only
    the second step failed."""
    add_lab(site, kind)
    client = site.user('s')
    site.cluster.late = True
    site.cluster.happens['accepted'] = ResourceException(
        500, 'Internal Server Error', "can't lock file '/var/log/pve/tasks/.active.lock'")
    assert not deploy(client)[1]['success']
    assert len(claims(site.app)) == 1
    site.cluster.arrive()
    passes(site, clock, monkeypatch, count=2)
    assert site.alerts() == ['launch_recovered']
    a_new_launch_works(site, client)


def test_something_else_that_already_exists_is_no_taken_number(site):
    add_lab(site)
    site.cluster.refuse = lambda name: ResourceException(
        500, 'Internal Server Error', "volume 'vm-9001-disk-0' already exists")
    assert not deploy(site.user('s'))[1]['success']
    assert len(site.cluster.creates) == 1 and len(claims(site.app)) == 1


def test_a_clone_task_that_found_its_number_taken_is_tried_again(site):
    """`exitstatus` is the only field in which a task says why it failed."""
    add_lab(site)

    def taken(vmid):
        site.cluster.guests[vmid].update(name='squatter', config={'name': 'squatter'})
        site.cluster.create_task = {
            'status': 'stopped',
            'exitstatus': f'unable to create VM {vmid}: config file already exists'}
        site.cluster.happens['sent'] = lambda _vmid: site.cluster.create_task.clear()
    site.cluster.happens['accepted'] = taken
    assert deploy(site.user('s'))[1]['success']
    [(first, _), (second, _)] = site.cluster.creates
    assert guests(site) == [first, second] and claims(site.app) == []
    assert [vmid for vmid, _name in records(site)] == [second]


def a_running_clone(site):
    site.cluster.tasks[site.cluster._task(
        kind='qmclone', about=TEMPLATE, node='n1')]['status'] = 'running'


def no_task_permission(site):
    site.cluster.permissions['/nodes/n1'] = {}


def no_guest_permission(site):
    [claim] = claims(site.app)
    site.cluster.permissions[f'/vms/{claim.vmid}'] = {}


@pytest.mark.parametrize('doubt', [a_running_clone, no_task_permission, no_guest_permission])
def test_a_launch_is_not_given_up_while_its_end_is_in_doubt(
        site, clock, monkeypatch, doubt):  # noqa: F811
    add_lab(site)
    site.cluster.happens['sent'] = NO_ANSWER
    assert not deploy(site.user('s'))[1]['success']
    doubt(site)
    passes(site, clock, monkeypatch)
    assert len(claims(site.app)) == 1
    site.cluster.permissions.clear()
    site.cluster.tasks.clear()
    passes(site, clock, monkeypatch, count=2)
    assert claims(site.app) == []


def test_a_task_the_portal_may_not_read_is_not_a_forgotten_one(
        site, clock, monkeypatch):  # noqa: F811
    add_lab(site)
    site.cluster.happens['accepted'] = lambda vmid: site.cluster.guests.pop(vmid) and None
    site.cluster.happens['task'] = Killed()
    killed(site, site.user('s'))
    for _ in range(3):
        site.cluster.happens['task'] = ResourceException(403, 'Forbidden', 'Sys.Audit')
        passes(site, clock, monkeypatch, count=1)
        assert len(claims(site.app)) == 1


# --- a lab is committed only with every machine it claimed ------------------------------

def outlive_the_lease(site, clock, monkeypatch, before_the_pass=lambda: None):  # noqa: F811
    """The lease lapses and a pass runs just before the records are written,
    and the deployment has not noticed."""
    write_record = vm_creation.log_vm_to_database

    def outlived(*args, **kwargs):
        monkeypatch.setattr(vm_creation, 'log_vm_to_database', write_record)
        before_the_pass()
        clock['now'] += 16 * 60
        for _ in range(2):
            expiry_pass(site, monkeypatch)
        return write_record(*args, **kwargs)
    monkeypatch.setattr(vm_creation, 'log_vm_to_database', outlived)


def test_a_launch_that_still_runs_here_is_not_taken_for_a_dead_one(
        site, clock, monkeypatch):  # noqa: F811
    add_lab(site, count=2)
    outlive_the_lease(site, clock, monkeypatch)
    assert deploy(site.user('s'))[1]['success']
    assert len(guests(site)) == 2 and [vmid for vmid, _ in records(site)] == guests(site)
    assert claims(site.app) == [] and site.alerts() == []


def test_a_lab_that_lost_a_claim_is_not_recorded(site, clock, monkeypatch):  # noqa: F811
    """Another process recovered a machine of it."""
    add_lab(site, count=2)
    client = site.user('s')
    write_record = vm_creation.log_vm_to_database

    def taken(*args, **kwargs):
        monkeypatch.setattr(vm_creation, 'log_vm_to_database', write_record)
        vmid = guests(site)[0]
        del site.cluster.guests[vmid]
        with db.engine.begin() as conn:
            conn.execute(LaunchClaim.__table__.delete().where(LaunchClaim.vmid == vmid))
        return write_record(*args, **kwargs)
    monkeypatch.setattr(vm_creation, 'log_vm_to_database', taken)
    answer = deploy(client)[1]
    assert not answer['success'] and 'took too long' in job_of(site.app, answer).detail
    passes(site, clock, monkeypatch, count=2)
    a_new_launch_works(site, client)


def test_a_launch_is_refused_while_recovery_moves_the_last_one_into_a_record(
        site, clock, monkeypatch):  # noqa: F811
    """On MySQL the request's snapshot is older than that commit."""
    add_lab(site)
    add_lab(site, name='Other')
    client = site.user('s')
    site.cluster.happens['accepted'] = Killed()
    killed(site, client)
    [vmid] = guests(site)
    site.cluster.fail_delete.add(vmid)
    clock['now'] += 16 * 60
    of_owner = launch_claims.of_owner

    def too_late(*args):
        from threading import Thread

        def recover():
            with site.app.app_context():
                launch_claims.reconcile()
        recovery = Thread(target=recover)
        recovery.start()
        recovery.join()
        return of_owner(*args)
    monkeypatch.setattr(launch_claims, 'of_owner', too_late)
    status, answer = deploy(client, 'Other')
    assert not answer['success'] and guests(site) == [vmid]


# --- a claim holds everything its machine may use ---------------------------------------

ENTRY = {'vmid': 700, 'backend': 'proxmox', 'deployment_id': 'a' * 32, 'student_name': 's',
         'template_name': 'failed-deploy-leftover/Lab/lab0', 'vm_name': 'student-s-lab0',
         'vm_type': 'qemu', 'node': 'n1', 'memory': 2048}


def test_a_claimed_number_is_not_given_out_again(site, monkeypatch):
    with site.app.app_context():
        launch_claims.record(ENTRY, 'r')
        monkeypatch.setattr(config, 'VMID_RANGE', (800, 810))
        assert get_next_available_vmid(site.cluster, reservation_id='b' * 32) == 800
        monkeypatch.setattr(config, 'VMID_RANGE', (700, 710))
        assert get_next_available_vmid(site.cluster, reservation_id='c' * 32) == 701


def test_a_claim_is_only_changed_by_its_own_deployment(site):
    other = 'b' * 32
    with site.app.app_context():
        launch_claims.record(ENTRY, 'r')
        with pytest.raises(BackendError):
            launch_claims.record(dict(ENTRY, deployment_id=other), 's')
        launch_claims.accepted(700, other, 'UPID:other')
        launch_claims.release(700, other)
    [claim] = claims(site.app)
    assert (claim.deployment_id, claim.request_id) == ('a' * 32, 'r')


def test_an_unsettled_machine_keeps_its_memory(site, clock):  # noqa: F811
    add_lab(site)
    site.cluster.node_memory['n1'] = {'total': 64 * GIB, 'used': 50 * GIB}
    site.cluster.happens['sent'] = Killed()
    killed(site, site.user('s'))
    clock['now'] += 16 * 60
    with site.app.app_context():
        before = proxmox_service.promised_memory_percent(site.cluster)['n1']
        db.session.query(LaunchClaim).delete()
        db.session.commit()
        after = proxmox_service.promised_memory_percent(site.cluster)['n1']
    assert round((before - after) * 64 / 100) == 2


def test_an_unsettled_cloud_machine_keeps_its_slot_network(site, monkeypatch):
    released = []
    monkeypatch.setattr(site.aws, 'release_slot', released.append, raising=False)
    with site.app.app_context():
        launch_claims.record(dict(ENTRY, backend='aws', vm_type='aws', node='aws',
                                  network_slot=350), 'r')
        vm_provisioning.release_slot_if_unused('aws', 350)
        assert released == []
        vm_provisioning.release_slot_if_unused('aws', 351)
        launch_claims.release(700, 'a' * 32)
        vm_provisioning.release_slot_if_unused('aws', 350)
    assert released == [351, 350]


@pytest.mark.parametrize('moment', ['before the sweep', 'during it'])
def test_the_cloud_sweep_keeps_the_network_of_an_unsettled_launch(site, monkeypatch, moment):
    networks = [ManagedResource(backend='aws', kind='slot-network', provider_id=f'slot-{slot}',
                                name='', network_slot=slot, created_at_epoch=1)
                for slot in (350, 351)]
    reaped = []
    monkeypatch.setattr(site.aws, 'delete_resource', lambda resource: reaped.append(
        resource.network_slot))

    def claim():
        launch_claims.record(dict(ENTRY, backend='aws', vm_type='aws', node='aws',
                                  network_slot=350), 'r')
    with site.app.app_context():
        if moment == 'before the sweep':
            claim()
        else:
            reserved = orphan_reaper._recheck_and_delete_cloud

            def claimed_first(backend, resource, *args):
                if resource.network_slot == 350:
                    claim()
                return reserved(backend, resource, *args)
            monkeypatch.setattr(orphan_reaper, '_recheck_and_delete_cloud', claimed_first)
        monkeypatch.setattr(site.aws, 'list_managed', lambda: networks)
        orphan_reaper.reap_orphaned_cloud_resources(dry_run=False)
    assert reaped == [351]


# --- a game's networks ------------------------------------------------------------------

def a_game(site, status, tag=350):
    """A game with a machine on VLAN `tag` that nobody here knows."""
    add_lab(site)
    with site.app.app_context():
        game = KothGame(name='hill', deployment_group_name='Lab', status=status,
                        entry_vlan_tag=350, internal_vlan_tag=450)
        db.session.add(game)
        db.session.commit()
        game_id = game.id
    site.cluster.add_guest(700, f'koth-{game_id}-old', node='n1', status='running')
    site.cluster.guests[700]['config']['net1'] = f'virtio=BC:24:11:00:00:01,bridge=vmbr0,tag={tag}'
    return f'/koth/api/games/{game_id}'


@pytest.mark.parametrize('status, path', [
    ('draft', '/deploy'), ('active', '/redeploy'), ('deploying', '/force-reset'),
    ('draft', ''), ('ended', '')])
def test_a_machine_nobody_knows_on_a_games_network_blocks_it(site, monkeypatch, status, path):
    url = a_game(site, status)
    admin = site.user('root', admin=True)
    monkeypatch.setattr(koth_admin, '_resolve_koth_group',
                        lambda game: (site.catalog['deployment_groups'][0], None))
    answer = admin.post(url + path) if path else admin.delete(url)
    assert answer.status_code == 409
    said = answer.get_data(as_text=True)
    assert 'VMID 700 on n1' in said and 'VLAN 350' in said
    assert site.cluster.guests[700]['status'] == 'running' and site.cluster.creates == []
    with site.app.app_context():
        assert KothGame.query.one().status == status


@pytest.mark.parametrize('unread', ['config', 'inventory'])
def test_a_game_stays_while_its_networks_cannot_be_looked_at(site, unread):
    url = a_game(site, 'ended', tag=1350)
    admin = site.user('root', admin=True)
    if unread == 'config':
        site.cluster.corrupt_config.add(700)
    else:
        site.down('proxmox')
    answer = admin.delete(url)
    assert answer.status_code == 409
    assert 'read' in answer.get_json()['error']
    site.cluster.corrupt_config.clear()
    site.back('proxmox')
    assert admin.delete(url).status_code == 200


@pytest.mark.parametrize('status', ['draft', 'ended'])
def test_another_portals_game_on_other_networks_blocks_nothing(site, status):
    url = a_game(site, status, tag=1350)
    assert site.user('root', admin=True).delete(url).status_code == 200
    assert 700 in site.cluster.guests


def test_a_reset_never_interrupts_a_running_deploy(site):
    url = a_game(site, 'deploying', tag=1350)
    admin = site.user('root', admin=True)
    game_id = int(url.rsplit('/', 1)[1])
    lock = koth_admin._acquire_game_lock(game_id)
    try:
        assert admin.post(f'{url}/force-reset').status_code == 409
        assert koth_admin._acquire_game_lock(game_id) is None
        with site.app.app_context():
            assert KothGame.query.one().status == 'deploying'
    finally:
        lock.release()
    assert admin.post(f'{url}/force-reset').status_code == 200


# --- what settling costs ----------------------------------------------------------------

def test_many_open_launches_are_settled_a_few_at_a_time(site, clock, monkeypatch):  # noqa: F811
    """All of them listed, and none provable."""
    with site.app.app_context():
        for vmid in range(700, 800):
            launch_claims.record(dict(ENTRY, vmid=vmid, deployment_id=f'{vmid:032d}'), 'r')
            site.cluster.add_guest(vmid, 'x', node='n1', description=OTHER)
        seen = set()
        for _ in range(5):
            site.cluster.calls.clear()
            launch_claims.reconcile()
            assert len(reads(site, 'resources')) == 1
            looked_at = {int(call[1][3]) for call in reads(site, 'config')}
            assert len(looked_at) == 20 and not looked_at & seen
            seen |= looked_at
    assert len(seen) == 100


@pytest.mark.parametrize('slow', ['config', 'after'])
def test_a_pass_ends_when_its_time_is_over_and_the_next_goes_on(
        site, monkeypatch, slow):
    """Each launch takes ten seconds: to read its guest, or to clean up after."""
    now = {'now': 0.0}
    monkeypatch.setattr(launch_claims, 'monotonic', lambda: now['now'])
    spent, settled = [], []

    def takes_time(*_args):
        now['now'] += 10
    with site.app.app_context():
        for vmid in range(700, 706):
            launch_claims.record(dict(ENTRY, vmid=vmid, deployment_id=f'{vmid:032d}'), 'r')
            if slow == 'config':
                site.cluster.add_guest(vmid, 'x', node='n1', description=OTHER)
        if slow == 'after':
            monkeypatch.setattr(ProxmoxBackend, 'trace_launches', lambda self, launches, *_args: [
                (LAUNCH_GONE, None)] * len(launches))
            monkeypatch.setattr(vm_provisioning, 'after_record_retired', takes_time)
        handle = site.cluster.handle

        def read(method, parts, kwargs):
            if parts[4:] == ('config',):
                settled.append(int(parts[3]))
                takes_time()
            return handle(method, parts, kwargs)
        monkeypatch.setattr(site.cluster, 'handle', read)
        for _ in range(6):
            began = now['now']
            launch_claims.reconcile()
            spent.append(now['now'] - began)
        left = len(claims(site.app))
    assert max(spent) <= launch_claims.SETTLE_PASS_SECONDS
    if slow == 'config':
        assert set(settled) == set(range(700, 706)) and left == 6
    else:
        assert left == 0


def test_staff_hear_of_an_old_launch_while_its_backend_is_down(site, clock):  # noqa: F811
    with site.app.app_context():
        launch_claims.record(ENTRY, 'r')
        clock['now'] += 61 * 60
        for _ in range(2):
            launch_claims.reconcile(skip_backends={'proxmox'})
    assert site.alerts() == ['launch_unsettled'] and site.cluster.calls == []


# --- the start --------------------------------------------------------------------------

@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('lost', [NO_ANSWER, ResourceException(596, 'Broken pipe', '')])
def test_a_lost_answer_to_the_start_does_not_cost_the_lab(site, launched, kind, lost):  # noqa: F811
    add_lab(site, kind)
    site.cluster.happens['started'] = lost
    assert deploy(site.user('s'))[1]['success']
    assert [vm.started for vm in launched] == [False]
    assert len(records(site)) == len(guests(site)) == 1 and claims(site.app) == []


def test_a_lost_answer_to_an_ordered_start_fails_the_lab(site):
    group = add_lab(site, count=2)
    group['templates'][0]['ready'] = {'agent': True}
    group['templates'][1]['start_after'] = ['lab0']
    site.cluster.happens['started'] = NO_ANSWER
    assert not deploy(site.user('s'))[1]['success']
