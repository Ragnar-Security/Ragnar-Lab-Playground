"""Launching and destroying through the routes, with the work done for real
against pretend providers: what each step says, what a restart in the middle
leads to, and what a request gets that is repeated or comes too late."""

import json
import threading

import pytest
import requests
from sqlalchemy import update

from app import lab_destroy, lab_jobs
from app.models import StudentGroupMember, VMRecord, db
from tests.launches import destroy, job_of, key_of_lab, reason_of
from tests.test_admin_only_groups import _launch_form, _post, portal  # noqa: F401
from tests.test_deploy_order_deploy import clock, deploy, world  # noqa: F401
from tests.test_proxmox_launch_claims import (  # noqa: F401
    Killed, add_lab, guests, records, site,
)

KEY = '0123456789abcdef' * 2


def told(answer):
    """(what, state) of every step that people read."""
    return [(step['text'], step['state']) for step in answer['job']['steps']]


def done(*texts):
    return [(text, 'done') for text in texts]


# ---- What a launch says --------------------------------------------------------

def test_every_step_of_a_launch_on_proxmox_is_told(site):  # noqa: F811
    add_lab(site, count=2)['templates'][1]['mask_ip'] = True
    client = site.user('s')
    status, answer = deploy(client)
    assert (status, answer['job']['state']) == (200, 'done')
    assert told(answer) == done(
        'check the lab', 'reserve a place for 2 machines', 'create lab0 and start it',
        'create lab1 and start it', 'save the lab and start its clock')
    [lab] = client.get('/api/labs').get_json()['labs']
    assert answer['job']['launch'] == lab['launch'] == key_of_lab(site.app, 'Lab')
    with site.app.app_context():
        # As it was at the launch, whatever the catalog says later.
        assert [(record.catalog_name, record.networks, record.address_hidden)
                for record in VMRecord.query.order_by(VMRecord.vmid)] == [
            ('lab0', 'entry,internal', False), ('lab1', 'internal', True)]


def test_the_steps_of_an_ordered_start_are_told(site):  # noqa: F811
    group = add_lab(site, count=2)
    group['templates'][0]['ready'] = {'agent': True}
    group['templates'][1]['start_after'] = ['lab0']
    answer = deploy(site.user('s'))[1]
    assert told(answer) == done(
        'check the lab', 'reserve a place for 2 machines', 'create 2 machines', 'start lab0',
        'wait until lab0 answers', 'start lab1', 'save the lab and start its clock')
    assert [host['state'] for host in answer['job']['hosts']] == ['up', 'started']


# Catches a machine without a name, which the start order calls something else
# than the steps do, ending the launch before it begins.
def test_an_ordered_lab_may_have_a_machine_without_a_name(site):  # noqa: F811
    group = add_lab(site, count=3)
    first, second, nameless = group['templates']
    first['ready'] = {'agent': True}
    second['start_after'] = ['lab0']
    del nameless['name']
    client = site.user('s')
    answer = deploy(client)[1]
    assert told(answer) == done(
        'check the lab', 'reserve a place for 3 machines', 'create 3 machines', 'start lab0',
        'start vm', 'wait until lab0 answers', 'start lab1', 'save the lab and start its clock')
    [lab] = client.get('/api/labs').get_json()['labs']
    assert [host['name'] for host in lab['hosts']] == ['lab0', 'lab1', 'vm']


def test_a_cloud_lab_has_a_network_that_comes_and_goes(world):  # noqa: F811
    world.lab('Cloud', backend='aws')
    client = world.user('s')
    assert told(deploy(client, 'Cloud')[1]) == done(
        'check the lab', 'reserve a place for 1 machine', 'prepare the network',
        'create cloud0 and start it', 'save the lab and start its clock')
    answer = destroy(client, 'Cloud').get_json()
    assert told(answer) == done('delete cloud0', 'remove the network')
    assert world.aws.instances == {} and world.aws.slot_networks == set()


def test_a_failed_create_says_what_was_done_about_it(world):  # noqa: F811
    world.lab('Cloud', backend='aws')
    world.aws.fail_next_create = True
    answer = deploy(world.user('s'), 'Cloud')[1]
    assert told(answer)[3:] == [
        ('create cloud0 and start it', 'failed'),
        ('remove what was created', 'done'), ('save the lab and start its clock', 'skipped')]
    assert answer['error'] == answer['job']['message']
    assert answer['error'].endswith('Nothing is left running, so you can try again.')
    assert answer['job']['retry'] == {'deployment_group': 'Cloud'}


# Catches a step, a reason or an address by which a student could tell which of
# the places took the lab.
@pytest.mark.parametrize('first', ['proxmox', 'aws'])
def test_a_student_is_not_told_which_place_took_the_lab(world, first):  # noqa: F811
    world.lab()
    world.order(first, 'gcp')
    client = world.user('s')
    launched = deploy(client)[1]
    listed = client.get('/api/labs').get_json()['labs']
    described = client.get('/api/vms').get_json()['vms']
    assert told(launched) == done(
        'check the lab', 'reserve a place for 1 machine', 'create lab0 and start it',
        'save the lab and start its clock')
    text = json.dumps([launched, listed, described, destroy(client, 'Lab').get_json()]).lower()
    for word in ('proxmox', 'aws', 'amazon', 'google', 'gcp', 'memory-zone', 'qemu', '"n1"'):
        assert word not in text, word


# ---- The same request again ----------------------------------------------------

def test_a_request_that_is_sent_twice_launches_once(world):  # noqa: F811
    world.lab()
    world.lab('Second')
    client = world.user('s')
    first = deploy(client, request_key=KEY)[1]
    status, again = deploy(client, request_key=KEY)
    assert status == 200 and again['job'] == first['job']
    assert deploy(client, 'Second', request_key=KEY)[0] == 409
    assert deploy(client, request_key='short')[0] == 400
    assert len(world.records()) == 1


@pytest.fixture
def in_threads(world):  # noqa: F811
    """Jobs run in threads of their own, as they do outside of tests."""
    threads = []

    def spawn(target):
        threads.append(threading.Thread(target=world.in_a_thread, args=(target,)))
        threads[-1].start()
    world.app.extensions['lab_job_spawn'] = spawn
    yield lambda: [thread.join(30) for thread in threads]
    for thread in threads:
        thread.join(30)


def test_a_launch_is_answered_while_it_runs(site, in_threads):  # noqa: F811
    add_lab(site)
    client, creating, go_on = site.user('s'), threading.Event(), threading.Event()

    def hold(_vmid):
        creating.set()
        assert go_on.wait(30)
    site.cluster.happens['sent'] = hold
    try:
        status, answer = deploy(client, request_key=KEY)
        assert (status, answer['success'], answer['job']['state']) == (202, True, 'running')
        assert creating.wait(30)
        site.app.extensions['lab_jobs'].write_changes()
        [job] = client.get('/api/jobs').get_json()['jobs']
        assert (job['id'], job['launch']) == (answer['job']['id'], None)
        assert ('create lab0 and start it', 'running') in told({'job': job})
        # Another click, and the same request again.
        status, other = deploy(client)
        assert status == 409 and other['job']['id'] == job['id']
        status, same = deploy(client, request_key=KEY)
        assert status == 202 and same['job']['id'] == job['id']
    finally:
        go_on.set()
    in_threads()
    [job] = client.get('/api/jobs').get_json()['jobs']
    assert job['state'] == 'done' and len(guests(site)) == 1


def test_a_destroy_that_runs_is_found_by_the_next_click(site, in_threads):  # noqa: F811
    add_lab(site)
    client, deleting, go_on = site.user('s'), threading.Event(), threading.Event()
    deploy(client)
    in_threads()

    def hold(_vmid):
        deleting.set()
        assert go_on.wait(30)
    site.cluster.happens['delete'] = hold
    try:
        first = destroy(client, 'Lab')
        assert first.status_code == 202 and deleting.wait(30)
        second = destroy(client, 'Lab')
        assert second.status_code == 202
        assert second.get_json()['job']['id'] == first.get_json()['job']['id']
    finally:
        go_on.set()
    in_threads()
    assert guests(site) == [] and records(site) == []


# ---- While a destroy works -------------------------------------------------------

def fail_deletes(cluster, number, meanwhile=lambda: None):
    """The next `number` deletes get no answer."""
    def lost(_vmid):
        meanwhile()
        if number > 1:
            fail_deletes(cluster, number - 1)
        return requests.ConnectionError('connection reset')
    cluster.happens['delete'] = lost


def test_a_destroy_asks_again_when_it_gets_no_answer(site):  # noqa: F811
    add_lab(site)
    client = site.user('s')
    deploy(client)
    fail_deletes(site.cluster, 3)
    assert destroy(client, 'Lab').get_json()['success']
    assert guests(site) == [] and records(site) == []


def test_a_destroy_that_never_gets_an_answer_keeps_the_lab_listed(site):  # noqa: F811
    add_lab(site)
    client = site.user('s')
    deploy(client)
    fail_deletes(site.cluster, 1 + len(lab_destroy.RETRY_AFTER))
    answer = destroy(client, 'Lab').get_json()
    assert reason_of(site.app, answer) == 'unreachable'
    assert answer['job']['state'] == 'unconfirmed'
    assert len(client.get('/api/labs').get_json()['labs']) == 1
    # And can be destroyed again at once.
    assert destroy(client, 'Lab').get_json()['success']
    assert guests(site) == []


# Catches a retry that still acts on the right the person had at the click.
def test_a_member_who_leaves_between_two_tries_destroys_nothing_more(
        portal, monkeypatch):  # noqa: F811
    vmid = portal.ordinary_record()
    answer, tries = portal.fake.handle, []

    def handle(method, parts, kwargs):
        if method == 'DELETE':
            tries.append(parts)
            with db.engine.begin() as conn:
                conn.execute(update(StudentGroupMember.__table__).where(
                    StudentGroupMember.user_id == portal.ids['member'])
                    .values(group_id=portal.ids['team-b']))
            raise requests.ConnectionError('connection reset')
        return answer(method, parts, kwargs)
    monkeypatch.setattr(portal.fake, 'handle', handle)
    status, _body = _post(portal.client('member'), '/destroy',
                          **_launch_form(portal, 'Ordinary Lab'))
    assert status == 404 and len(tries) == 1
    assert vmid in portal.fake.guests and not portal.record(vmid)['destroyed']
    [job] = portal.client('admin').get('/api/jobs?scope=all').get_json()['jobs']
    assert job['state'] == 'failed'
    assert 'may not change the lab any more' in job['message']
    assert 'member may not change this machine any more' in job['staff']['detail']


# Catches the destroy of a lab that is gone by now reaching the next lab, which
# has its numbers.
def test_a_number_that_is_used_again_is_left_alone(site):  # noqa: F811
    add_lab(site)
    client = site.user('s')
    deploy(client)

    def replaced():
        with db.engine.begin() as conn:
            conn.execute(update(VMRecord.__table__).values(
                deployment_id='e' * 32, student_name='t'))
    fail_deletes(site.cluster, 1, replaced)
    answer = destroy(client, 'Lab').get_json()
    assert answer['success'], answer
    assert len(guests(site)) == 1 and len(records(site)) == 1


# ---- A restart in the middle -------------------------------------------------------

def next_process(app, monkeypatch):
    """Another process starts and has not looked yet what this one left."""
    monkeypatch.setattr(lab_jobs, 'RUNNER', f'{lab_jobs.RUNNER[:-1]}x')
    spawn = app.extensions['lab_job_spawn']
    lab_jobs.init_app(app, testing=False)
    app.extensions['lab_job_spawn'] = spawn
    jobs = app.extensions['lab_jobs']
    jobs.destroy_work = lab_destroy.work_of
    return jobs


def destroy_dies_half_way(site, monkeypatch):  # noqa: F811
    add_lab(site, count=2)
    client = site.user('s')
    deploy(client)
    site.cluster.happens['deleted'] = Killed()
    response = destroy(client, 'Lab')
    assert response.status_code == 202 and site.deaths == [Killed]
    # The first machine is gone, and nobody has told its record.
    assert len(guests(site)) == 1 and len(records(site)) == 2
    jobs = next_process(site.app, monkeypatch)
    refused = destroy(client, 'Lab')
    assert refused.status_code == 503 and refused.get_json()['error'] == lab_jobs.JUST_STARTED
    with site.app.app_context():
        jobs.take_over()
    assert guests(site) == [] and records(site) == []
    [job] = [job for job in client.get('/api/jobs').get_json()['jobs'] if job['kind'] == 'destroy']
    assert (job['id'], job['state']) == (response.get_json()['job']['id'], 'done')
    assert [state for _text, state in told({'job': job})] == ['done', 'done']


def test_a_destroy_goes_on_after_a_restart(site, monkeypatch):  # noqa: F811
    destroy_dies_half_way(site, monkeypatch)


def test_a_bulk_destroy_goes_on_after_a_restart(site, monkeypatch):  # noqa: F811
    add_lab(site)
    deploy(site.user('a'))
    deploy(site.user('b'))
    admin = site.user('root', admin=True)
    with site.app.app_context():
        numbers = [record.id for record in VMRecord.query]
    site.cluster.happens['deleted'] = Killed()
    answer = admin.post('/admin/bulk-destroy', json={'vm_ids': numbers}).get_json()
    jobs = next_process(site.app, monkeypatch)
    with site.app.app_context():
        jobs.take_over()
    assert job_of(site.app, answer).state == 'done'
    assert guests(site) == [] and records(site) == []


@pytest.mark.parametrize('method, path', [
    ('POST', '/create'), ('POST', '/extend'), ('POST', '/destroy'),
    ('POST', '/admin/bulk-destroy'), ('POST', '/admin/bulk-extend'),
    ('POST', f"/admin/unsettled/{'d' * 32}/clear"),
    ('DELETE', '/admin/groups/1'), ('POST', '/admin/groups/yaml/apply'),
    ('POST', '/koth/api/games/1/deploy'), ('POST', '/koth/api/games/1/redeploy'),
    ('POST', '/koth/api/games/1/end'), ('POST', '/koth/api/games/1/cleanup-vms'),
    ('POST', '/koth/api/games/1/force-reset'), ('DELETE', '/koth/api/games/1'),
])
def test_nothing_changes_a_lab_right_after_a_start(portal, method, path):  # noqa: F811
    portal.app.extensions['lab_jobs'].recovered = False
    response = portal.client('admin').open(path, method=method)
    assert (response.status_code, response.get_json()['error']) == (503, lab_jobs.JUST_STARTED)
