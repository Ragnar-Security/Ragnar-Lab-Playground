"""Jobs on a live MySQL 8 server, where transactions wait for each other.

Skipped unless KOTH_TEST_MYSQL_URL names a disposable MySQL 8 server account
allowed to create and drop databases. Each test works in its own database.
"""

import os
import threading

import pytest
from sqlalchemy.exc import IntegrityError

from app import create_app, lab_jobs
from app.lab_jobs import Ended, NewJob, SameRequest, Step
from app.models import LabJob, LabJobStep, User, db
from tests.test_vm_lab_network_migration_mysql import mysql_url  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.getenv('KOTH_TEST_MYSQL_URL'),
    reason='KOTH_TEST_MYSQL_URL not set (needs a disposable MySQL 8 server)')

PEOPLE = 40
KEY = 'abcdef0123456789' * 2


@pytest.fixture
def app(mysql_url):  # noqa: F811
    app = create_app(testing=True, test_config={
        'SQLALCHEMY_DATABASE_URI': mysql_url,
        'SQLALCHEMY_ENGINE_OPTIONS': {'pool_size': 50, 'max_overflow': 20}})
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
            created_by_user_id=1, owner_name='student01', machines='[]', runner='another one'))
        db.session.commit()

    def commit():
        with app.app_context():
            jobs._live.clear()
            progress = lab_jobs.Progress(jobs, 'j' * 32, kind='launch', created_at=None, lines=[],
                                         machines=[])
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
