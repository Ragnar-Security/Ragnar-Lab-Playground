"""What becomes of a Proxmox launch when the portal dies, an answer is lost or a
guest appears late: through /create and the expiry pass, against a cluster
double that can do all three at a chosen moment."""

import json
import logging
from datetime import datetime, timedelta

import pytest
import requests
from proxmoxer.core import ResourceException
from sqlalchemy.exc import OperationalError

from app import launch_claims, proxmox_service, vm_provisioning
from app.backends.base import (
    LAUNCH_FOUND, LAUNCH_GONE, LAUNCH_UNSEEN, BackendError, CapacityExhausted, DestroyPolicy,
    LaunchUnproven, TierLimits, VMRef,
)
from app.backends.proxmox import ProxmoxBackend
from app.models import AlertOutbox, KothGame, LaunchClaim, VMRecord, db
from app.orphan_reaper import reap_orphaned_vms
from app.proxmox_service import guest_description, machines_in_use
from app.routes import vm_creation
from tests.launches import job_of
from tests.test_bundle_admission import BEST, Cluster, admit, machines
from tests.test_deploy_order_deploy import (  # noqa: F401 - clock and world are fixtures
    TEMPLATE, Site, clock, deploy, expiry_pass, lose_commit_answer, world,
)

KINDS = ('qemu', 'lxc')
UNSETTLED = (409, vm_creation.LAUNCH_UNSETTLED)
DEPLOYMENT = 'd' * 32


class Killed(BaseException):
    """The portal's process ends here: nothing after this line runs."""


NO_ANSWER = requests.ConnectionError('connection reset')


class Pve(Cluster):
    """A cluster on which something can happen at one moment of a create:
    'sent' (Proxmox has not seen the request yet), 'accepted' (the answer has
    not arrived yet), 'task' (the first look at the create task), 'config' (a
    guest's config is read), 'started' (the start was accepted), and 'delete'
    and 'deleted' around a guest's removal."""

    def __init__(self, app):
        super().__init__(n1=(64, 8))
        self.add_guest(TEMPLATE, 'template', node='n1', template=1)
        self.app = app
        self.happens = {}
        # Accepted creates stay out of the inventory until arrive().
        self.late = False
        self.coming = {}
        self.refuse = lambda name: None
        self.create_task = {}
        self.creates = []  # (vmid, VMIDs claimed when the request arrived)

    def moment(self, name, vmid=None):
        event = self.happens.pop(name, None)
        if callable(event) and not isinstance(event, type):
            event = event(vmid)
        if event is not None:
            raise event

    def arrive(self):
        self.guests.update(self.coming)
        self.coming = {}

    def handle(self, method, parts, kwargs):
        if method == 'GET' and parts[4:] == ('config',):
            self.moment('config', int(parts[3]))
        if method == 'POST' and parts[4:] == ('status', 'start'):
            upid = super().handle(method, parts, kwargs)
            self.moment('started', int(parts[3]))
            return upid
        if method == 'GET' and parts[2:3] == ('tasks',) and parts[3:]:
            self.moment('task')
            if self.create_task:
                return dict(self.create_task)
        if method == 'DELETE':
            self.moment('delete')
            answer = super().handle(method, parts, kwargs)
            self.moment('deleted')
            return answer
        if method != 'POST' or not (parts[4:] == ('clone',) or parts[2:] == ('lxc',)):
            return super().handle(method, parts, kwargs)
        vmid = int(kwargs.get('newid') or kwargs['vmid'])
        self.creates.append((vmid, [claim.vmid for claim in claims(self.app)]))
        self.moment('sent', vmid)
        refusal = self.refuse(kwargs.get('name') or kwargs['hostname'])
        if refusal is not None:
            raise refusal
        upid = super().handle(method, parts, kwargs)
        if self.late:
            self.coming[vmid] = self.guests.pop(vmid)
        self.moment('accepted', vmid)
        return upid


def claims(app):
    with app.app_context():
        rows = LaunchClaim.query.order_by(LaunchClaim.vmid).all()
        db.session.expunge_all()
        return rows


@pytest.fixture
def site(world, monkeypatch):  # noqa: F811
    """World with a cluster that can misbehave, and one lab of its own."""
    world.cluster = Pve(world.app)
    world.proxmox = Site(world.cluster)
    monkeypatch.setattr(launch_claims, '_last_look', {})
    monkeypatch.setattr(launch_claims, '_overdue_told', set())
    monkeypatch.setattr(launch_claims, '_resume_after', {})
    monkeypatch.setattr(vm_creation, '_unknown_guests_told', set())
    return world


def add_lab(site, kind='qemu', count=1, name='Lab'):
    group = site.lab(name, machines=count)
    for template in group['templates']:
        template.update(type=kind, ostemplate='local:vztmpl/debian.tar.zst')
    return group


def guests(site):
    return sorted(set(site.cluster.guests) - {TEMPLATE})


def killed(site, client, lab='Lab'):
    site.deaths.clear()
    deploy(client, lab)
    assert site.deaths == [Killed]


def settle(site, monkeypatch):
    """One pass gives a lost machine its record, the next one destroys it."""
    for _ in range(2):
        expiry_pass(site, monkeypatch)


def records(site):
    with site.app.app_context():
        return sorted((record.vmid, record.template_name) for record in
                      VMRecord.query.filter_by(destroyed=False))


def a_new_launch_works(site, client):
    """The owner is free again, and nothing of the earlier try is left."""
    assert claims(site.app) == [] and guests(site) == [] and records(site) == []
    site.cluster.late = False
    status, answer = deploy(client)
    assert answer['success'], answer
    assert claims(site.app) == []
    assert [vmid for vmid, _name in records(site)] == guests(site)


# --- the portal dies --------------------------------------------------------------------

@pytest.mark.parametrize('kind', KINDS)
def test_dying_before_the_claim_sends_nothing(site, kind, monkeypatch):
    add_lab(site, kind)
    client = site.user('s')

    def dies(entry, request_id):
        raise Killed()
    with monkeypatch.context() as patch:
        patch.setattr(launch_claims, 'record', dies)
        killed(site, client)
    assert site.cluster.creates == []
    a_new_launch_works(site, client)


@pytest.mark.parametrize('kind', KINDS)
def test_dying_after_the_claim_keeps_the_owner_waiting_until_two_looks_found_nothing(
        site, clock, monkeypatch, kind):  # noqa: F811
    add_lab(site, kind)
    client = site.user('s')
    site.cluster.happens['sent'] = Killed()
    killed(site, client)
    [claim] = claims(site.app)
    assert site.cluster.creates == [(claim.vmid, [claim.vmid])] and guests(site) == []
    for minutes in (0, 16, 14):
        clock['now'] += minutes * 60
        expiry_pass(site, monkeypatch)
        status, answer = deploy(client)
        assert (status, answer['error']) == UNSETTLED
    clock['now'] += 2 * 60
    expiry_pass(site, monkeypatch)
    a_new_launch_works(site, client)


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('moment', ['accepted', 'task'])
def test_dying_after_the_create_was_accepted_finds_and_removes_the_guest(
        site, clock, monkeypatch, kind, moment):  # noqa: F811
    add_lab(site, kind)
    client = site.user('s')
    site.cluster.happens[moment] = Killed()
    killed(site, client)
    [claim] = claims(site.app)
    assert guests(site) == [claim.vmid] and records(site) == []
    assert claim.request_id.startswith('UPID:') is (moment == 'task')
    # The dead deployment's lease still stands: nobody can tell that it is dead.
    expiry_pass(site, monkeypatch)
    assert guests(site) == [claim.vmid]
    assert (deploy(client)[0], deploy(client)[1]['error']) == UNSETTLED
    clock['now'] += 16 * 60
    settle(site, monkeypatch)
    assert site.alerts() == ['launch_recovered']
    a_new_launch_works(site, client)


def squat(site, name='squatter', **guest):
    """Somebody else takes the VMID while the clone request is on its way."""
    def take(vmid):
        site.cluster.add_guest(vmid, name, node='n1', **guest)
    site.cluster.happens['sent'] = take


def test_dying_after_a_collision_retry_leaves_the_other_guest_alone(
        site, clock, monkeypatch):  # noqa: F811
    add_lab(site)
    client = site.user('s')
    squat(site)
    site.cluster.happens['accepted'] = Killed()
    killed(site, client)
    [(taken, first), (retry, second)] = site.cluster.creates
    assert (first, second) == ([taken], [retry])
    assert [claim.vmid for claim in claims(site.app)] == [retry]
    clock['now'] += 16 * 60
    settle(site, monkeypatch)
    assert guests(site) == [taken] and site.cluster.guests[taken]['name'] == 'squatter'
    del site.cluster.guests[taken]
    a_new_launch_works(site, client)


@pytest.mark.parametrize('kind', KINDS)
def test_dying_before_the_commit_removes_the_unrecorded_lab(
        site, clock, monkeypatch, kind):  # noqa: F811
    add_lab(site, kind, count=2)
    client = site.user('s')
    lose_commit_answer(monkeypatch, landed=False, error=Killed())
    killed(site, client)
    assert [claim.vmid for claim in claims(site.app)] == guests(site)
    assert len(guests(site)) == 2 and records(site) == []
    clock['now'] += 16 * 60
    settle(site, monkeypatch)
    a_new_launch_works(site, client)


@pytest.mark.parametrize('kind', KINDS)
def test_dying_after_the_commit_keeps_the_lab(site, clock, monkeypatch, kind):  # noqa: F811
    add_lab(site, kind, count=2)
    client = site.user('s')
    lose_commit_answer(monkeypatch, landed=True, error=Killed())
    killed(site, client)
    running = guests(site)
    assert claims(site.app) == [] and [vmid for vmid, _name in records(site)] == running
    clock['now'] += 16 * 60
    expiry_pass(site, monkeypatch)
    assert guests(site) == running and len(running) == 2
    assert all(site.cluster.guests[vmid]['status'] == 'running' for vmid in running)
    assert site.alerts() == []


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('moment', ['delete', 'deleted'])
def test_dying_during_the_cleanup_of_a_failed_launch(
        site, clock, monkeypatch, kind, moment):  # noqa: F811
    add_lab(site, kind, count=2)
    client = site.user('s')
    site.cluster.refuse = lambda name: (
        ResourceException(400, 'Bad Request', 'no') if name.endswith('1') else None)
    site.cluster.happens[moment] = Killed()
    killed(site, client)
    # The machine already has its cleanup record when its removal begins.
    assert claims(site.app) == [] and len(records(site)) == 1
    assert len(guests(site)) == (1 if moment == 'delete' else 0)
    site.cluster.refuse = lambda name: None
    clock['now'] += 16 * 60
    settle(site, monkeypatch)
    a_new_launch_works(site, client)


def test_dying_before_the_cleanup_leaves_one_record_for_the_guest(
        site, clock, monkeypatch):  # noqa: F811
    add_lab(site, count=2)
    client = site.user('s')
    site.cluster.refuse = lambda name: (
        ResourceException(400, 'Bad Request', 'no') if name.endswith('1') else None)
    monkeypatch.setattr(ProxmoxBackend, '_delete', refuse_delete)

    def dies(*_args, **_kwargs):
        raise Killed()
    with monkeypatch.context() as patch:
        patch.setattr(vm_creation, '_cleanup_with_sweep', dies)
        killed(site, client)
    [vmid] = guests(site)
    assert records(site) == [(vmid, 'failed-deploy-leftover/Lab/lab0')]
    clock['now'] += 16 * 60
    expiry_pass(site, monkeypatch)
    # The record answers for the guest, so nobody is told of a lost machine.
    assert claims(site.app) == [] and site.alerts() == []
    assert records(site) == [(vmid, 'failed-deploy-leftover/Lab/lab0')]


def refuse_delete(self, ref, policy: DestroyPolicy, force_corrupt):
    raise BackendError('storage is locked')


# --- the portal lives, an answer is lost ------------------------------------------------

@pytest.mark.parametrize('kind', KINDS)
def test_a_guest_that_appears_after_the_cleanup_is_removed_without_a_restart(
        site, clock, monkeypatch, kind):  # noqa: F811
    add_lab(site, kind)
    client = site.user('s')
    site.cluster.late = True
    site.cluster.happens['accepted'] = NO_ANSWER
    assert not deploy(client)[1]['success']
    assert guests(site) == [] and len(claims(site.app)) == 1
    status, answer = deploy(client)
    assert (status, answer['error']) == UNSETTLED
    clock['now'] += 14 * 60
    expiry_pass(site, monkeypatch)
    site.cluster.arrive()
    settle(site, monkeypatch)
    assert site.alerts() == ['launch_recovered']
    a_new_launch_works(site, client)


@pytest.mark.parametrize('kind', KINDS)
def test_a_guest_that_is_there_when_the_cleanup_looks_is_removed_at_once(site, kind):
    add_lab(site, kind)
    client = site.user('s')
    site.cluster.happens['accepted'] = NO_ANSWER
    assert not deploy(client)[1]['success']
    assert site.cluster.creates[0][1] and site.alerts() == []
    a_new_launch_works(site, client)


@pytest.mark.parametrize('kind', KINDS)
def test_a_guest_still_being_created_is_waited_for(site, clock, monkeypatch, kind):  # noqa: F811
    """Listed without name and notes, far longer than a claim otherwise lasts."""
    add_lab(site, kind)
    client = site.user('s')
    finished = {}

    def half_made(vmid):
        guest = site.cluster.guests[vmid]
        finished.update(config=guest['config'], name=guest['name'])
        guest.update(config={'lock': 'create'}, name=f'VM {vmid}')
        return NO_ANSWER
    site.cluster.happens['accepted'] = half_made
    assert not deploy(client)[1]['success']
    [vmid] = guests(site)
    for _ in range(3):
        clock['now'] += 16 * 60
        expiry_pass(site, monkeypatch)
        assert guests(site) == [vmid]
        assert [claim.unseen_since for claim in claims(site.app)] == [None]
    site.cluster.guests[vmid].update(finished)
    with site.app.app_context():
        # The expiry pass waits longer after each try; that wait is over.
        VMRecord.query.update({'deletion_last_attempt_at': None})
        db.session.commit()
    settle(site, monkeypatch)
    a_new_launch_works(site, client)


def test_a_look_that_finds_something_starts_the_wait_again(
        site, clock, monkeypatch):  # noqa: F811
    """Unlisted, then listed but not provable, then unlisted again."""
    add_lab(site)
    site.cluster.happens['sent'] = NO_ANSWER
    assert not deploy(site.user('s'))[1]['success']
    [claim] = claims(site.app)
    assert claim.unseen_since is not None
    site.cluster.add_guest(claim.vmid, None, node='n1')
    clock['now'] += 60
    expiry_pass(site, monkeypatch)
    del site.cluster.guests[claim.vmid]
    clock['now'] += 16 * 60
    expiry_pass(site, monkeypatch)
    assert len(claims(site.app)) == 1
    clock['now'] += 16 * 60
    expiry_pass(site, monkeypatch)
    assert claims(site.app) == []


def test_a_commit_that_landed_without_an_answer_keeps_the_lab(site, monkeypatch):
    add_lab(site, count=2)
    lose_commit_answer(monkeypatch)
    assert deploy(site.user('s'))[1]['success']
    assert claims(site.app) == [] and len(records(site)) == len(guests(site)) == 2


def test_a_commit_that_did_not_land_cleans_up(site, monkeypatch):
    add_lab(site, count=2)
    client = site.user('s')
    lose_commit_answer(monkeypatch, landed=False)
    assert not deploy(client)[1]['success']
    a_new_launch_works(site, client)


def test_a_commit_nobody_can_confirm_removes_nothing_until_it_is_known(
        site, clock, monkeypatch):  # noqa: F811
    add_lab(site)
    client = site.user('s')
    lose_commit_answer(monkeypatch, landed=False)
    with monkeypatch.context() as patch:
        patch.setattr(vm_creation, '_commit_outcome', lambda *_args: None)
        assert site.why(deploy(client)[1]) == 'not_recorded'
    [vmid] = guests(site)
    expiry_pass(site, monkeypatch)
    assert site.cluster.guests[vmid]['status'] == 'running'
    clock['now'] += 16 * 60
    settle(site, monkeypatch)
    a_new_launch_works(site, client)


def test_a_lab_whose_machines_were_taken_away_meanwhile_is_not_reported_as_running(
        site, clock, monkeypatch):  # noqa: F811
    """The leases lapsed in an outage, so the expiry pass of another process
    took the lab for a dead portal's just before its records were written."""
    add_lab(site, count=2)
    client = site.user('s')
    admissions, opened = [], vm_provisioning.BundleAdmission.open
    write_record = vm_creation.log_vm_to_database

    def open_(*args, **kwargs):
        admissions.append(opened(*args, **kwargs))
        return admissions[-1]

    def outlived(*args, **kwargs):
        monkeypatch.setattr(vm_creation, 'log_vm_to_database', write_record)
        clock['now'] += 16 * 60
        admissions[0].renew()
        with monkeypatch.context() as patch:
            patch.setattr(launch_claims, '_attempts', {})
            settle(site, monkeypatch)
        return write_record(*args, **kwargs)
    monkeypatch.setattr(vm_provisioning.BundleAdmission, 'open', open_)
    monkeypatch.setattr(vm_creation, 'log_vm_to_database', outlived)
    answer = deploy(client)[1]
    assert not answer['success'] and 'took too long' in job_of(site.app, answer).detail
    a_new_launch_works(site, client)


# --- ordinary failures do not keep anybody waiting --------------------------------------

@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('status', [400, 403])
def test_a_refused_create_leaves_no_claim(site, kind, status):
    add_lab(site, kind)
    client = site.user('s')
    site.cluster.refuse = lambda name: ResourceException(status, 'no', 'storage does not exist')
    assert not deploy(client)[1]['success']
    site.cluster.refuse = lambda name: None
    a_new_launch_works(site, client)


@pytest.mark.parametrize('status', [401, 500, 502, 595, 596])
def test_any_other_error_is_no_refusal(site, status):
    add_lab(site)
    client = site.user('s')
    site.cluster.refuse = lambda name: ResourceException(status, 'Broken pipe', '')
    assert not deploy(client)[1]['success']
    assert len(claims(site.app)) == 1


@pytest.mark.parametrize('kind', KINDS)
def test_a_create_task_that_failed_leaves_no_claim(site, kind):
    add_lab(site, kind)
    client = site.user('s')

    def fails(vmid):
        # Proxmox removes what a failed create had made so far.
        del site.cluster.guests[vmid]
        site.cluster.create_task = {'status': 'stopped', 'exitstatus': 'no space left'}
    site.cluster.happens['accepted'] = fails
    assert not deploy(client)[1]['success']
    site.cluster.create_task = {}
    a_new_launch_works(site, client)


@pytest.mark.parametrize('kind', KINDS)
def test_nothing_is_sent_that_could_not_be_claimed(site, kind, monkeypatch):
    add_lab(site, kind)

    def read_only(_table):
        raise OperationalError('INSERT INTO launch_claims', {}, Exception('read only'))
    monkeypatch.setattr(launch_claims, 'insert', read_only)
    monkeypatch.setattr(site.cluster, 'moment', lambda *_args: pytest.fail('a create was sent'))
    answer = deploy(site.user('s'))[1]
    assert 'could not be noted' in job_of(site.app, answer).detail
    assert 'INSERT' not in json.dumps(answer)
    assert guests(site) == []


# --- guests of somebody else ------------------------------------------------------------

def no_notes(_claim):
    return {}


def another_deployment(_claim):
    return {'description': guest_description(datetime.now(), 'e' * 32), 'vmgenid': 'x'}


def a_restored_copy(claim):
    return {'description': guest_description(datetime.now(), claim.deployment_id, 'before'),
            'vmgenid': 'after the restore'}


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('notes', [no_notes, another_deployment, a_restored_copy])
def test_a_guest_with_our_name_and_number_but_other_notes_stays(
        site, clock, monkeypatch, kind, notes):  # noqa: F811
    add_lab(site, kind)
    client = site.user('s')

    def somebody_is_faster(vmid):
        [claim] = claims(site.app)
        name = 'student-s-lab0'
        site.cluster.add_guest(vmid, name, node='n1', vm_type=kind, status='running')
        site.cluster.guests[vmid]['config'].update(notes(claim))
        return NO_ANSWER
    site.cluster.happens['sent'] = somebody_is_faster
    assert not deploy(client)[1]['success']
    [vmid] = guests(site)
    for _ in range(4):
        clock['now'] += 16 * 60
        expiry_pass(site, monkeypatch)
    assert site.cluster.guests[vmid]['status'] == 'running'
    assert records(site) == [] and [claim.vmid for claim in claims(site.app)] == [vmid]
    with site.app.app_context():
        [open_] = launch_claims.unsettled()
    assert f'VMID {vmid} is on n1, but' in open_['last_look']


def test_a_guest_with_our_name_under_another_number_stays_when_a_launch_fails(site):
    add_lab(site)
    squat_name = 'student-s-lab0'

    def appears(vmid):
        site.cluster.add_guest(vmid + 50, squat_name, node='n1', status='running',
                               description=guest_description(datetime.now(), 'e' * 32))
        return ResourceException(400, 'Bad Request', 'no')
    site.cluster.happens['sent'] = appears
    assert not deploy(site.user('s'))[1]['success']
    [vmid] = guests(site)
    assert site.cluster.guests[vmid]['status'] == 'running' and records(site) == []


def test_a_container_number_that_is_taken_is_not_ours(site):
    add_lab(site, 'lxc')
    squat(site, 'student-s-lab0', vm_type='lxc')
    assert not deploy(site.user('s'))[1]['success']
    assert len(guests(site)) == 1
    assert claims(site.app) == [] and records(site) == []


@pytest.mark.parametrize('notes', [
    '', 'Expires: 2030-01-01T00:00:00', guest_description(datetime.now(), 'e' * 32)],
    ids=['none', 'no launch', "another portal's launch"])
def test_a_guest_nobody_here_knows_refuses_the_launch_and_staff_hear_of_it_once(
        site, caplog, notes):
    add_lab(site)
    client = site.user('s')
    site.cluster.add_guest(700, 'student-s-lab0', node='n1', status='running',
                           description=notes)
    with caplog.at_level(logging.ERROR):
        for _ in range(2):
            answer = deploy(client)[1]
            assert site.why(answer) == 'name_taken' and 'Nothing was changed' in answer['error']
            assert '700' not in json.dumps(answer) and 'n1' not in json.dumps(answer)
    assert 'VM 700 (student-s-lab0) on node n1' in caplog.text
    assert site.cluster.guests[700]['status'] == 'running' and site.cluster.creates == []
    assert site.alerts() == ['unknown_guest']
    with site.app.app_context():
        told = json.loads(AlertOutbox.query.one().payload)
    assert told['details'] == {'vmid': 700, 'node': 'n1', 'name': 'student-s-lab0'}


def test_an_unsettled_launch_of_another_owner_is_nobodys_leftover(site):
    """Owner 's' with machine 'x-lab0' and owner 's-x' with 'lab0' share a name."""
    add_lab(site)
    group = add_lab(site, name='Other')
    group['templates'][0]['name'] = 'x-lab0'
    site.cluster.happens['accepted'] = Killed()
    killed(site, site.user('s'), 'Other')
    with site.app.app_context():
        proxmox_service._clear_vmid_reservations()
    before = guests(site)
    assert site.why(deploy(site.user('s-x'))[1]) == 'name_taken'
    assert guests(site) == before


def test_the_orphan_sweep_leaves_a_claimed_guest_to_the_expiry_pass(site):
    add_lab(site)
    site.cluster.happens['accepted'] = Killed()
    killed(site, site.user('s'))
    [vmid] = guests(site)
    later = datetime.now() + timedelta(days=2)
    with site.app.app_context():
        proxmox_service._clear_vmid_reservations()
        assert reap_orphaned_vms(site.cluster, now=later) == []
        launch_claims.release(vmid, LaunchClaim.query.one().deployment_id)
        db.session.rollback()  # On MySQL this session still sees the claim.
        assert [report['vmid'] for report in reap_orphaned_vms(site.cluster, now=later)] == [vmid]


# --- what Proxmox says about a launch ---------------------------------------------------

UPID = 'UPID:n1:00000001:00000002:00000003:qmclone:9000:portal@pve:'


@pytest.fixture
def pve(app):
    proxmox_service.reset_cluster_vm_index()
    yield Pve(app)
    proxmox_service.reset_cluster_vm_index()


def trace(pve, request_id, kind='qemu'):
    [answer] = ProxmoxBackend(client=pve).trace_launches([(VMRef(
        vmid=700, vm_name='student-s-lab0', vm_type=kind, location='n1', backend='proxmox',
        deployment_id=DEPLOYMENT, exact=True), request_id, 60)])
    if isinstance(answer, Exception):
        raise answer
    return answer


@pytest.mark.parametrize('request_id, task, outcome', [
    (f'{DEPLOYMENT}-700', None, LAUNCH_UNSEEN),
    # It made a guest, so the inventory is late or somebody removed it.
    (UPID, {'status': 'stopped', 'exitstatus': 'OK'}, LAUNCH_UNSEEN),
    (UPID, {'status': 'stopped', 'exitstatus': 'no space'}, LAUNCH_GONE),
    (UPID, {'status': 'running'}, LaunchUnproven),
])
def test_a_launch_that_is_not_listed(pve, request_id, task, outcome):
    if task is not None:
        pve.tasks[UPID] = task
    if outcome is LaunchUnproven:
        with pytest.raises(LaunchUnproven, match='still creating'):
            trace(pve, request_id)
    else:
        assert trace(pve, request_id) == (outcome, None)


def test_a_task_proxmox_has_forgotten_leaves_the_list_of_running_ones(pve):
    pve.happens['task'] = ResourceException(
        400, 'Parameter verification failed.', '', errors={'upid': 'no such task'})
    assert trace(pve, UPID) == (LAUNCH_UNSEEN, None)


@pytest.mark.parametrize('created_by', ['the task', 'an unknown task'])
def test_a_clone_without_its_generation_is_proven_once_and_gets_it(pve, created_by):
    pve.add_guest(700, 'renamed', node='n1',
                  description=guest_description(datetime.now(), DEPLOYMENT))
    pve.guests[700]['config']['vmgenid'] = 'g1'
    request_id = f'{DEPLOYMENT}-700'
    if created_by == 'the task':
        request_id = UPID
        pve.tasks[UPID] = {'status': 'stopped', 'exitstatus': 'OK'}
    outcome, found = trace(pve, request_id)
    assert (outcome, found.vmid, found.location, found.vm_type) == (LAUNCH_FOUND, 700, 'n1', 'qemu')
    assert pve.guests[700]['config']['description'].endswith(f'Deployment: {DEPLOYMENT} g1')
    # Now its notes alone are enough.
    pve.old_task_listed = False
    pve.tasks.clear()
    assert trace(pve, f'{DEPLOYMENT}-700')[0] == LAUNCH_FOUND


def test_a_create_that_is_no_longer_listed_proves_nothing(pve):
    """The list of tasks is cut off after the create, so a destroy and a restore
    in between may be missing from it too."""
    pve.add_guest(700, 'student-s-lab0', node='n1',
                  description=guest_description(datetime.now(), DEPLOYMENT))
    pve.guests[700]['config']['vmgenid'] = 'g1'
    pve.tasks[UPID] = {'status': 'stopped', 'exitstatus': 'OK'}
    pve.unlisted_tasks.add(UPID)
    with pytest.raises(LaunchUnproven, match='task log'):
        trace(pve, UPID)


@pytest.mark.parametrize('exit_status, ours', [
    ('OK', False), ('WARNINGS: 1', False), ('storage is locked', True)])
def test_a_destroy_that_failed_left_the_same_container(pve, exit_status, ours):
    pve.add_guest(700, 'student-s-lab0', node='n1', vm_type='lxc',
                  description=guest_description(datetime.now(), DEPLOYMENT))
    create = pve._task(kind='vzcreate', about=700, node='n1')
    pve._task(exit_status, kind='vzdestroy', about=700, node='n1')
    if ours:
        assert trace(pve, create, 'lxc')[0] == LAUNCH_FOUND
    else:
        with pytest.raises(LaunchUnproven, match='task log'):
            trace(pve, create, 'lxc')


@pytest.mark.parametrize('config, reason', [
    ({'lock': 'clone'}, 'ended half-way'),
    ({'name': 'student-s-lab0'}, 'do not name this launch'),
    ({'name': 'student-s-lab0', 'description': guest_description(datetime.now(), 'e' * 32)},
     'do not name this launch'),
    ({'name': 'student-s-lab0', 'vmgenid': 'g2',
      'description': guest_description(datetime.now(), DEPLOYMENT, 'g1')},
     'those of another machine'),
    # The template has no vmgenid, so a copy could not be told from it.
    ({'name': 'student-s-lab0', 'description': guest_description(datetime.now(), DEPLOYMENT)},
     'which copy'),
    (None, 'could not be read'),
])
def test_a_listed_guest_that_is_not_provably_the_launch(pve, config, reason):
    pve.add_guest(700, 'student-s-lab0', node='n1')
    pve.guests[700]['config'] = config or {}
    if config is None:
        pve.corrupt_config.add(700)
    pve.tasks[UPID] = {'status': 'stopped', 'exitstatus': 'OK'}
    with pytest.raises(LaunchUnproven, match=reason):
        trace(pve, UPID)


def test_a_guest_whose_create_still_runs_is_not_ready_whatever_its_notes_say(pve):
    pve.add_guest(700, 'student-s-lab0', node='n1',
                  description=guest_description(datetime.now(), DEPLOYMENT))
    pve.tasks[UPID] = {'status': 'running'}
    for request_id in (f'{DEPLOYMENT}-700', UPID):
        with pytest.raises(LaunchUnproven, match='still creating'):
            trace(pve, request_id)


def test_an_unread_inventory_or_task_says_nothing(pve, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(pve, 'cluster_error', requests.ConnectionError('no route'))
        with pytest.raises(BackendError) as unread:
            trace(pve, f'{DEPLOYMENT}-700')
        assert not isinstance(unread.value, LaunchUnproven)
    pve.happens['task'] = ResourceException(595, 'No route to host', '')
    with pytest.raises(BackendError, match='create task'):
        trace(pve, UPID)


def test_a_guest_that_appears_while_its_task_ends_is_not_called_gone(pve):
    """The task is read before the inventory, never after it."""
    def ends(_vmid):
        pve.add_guest(700, 'student-s-lab0', node='n1',
                      description=guest_description(datetime.now(), DEPLOYMENT))
        pve.guests[700]['config']['vmgenid'] = 'g1'
        pve.tasks[UPID] = {'status': 'stopped', 'exitstatus': 'OK'}
    pve.happens['task'] = ends
    assert trace(pve, UPID)[0] == LAUNCH_FOUND


# --- a task that never ends -------------------------------------------------------------

def test_a_task_that_never_ends_is_shown_to_staff_and_can_be_cleared(
        site, clock, monkeypatch):  # noqa: F811
    add_lab(site)
    client, admin = site.user('s'), site.user('root', admin=True)
    site.cluster.late = True
    site.cluster.create_task = {'status': 'running'}

    def times_out(*_args, **_kwargs):
        raise TimeoutError('the clone did not complete within 300s')
    with monkeypatch.context() as patch:
        patch.setattr(vm_creation, 'wait_for_proxmox_task', times_out)
        assert not deploy(client)[1]['success']
    for _ in range(5):
        clock['now'] += 16 * 60
        expiry_pass(site, monkeypatch)
        assert (deploy(client)[0], deploy(client)[1]['error']) == UNSETTLED
    [claim] = claims(site.app)
    # Told once, with the place and the reason; listed where the clouds' are.
    assert site.alerts() == ['launch_unsettled']
    with site.app.app_context():
        assert 'still creating' in AlertOutbox.query.one().payload
        [shown] = launch_claims.unsettled()
        assert (shown['vmid'], shown['node'], shown['owner'], shown['deployment_id']) == (
            claim.vmid, 'n1', 's', claim.deployment_id)
    [listed] = admin.get('/admin/deploy-order').get_json()['unsettled']
    assert (listed['vmid'], listed['backend'], listed['owner']) == (claim.vmid, 'proxmox', 's')

    # Staff stop the task in Proxmox: the portal finds that out by itself.
    site.cluster.coming = {}
    site.cluster.create_task = {'status': 'stopped', 'exitstatus': 'interrupted by signal'}
    with monkeypatch.context() as patch:
        patch.setattr(launch_claims, 'SETTLE_SECONDS', 10 ** 9)
        expiry_pass(site, monkeypatch)
    site.cluster.create_task = {}
    a_new_launch_works(site, client)


def test_clearing_a_launch_frees_its_owner_only(site, clock):  # noqa: F811
    add_lab(site)
    clients = [site.user('a'), site.user('b')]
    for client in clients:
        site.cluster.happens['sent'] = NO_ANSWER
        assert not deploy(client)[1]['success']
    first, second = claims(site.app)
    told = []

    def also(_conn, cleared):
        told.append([entry['vmid'] for entry in cleared])
    with site.app.app_context():
        assert [entry['vmid'] for entry in launch_claims.clear(
            first.deployment_id, also)] == [first.vmid]
        assert launch_claims.clear(first.deployment_id, also) == []
    assert told == [[first.vmid]]
    assert [claim.vmid for claim in claims(site.app)] == [second.vmid]
    assert deploy(clients[0])[1]['success']
    assert deploy(clients[1])[0] == 409


def test_a_silent_cluster_is_asked_once_a_pass(site, clock, monkeypatch):  # noqa: F811
    add_lab(site)
    for name in ('a', 'b', 'c'):
        site.cluster.happens['sent'] = NO_ANSWER
        assert not deploy(site.user(name))[1]['success']
    clock['now'] += 16 * 60
    asked = []

    def no_answer(*call):
        asked.append(call)
        raise proxmox_service.ProxmoxUnreachable('no route')
    monkeypatch.setattr(site.cluster, 'handle', no_answer)
    with site.app.app_context():
        launch_claims.reconcile()
    assert len(asked) == 1 and len(claims(site.app)) == 3


# --- counting ---------------------------------------------------------------------------

def test_a_running_launch_counts_once(site):
    add_lab(site, count=2)
    seen = []

    def look(_vmid):
        with site.app.app_context():
            seen.append(machines_in_use(['proxmox'])['proxmox'])
    site.cluster.happens['accepted'] = look
    assert deploy(site.user('s'))[1]['success']
    assert seen == [2]
    with site.app.app_context():
        assert machines_in_use(['proxmox']) == {'proxmox': 2}


def test_an_unsettled_launch_counts_against_max_vms(site, clock):  # noqa: F811
    add_lab(site)
    site.cluster.happens['sent'] = Killed()
    killed(site, site.user('s'))
    clock['now'] += 16 * 60  # Its lease is gone, its claim is not.
    with site.app.app_context():
        assert machines_in_use(['proxmox']) == {'proxmox': 1}
        with pytest.raises(CapacityExhausted):
            admit(site.cluster, machines(2), limits=TierLimits(max_vms=2), balancing=BEST)
        assert admit(site.cluster, machines(1), limits=TierLimits(max_vms=2),
                     balancing=BEST) == ['n1']


# --- a game -----------------------------------------------------------------------------

def deploy_game(site, **options):
    """What the game's deploy and redeploy call."""
    with site.app.app_context():
        game = KothGame.query.first()
        if game is None:
            game = KothGame(name='hill', deployment_group_name='Lab', status='deploying',
                            entry_vlan_tag=350, internal_vlan_tag=450)
            db.session.add(game)
            db.session.commit()
        return [record.vmid for record in vm_creation.deploy_bundle(
            deployment_group_name='Lab', templates=site.catalog['deployment_groups'][0]['templates'],
            owning_identifier=str(game.id), entry_vlan=350, internal_vlan=450,
            uptime_minutes=60, user_id=None, koth_game_id=game.id, **options)]


@pytest.mark.parametrize('kind', KINDS)
def test_a_games_machines_are_claimed_and_recorded(site, kind):
    add_lab(site, kind, count=2)
    vmids = deploy_game(site)
    assert sorted(vmids) == guests(site)
    assert all(vmid in claimed for vmid, claimed in site.cluster.creates)
    assert claims(site.app) == []


def test_a_failed_game_deploy_leaves_nothing(site):
    add_lab(site, count=2)
    site.cluster.refuse = lambda name: (
        ResourceException(400, 'Bad Request', 'no') if name.endswith('1') else None)
    with pytest.raises(vm_creation.DeployFailed):
        deploy_game(site)
    assert guests(site) == [] and claims(site.app) == [] and records(site) == []


def test_a_games_late_machine_is_removed_while_its_redeploy_runs_on(
        site, clock, monkeypatch):  # noqa: F811
    add_lab(site)
    site.cluster.late = True
    site.cluster.happens['accepted'] = NO_ANSWER
    with pytest.raises(vm_creation.DeployFailed):
        deploy_game(site)
    site.cluster.late = False
    [second] = deploy_game(site)
    site.cluster.arrive()
    assert len(guests(site)) == 2
    clock['now'] += 60
    settle(site, monkeypatch)
    assert guests(site) == [second] and claims(site.app) == []
    assert site.alerts() == ['launch_recovered']


def a_dead_game_deploy(site, moment, event):
    """The URL of a game whose deploy died, and an administrator."""
    add_lab(site)
    site.cluster.happens[moment] = event
    with pytest.raises(Killed):
        deploy_game(site)
    with site.app.app_context():
        game_id = KothGame.query.one().id
    return f'/koth/api/games/{game_id}', site.user('root', admin=True)


def test_resetting_a_dead_game_deploy_removes_its_own_machine_only(site):
    url, admin = a_dead_game_deploy(site, 'accepted', Killed())
    [vmid] = guests(site)
    # Another portal's game with the same number, on networks of its own.
    site.cluster.add_guest(vmid + 50, f"koth-{url.rsplit('/', 1)[1]}-lab0", node='n1',
                           status='running',
                           description=guest_description(datetime.now(), 'e' * 32))
    answer = admin.post(f'{url}/force-reset')
    assert answer.status_code == 200 and answer.get_json()['destroyed_vms'] == 1
    assert guests(site) == [vmid + 50] and claims(site.app) == []
    assert site.alerts() == ['launch_recovered', 'unknown_guest']


def test_resetting_a_game_waits_for_a_machine_still_being_created(site):
    def half_made(vmid):
        site.cluster.guests[vmid].update(config={'lock': 'clone'})
        return Killed()
    url, admin = a_dead_game_deploy(site, 'accepted', half_made)
    answer = admin.post(f'{url}/force-reset')
    assert answer.status_code == 409
    [claim] = claims(site.app)
    assert f'VMID {claim.vmid} on n1' in answer.get_json()['error']
    assert guests(site) == [claim.vmid]
    # The portal knows that machine, so staff are not told that nobody does.
    assert site.alerts() == []


def test_a_game_keeps_its_networks_while_a_launch_of_it_is_open(
        site, clock, monkeypatch):  # noqa: F811
    monkeypatch.setattr('app.routes.koth_admin._resolve_koth_group',
                        lambda game: (site.catalog['deployment_groups'][0], None))
    url, admin = a_dead_game_deploy(site, 'sent', Killed())
    [claim] = claims(site.app)
    assert admin.post(f'{url}/force-reset').status_code == 409
    with site.app.app_context():
        # As a game whose deploy failed in an orderly way.
        KothGame.query.update({'status': 'draft'})
        db.session.commit()
    for refused in (admin.delete(url), admin.post(f'{url}/deploy')):
        assert refused.status_code == 409
        assert f'VMID {claim.vmid} on n1' in refused.get_data(as_text=True)
    with site.app.app_context():
        with pytest.raises(launch_claims.StillWorkedOn):
            launch_claims.clear(claim.deployment_id)
        clock['now'] += 16 * 60
        launch_claims.clear(claim.deployment_id)
    assert admin.delete(url).status_code == 200


# --- the start --------------------------------------------------------------------------

@pytest.fixture
def launched(monkeypatch):
    """Every LaunchedVM that create() returned."""
    seen, create = [], ProxmoxBackend.create

    def recorded(self, *args, **kwargs):
        seen.append(create(self, *args, **kwargs))
        return seen[-1]
    monkeypatch.setattr(ProxmoxBackend, 'create', recorded)
    return seen


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('outcome', ['ok', 'failed', 'slow'])
def test_a_start_nobody_confirmed_is_said_and_does_not_fail_the_lab(
        site, launched, monkeypatch, kind, outcome):
    add_lab(site, kind)
    waits = []
    if outcome == 'failed':
        site.cluster.fail_start = lambda guest: True
    elif outcome == 'slow':
        def never(proxmox, node, upid, timeout, poll_interval):
            waits.append(timeout)
            raise TimeoutError(f'Task {upid} did not complete')
        monkeypatch.setattr(proxmox_service, 'wait_for_proxmox_task', never)
    assert deploy(site.user('s'))[1]['success']
    assert [vm.started for vm in launched] == [outcome == 'ok']
    assert len(records(site)) == 1 and claims(site.app) == []
    assert waits == ([60] if outcome == 'slow' else [])


def test_a_machine_left_for_an_ordered_start_is_not_called_started(site, launched):
    group = add_lab(site, count=2)
    group['templates'][0]['ready'] = {'agent': True}
    group['templates'][1]['start_after'] = ['lab0']
    assert deploy(site.user('s'))[1]['success']
    assert [vm.started for vm in launched] == [False, False]
    assert all(site.cluster.guests[vmid]['status'] == 'running' for vmid in guests(site))


def test_the_clone_says_whose_it_is_and_when_it_ends(site):
    add_lab(site)
    assert deploy(site.user('s'))[1]['success']
    [clone] = [kwargs for method, parts, kwargs in site.cluster.calls
               if method == 'POST' and parts[4:] == ('clone',)]
    with site.app.app_context():
        record = VMRecord.query.one()
        expires, deployment = clone['description'].split('\n')
        assert deployment == f'Deployment: {record.deployment_id}'
    ends = datetime.fromisoformat(expires.removeprefix('Expires: '))
    assert timedelta(minutes=55) < ends - datetime.now() < timedelta(minutes=61)
