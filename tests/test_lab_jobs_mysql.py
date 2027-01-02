"""Jobs on a live MySQL 8 server, where transactions wait for each other.

Skipped unless KOTH_TEST_MYSQL_URL names a disposable MySQL 8 server account
allowed to create and drop databases. Each test works in its own database.
"""

import faulthandler
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime

import pymysql
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import coordination, create_app, lab_jobs, lab_terminal
from app.config import MYSQL_LIMITS, ProductionConfig
from app.lab_jobs import Ended, NewJob, NotStored, SameRequest, Step
from app.models import (
    LabJob, LabJobStep, LabTerminal, LabTerminalLine, LaunchClaim, User, VMIDReservation, db)
from tests.test_deploy_order_deploy import (  # noqa: F401
    config, deploy, lose_commit_answer, world,
)
from tests.test_lab_job_routes import (
    destroy_dies_half_way, retry_answers_for_the_first_try, sent_delete_outlives_the_process,
    terminal_outlives_the_process,
)
from tests.test_proxmox_launch_claims import site  # noqa: F401
from tests.test_vm_lab_network_migration_mysql import mysql_url  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.getenv('KOTH_TEST_MYSQL_URL'),
    reason='KOTH_TEST_MYSQL_URL not set (needs a disposable MySQL 8 server)')

PEOPLE = 40
NOW = datetime(2027, 1, 1, 10, 0)
KEY = 'abcdef0123456789' * 2


@pytest.fixture
def app(mysql_url):  # noqa: F811
    app = create_app(testing=True, test_config={
        'SQLALCHEMY_DATABASE_URI': mysql_url,
        'SQLALCHEMY_ENGINE_OPTIONS': {
            **ProductionConfig.SQLALCHEMY_ENGINE_OPTIONS, 'connect_args': MYSQL_LIMITS}})
    with app.app_context():
        db.create_all()
        db.session.add_all([User(id=number, login_id=f'student{number:02}', password_hash='none',
                                 session_version=1) for number in range(1, PEOPLE + 1)])
        db.session.commit()
    yield app
    with app.app_context():
        app.extensions['lab_jobs'].engine().dispose()
        db.session.remove()
        db.engine.dispose()


def _new(user_id, **values):
    return NewJob(**{
        'kind': 'launch', 'lab_name': 'Pivot Lab', 'user_id': user_id,
        'owner_name': f'student{user_id:02}', 'steps': [
            Step('check'), Step('reserve'), *(Step('create', f'host{n}') for n in range(5)),
            Step('record')],
        'machines': [{'name': f'host{n}', 'networks': None, 'entry': False, 'state': 'waiting'}
                     for n in range(5)], **values})


# Catches jobs that lock each other out, or a pool so small that steps are lost
# when a whole class launches at the same moment.
def test_mysql_a_class_launches_at_the_same_moment(app, caplog):
    jobs, together = app.extensions['lab_jobs'], threading.Barrier(PEOPLE)
    ids, errors = [], []

    def work(progress):
        together.wait(30)
        progress.begin('reserve')
        progress.deployment(progress.job_id, 'proxmox')
        machines = [threading.Thread(target=create, args=(progress, n)) for n in range(5)]
        for thread in machines:
            thread.start()
        for thread in machines:
            thread.join(60)
        progress.begin('record')
        progress.stage_recorded(db.session)
        db.session.commit()
        progress.done('record')
        return Ended('done')

    def create(progress, number):
        progress.begin('create', f'host{number}')
        progress.done('create', f'host{number}')

    def launch(user_id):
        try:
            with app.app_context():
                ids.append(jobs.start(_new(user_id), work))
        except Exception as error:
            errors.append(error)
    threads = [threading.Thread(target=launch, args=(number + 1,)) for number in range(PEOPLE)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    assert errors == [] and len(ids) == PEOPLE
    with app.app_context():
        jobs.write_changes()
        for job in LabJob.query:
            assert job.state == 'done' and job.launch_key == job.id
            # A start that nobody reported would be called a request.
            assert '"state": "waiting"' not in job.machines
            assert [step.state for step in job.steps if step.code != 'reserve'] == ['done'] * 7
        assert LabJobStep.query.count() == PEOPLE * 8
    assert 'deadlock' not in caplog.text.lower()


# Catches a launch that is called failed because its records were just being
# committed when the next process looked.
def test_mysql_recovery_waits_for_a_commit_that_is_still_written(app, monkeypatch):
    jobs, committing, go_on = app.extensions['lab_jobs'], threading.Event(), threading.Event()
    with app.app_context():
        db.session.add(LabJob(
            id='j' * 32, kind='launch', state='running', lab_name='Pivot Lab', launch_key='d' * 32,
            created_by_user_id=1, owner_name='student01', machines='[]', runner='another one',
            begun_at=0))
        db.session.commit()

    def commit():
        with app.app_context():
            jobs._live.clear()
            progress = lab_jobs.Progress(jobs, 'j' * 32, kind='launch', lines=[], machines=[])
            progress.stage_recorded(db.session)
            committing.set()
            assert go_on.wait(20)
            db.session.commit()

    def take_over():
        with app.app_context():
            jobs.take_over()
    writer, supervisor = threading.Thread(target=commit), threading.Thread(target=take_over)
    writer.start()
    assert committing.wait(20)
    supervisor.start()
    supervisor.join(1)
    assert supervisor.is_alive()
    go_on.set()
    for thread in (writer, supervisor):
        thread.join(20)
    with app.app_context():
        assert db.session.get(LabJob, 'j' * 32).state == 'done'


def test_mysql_the_key_of_a_request_is_compared_exactly(app):
    jobs = app.extensions['lab_jobs']

    def work(progress):
        return Ended('failed', 'no_place')
    with app.app_context():
        first = jobs.start(_new(1, request_key=KEY), work)
        with pytest.raises(SameRequest) as same:
            jobs.start(_new(1, request_key=KEY), work)
        assert same.value.job_id == first
        assert lab_jobs.job_of_request(1, KEY.upper()) is None
        assert lab_jobs.job_of_request(2, KEY) is None
        db.session.add(LabJob(
            id='j' * 32, kind='launch', state='done', lab_name='Pivot Lab', created_by_user_id=1,
            owner_name='student01', machines='[]', runner='r', request_key=KEY))
        with pytest.raises(IntegrityError):
            db.session.commit()


# Catches an error so long that MySQL refuses it again and again, with the job
# running for ever.
def test_mysql_an_error_of_any_length_is_stored(app):
    def work(progress):
        for _ in range(20):
            progress.note('\u20ac' * 30_000)
        return Ended('failed', 'error', '\ud800 first ' + '\u20ac' * 70_000)
    with app.app_context():
        job = db.session.get(LabJob, app.extensions['lab_jobs'].start(_new(1), work))
        assert job.state == 'failed' and 10_000 < len(job.detail.encode()) < 65_536


@contextmanager
def _next_process(app, monkeypatch):
    spawn = app.extensions['lab_job_spawn']
    with monkeypatch.context() as patch:
        patch.setattr(lab_jobs, 'RUNNER', 'the next one')
        lab_jobs.init_app(app, testing=False)
        app.extensions['lab_job_spawn'] = spawn
        yield app.extensions['lab_jobs']


# Catches a destroy that runs after a restart although whoever asked for it was
# told that it could not be started.
def test_mysql_a_destroy_whose_answer_got_lost_never_runs(app, monkeypatch):
    jobs = app.extensions['lab_jobs']

    def destroy(progress):
        pytest.fail('it ran')
    with app.app_context():
        commit, lost = db.engine.dialect.do_commit, []

        def lose(connection):
            commit(connection)
            if not lost:
                lost.append(1)
                raise pymysql.err.OperationalError(2013, 'Lost connection to MySQL server')
        monkeypatch.setattr(db.engine.dialect, 'do_commit', lose)
        with pytest.raises(NotStored):
            jobs.start(_new(1, kind='destroy', launch_key='d' * 32, machines=[
                {'name': 'host0', 'record_id': 1, 'vmid': 101}], steps=[Step('delete', '1')]),
                destroy)
        assert lost and LabJob.query.one().state == 'running'
        jobs.engine().dispose()
        db.session.rollback()
        with _next_process(app, monkeypatch) as jobs:
            jobs.destroy_work = lambda job: destroy
            jobs.take_over()
            assert jobs.recovered
            job = LabJob.query.one()
            assert (job.state, job.reason) == ('failed', 'not_begun')


# Catches a launch that staff close while it works: the sign-in of the request
# has read the database before the launch took its numbers.
def test_mysql_closing_a_launch_sees_what_began_after_the_sign_in(app, monkeypatch):
    from app.routes import labs
    signed_in = labs.get_authenticated_user

    def then_a_launch_begins():
        user = signed_in()
        assert user.login_id == 'student01'
        # So that this transaction has its picture of every table.
        assert VMIDReservation.query.count() == 0
        with db.engine.begin() as conn:
            conn.execute(VMIDReservation.__table__.insert().values(
                vmid=101, reservation_id='d' * 32, expires_at=coordination.lease_clock() + 900))
        with db.engine.begin() as conn:
            conn.execute(LaunchClaim.__table__.insert().values(
                vmid=101, backend='proxmox', deployment_id='d' * 32, request_id='r',
                student_name='student02', template_name='Pivot Lab/web',
                entry='{"vmid": 101, "backend": "proxmox", "student_name": "student02", '
                      '"template_name": "Pivot Lab/web"}', sent_at=0))
        return user
    monkeypatch.setattr(labs, 'get_authenticated_user', then_a_launch_begins)
    with app.app_context():
        User.query.filter_by(id=1).update({'is_admin': True})
        db.session.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user_id=1, session_version=1)
    answer = client.post(f"/admin/unsettled/{'d' * 32}/clear")
    with app.app_context():
        assert LaunchClaim.query.count() == 1
    assert answer.status_code == 409


# ---- Through the routes ---------------------------------------------------------

@pytest.fixture
def clock():
    """The server has a clock of its own."""


# Catches a second copy of a request that is refused although the first one has
# begun: its transaction does not see what was committed after it had started.
def test_mysql_a_copy_of_a_request_finds_the_job_of_the_first(world, monkeypatch):  # noqa: F811
    world.lab(backend='aws')
    clients, pending = [world.user('s'), world.app.test_client()], []
    clients[1].post('/auth/login', data={'login_id': 's', 'password': 'password123'})
    world.app.extensions['lab_job_spawn'] = pending.append
    lookup, first, copy = lab_jobs.job_of_request, [], threading.current_thread()

    def overtaken(*about):
        known = lookup(*about)
        if threading.current_thread() is copy and not first:
            other = threading.Thread(target=lambda: first.append(
                deploy(clients[0], request_key=KEY)), daemon=True)
            other.start()
            other.join(30)
            assert first and first[0][0] == 202
        return known
    monkeypatch.setattr(lab_jobs, 'job_of_request', overtaken)
    status, answer = deploy(clients[1], request_key=KEY)
    assert status == 202 and answer['job']['id'] == first[0][1]['job']['id']
    [work] = pending
    work()
    assert len(world.aws.instances) == 1


# Catches launches and destroys that hold a connection while the provider works,
# so that the pages, which ask every two seconds, wait for one in vain. Whatever
# hangs, the test ends and shows where.
def test_mysql_a_class_launches_watches_and_destroys(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, 'AWS_MAX_VMS', 200)
    world.lab(machines=3)
    world.order('aws')
    clients = [world.user(f's{number:02}') for number in range(PEOPLE)]
    create, at_once = world.aws.create, threading.Barrier(PEOPLE)

    def slow(spec, location, **options):
        time.sleep(1)
        return create(spec, location, **options)
    monkeypatch.setattr(world.aws, 'create', slow)

    def slowly(work):
        def cleanup(number):
            if db.session().in_transaction():
                problems.append(f'{work.__name__} holds a transaction')
            time.sleep(1)
            return work(number)
        return cleanup
    for name in ('cleanup_deployment', 'release_slot'):
        monkeypatch.setattr(world.aws, name, slowly(getattr(world.aws, name)))
    world.app.extensions['lab_job_spawn'] = lambda target: threading.Thread(
        target=target, daemon=True).start()
    jobs, problems, stop = world.app.extensions['lab_jobs'], [], threading.Event()
    writer = threading.Thread(target=_write_until, args=(world.app, jobs, stop), daemon=True)
    writer.start()

    def follow(client, response):
        answer = response.get_json()
        assert response.status_code in (200, 202) and answer['success'], answer
        until, lines = time.monotonic() + 90, []
        while time.monotonic() < until:
            listed = client.get('/api/jobs').get_json()
            # What the page has read is the beginning of what it reads now.
            [box] = listed['terminals']
            assert box['lines'][:len(lines)] == lines
            lines = box['lines']
            [job] = [job for job in listed['jobs'] if job['id'] == answer['job']['id']]
            if job['state'] != 'running':
                assert job['state'] == 'done', job
                assert box['id'] == job['terminal'] and box['ended'] is (job['kind'] == 'destroy')
                return client.get('/api/labs').get_json()['labs']
            # Twice as often as a page does
            time.sleep(1)
        raise AssertionError('the job did not end')

    def one_person(client):
        try:
            at_once.wait(60)
            labs = follow(client, client.post('/create', data={'deployment_group': 'Lab'}))
            assert [len(lab['hosts']) for lab in labs] == [3]
            at_once.wait(120)
            assert follow(client, client.post(
                '/destroy', data={'launch': labs[0]['launch']})) == []
        except Exception as error:
            at_once.abort()
            problems.append(repr(error))
    threads = [threading.Thread(target=one_person, args=(client,), daemon=True)
               for client in clients]
    for thread in threads:
        thread.start()
    until = time.monotonic() + 180
    for thread in threads:
        thread.join(max(0, until - time.monotonic()))
    stop.set()
    writer.join(30)
    if any(thread.is_alive() for thread in (*threads, writer)):
        faulthandler.dump_traceback()
        pytest.fail('something hangs; see the threads above')
    assert problems == []
    assert world.aws.instances == {} and world.records() == []


def _write_until(app, jobs, stop):
    while not stop.wait(0.5):
        with app.app_context():
            jobs.write_changes()


@pytest.mark.parametrize('landed', [True, False])
def test_mysql_a_launch_whose_last_commit_gets_no_answer(world, monkeypatch, landed):  # noqa: F811
    world.lab('Cloud', machines=2, backend='aws')
    client = world.user('s')
    lose_commit_answer(monkeypatch, landed=landed)
    answer = deploy(client, 'Cloud')[1]
    assert (answer['success'], answer['job']['state']) == (
        (True, 'done') if landed else (False, 'failed'))
    assert len(world.aws.instances) == len(world.records()) == (2 if landed else 0)


def test_mysql_a_destroy_goes_on_after_a_restart(site, monkeypatch):  # noqa: F811
    destroy_dies_half_way(site, monkeypatch)


def test_mysql_a_sent_delete_outlives_the_process(world, monkeypatch):  # noqa: F811
    sent_delete_outlives_the_process(world, monkeypatch, loses_right=True)


@pytest.mark.parametrize('restarts', [False, True])
def test_mysql_a_retry_answers_for_the_first_try(world, monkeypatch, restarts):  # noqa: F811
    retry_answers_for_the_first_try(world, monkeypatch, restarts)


# Catches lines that become visible in another order than that of their numbers:
# a page would see one appear in the middle of what it has read.
def test_mysql_everybody_who_writes_into_a_terminal_appends(app):
    with app.app_context():
        db.session.add(LabTerminal(id='b', lab_name='Pivot Lab', owner_name='student01',
                                   created_by_user_id=1, created_at=NOW))
        db.session.commit()
    problems, writing, read = [], threading.Event(), []
    writing.set()

    def write(writer):
        try:
            with app.app_context():
                for number in range(15):
                    with db.engine.begin() as conn:
                        # A snapshot from before the others have written
                        conn.execute(select(LabTerminal.line_count)).scalar()
                        time.sleep(0.01 * (writer % 3))
                        lab_terminal._append(conn, 'b', NOW, [
                            lab_terminal.Line('ok', f'{writer} {number} {part}', 0.0, 'end')
                            for part in range(2)])
                        time.sleep(0.01)
        except Exception as error:
            problems.append(repr(error))

    def watch():
        try:
            while writing.is_set():
                with app.app_context():
                    rows = db.session.execute(select(LabTerminalLine.n, LabTerminalLine.text)
                                              .order_by(LabTerminalLine.n)).all()
                assert rows[:len(read)] == read
                assert [row.n for row in rows] == list(range(1, len(rows) + 1))
                read[:] = rows
        except Exception as error:
            problems.append(repr(error))
    reader = threading.Thread(target=watch)
    writers = [threading.Thread(target=write, args=(number,)) for number in range(6)]
    for thread in (reader, *writers):
        thread.start()
    for thread in writers:
        thread.join(60)
    writing.clear()
    reader.join(20)
    assert problems == [] and len(read) >= 2
    with app.app_context():
        assert db.session.execute(select(LabTerminal.line_count)).scalar() == 180
        assert LabTerminalLine.query.count() == 180


# Two requests that find a lab from before there were terminals
def test_mysql_two_at_once_make_one_box(app):
    together, problems = threading.Barrier(2), []

    def write():
        try:
            with app.app_context(), db.engine.begin() as conn:
                conn.execute(select(LabTerminal.id)).all()
                together.wait(20)
                box = lab_terminal._box_of(
                    conn, 'd' * 32, lab_name='Pivot Lab', owner_name='student01', staff_only=False,
                    owner_group_id=None, created_by_user_id=1, created_at=NOW)
                lab_terminal._append(conn, box, NOW, [lab_terminal.Line('ok', 'x', 0.0, 'end')])
        except Exception as error:
            problems.append(repr(error))
    threads = [threading.Thread(target=write) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert problems == []
    with app.app_context():
        assert [box.line_count for box in LabTerminal.query] == [2]


# The text goes on where the last process left it.
def test_mysql_a_restart_in_the_middle_leaves_the_text_as_it_was(site, monkeypatch):  # noqa: F811
    client = terminal_outlives_the_process(site, monkeypatch)
    [box] = client.get('/api/jobs').get_json()['terminals']
    assert box['ended'] and box['lines'][-1]['text'] == 'Lab is gone'
