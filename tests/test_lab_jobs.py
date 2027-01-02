"""Jobs: what their work says ends up in GET /api/jobs as the examples have it, no
lock outlives a job, and a database that is away holds nothing up."""

import json
import threading
import time
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from app import coordination, lab_job_view, lab_jobs
from app.backends.base import (
    AdmissionRefused, BackendUnreachable, CapacityExhausted, InventoryUnavailable,
    PlacementUndecided)
from app.lab_jobs import AlreadyRunning, Ended, NotStored, SameRequest, TooManyJobs
from app.lab_readiness import StartOrderFailed
from app.models import LabJob, LabJobStep, StudentLabAssignment, db
from app.proxmox_service import ProxmoxConnectionError, ProxmoxUnreachable
from tests.lab_api import JOB, STAFF_JOB, cases, check
from tests.lab_portal import LONG_LOGIN, portal, recorded, soon  # noqa: F401

EXAMPLES = cases('jobs')
LABS = {name: example['lab'] for name, example in cases('labs').items()}


class Clock:
    """Seconds since the job began, for steps and for what looks at it later."""

    def __init__(self, monkeypatch):
        self.now = 0.0
        monkeypatch.setattr(lab_jobs.Progress, 'now', lambda progress: self.now)
        monkeypatch.setattr(lab_jobs, '_elapsed', lambda *_about: self.now)


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


# ---- The examples ------------------------------------------------------------
#
# What the launch path says about each example, as (second, call, arguments...).
# A call of several machines has their names in a tuple.

DEPLOYMENT = 'dca758fd47f2bcd3bbf3f20bbfe2e975'
GONE = 'HTTPSConnectionPool'


def begin(at, backend='proxmox', reserved_at=None):
    """Until the first machine is created."""
    return [(at, 'begin', 'reserve'), (reserved_at or at + 1, 'done', 'reserve'),
            (reserved_at or at + 1, 'deployment', DEPLOYMENT, backend)]


def creating(at, names):
    return [(at, 'begin', 'create', names)]


PIVOT = ('attacker', 'web01', 'files')
CREATED_PIVOT = [*begin(1), *creating(2, PIVOT), (90, 'done', 'create', ('attacker', 'files')),
                 (139, 'fail', 'create', ('web01',), 'unreachable')]
DOMAIN = [*begin(1), (2, 'begin', 'create_all'), (87, 'done', 'create_all', (None,) * 3),
          (88, 'begin', 'start', ('dc01',)), (89, 'done', 'start', ('dc01',)),
          (90, 'begin', 'ready', ('dc01',))]
TEAM = ('gateway', 'srv01')

# name: (lab, seconds at which it is looked at, calls, how the work ended or
# None while it runs, options of Portal.launch)
LAUNCHES = {
    'running_check': ('Pivot Lab', 1, [], None, {}),
    'running_create': ('Pivot Lab', 72, [
        *begin(1), *creating(2, PIVOT), (70, 'done', 'create', ('attacker',))], None, {}),
    'running_start_requested': ('Pivot Lab', 95, [
        *begin(1), *creating(2, PIVOT), (70, 'done', 'create', ('attacker',)),
        (93, 'not_seen', 'create', ('web01', 'files')), (94, 'begin', 'record')], None, {}),
    'running_clear': ('Windows Desktop', 9, [(2, 'extra', 'clear')], None, {}),
    'running_ordered': ('Small Domain', 151, [
        *DOMAIN, (147, 'done', 'ready', ('dc01',)),
        (148, 'begin', 'start', ('srv01', 'attacker'))], None, {}),
    'running_ordered_wait': ('Small Domain', 97, DOMAIN, None, {}),
    'running_cloud': ('Active Recon', 24, [
        *begin(1, 'gcp'), *creating(2, ('recon-target',)), (2, 'begin', 'network')], None, {}),
    'running_deploy_order': ('Linux Basics', 24, [
        (5, 'plan_for', 'aws'), *begin(6, 'aws'), *creating(7, ('workstation',)),
        (7, 'begin', 'network')], None, {}),
    'running_deploy_order_differs': ('Linux Service', 24, [
        (5, 'plan_for', 'aws'), *begin(6, 'aws'), *creating(7, ('service01', 'store')),
        (20, 'done', 'create', ('service01',))], None, {}),
    'running_group': ('Team Lab', 31, [*begin(1), *creating(2, TEAM)], None,
                      {'starter': 'student02', 'group': 'team-1'}),
    'running_cleanup': ('Pivot Lab', 143, [*CREATED_PIVOT, (140, 'cleanup')], None, {}),
    'running_recorded': ('Pivot Lab', 96, [
        *begin(1), *creating(2, PIVOT), (70, 'done', 'create', ('attacker', 'web01')),
        (93, 'not_seen', 'create', ('files',)), (96, 'begin', 'record'), (96, 'recorded')],
        None, {}),
    'done': ('Pivot Lab', 97, [
        *begin(1), *creating(2, PIVOT), (70, 'done', 'create', ('attacker', 'web01')),
        (93, 'not_seen', 'create', ('files',)), (96, 'begin', 'record')], 'recorded', {}),
    'done_deploy_order': ('Linux Basics', 41, [
        (5, 'plan_for', 'aws'), *begin(6, 'aws'), *creating(7, ('workstation',)),
        (39, 'done', 'create', ('workstation',)), (40, 'begin', 'record')], 'recorded', {}),
    'done_already_there': ('Windows Desktop', 2, [],
                           Ended('done', launch=LABS['ends_soon']['launch']), {}),
    'failed': ('Pivot Lab', 151, [*CREATED_PIVOT, (140, 'cleanup'), (150, 'done', 'cleanup')],
               Ended('failed', 'unreachable', GONE), {}),
    'failed_left': ('Pivot Lab', 271, [
        *CREATED_PIVOT, (140, 'cleanup'), (270, 'done', 'cleanup')],
        Ended('failed', 'unreachable', GONE), {'left': True}),
    'failed_not_ready': ('Small Domain', 645, [
        *DOMAIN, (630, 'fail', 'ready', ('dc01',), 'not_ready'), (631, 'cleanup'),
        (644, 'done', 'cleanup')], Ended('failed', 'not_ready', GONE), {}),
    'failed_no_place': ('Linux Basics', 4, [], Ended('failed', 'no_place', GONE), {}),
    'failed_name_taken': ('Team Lab', 1, [], Ended('failed', 'name_taken', GONE),
                          {'group': 'team-1'}),
    'failed_by_a_mate': ('Team Lab', 130, [
        *begin(1), *creating(2, TEAM), (60, 'done', 'create', ('gateway',)),
        (120, 'fail', 'create', ('srv01',), 'not_started'), (121, 'cleanup'),
        (129, 'done', 'cleanup')], Ended('failed', 'not_started', GONE),
        {'starter': 'student02', 'group': 'team-1'}),
    'unconfirmed_not_recorded': ('Pivot Lab', 112, [
        *begin(1), *creating(2, PIVOT), (90, 'done', 'create', PIVOT), (96, 'begin', 'record')],
        Ended('failed', 'not_recorded', GONE), {'claimed': True}),
    'long_name': (EXAMPLES['long_name']['job']['lab'], 12, [
        *begin(1), *creating(2, (EXAMPLES['long_name']['job']['hosts'][0]['name'],))], None, {}),
    'hostile_name': (EXAMPLES['hostile_name']['job']['lab'], 12, [
        *begin(1), *creating(2, ('<b onclick="x">box',)),
        (8, 'fail', 'create', ('<b onclick="x">box',), 'unreachable'),
        (9, 'cleanup'), (11, 'done', 'cleanup')], Ended('failed', 'unreachable', GONE), {}),
    'staff_running': ('Linux Basics', 24, [
        (5, 'note', 'Proxmox: full, 84 of 80 percent of the memory'), (5, 'plan_for', 'aws'),
        *begin(6, 'aws'), (7, 'begin', 'network'), *creating(7, ('workstation',))], None,
        {'starter': 'student02'}),
    'staff_started_running': ('Staff Demo', 18, [*begin(1), *creating(2, ('demo',))], None,
                              {'starter': 'staff', 'group': 'team-1', 'choice': 'group',
                               'staff_only': True}),
    'staff_started_done': ('Staff Demo', 35, [
        *begin(1), *creating(2, ('demo',)), (33, 'done', 'create', ('demo',)),
        (34, 'begin', 'record')], 'recorded',
        {'starter': 'staff', 'group': 'team-1', 'choice': 'group', 'staff_only': True}),
    'staff_failed': ('Team Lab', 151, [
        *begin(1), *creating(2, TEAM), (60, 'done', 'create', ('gateway',)),
        (139, 'fail', 'create', ('srv01',), 'unreachable'), (140, 'cleanup'),
        (150, 'done', 'cleanup')],
        Ended('failed', 'unreachable', EXAMPLES['staff_failed']['job']['staff']['detail']),
        {'starter': 'staff', 'group': 'team-1', 'choice': 'group'}),
    'staff_failed_for_me': ('Team Lab', 3, [(1, 'begin', 'reserve')],
                            Ended('failed', 'needs_staff',
                                  'no node has a template for machine srv01'),
                            {'starter': 'staff', 'choice': 'me'}),
}

# name: (example of the lab, calls with the numbers of its machines, end, options)
BULK = {'is_bulk': True, 'starter': 'staff'}
DESTROYS = {
    'destroy_running': ('up', [(13, 'done', 1), (14, 'begin', 2)], None, {}),
    'destroy_running_cloud': ('recon', [(43, 'done', 1), (44, 'begin', 'release')], None, {}),
    'destroy_done': ('recon', [(43, 'done', 1), (44, 'begin', 'release'), (51, 'later', 'release')],
                     Ended('done'), {}),
    'destroy_done_unclear': ('recon', [(43, 'done', 1), (44, 'begin', 'release')], Ended('done'),
                             {}),
    'destroy_done_several': ('up', [
        (13, 'done', 1), (14, 'begin', 2), (32, 'done', 2), (33, 'begin', 3), (43, 'done', 3)],
        Ended('done'), {}),
    'destroy_unconfirmed': ('cloud_two_networks', [
        (5, 'done', 1), (6, 'begin', 2), (57, 'fail', 2, 'unreachable')],
        Ended('unconfirmed', 'unreachable', GONE), {}),
    'destroy_not_ours': ('ends_soon', [(3, 'fail', 1, 'not_ours')],
                         Ended('failed', 'not_ours', GONE), {}),
    'staff_destroy_running': ('launched_by_staff', [], None, {'starter': 'staff'}),
    'staff_destroy_done': ('launched_by_staff', [(15, 'done', 1)], Ended('done'),
                           {'starter': 'staff'}),
    'staff_bulk_running': (None, [(8, 'done', 1), (9, 'begin', 2)], None, BULK),
    'staff_bulk_done': (None, [
        (8, 'done', 1), (9, 'begin', 2), (26, 'done', 2), (27, 'begin', 3), (40, 'done', 3)],
        Ended('done'), BULK),
    'staff_bulk_unconfirmed': (None, [
        (8, 'done', 1), (9, 'begin', 2), (63, 'fail', 2, 'error'), (64, 'begin', 3),
        (96, 'done', 3)],
        Ended('unconfirmed', 'error',
              'aws: UnauthorizedOperation: You are not authorized to perform this operation.'), BULK),
    'staff_bulk_failed': (None, [(8, 'done', 1), (9, 'begin', 2), (11, 'fail', 2, 'not_allowed')],
                          Ended('failed', 'not_allowed', 'staff02 is not an administrator any more'),
                          {'is_bulk': True, 'starter': 'staff02'}),
}
# Produced in tests/test_lab_job_recovery.py
RECOVERED = {'failed_restarted', 'failed_not_begun', 'failed_cleared', 'unconfirmed_restarted',
             'unconfirmed_waits', 'staff_unconfirmed'}


def test_every_example_is_produced():
    assert set(LAUNCHES) | set(DESTROYS) | RECOVERED == set(EXAMPLES)


def _say(progress, calls, clock):
    for at, call, *rest in calls:
        clock.now = float(at)
        if call == 'recorded':
            recorded(progress)
        elif call in ('begin', 'done', 'fail', 'not_seen'):
            code, hosts, *reason = (*rest, (None,)) if len(rest) == 1 else rest
            for host in hosts:
                if call == 'not_seen':
                    progress.done(code, host, started=False)
                else:
                    getattr(progress, call)(code, host, **({'reason': reason[0]} if reason else {}))
        else:
            getattr(progress, call)(*rest)


def _like(job, example, shape):
    """The same but for the id, the moment it began and how long it runs."""
    check(job, shape)
    example = json.loads(json.dumps(example))
    if example['state'] == 'running':
        job = {**job, 'seconds': example['seconds']}
    assert {**job, 'id': example['id'], 'started_at': example['started_at']} == example


def _viewer(name):
    return ('staff' if EXAMPLES[name]['viewer'] == 'staff' else 'student'), EXAMPLES[name]['scope']


@pytest.mark.parametrize('name', LAUNCHES)
def test_a_launch_reads_like_its_example(portal, clock, name):
    lab, seconds, calls, end, options = LAUNCHES[name]
    example, (login, scope) = EXAMPLES[name]['job'], _viewer(name)
    seen = []
    if options.get('claimed'):
        portal.claim(DEPLOYMENT, 9101)
    if options.get('left'):
        portal.add_lab({**LABS['ends_soon'], 'launch': DEPLOYMENT, 'state': 'being_removed'})

    def work(progress):
        _say(progress, calls, clock)
        clock.now = float(seconds)
        seen.append(portal.seen(login, progress.job_id, scope=scope))
        return recorded(progress) if end == 'recorded' else end or Ended('failed', 'error')

    job_id = portal.launch(lab, work, request_key=example['request_key'] or 'f' * 32, **{
        key: value for key, value in options.items() if key not in ('claimed', 'left')})
    job = seen[0] if end is None else portal.seen(login, job_id, scope=scope)
    if end == 'recorded':
        assert job['launch'] == DEPLOYMENT
        job['launch'] = example['launch']
    _like(job, example, STAFF_JOB if login == 'staff' else JOB)


@pytest.mark.parametrize('name', DESTROYS)
def test_a_destroy_reads_like_its_example(portal, clock, name):
    lab, calls, end, options = DESTROYS[name]
    example, (login, scope) = EXAMPLES[name]['job'], _viewer(name)
    if lab is None:
        numbers = [number for example_name, host, owner, first in (
            ('masked', 1, 'student02', 1), ('deploy_order', 0, 'student02', 2),
            ('ends_soon', 0, LONG_LOGIN, 3))
            for number in portal.add_lab(
                {**LABS[example_name], 'hosts': [LABS[example_name]['hosts'][host]]},
                backend='aws' if example_name == 'deploy_order' else None, owner=owner,
                first_id=first)]
    else:
        numbers = portal.add_lab(LABS[lab], owner='team-1' if LABS[lab]['group'] else 'student')
    seen = []

    def work(progress):
        for at, call, what, *reason in calls:
            clock.now = float(at)
            step = ('release',) if what == 'release' else ('delete', str(what))
            if call == 'later':
                progress.done(*step, reason='later')
            elif call == 'fail':
                progress.fail(*step, *reason)
            else:
                getattr(progress, call)(*step)
            if call == 'done':
                portal.remove(what)
        clock.now = float(example['seconds'])
        seen.append(portal.seen(login, progress.job_id, scope=scope))
        return end or Ended('failed', 'error')

    job_id = portal.destroy(numbers, work, launch=example['launch'], **options)
    _like(seen[0] if end is None else portal.seen(login, job_id, scope=scope), example,
          STAFF_JOB if login == 'staff' else JOB)


# ---- How a job ends ----------------------------------------------------------

def _runs_quietly(progress):
    progress.begin('reserve')
    progress.done('reserve')
    progress.deployment(DEPLOYMENT, 'proxmox')


# Catches a thread that says "done" although nothing of its lab was recorded,
# and one that says "failed" although the lab is there.
@pytest.mark.parametrize('says, has_record, has_claim, state', [
    (Ended('done'), False, False, 'failed'),
    (Ended('done'), False, True, 'unconfirmed'),
    (Ended('failed', 'error'), False, True, 'unconfirmed'),
    (Ended('failed', 'not_recorded'), True, False, 'done'),
    # A number that Proxmox refused may keep its claim for a while.
    (Ended('done'), True, True, 'done'),
    (Ended('failed', 'unreachable'), False, False, 'failed')])
def test_the_end_is_read_from_claims_and_records(portal, says, has_record, has_claim, state):
    def work(progress):
        _runs_quietly(progress)
        if has_claim:
            portal.claim(DEPLOYMENT, 9101)
        if has_record:
            recorded(progress)
        return says
    job = portal.job(portal.launch('Pivot Lab', work))
    assert job.state == state
    assert (job.reason is None) is (state == 'done')
    assert not {'waiting', 'running'} & {step.state for step in job.steps}


def test_a_destroy_is_not_done_while_a_record_is_there(portal):
    numbers = portal.add_lab(LABS['up'])
    job = portal.job(portal.destroy(numbers, lambda progress: Ended('done')))
    assert job.state == 'unconfirmed'


# Catches "nothing is left running" while a machine is still there, and a cleanup
# that is called done although nobody knows what the launch created.
@pytest.mark.parametrize('cleaned', [True, False])
@pytest.mark.parametrize('there', ['leftover', 'claim', None])
def test_what_is_said_to_be_left_is_what_is_left(portal, cleaned, there):
    def work(progress):
        _runs_quietly(progress)
        progress.fail('create', 'attacker', 'unreachable')
        if there == 'claim':
            portal.claim(DEPLOYMENT, 9101)
        elif there:
            portal.add_lab({**LABS['ends_soon'], 'launch': DEPLOYMENT, 'state': 'being_removed'})
        if cleaned:
            progress.cleanup()
            progress.done('cleanup')
        return Ended('failed', 'unreachable')
    job = portal.seen('student', portal.launch('Pivot Lab', work))
    cleanup = [(step['state'], step['reason']) for step in job['steps']
               if step['text'] == 'remove what was created']
    if there is None:
        assert 'Nothing is left running' in job['message']
        assert cleanup == [('done', None)] * cleaned
    else:
        assert 'left running' not in job['message']
        assert all(state == 'failed' for state, _reason in cleanup)
        assert job['state'] == ('unconfirmed' if there == 'claim' else 'failed')
    if there == 'leftover':
        assert 'could not be removed yet' in job['message'] and len(cleanup) == 1


# Catches a network that is called removed because the machines are.
@pytest.mark.parametrize('settled_later', [True, False])
@pytest.mark.parametrize('network', ['failed', 'unknown'])
def test_records_that_are_gone_say_nothing_about_the_network(portal, settled_later, network):
    numbers = portal.add_lab(LABS['cloud_two_networks'])

    def work(progress):
        for number in numbers:
            progress.fail('delete', str(number), 'unreachable')
        if network == 'failed':
            progress.fail('release', reason='unreachable')
        else:
            progress.begin('release')
        if not settled_later:
            portal.remove(*numbers)
        return Ended('unconfirmed', 'unreachable')
    job_id = portal.destroy(numbers, work)
    if settled_later:
        assert portal.job(job_id).state == 'unconfirmed'
        portal.remove(numbers[0])
        portal.run(portal.jobs.settle)
        # Each machine for itself.
        assert [step.state for step in portal.job(job_id).steps] == ['done', 'failed', network]
        portal.remove(numbers[1])
        portal.run(portal.jobs.settle)
    job = portal.job(job_id)
    assert job.state == 'done'
    assert [(step.code, step.state) for step in job.steps] == [
        ('delete', 'done'), ('delete', 'done'), ('release', network)]


@pytest.mark.parametrize('work', [
    lambda progress: Ended('done'), lambda progress: Ended('failed', 'no_place'),
    lambda progress: 1 / 0, lambda progress: recorded(progress)])
def test_locks_are_given_back_after_every_kind_of_end(portal, work):
    given_back = []
    portal.launch('Pivot Lab', work, release=[lambda: 1 / 0, lambda: given_back.append(1)])
    assert given_back == [1]
    assert portal.jobs.running_job('launch', owner_name='student') is None
    portal.launch('Pivot Lab', work)


def test_an_error_nobody_expected_is_for_staff_only(portal):
    def work(progress):
        raise RuntimeError('node1 said 500')
    job_id = portal.launch('Pivot Lab', work)
    job = portal.seen('student', job_id)
    assert 'an error the portal did not expect' in job['message'] and 'node1' not in json.dumps(job)
    assert portal.seen('staff', job_id, scope='all')['staff']['detail'] == 'node1 said 500'


def test_a_second_launch_of_the_same_owner_gets_the_first_one(portal):
    def work(progress):
        with pytest.raises(AlreadyRunning) as running:
            portal.launch('Windows Desktop', work)
        assert running.value.job_id == progress.job_id
        # Another owner is not in the way, and neither is a group.
        other = portal.launch('Windows Desktop', lambda _progress: Ended('failed', 'no_place'),
                              starter='student02')
        assert other != progress.job_id
        portal.launch('Team Lab', lambda _progress: Ended('failed', 'no_place'), group='team-1')
        return Ended('failed', 'no_place')
    portal.launch('Pivot Lab', work)


def test_no_more_than_the_limit_run_at_once(portal, monkeypatch):
    monkeypatch.setattr(lab_jobs, 'MAX_JOBS', 1)
    given_back = []

    def work(progress):
        with pytest.raises(TooManyJobs):
            portal.launch('Pivot Lab', work, starter='student02',
                          release=[lambda: given_back.append(1)])
        return Ended('failed', 'no_place')
    portal.launch('Pivot Lab', work)
    assert given_back == [] and portal.run(lambda: LabJob.query.count()) == 1


def test_a_thread_that_cannot_start_leaves_a_job_that_says_so(portal):
    def refuse(target):
        raise RuntimeError("can't start new thread")
    portal.app.extensions['lab_job_spawn'] = refuse
    given_back = []
    with pytest.raises(NotStored):
        portal.launch('Pivot Lab', None, release=[lambda: given_back.append(1)])
    assert given_back == []  # They are still the caller's.
    [job] = portal.get('student', '/api/jobs')['jobs']
    assert job['state'] == 'failed' and 'nothing was changed' in job['message']
    assert portal.jobs.running_job('launch', owner_name='student') is None


KEY = '0123456789abcdef' * 2


# Catches a second lab for a request that was only repeated.
def test_a_repeated_request_gets_the_job_of_the_first(portal):
    first = portal.launch('Pivot Lab', _failed, request_key=KEY)
    for lab in ('Pivot Lab', 'Windows Desktop'):
        with pytest.raises(SameRequest) as same:
            portal.launch(lab, lambda progress: pytest.fail('it ran'), request_key=KEY)
        assert same.value.job_id == first
    # The key of somebody else says nothing, and without one nothing is the same.
    others = {portal.launch('Pivot Lab', _failed, starter='student02', request_key=KEY),
              portal.launch('Pivot Lab', _failed), portal.launch('Pivot Lab', _failed)}
    assert len(others | {first}) == 4


# Catches two requests that both look before either has stored its job.
def test_a_request_that_comes_twice_at_the_same_moment(portal, monkeypatch):
    look, looked = lab_jobs._refuse_same_request, []

    def late(job):
        looked.append(1)
        if len(looked) == 1:
            first.append(portal.launch('Team Lab', _failed, group='team-1', request_key=KEY))
        else:
            look(job)
    first = []
    monkeypatch.setattr(lab_jobs, '_refuse_same_request', late)
    with pytest.raises(SameRequest) as same:
        portal.launch('Pivot Lab', lambda progress: pytest.fail('it ran'), request_key=KEY)
    assert same.value.job_id == first[0]


def test_when_a_request_is_the_same(portal):
    job = portal.job(portal.launch('Team Lab', _failed, starter='staff', group='team-1',
                                   choice='group', request_key=KEY))
    found = portal.run(lambda: lab_jobs.job_of_request(portal.user_id('staff'), KEY).id)
    assert found == job.id
    assert lab_jobs.same_launch(job, 'Team Lab', 'group', 'team-1')
    for other in (('Pivot Lab', 'group', 'team-1'), ('Team Lab', 'group', 'team-2'),
                  ('Team Lab', 'me', None), ('Team Lab', None, None)):
        assert not lab_jobs.same_launch(job, *other)
    assert lab_jobs.is_request_key(KEY)
    for wrong in ('', KEY.upper(), KEY[1:], KEY + '0', KEY + '\n'):
        assert not lab_jobs.is_request_key(wrong)


# ---- Threads and a database that is away -------------------------------------

@pytest.fixture
def threads(portal):
    """Real threads, as in production."""
    started = []

    def spawn(target):
        started.append(threading.Thread(target=target, daemon=True))
        started[-1].start()
    portal.app.extensions['lab_job_spawn'] = spawn
    yield started
    for thread in started:
        thread.join(20)
        assert not thread.is_alive()


def _wait_for(condition):
    for _ in range(200):
        found = condition()
        if found:
            return found
        time.sleep(0.05)
    raise AssertionError('it did not happen')


# Catches work that runs inside the request, and steps that come with the end.
def test_the_steps_can_be_read_while_the_work_goes_on(portal, threads):
    may_go_on = threading.Event()

    def work(progress):
        _runs_quietly(progress)
        progress.begin('create', 'attacker')
        assert may_go_on.wait(20)
        return Ended('failed', 'unreachable')
    job_id = portal.launch('Pivot Lab', work)
    job = _wait_for(lambda: next((job for job in [portal.seen('student', job_id)]
                                  if job['steps'][2]['state'] == 'running'), None))
    assert job['state'] == 'running' and [step['state'] for step in job['steps'][:2]] == ['done'] * 2
    assert portal.jobs.running_job('launch', owner_name='student') == job_id
    may_go_on.set()
    threads[0].join(20)
    assert portal.seen('student', job_id)['state'] == 'failed'


# Catches work that waits until its step is written, or that of another job.
def test_no_step_waits_for_a_database_that_hangs(portal, threads, monkeypatch):
    store, hangs, go_on, took = lab_jobs._store, threading.Event(), threading.Event(), []

    def slow(*arguments, **values):
        hangs.set()
        assert go_on.wait(20)
        store(*arguments, **values)

    def work(progress):
        monkeypatch.setattr(lab_jobs, '_store', slow)
        writer = threading.Thread(target=portal.write, daemon=True)
        for host in ('attacker', 'web01'):
            began = time.monotonic()
            progress.begin('create', host)
            took.append(time.monotonic() - began)
            if host == 'attacker':
                writer.start()
                assert hangs.wait(20)
        go_on.set()
        writer.join(20)
        states.append([step.state for step in portal.job(progress.job_id).steps
                       if step.code == 'create'])
        return Ended('failed', 'error')
    states = []
    # The hang must end even if the work waits for it.
    threading.Timer(3, go_on.set).start()
    portal.launch('Pivot Lab', work)
    threads[0].join(30)
    assert max(took) < 1
    # What came while the writer was busy is stored by its next round.
    assert states == [['running', 'running', 'waiting']]


# Catches steps that nobody writes, and a writer that one failure ends.
def test_the_writer_stores_what_has_changed(portal, monkeypatch):
    written, slept = [], []

    def write_changes():
        written.append(1)
        if len(written) == 1:
            raise ConnectionError('away')

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 2:
            raise SystemExit()
    monkeypatch.setattr(portal.jobs, 'write_changes', write_changes)
    monkeypatch.setattr(lab_jobs.time, 'sleep', sleep)
    monkeypatch.setattr(lab_jobs, 'RETRY_SECONDS', 0.01)
    with pytest.raises(SystemExit):
        portal.jobs.keep_writing()
    assert len(written) == 2


# Catches a job that says "running" for ever because its writer was killed.
def test_a_writer_that_was_killed_is_followed_by_the_next(portal, monkeypatch):
    def work(progress):
        with monkeypatch.context() as patch:
            def kill(*_arguments, **_values):
                raise SystemExit()
            patch.setattr(lab_jobs, '_store', kill)
            progress.begin('reserve')
            with pytest.raises(SystemExit):
                progress.write()
        assert portal.job(progress.job_id).steps[1].state == 'running'
        return Ended('failed', 'no_place')
    assert portal.job(portal.launch('Pivot Lab', work)).state == 'failed'


@pytest.fixture
def database(portal):
    """`away` makes every write to the tables of jobs fail."""
    class Database:
        away = False
    with portal.app.app_context():
        @event.listens_for(db.engine, 'before_cursor_execute')
        def refuse(_conn, _cursor, statement, *_rest):
            if Database.away and 'lab_job' in statement and not statement.startswith('SELECT'):
                raise OperationalError(statement, {}, Exception('gone away'))
    return Database


def test_steps_that_could_not_be_written_come_with_the_next(portal, database):
    def work(progress):
        database.away = True
        progress.begin('reserve')
        progress.done('reserve')
        portal.write()
        database.away = False
        stored = portal.seen('student', progress.job_id, write=False)
        assert stored['steps'][0]['state'] == 'running'
        progress.begin('create', 'attacker')
        states = [step['state'] for step in portal.seen('student', progress.job_id)['steps']]
        assert states == ['done', 'done', 'running', 'waiting', 'waiting', 'waiting']
        return Ended('failed', 'error')
    portal.launch('Pivot Lab', work)


def test_an_end_that_could_not_be_written_is_written_later(portal, database):
    def work(progress):
        database.away = True
        return Ended('failed', 'no_place')
    job_id = portal.launch('Pivot Lab', work)
    database.away = False
    assert portal.job(job_id, write=False).state == 'running'
    # Its owner is not kept waiting for the database.
    assert portal.jobs.running_job('launch', owner_name='student') is None
    portal.run(portal.jobs.settle)
    assert portal.job(job_id, write=False).state == 'running'
    assert portal.job(job_id).reason == 'no_place'


# Catches a launch that goes on although nobody could tell after a restart which
# machines are its own.
def test_nothing_is_sent_when_the_launch_cannot_be_noted(portal, database):
    sent = []

    def work(progress):
        database.away = True
        try:
            progress.deployment(DEPLOYMENT, 'proxmox')
            sent.append(1)
        finally:
            database.away = False
    job = portal.job(portal.launch('Pivot Lab', work))
    assert sent == [] and job.state == 'failed' and job.launch_key is None


def test_a_job_that_cannot_be_stored_begins_nothing(portal, database):
    database.away = True
    with pytest.raises(NotStored):
        portal.launch('Pivot Lab', lambda progress: pytest.fail('it ran'))
    database.away = False
    assert portal.jobs.running_job('launch', owner_name='student') is None


def test_an_account_that_goes_takes_its_job_along(portal):
    def work(progress):
        with portal.app.app_context():
            LabJobStep.query.delete()
            LabJob.query.delete()
            db.session.commit()
        progress.begin('reserve')
        with pytest.raises(NotStored):
            progress.deployment(DEPLOYMENT, 'proxmox')
        return Ended('failed', 'error')
    portal.launch('Pivot Lab', work)
    assert portal.run(lambda: (LabJob.query.count(), LabJobStep.query.count())) == (0, 0)


# ---- Steps -------------------------------------------------------------------

def test_a_step_that_several_machines_share_ends_with_the_last(portal):
    def work(progress):
        _runs_quietly(progress)
        states = []
        for _machine in range(3):
            progress.begin('create_all')
            progress.done('create_all')
            states.append(portal.job(progress.job_id).steps[2].state)
        assert states == ['running', 'running', 'done']
        return Ended('failed', 'error')
    portal.launch('Small Domain', work)


def test_another_place_changes_only_what_has_not_begun(portal):
    def codes(job_id):
        job = portal.job(job_id)
        positions = [step.position for step in job.steps]
        assert positions == sorted(set(positions))
        return [step.code for step in job.steps]

    def work(progress):
        assert codes(progress.job_id) == ['check', 'reserve', 'create', 'create', 'record']
        progress.plan_for('aws')
        assert codes(progress.job_id) == [
            'check', 'reserve', 'network', 'create', 'create', 'record']
        progress.begin('reserve')
        progress.plan_for('proxmox')
        assert codes(progress.job_id) == ['check', 'reserve', 'create', 'create', 'record']
        return Ended('failed', 'no_place')
    portal.launch('Linux Service', work)


def test_a_step_that_does_not_exist_fails_nothing(portal, caplog):
    def work(progress):
        progress.begin('create', 'nobody')
        return recorded(progress)
    assert portal.job(portal.launch('Pivot Lab', work)).state == 'done'
    assert 'has no step create nobody' in caplog.text


@pytest.mark.parametrize('error, reason', [
    (CapacityExhausted('x'), 'no_place'), (PlacementUndecided('x'), 'undecided'),
    (InventoryUnavailable('x'), 'unreachable'), (AdmissionRefused('x'), 'tell_staff'),
    (ProxmoxConnectionError('x', 401), 'tell_staff'), (ProxmoxUnreachable('x'), 'unreachable'),
    (BackendUnreachable('x'), 'unreachable'), (StartOrderFailed('dc01', 'start'), 'not_started'),
    (StartOrderFailed('dc01', 'agent'), 'not_ready'), (StartOrderFailed('', 'lease'), 'error'),
    (ValueError('x'), 'error')])
def test_what_people_read_for_an_error(error, reason):
    assert lab_jobs.classify(error) == reason
    wrapped = RuntimeError('wrapped')
    wrapped.refusal = error
    assert lab_jobs.classify(wrapped) == reason


def test_every_code_has_its_words():
    steps = set(lab_job_view.STEPS)
    assert {'check', 'clear', 'reserve', 'network', 'create', 'create_all', 'start', 'ready',
            'record', 'cleanup', 'recheck', 'delete', 'release'} == steps


# ---- Clocks that are set ------------------------------------------------------

def _set_clocks(monkeypatch, **difference):
    """Every clock of this computer but the one that counts from its start."""
    class Shifted(datetime):
        @classmethod
        def now(cls, *zone):
            return datetime.now(*zone) + timedelta(**difference)
    for module in (lab_jobs, lab_job_view):
        monkeypatch.setattr(module, 'datetime', Shifted)
    moved = time.time() + timedelta(**difference).total_seconds()
    monkeypatch.setattr(coordination, 'lease_clock', lambda: moved)


# Catches a result that is too old to be listed the moment it is there, and a job
# that ran for an hour because the clock was set.
@pytest.mark.parametrize('hours', [1, -1])
def test_a_clock_that_is_set_while_a_job_runs(portal, monkeypatch, hours):
    seconds = []

    def work(progress):
        _set_clocks(monkeypatch, hours=hours)
        seconds.append(portal.seen('student', progress.job_id)['seconds'])
        return recorded(progress)
    job_id = portal.launch('Pivot Lab', work)
    job = portal.seen('student', job_id)
    assert job['state'] == 'done'
    assert 0 <= seconds[0] < 30 and 0 <= job['seconds'] < 30
    stored = portal.job(job_id)
    assert stored.finished_at >= stored.created_at


# ---- Who sees what -----------------------------------------------------------

def _failed(progress):
    return Ended('failed', 'no_place')


def test_who_sees_a_job(portal):
    jobs = {
        'own': portal.launch('Pivot Lab', _failed),
        'of the group': portal.launch('Team Lab', _failed, starter='student02', group='team-1'),
        'of another': portal.launch('Pivot Lab', _failed, starter='student03'),
        'of staff for the group': portal.launch(
            'Staff Demo', _failed, starter='staff', group='team-1', staff_only=True),
        'of staff': portal.launch('Pivot Lab', _failed, starter='staff02')}

    def names(login, scope='mine'):
        shown = {job['id'] for job in portal.get(login, f'/api/jobs?scope={scope}')['jobs']}
        return {name for name, job_id in jobs.items() if job_id in shown}
    assert names('student') == {'own', 'of the group'}
    assert names('student02') == {'of the group'}
    assert names('student03') == {'of another'}
    assert names('student04') == set()
    assert names('staff') == {'of staff for the group'}
    assert names('staff', 'all') == set(jobs)
    assert portal.client('student').get('/api/jobs?scope=all').status_code == 403
    assert portal.app.test_client().get('/api/jobs').status_code == 401


# Catches the name of a lab that is hidden from a member in the failed launch of
# another one.
def test_a_launch_for_the_group_does_not_name_a_hidden_lab(portal):
    job_id = portal.launch('Team Lab', _failed, starter='student02', group='team-1')
    with portal.app.app_context():
        db.session.add(StudentLabAssignment(
            user_id=portal.user_id('student02'), deployment_group_name='Team Lab'))
        db.session.commit()
    assert portal.seen('student', job_id) is None and portal.seen('student02', job_id)
    # A lab that runs, or ran, all members know.
    job_id = portal.launch('Team Lab', recorded, starter='student02', group='team-1')
    assert portal.seen('student', job_id)


def _change(portal, job_id, **values):
    with portal.app.app_context():
        LabJob.query.filter_by(id=job_id).update(values)
        db.session.commit()


def test_how_long_a_job_is_listed(portal):
    failed = portal.launch('Pivot Lab', _failed)
    done = portal.launch('Team Lab', recorded, group='team-1')
    _change(portal, failed, finished_at=soon(hours=-23))
    _change(portal, done, finished_at=soon(minutes=-9))
    assert portal.seen('student', failed) and portal.seen('student', done)
    _change(portal, failed, finished_at=soon(hours=-25))
    _change(portal, done, finished_at=soon(minutes=-11))
    assert portal.get('student', '/api/jobs')['jobs'] == []
    _change(portal, failed, finished_at=soon())
    # The next launch of the same owner takes its place.
    again = portal.launch('Windows Desktop', recorded)
    assert [job['id'] for job in portal.get('student', '/api/jobs')['jobs']] == [again]


def test_hiding_a_failed_job(portal):
    mine = portal.launch('Team Lab', _failed, group='team-1')

    def dismiss(login, job_id):
        return portal.client(login).post(f'/api/jobs/{job_id}/dismiss')
    gone = cases('refusals')['job_gone']
    for login, job_id in (('student02', mine), ('student03', mine), ('staff', mine),
                          ('student', 'unknown')):
        answer = dismiss(login, job_id)
        assert (answer.status_code, answer.get_json()) == (gone['status'], gone['answer']), login
    assert dismiss('student', mine).get_json() == {'success': True}
    assert portal.seen('student', mine) is None and portal.seen('student02', mine) is None
    assert dismiss('student', mine).status_code == 404

    def work(progress):
        assert dismiss('student', progress.job_id).status_code == 404
        return recorded(progress)
    assert dismiss('student', portal.launch('Pivot Lab', work)).status_code == 404


# Every tab asks every two seconds, so one more job, step or member must not
# mean one more query, and the catalog is not read again for each.
def test_the_list_needs_the_same_queries_for_many_jobs(portal):
    def queries():
        statements = []
        with portal.app.app_context():
            engine = db.engine

        def count(_conn, _cursor, statement, *_rest):
            statements.append(statement)
        event.listen(engine, 'before_cursor_execute', count)
        try:
            portal.get('student', '/api/jobs')
        finally:
            event.remove(engine, 'before_cursor_execute', count)
        return statements
    portal.launch('Team Lab', recorded, group='team-1')
    one = queries()
    for _ in range(5):
        portal.launch('Team Lab', recorded, starter='student02', group='team-1')
    many = queries()
    assert len(many) == len(one) <= 5, many


def test_old_jobs_are_forgotten(portal):
    jobs = {state: portal.launch('Pivot Lab', _failed, starter=login) for state, login in (
        ('failed', 'student'), ('unconfirmed', 'student02'), ('running', 'student03'))}
    young = portal.launch('Pivot Lab', _failed, starter='student04')
    for state, job_id in jobs.items():
        _change(portal, job_id, state=state, finished_at=soon(days=-31))
    assert portal.run(lab_jobs.forget_old) == 1
    left = portal.run(lambda: {job.id for job in LabJob.query})
    assert left == {jobs['unconfirmed'], jobs['running'], young}
    assert portal.run(lambda: {step.job_id for step in LabJobStep.query}) == left
