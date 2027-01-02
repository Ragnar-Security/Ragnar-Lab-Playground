"""What becomes of a job when the process that worked on it is gone, when nobody
could say how it ended, or when it never began."""

import pytest

from app import coordination, lab_jobs, launch_claims
from app.lab_jobs import Ended
from app.models import AlertOutbox, LabJob, LaunchClaim, VMIDReservation, VMRecord, db
from tests.lab_api import JOB, STAFF_JOB, cases, check
from tests.lab_portal import portal, recorded, soon  # noqa: F401
from tests.test_lab_jobs import (  # noqa: F401
    DEPLOYMENT, EXAMPLES, LABS, PIVOT, _like, begin, clock, creating, _say)

DESKTOP = ('desktop',)


class Killed(BaseException):
    """The process ends here: nothing after it runs."""


def _die(portal, monkeypatch, lab, calls, clock, *, before=None, **options):
    """A launch whose process was killed after `calls`; then another one starts."""
    ids = []

    def work(progress):
        ids.append(progress.job_id)
        _say(progress, calls, clock)
        if before is not None:
            before(progress)
        raise Killed()
    # What the thread would still do at its end is what a dead one does not.
    with monkeypatch.context() as patch:
        patch.setattr(lab_jobs.Progress, 'close', lambda progress, ended: None)
        patch.setattr(lab_jobs.LabJobs, '_store_end_of', lambda jobs, progress: None)
        with pytest.raises(Killed):
            portal.launch(lab, work, **options)
    portal.restart(monkeypatch)
    return ids[0]


def _take_over(portal):
    portal.run(portal.jobs.take_over)
    assert portal.jobs.recovered


PIVOT_CREATES = [*begin(1), *creating(2, PIVOT), (50, 'done', 'create', ('attacker',))]


@pytest.mark.parametrize('name, login', [
    ('unconfirmed_restarted', 'student'), ('staff_unconfirmed', 'staff')])
def test_a_launch_with_machines_nobody_has_confirmed(portal, monkeypatch, clock, name, login):
    example = EXAMPLES[name]['job']
    starter = example['staff']['starter'] if login == 'staff' else 'student'
    job_id = _die(portal, monkeypatch, 'Pivot Lab', PIVOT_CREATES, clock, starter=starter,
                  before=lambda _progress: portal.claim(DEPLOYMENT, 9102, 9103),
                  request_key=example['request_key'] or 'f' * 32)
    clock.now = 61.0
    _take_over(portal)
    job = portal.seen(login, job_id, scope=EXAMPLES[name]['scope'])
    job['seconds'] = example['seconds']
    if login == 'staff':
        assert 'restarted' in job['staff']['detail'] and '2' in job['staff']['detail']
        job['staff']['detail'] = example['staff']['detail']
    _like(job, example, STAFF_JOB if login == 'staff' else JOB)


def test_a_launch_that_left_nothing(portal, monkeypatch, clock):
    example = EXAMPLES['failed_restarted']['job']
    job_id = _die(portal, monkeypatch, 'Windows Desktop', [*begin(1), *creating(2, DESKTOP)],
                  clock, request_key=example['request_key'],
                  before=lambda _progress: portal.claim(DEPLOYMENT, 9104))
    clock.now = 61.0
    _take_over(portal)
    portal.run(portal.jobs.settle)
    assert portal.job(job_id).state == 'unconfirmed'
    portal.settle_claims(DEPLOYMENT)
    clock.now = 380.0
    portal.run(portal.jobs.settle)
    _like(portal.seen('student', job_id), example, JOB)


# Catches a lab called failed because the process died between the commit and
# the last step.
@pytest.mark.parametrize('still_runs', [True, False])
def test_a_launch_whose_records_were_committed_is_done(portal, monkeypatch, clock, still_runs):
    def commit(progress):
        recorded(progress)
        if still_runs:
            portal.add_lab({**LABS['ends_soon'], 'launch': DEPLOYMENT})
    job_id = _die(portal, monkeypatch, 'Windows Desktop', [
        *begin(1), *creating(2, DESKTOP), (5, 'begin', 'record')], clock, before=commit)
    _take_over(portal)
    job = portal.seen('student', job_id)
    assert (job['state'], job['launch'], job['message']) == ('done', DEPLOYMENT, None)
    assert {step['state'] for step in job['steps']} == {'done'}
    # Nobody saw the start, so it is not called started.
    assert job['hosts'] == [{'name': 'desktop', 'state': 'start_requested'}]


def test_a_launch_that_was_killed_before_anything_was_sent(portal, monkeypatch, clock):
    job_id = _die(portal, monkeypatch, 'Pivot Lab', [(1, 'begin', 'reserve')], clock)
    _take_over(portal)
    job = portal.seen('student', job_id)
    assert job['state'] == 'failed' and job['retry']
    assert [step['state'] for step in job['steps']] == [
        'done', 'failed', 'done', 'skipped', 'skipped', 'skipped', 'skipped']


# Catches a lab called done because records of its deployment exist, which are
# only there to have it removed.
def test_what_is_still_being_removed_is_no_lab(portal, monkeypatch, clock):
    leftover = {**LABS['ends_soon'], 'launch': DEPLOYMENT, 'state': 'being_removed'}
    job_id = _die(portal, monkeypatch, 'Windows Desktop', [*begin(1), *creating(2, DESKTOP)],
                  clock, before=lambda _progress: portal.add_lab(leftover))
    _take_over(portal)
    job = portal.seen('student', job_id)
    assert job['state'] == 'failed' and 'could not be removed yet' in job['message']
    portal.remove(1)
    portal.run(portal.jobs.settle)
    assert 'Nothing is left running' in portal.seen('student', job_id)['message']


# Catches claims that wait for the lease of a dead launch to run out.
def test_the_lease_of_a_dead_launch_is_given_back(portal, monkeypatch, clock):
    def hold(_progress):
        portal.claim(DEPLOYMENT, 9101)
        with portal.app.app_context():
            db.session.add(VMIDReservation(vmid=9101, reservation_id=DEPLOYMENT,
                                           expires_at=coordination.lease_clock() + 900))
            db.session.commit()
    _die(portal, monkeypatch, 'Windows Desktop', begin(1), clock, before=hold)
    _take_over(portal)
    assert portal.run(lambda: VMIDReservation.query.count()) == 0
    assert portal.run(lambda: launch_claims.of_deployment(DEPLOYMENT))


def test_nothing_is_decided_while_the_database_is_away(portal, monkeypatch, clock):
    job_id = _die(portal, monkeypatch, 'Pivot Lab', begin(1), clock)

    def refuse(*_arguments):
        raise ConnectionError('gone away')
    monkeypatch.setattr(lab_jobs, '_verdict', refuse)
    with pytest.raises(ConnectionError):
        portal.run(portal.jobs.take_over)
    assert not portal.jobs.recovered and portal.job(job_id).state == 'running'
    refused = portal.client('staff').post(f'/admin/unsettled/{DEPLOYMENT}/clear')
    example = cases('refusals')['just_started']
    assert (refused.status_code, refused.get_json()) == (example['status'], example['answer'])
    # Reading goes on.
    assert portal.seen('student', job_id)['state'] == 'running'
    assert portal.client('student').get('/api/labs').status_code == 200


def test_the_supervisor_asks_until_it_knows(portal, monkeypatch):
    portal.restart(monkeypatch)
    answers = [ConnectionError('away'), ConnectionError('away'), None]
    waited = []

    def take_over():
        error = answers.pop(0)
        if error:
            raise error
        portal.jobs.recovered = True

    def sleep(seconds):
        waited.append(seconds)
        if portal.jobs.recovered:
            raise Killed()
    monkeypatch.setattr(portal.jobs, 'take_over', take_over)
    monkeypatch.setattr(lab_jobs.time, 'sleep', sleep)
    with pytest.raises(Killed):
        portal.jobs.supervise()
    assert waited == [1, 2, lab_jobs.RETRY_SECONDS]


# ---- Destroys ----------------------------------------------------------------

def _dead_destroy(portal, monkeypatch, numbers, *removed, **options):
    def work(progress):
        for number in removed:
            progress.begin('delete', str(number))
            portal.remove(number)
        raise Killed()
    with monkeypatch.context() as patch:
        patch.setattr(lab_jobs.Progress, 'close', lambda progress, ended: None)
        patch.setattr(lab_jobs.LabJobs, '_store_end_of', lambda jobs, progress: None)
        with pytest.raises(Killed):
            portal.destroy(numbers, work, **options)
    portal.restart(monkeypatch)
    return portal.run(lambda: LabJob.query.one().id)


def test_a_destroy_goes_on_with_the_same_list(portal, monkeypatch):
    numbers = portal.add_lab(LABS['up'])
    job_id = _dead_destroy(portal, monkeypatch, numbers, 1)
    seen = []

    def destroy(job):
        def work(progress):
            # Whoever asks to destroy it again is shown this job.
            assert portal.jobs.running_job('destroy', launch_key=job.launch_key) == job_id
            for number in numbers:
                seen.append(portal.run(lambda: db.session.get(VMRecord, number) is not None))
                progress.begin('delete', str(number))
                portal.remove(number)
                progress.done('delete', str(number))
            return Ended('done')
        return work
    portal.jobs.destroy_work = destroy
    _take_over(portal)
    assert seen == [False, True, True]
    job = portal.seen('student', job_id)
    assert job['state'] == 'done' and {step['state'] for step in job['steps']} == {'done'}
    assert portal.jobs.running_job('destroy', launch_key=LABS['up']['launch']) is None


def test_a_destroy_nobody_could_confirm_ends_with_its_last_record(portal):
    numbers = portal.add_lab(LABS['ends_soon'])

    def no_answer(progress):
        progress.fail('delete', '1', 'unreachable')
        return Ended('unconfirmed', 'unreachable')
    first = portal.destroy(numbers, no_answer)
    portal.run(portal.jobs.settle)
    assert portal.job(first).state == 'unconfirmed'
    # A new try takes its place in the list.
    second = portal.destroy(numbers, no_answer)
    assert [job['id'] for job in portal.get('student', '/api/jobs')['jobs']] == [second]
    portal.remove(*numbers)
    portal.run(portal.jobs.settle)
    job = portal.seen('student', second)
    assert job['state'] == 'done' and job['steps'][0]['state'] == 'done'


# ---- Jobs that never began, and launches that staff close --------------------

def test_a_job_without_a_thread_never_began(portal, clock):
    example = EXAMPLES['failed_not_begun']['job']
    job_id = portal.launch('Windows Desktop', lambda progress: Ended('failed', 'error'),
                           request_key=example['request_key'])
    clock.now = 60.0
    with portal.app.app_context():
        job = db.session.get(LabJob, job_id)
        job.state, job.reason, job.finished_at = 'running', None, None
        for step in job.steps:
            step.state, step.began_after, step.ended_after, step.reason = (
                ('running', 0, None, None) if step.code == 'check' else ('waiting',) + (None,) * 3)
        db.session.commit()
    portal.run(portal.jobs.settle)
    assert portal.job(job_id).state == 'running'  # It may just have been stored.
    with portal.app.app_context():
        LabJob.query.update({'created_at': soon(seconds=-61)})
        db.session.commit()
    portal.run(portal.jobs.settle)
    _like(portal.seen('student', job_id), example, JOB)


def _unconfirmed(portal, clock, example):
    def work(progress):
        _say(progress, [*begin(1), *creating(2, DESKTOP)], clock)
        portal.claim(DEPLOYMENT, 9104, lab='Windows Desktop')
        _say(progress, [(300, 'fail', 'create', DESKTOP, 'unreachable'), (302, 'cleanup'),
                        (304, 'fail', 'cleanup', (None,), 'unreachable')], clock)
        return Ended('failed', 'unreachable')
    return portal.launch('Windows Desktop', work, request_key=example['request_key'])


def test_staff_close_a_launch_that_nobody_can_settle(portal, clock):
    example = EXAMPLES['failed_cleared']['job']
    job_id = _unconfirmed(portal, clock, example)
    assert 'finds out what was created' in portal.seen('student', job_id)['message']
    path = f'/admin/unsettled/{DEPLOYMENT}/clear'
    assert portal.client('student').post(path).status_code == 403
    assert portal.run(lambda: LaunchClaim.query.count()) == 1
    clock.now = 5410.0
    assert portal.client('staff').post(path).get_json() == {'success': True}
    _like(portal.seen('student', job_id), example, JOB)
    assert portal.run(lambda: LaunchClaim.query.count()) == 0
    [alert] = portal.run(lambda: [row.payload for row in AlertOutbox.query])
    assert 'staff closed a launch of student' in alert
    gone, answer = cases('refusals')['clear_gone'], portal.client('staff').post(path)
    assert (answer.status_code, answer.get_json()) == (gone['status'], gone['answer'])


# Catches a machine that is created although staff were told it is not there.
@pytest.mark.parametrize('by', ['thread', 'lease'])
def test_a_launch_in_progress_cannot_be_closed(portal, by):
    example = cases('refusals')['clear_busy']

    def refused():
        answer = portal.client('staff').post(f'/admin/unsettled/{DEPLOYMENT}/clear')
        assert (answer.status_code, answer.get_json()) == (example['status'], example['answer'])
        assert portal.run(lambda: LaunchClaim.query.count()) == 1

    def work(progress):
        progress.deployment(DEPLOYMENT, 'proxmox')
        refused()
        return Ended('failed', 'error')
    portal.claim(DEPLOYMENT, 9101)
    if by == 'thread':
        portal.launch('Pivot Lab', work)
        return
    with portal.app.app_context():
        db.session.add(VMIDReservation(vmid=9101, reservation_id=DEPLOYMENT,
                                       expires_at=coordination.lease_clock() + 900))
        db.session.commit()
    refused()


def test_a_closed_launch_that_was_recorded_after_all_stays_done(portal):
    job_id = portal.launch('Pivot Lab', lambda progress: (
        progress.deployment(DEPLOYMENT, 'proxmox'), recorded(progress))[1])
    portal.claim(DEPLOYMENT, 9101)
    assert portal.client('staff').post(f'/admin/unsettled/{DEPLOYMENT}/clear').status_code == 200
    assert portal.job(job_id).state == 'done'
    check(portal.seen('student', job_id), JOB)
