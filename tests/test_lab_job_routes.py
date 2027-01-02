"""Launching and destroying through the routes, with the work done for real
against pretend providers: what each step says, what a restart in the middle
leads to, and what a request gets that is repeated or comes too late."""

import json
import threading
from datetime import datetime, timedelta

import pytest
import requests
from sqlalchemy import update

from app import lab_destroy, lab_job_view, lab_jobs
from app.backends.base import GUEST_MISMATCH, GUEST_UNKNOWN
from app.models import LabJob, StudentGroup, StudentGroupMember, User, VMRecord, db
from scripts.list_unsettled import unsettled
from tests.launches import chosen, destroy, job_of, key_of_lab, reason_of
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

# Catches a page of the release before, still open after an update, that launches a
# lab and then says that it has been created.
@pytest.mark.parametrize('headers', [
    {'Sec-Fetch-Site': 'same-origin'}, {'Origin': 'http://localhost'}], ids=['fetch', 'origin'])
def test_an_old_page_has_to_be_reloaded_first(world, headers):  # noqa: F811
    world.lab()
    client = world.user('s')

    def launch(**fields):
        answer = client.post('/create', headers=headers, data={'deployment_group': 'Lab', **fields})
        return answer.status_code, answer.get_json()
    status, answer = launch()
    assert status == 409 and answer == {
        'success': False, 'error': 'This page is from before an update. Reload it.'}
    assert world.records() == [] and client.get('/api/jobs').get_json()['jobs'] == []
    assert launch(request_key=KEY)[1]['success'] is True
    assert len(world.records()) == 1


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


# Catches a second copy of a request that is told "you already have a lab",
# because the first one has got it while the second one waited.
def test_a_request_that_is_overtaken_by_its_copy_gets_the_same_job(world, monkeypatch):  # noqa: F811
    world.lab()
    client, lookup, first = world.user('s'), lab_jobs.job_of_request, []

    def overtaken(*about):
        known = lookup(*about)
        if not first:
            first.append(None)
            first[0] = deploy(client, request_key=KEY)[1]
        return known
    monkeypatch.setattr(lab_jobs, 'job_of_request', overtaken)
    status, answer = deploy(client, request_key=KEY)
    assert status == 200 and answer['job']['id'] == first[0]['job']['id']
    assert len(world.records()) == 1


# Catches "it failed" for something that goes on: the person would do it again.
@pytest.mark.parametrize('what', ['launch', 'destroy', 'bulk destroy'])
def test_what_has_begun_is_never_answered_like_a_refusal(world, monkeypatch, what):  # noqa: F811
    world.lab(backend='aws')
    client, admin, begun = world.user('s'), world.user('root', admin=True), []
    if what != 'launch':
        deploy(client)
    with world.app.app_context():
        machines = chosen(world.app, *[record.id for record in VMRecord.query])

    def fail(*_about):
        raise RuntimeError('the database went away')
    world.app.extensions['lab_job_spawn'] = begun.append
    with monkeypatch.context() as patch:
        patch.setattr(lab_job_view, 'answer_for', fail)
        response = {
            'launch': lambda: client.post('/create', data={
                'deployment_group': 'Lab', 'request_key': KEY}),
            'destroy': lambda: destroy(client, 'Lab'),
            'bulk destroy': lambda: admin.post('/admin/bulk-destroy', json=machines)}[what]()
    answer = response.get_json()
    # What static/js/core/api.js calls lost: no reason, and no success either.
    assert response.status_code == 500 and not {'error', 'errors'} & set(answer)
    [work] = begun
    work()
    assert len(world.aws.instances) == (1 if what == 'launch' else 0)
    jobs = admin.get('/api/jobs?scope=all').get_json()['jobs']
    assert jobs[0]['id'] == answer['job_id'] and jobs[0]['state'] == 'done'
    if what == 'launch':
        assert deploy(client, request_key=KEY)[1]['job']['id'] == answer['job_id']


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
    assert status == 500 and len(tries) == 1
    assert vmid in portal.fake.guests and not portal.record(vmid)['destroyed']

    def job():
        [job] = portal.client('admin').get('/api/jobs?scope=all').get_json()['jobs']
        return job
    # The first delete was sent, so the machine was not simply left alone.
    assert job()['state'] == 'unconfirmed' and 'no answer' in job()['message']
    with portal.app.app_context():
        VMRecord.query.filter_by(vmid=vmid).delete()
        db.session.commit()
        portal.app.extensions['lab_jobs'].settle()
    assert job()['state'] == 'done'


# Catches a right that is taken away while the provider is asked about the
# machine, which can take a minute, and is used all the same.
@pytest.mark.parametrize('loses', ['role', 'account', 'group'])
def test_a_right_that_ends_during_the_look_destroys_nothing(
        world, monkeypatch, loses):  # noqa: F811
    world.lab(backend='aws')
    owner, actor = world.user('s'), world.user('t', admin=loses != 'group')
    assert deploy(owner)[1]['success']
    with world.app.app_context():
        [record] = VMRecord.query.all()
        [machine] = chosen(world.app, record.id)['machines']
        if loses == 'group':
            group = StudentGroup(name='team', display_name='Team', entry_vlan_tag=350,
                                 internal_vlan_tag=450)
            db.session.add(group)
            db.session.flush()
            member = User.query.filter_by(login_id='t').one()
            db.session.add(StudentGroupMember(group_id=group.id, user_id=member.id))
            db.session.get(VMRecord, machine['id']).owner_group_id = group.id
            db.session.commit()
    inspect, changes = world.aws.inspect, {
        'role': lambda: User.query.filter_by(login_id='t').update({'is_admin': False}),
        'account': lambda: User.query.filter_by(login_id='t').update({'disabled': True}),
        'group': lambda: StudentGroupMember.query.delete()}

    def slow(ref):
        with world.app.app_context():
            changes[loses]()
            db.session.commit()
        return inspect(ref)
    monkeypatch.setattr(world.aws, 'inspect', slow)
    if loses == 'group':
        actor.post('/destroy', data={'launch': machine['launch']})
    else:
        actor.post('/admin/bulk-destroy', json={'machines': [machine]})
    assert len(world.aws.instances) == len(world.records()) == 1
    with world.app.app_context():
        job = LabJob.query.filter_by(kind='destroy').one()
        assert (job.state, job.reason) == ('failed', 'not_allowed')


# Catches a job that is never settled, and holds up every update of the portal,
# because of a machine about which nothing is uncertain.
@pytest.mark.parametrize('first_goes', [True, False])
def test_a_job_is_settled_when_nothing_is_uncertain(world, monkeypatch, first_goes):  # noqa: F811
    world.lab('Amazon', backend='aws')
    world.lab('Google', backend='gcp')
    admin = world.user('root', admin=True)
    for login, lab in (('s', 'Amazon'), ('t', 'Google')):
        assert deploy(world.user(login), lab)[1]['success']
    monkeypatch.setattr(world.aws, 'inspect', lambda ref: GUEST_UNKNOWN)
    monkeypatch.setattr(world.gcp, 'inspect', lambda ref: GUEST_MISMATCH)
    with world.app.app_context():
        numbers = [record.id for record in VMRecord.query]
    answer = admin.post('/admin/bulk-destroy', json=chosen(world.app, *numbers)).get_json()
    assert answer['job']['state'] == 'unconfirmed'

    def settled(backend):
        with world.app.app_context():
            VMRecord.query.filter_by(backend=backend).delete()
            db.session.commit()
            world.app.extensions['lab_jobs'].settle()
        [job] = admin.get('/api/jobs?scope=all').get_json()['jobs'][:1]
        return job['state'], [step['state'] for step in job['steps']]
    if first_goes:
        assert settled('aws') == ('failed', ['done', 'failed'])
        assert job_of(world.app, answer).reason == 'not_ours'
    else:
        # The one nobody knows about is still listed.
        assert settled('gcp') == ('unconfirmed', ['failed', 'failed'])


# Catches a click of staff on a machine that is gone by now, which reaches the
# one that has its row: SQLite gives the number of a deleted row away again.
@pytest.mark.parametrize('action', ['bulk-destroy', 'bulk-extend'])
def test_a_choice_never_reaches_the_next_machine_in_the_same_row(world, action):  # noqa: F811
    world.lab(backend='aws')
    first, admin = world.user('s'), world.user('root', admin=True)
    assert deploy(first)[1]['success']

    def listed():
        [machine] = admin.get('/admin/vms?status=active').get_json()['vms']
        return machine
    old = listed()
    assert destroy(first, 'Lab').get_json()['success']
    assert deploy(world.user('t'))[1]['success']
    new = listed()
    assert old['id'] == new['id'] and old['launch'] != new['launch']

    def send(machine):
        return admin.post(f'/admin/{action}', json={'machines': [
            {name: machine[name] for name in ('id', 'vmid', 'launch')}]})
    refused = send(old)
    assert refused.status_code == 409 and refused.get_json()['vms'] == [new]
    assert 'Nothing was done' in refused.get_json()['error']
    assert listed() == new and len(world.aws.instances) == 1
    assert send(new).get_json()['success']


@pytest.mark.parametrize('machines', [
    'all', 5, [5], [{}], [{'id': 1, 'vmid': 100}], [{'id': '1', 'vmid': 100, 'launch': 'x'}],
    [{'id': [1], 'vmid': 100, 'launch': 'x'}]])
def test_a_choice_that_names_no_machines_is_refused(world, machines):  # noqa: F811
    admin = world.user('root', admin=True)
    for action in ('bulk-destroy', 'bulk-extend'):
        assert admin.post(f'/admin/{action}', json={'machines': machines}).status_code == 400


# Catches a class that destroys its labs and holds all connections to the
# database while a provider removes the networks.
@pytest.mark.parametrize('launch_fails', [False, True])
def test_no_transaction_is_open_while_a_provider_works(
        world, monkeypatch, launch_fails):  # noqa: F811
    world.lab()
    world.order('aws')
    client, held = world.user('s'), []

    def watch(name):
        work = getattr(world.aws, name)

        def watched(*arguments):
            held.append((name, db.session().in_transaction()))
            return work(*arguments)
        monkeypatch.setattr(world.aws, name, watched)
    for name in ('destroy', 'cleanup_deployment', 'release_slot'):
        watch(name)
    # A machine is created in a thread without a session, for the one of the job.
    with world.app.app_context():
        pool = db.engine.pool
    create = world.aws.create

    def watched_create(*arguments, **options):
        held.append(('create', pool.checkedout() > 0))
        return create(*arguments, **options)
    monkeypatch.setattr(world.aws, 'create', watched_create)
    world.aws.fail_create_after_launch = launch_fails
    assert deploy(client)[1]['success'] is not launch_fails
    if not launch_fails:
        assert destroy(client, 'Lab').get_json()['success']
    assert {name for name, _is_open in held} == {
        'create', 'destroy', 'cleanup_deployment', 'release_slot'}
    assert not any(is_open for _name, is_open in held), held


# What is left of a launch that failed is nobody's business but the staff's: the
# lab may be hidden from the other members of the group.
@pytest.mark.parametrize('login', ['owner', 'mate'])
def test_students_never_see_what_a_failed_launch_has_left(world, login):  # noqa: F811
    clients = {name: world.user(name) for name in ('owner', 'mate')}
    admin = world.user('root', admin=True)
    with world.app.app_context():
        group = StudentGroup(name='team', display_name='Team', entry_vlan_tag=350,
                             internal_vlan_tag=450)
        db.session.add(group)
        db.session.flush()
        people = {user.login_id: user.id for user in User.query}
        db.session.add_all([StudentGroupMember(group_id=group.id, user_id=people[name])
                            for name in clients])
        for vmid, owner_group in ((701, None), (702, group.id)):
            db.session.add(VMRecord(
                vmid=vmid, vm_name='student-owner-x', vm_type='qemu', node='n1',
                template_name='failed-deploy-leftover/Hidden Lab/x', student_name='owner',
                created_by_user_id=people['owner'], owner_group_id=owner_group,
                expires_at=datetime.now() + timedelta(hours=1)))
        db.session.commit()
    client = clients[login]
    for active in ('true', 'false'):
        assert client.get(f'/api/vms?active={active}').get_json()['vms'] == []
    for path in ('/api/vms/{}', '/time-remaining?vm_id={}'):
        unknown = client.get(path.format(799))
        for vmid in (701, 702):
            answer = client.get(path.format(vmid))
            assert answer.status_code == unknown.status_code == 404
            assert answer.get_data(as_text=True) == unknown.get_data(as_text=True).replace(
                '799', str(vmid))
    assert len(admin.get('/api/vms').get_json()['vms']) == 2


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


def terminal_outlives_the_process(site, monkeypatch):  # noqa: F811
    add_lab(site, count=2)
    client = site.user('s')

    def lines():
        [box] = client.get('/api/jobs').get_json()['terminals']
        return box['lines']
    deploy(client)
    launched = lines()
    assert launched[0]['text'] == 'launch Lab' and launched[-1]['text'] == 'Lab runs'
    site.cluster.happens['deleted'] = Killed()
    destroy(client, 'Lab')
    half_way = lines()
    jobs = next_process(site.app, monkeypatch)
    assert lines() == half_way
    with site.app.app_context():
        jobs.take_over()
    done = lines()
    assert half_way[:len(launched)] == launched and done[:len(half_way)] == half_way
    assert [line['text'] for line in done[len(launched):]] == [
        'destroy Lab', 'deleted lab0', 'deleted lab1', 'Lab is gone']
    return client


def test_the_terminal_goes_on_after_a_restart(site, monkeypatch):  # noqa: F811
    terminal_outlives_the_process(site, monkeypatch)


def test_a_bulk_destroy_goes_on_after_a_restart(site, monkeypatch):  # noqa: F811
    add_lab(site)
    deploy(site.user('a'))
    deploy(site.user('b'))
    admin = site.user('root', admin=True)
    with site.app.app_context():
        numbers = [record.id for record in VMRecord.query]
    site.cluster.happens['deleted'] = Killed()
    answer = admin.post('/admin/bulk-destroy', json=chosen(site.app, *numbers)).get_json()
    jobs = next_process(site.app, monkeypatch)
    with site.app.app_context():
        jobs.take_over()
    assert job_of(site.app, answer).state == 'done'
    assert guests(site) == [] and records(site) == []


def _change_account(world, login, **values):
    with world.app.app_context():
        User.query.filter_by(login_id=login).update(values)
        db.session.commit()


def _open_destroys(world):
    """What holds up an update of the portal and a term changeover."""
    with world.app.app_context():
        with db.engine.connect() as conn:
            lines = unsettled(conn)
        jobs = LabJob.query.filter_by(kind='destroy', state='unconfirmed').all()
        assert len(lines) == len(jobs)
        return [job.id for job in jobs]


def _record_goes(world, *vmids):
    """As when the expiry pass has proved that the machines are gone."""
    with world.app.app_context():
        VMRecord.query.filter(VMRecord.vmid.in_(vmids)).delete()
        db.session.commit()
        world.app.extensions['lab_jobs'].settle()


def sent_delete_outlives_the_process(world, monkeypatch, loses_right):  # noqa: F811
    world.lab(backend='aws', machines=2)
    client = world.user('s')
    assert deploy(client)[1]['success']
    first, second = sorted(world.aws.instances)
    sent, real = [], world.aws.destroy

    def killed(ref, _policy):
        sent.append(ref.vmid)
        raise Killed()
    monkeypatch.setattr(world.aws, 'destroy', killed)
    answer = destroy(client, 'Lab')
    assert answer.status_code == 202 and sent == [first]
    if loses_right:
        _change_account(world, 's', disabled=True)
    monkeypatch.setattr(world.aws, 'destroy', real)
    jobs = next_process(world.app, monkeypatch)
    with world.app.app_context():
        jobs.take_over()
    job_id = answer.get_json()['job']['id']
    if not loses_right:
        assert _open_destroys(world) == [] and world.records() == []
        return
    assert set(world.aws.instances) == {first, second}
    assert _open_destroys(world) == [job_id]
    with world.app.app_context():
        job = db.session.get(LabJob, job_id)
        # The second one was never touched, and that is known.
        assert job.reason == 'not_known'
        assert [step.reason for step in job.steps if step.code == 'delete'] == [
            'not_known', 'not_allowed']
    _record_goes(world, first)
    assert _open_destroys(world) == []
    with world.app.app_context():
        job = db.session.get(LabJob, job_id)
        assert (job.state, job.reason) == ('failed', 'not_allowed')


# Catches "you may not change this" for a machine whose delete the last process had
# sent: nothing would hold up an update while the provider may still be at it.
@pytest.mark.parametrize('loses_right', [True, False])
def test_a_sent_delete_outlives_the_process(world, monkeypatch, loses_right):  # noqa: F811
    sent_delete_outlives_the_process(world, monkeypatch, loses_right)


def retry_answers_for_the_first_try(world, monkeypatch, restarts):  # noqa: F811
    world.lab(backend='aws', machines=2)
    client, admin = world.user('s'), world.user('root', admin=True)
    assert deploy(client)[1]['success']
    vmids = sorted(world.aws.instances)

    def no_answer(_ref, _policy):
        raise requests.ConnectionError('connection reset')
    with monkeypatch.context() as patch:
        patch.setattr(world.aws, 'destroy', no_answer)
        first = destroy(client, 'Lab').get_json()['job']
    assert first['state'] == 'unconfirmed'
    inspect = world.aws.inspect

    def while_the_right_ends(ref):
        _change_account(world, 's', disabled=True)
        if restarts:
            raise Killed()
        return inspect(ref)
    with monkeypatch.context() as patch:
        patch.setattr(world.aws, 'inspect', while_the_right_ends)
        destroy(client, 'Lab')
    if restarts:
        jobs = next_process(world.app, monkeypatch)
        with world.app.app_context():
            jobs.take_over()
    assert set(world.aws.instances) == set(vmids)
    [second] = _open_destroys(world)
    assert second != first['id']
    # The list has one entry for the lab, not one for each try.
    listed = [job for job in admin.get('/api/jobs?scope=all').get_json()['jobs']
              if job['kind'] == 'destroy']
    assert [(job['id'], job['state']) for job in listed] == [(second, 'unconfirmed')]
    assert 'could not confirm' in listed[0]['message']
    # Both deletes of the first try were sent, so both have to be accounted for.
    _record_goes(world, vmids[0])
    assert _open_destroys(world) == [second]
    _record_goes(world, vmids[1])
    assert _open_destroys(world) == []
    with world.app.app_context():
        assert db.session.get(LabJob, second).state == 'done'


# Catches a second try that ends the first one by beginning, and then does nothing:
# nobody would look after the deletes of the first any more.
@pytest.mark.parametrize('restarts', [False, True])
def test_a_retry_answers_for_the_first_try(world, monkeypatch, restarts):  # noqa: F811
    retry_answers_for_the_first_try(world, monkeypatch, restarts)


# Catches a mark that is lost with the answer to the commit that has passed it on.
def test_a_retry_whose_start_gets_no_answer_keeps_the_mark(world, monkeypatch):  # noqa: F811
    world.lab(backend='aws')
    client = world.user('s')
    assert deploy(client)[1]['success']

    def no_answer(_ref, _policy):
        raise requests.ConnectionError('connection reset')
    monkeypatch.setattr(world.aws, 'destroy', no_answer)
    assert destroy(client, 'Lab').get_json()['job']['state'] == 'unconfirmed'
    begun, lost = [], []
    world.app.extensions['lab_job_spawn'] = begun.append
    assert destroy(client, 'Lab').status_code == 202
    with world.app.app_context():
        dialect = db.engine.dialect
    commit = dialect.do_commit

    def lose(connection):
        commit(connection)
        if not lost:
            lost.append(1)
            raise OSError('the server has gone away')
    _change_account(world, 's', disabled=True)
    with monkeypatch.context() as patch:
        patch.setattr(dialect, 'do_commit', lose)
        begun.pop()()
    assert lost and len(_open_destroys(world)) == 1


# Catches a delete of which the next process would not know.
def test_a_delete_that_cannot_be_noted_is_not_sent(world, monkeypatch):  # noqa: F811
    world.lab(backend='aws')
    client = world.user('s')
    assert deploy(client)[1]['success']

    def away(*_about):
        raise OSError('the server has gone away')
    with monkeypatch.context() as patch:
        patch.setattr(lab_jobs.Progress, '_mark_sent', away)
        patch.setattr(lab_jobs.Progress, '_take_over_unconfirmed', lambda *_about: set())
        patch.setattr(lab_jobs.Progress, 'begin_work', lambda progress: None)
        answer = destroy(client, 'Lab').get_json()
    assert not answer['success'] and len(world.aws.instances) == 1
    assert world.aws.destroyed == {}
    assert destroy(client, 'Lab').get_json()['success']


@pytest.mark.parametrize('method, path', [
    ('POST', '/create'), ('POST', '/extend'), ('POST', '/destroy'),
    ('POST', '/admin/bulk-destroy'), ('POST', '/admin/bulk-extend'),
    ('POST', f"/admin/unsettled/{'d' * 32}/clear"),
    ('DELETE', '/admin/groups/1'), ('POST', '/admin/groups/yaml/apply'),
    ('POST', '/koth/api/games'), ('POST', '/koth/api/games/1/deploy'), ('POST', '/koth/api/games/1/redeploy'),
    ('POST', '/koth/api/games/1/end'), ('POST', '/koth/api/games/1/cleanup-vms'),
    ('POST', '/koth/api/games/1/force-reset'), ('DELETE', '/koth/api/games/1'),
])
def test_nothing_changes_a_lab_right_after_a_start(portal, method, path):  # noqa: F811
    portal.app.extensions['lab_jobs'].recovered = False
    response = portal.client('admin').open(path, method=method)
    assert (response.status_code, response.get_json()['error']) == (503, lab_jobs.JUST_STARTED)
