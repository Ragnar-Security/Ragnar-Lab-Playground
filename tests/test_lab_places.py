"""A lab that may run in several places reads the same for a student in each of
them, also if the catalog gives its machines other names, networks, logins or an
order there."""

import copy
import json

import pytest
import yaml

from app import template_manager
from app.lab_jobs import Ended
from app.models import VMRecord, db
from tests.lab_api import JOB, LAB, OFFER, check
from tests.lab_portal import portal, recorded  # noqa: F401

LAB_NAME = 'Two Places'
DEPLOYMENT = 'dca758fd47f2bcd3bbf3f20bbfe2e975'
MACHINE = {'type': 'qemu', 'memory': 1024, 'cores': 1, 'storage': 10,
           'template_locations': {'node1': 7101}}
CLOUD = {'image_id': 'ami-00000000000000001', 'instance_type': 't3.small'}
# On Proxmox everything has another name.
CATALOG = {'deployment_groups': [{
    'display_name': LAB_NAME, 'description': '', 'enabled': True,
    'deploy_order': [{'backend': 'proxmox'}, {'backend': 'aws'}],
    'uptime_minutes': 60, 'extend_time_minutes': 60,
    'templates': [
        {'name': 'web', **MACHINE, 'aws': CLOUD, 'entry_point': True,
         'connect': {'protocol': 'ssh', 'username': 'cloud-user'},
         'proxmox': {'name': 'pve-web', 'connect': {'protocol': 'rdp', 'username': 'pve-user'},
                     'start_here': 'pve-tool {address}'}},
        {'name': 'store', **MACHINE, 'aws': CLOUD, 'entry_point': True,
         'proxmox': {'name': 'pve-store', 'entry_point': False}}]}]}
TELLS = ('pve', 'cloud-user', 'aws', 'AWS', 'roxmox', 'the network', 'answers', 'in time')


def _with_a_start_order():
    """Only Proxmox takes such a lab, and its steps would say so."""
    catalog = copy.deepcopy(CATALOG)
    web, store = catalog['deployment_groups'][0]['templates']
    web['proxmox']['ready'] = {'agent': True}
    store['proxmox']['start_after'] = ['pve-web']
    return catalog


@pytest.fixture
def two_places(portal, monkeypatch, tmp_path):  # noqa: F811
    path = tmp_path / 'catalog.yaml'
    path.write_text(yaml.safe_dump(CATALOG), encoding='utf-8')
    monkeypatch.setattr(template_manager, 'TEMPLATES_FILE', str(path))
    return portal


def _names(backend):
    return ('pve-web', 'pve-store') if backend == 'proxmox' else ('web', 'store')


def _create(progress, backend, until):
    """The same things happen in both places, in the steps that each has."""
    web, store = _names(backend)
    if backend == 'aws':
        progress.plan_for('aws')
    progress.begin('reserve')
    progress.done('reserve')
    progress.deployment(DEPLOYMENT, backend)
    if backend == 'aws':
        progress.begin('network')
        for name in (web, store):
            progress.begin('create', name)
    else:
        progress.begin('create_all')
    if until == 'creating':
        return
    if backend == 'aws':
        if until == 'failed':
            progress.fail('create', web, 'not_started')
            return
        progress.done('create', web)
        progress.done('create', store)
        progress.done('network')
        progress.done('network')
        return
    for _machine in (web, store):
        progress.done('create_all')
    progress.done('start', web)
    if until == 'failed':
        progress.fail('ready', web, 'not_ready')
        return
    progress.done('ready', web)
    progress.done('start', store)


@pytest.mark.parametrize('until', ['creating', 'failed', 'done'])
def test_a_launch_reads_the_same_in_every_place(two_places, monkeypatch, tmp_path, until):
    path = tmp_path / 'with_a_start_order.yaml'
    path.write_text(yaml.safe_dump(_with_a_start_order()), encoding='utf-8')
    monkeypatch.setattr(template_manager, 'TEMPLATES_FILE', str(path))
    told = {}
    for backend in ('proxmox', 'aws'):
        seen = []

        def work(progress, backend=backend, seen=seen):
            _create(progress, backend, until)
            seen.append(two_places.seen('student', progress.job_id))
            if until == 'done':
                return recorded(progress)
            return Ended('failed', 'not_ready' if backend == 'proxmox' else 'not_started')
        job_id = two_places.launch(LAB_NAME, work)
        seen.append(two_places.seen('student', job_id))
        for job in seen:
            check(job, JOB)
            assert not [word for word in TELLS if word in json.dumps(job)]
            for key in ('id', 'terminal', 'started_at', 'seconds'):
                del job[key]
            for step in job['steps']:
                del step['at']
        box = two_places.get('student', '/api/jobs')['terminals'][0]
        assert not [word for word in TELLS if word in json.dumps(box)]
        # How far the other machine was when one failed differs.
        lines = [(line['kind'], line['text']) for line in box['lines']
                 if until != 'failed' or 'store' not in line['text']]
        told[backend] = [seen, lines]
        # Staff see how it is.
        [job] = [job for job in two_places.get('staff', '/api/jobs?scope=all')['jobs']
                 if job['id'] == job_id]
        assert ('pve-web' in json.dumps(job)) is (backend == 'proxmox')
    if until == 'failed':
        # What a place had not begun yet is skipped, and how far it was differs.
        for seen, _lines in told.values():
            for job in seen:
                [store] = [step for step in job['steps'] if 'store' in step['text']]
                assert store['state'] in ('running', 'failed', 'skipped')
                del store['state'], store['reason']
                for host in job['hosts']:
                    del host['state']
    assert told['proxmox'] == told['aws']


def _example(backend):
    def host(name, address):
        return {'name': name, 'networks': ['entry'], 'entry': True, 'state': 'up',
                'address': address, 'masked': False, 'through': None, 'connect': None,
                'start': None}
    web, store = _names(backend)
    return {
        'launch': 'e' * 32, 'name': LAB_NAME, 'group': None, 'state': 'up', 'seconds_left': 7200,
        'until_game_ends': False, 'managed_by_staff': False, 'can_extend': False,
        'can_destroy': True, 'runs_on': None, 'access_note': None, 'notices': [], 'path': [],
        'hosts': [host(web, '10.101.4.20'), host(store, '10.101.4.21')]}


def test_a_lab_reads_the_same_in_every_place_but_for_its_logins(two_places):
    told, number_of_lines = {}, 0
    for backend in ('proxmox', 'aws'):
        numbers = two_places.add_lab(_example(backend), backend=backend, deploy_tier=1)
        [lab] = two_places.get('student', '/api/labs')['labs']
        check(lab, LAB)
        web = lab['hosts'][0]
        # Whoever has the lab needs the login that works.
        if backend == 'proxmox':
            assert web['connect']['username'] == 'pve-user'
            assert web['start']['command'] == 'pve-tool 10.101.4.20'
        else:
            assert web['start']['command'] == 'ssh cloud-user@10.101.4.20'
        del web['connect'], web['start'], lab['seconds_left']
        job_id = two_places.destroy(numbers, lambda progress: Ended('unconfirmed', 'unreachable'))
        job = two_places.seen('student', job_id)
        for key in ('id', 'started_at', 'seconds'):
            del job[key]
        # Its terminal goes on, because it has the same key in both places here.
        two_places.get('student', '/api/labs')
        [box] = two_places.get('student', '/api/jobs')['terminals']
        lines = [(line['kind'], line['text']) for line in box['lines'][number_of_lines:]]
        assert ('ok', 'web has 10.101.4.20') in lines and ('prompt', f'destroy {LAB_NAME}') in lines
        told[backend] = [lab, job, lines]
        assert not [word for word in TELLS if word in json.dumps(told[backend])]
        two_places.remove(*numbers)
        two_places.run(two_places.jobs.settle)
        number_of_lines = len(two_places.get('student', '/api/jobs')['terminals'][0]['lines'])
    assert told['proxmox'] == told['aws']


# Catches the name a machine has in one of the places, once the catalog cannot say
# any more which one it has in all of them.
@pytest.mark.parametrize('catalog', ['empty', 'without the order', 'with other machines'])
@pytest.mark.parametrize('is_recorded', [True, False])
def test_a_lab_that_left_the_catalog_still_reads_the_same(
        two_places, monkeypatch, tmp_path, catalog, is_recorded):
    later = copy.deepcopy(CATALOG)
    [lab] = later['deployment_groups']
    if catalog == 'empty':
        lab['display_name'] = 'Another Lab'
    elif catalog == 'without the order':
        del lab['deploy_order']
    else:
        lab['templates'] = [{**lab['templates'][0], 'name': 'new', 'proxmox': {'name': 'pve-new'}}]
    path = tmp_path / 'later.yaml'
    path.write_text(yaml.safe_dump(later), encoding='utf-8')
    told = {}
    for backend in ('proxmox', 'aws'):
        monkeypatch.setattr(template_manager, 'TEMPLATES_FILE', str(tmp_path / 'catalog.yaml'))
        numbers = two_places.add_lab(_example(backend), backend=backend, deploy_tier=1)
        if is_recorded:
            with two_places.app.app_context():
                for number, name in zip(numbers, ('web', 'store')):
                    db.session.get(VMRecord, number).catalog_name = name
                db.session.commit()
        monkeypatch.setattr(template_manager, 'TEMPLATES_FILE', str(path))
        [shown] = two_places.get('student', '/api/labs')['labs']
        job_id = two_places.destroy(numbers, lambda progress: Ended('unconfirmed', 'unreachable'))
        job = two_places.seen('student', job_id)
        for answer, keys in ((shown, ['seconds_left']), (job, ['id', 'started_at', 'seconds'])):
            for key in keys:
                del answer[key]
        for host in shown['hosts']:
            # The login of a lab that runs may tell the place.
            del host['connect'], host['start']
        told[backend] = [shown, job]
        text = json.dumps(told[backend])
        assert not [word for word in TELLS if word in text]
        names = ['web', 'store'] if is_recorded else ['machine 1', 'machine 2']
        if is_recorded or catalog == 'empty':
            assert [host['name'] for host in shown['hosts']] == names
            assert [step['text'] for step in job['steps']] == [f'delete {name}' for name in names]
        # Staff see what it is called where it runs.
        [for_staff] = two_places.get('staff', '/api/labs?scope=all')['labs']
        assert [host['name'] for host in for_staff['hosts']] == list(_names(backend))
        two_places.remove(*numbers)
        two_places.run(two_places.jobs.settle)
    assert told['proxmox'] == told['aws']


def test_the_offer_does_not_say_what_differs(two_places):
    answer = two_places.get('student', '/templates')
    check(answer, OFFER)
    [lab] = answer['deployment_groups']
    assert [host['name'] for host in lab['hosts']] == ['web', 'store']
    assert [spec['name'] for spec in lab['templates']] == ['web', 'store']
    assert lab['login'] is None and lab['templates'][0]['connect'] is None
    assert lab['hosts'][1] == {'name': 'store', 'networks': None, 'entry': False}
    assert not [word for word in TELLS if word in json.dumps(answer)]


# Catches the name at the provider, which holds the login of its owner.
def test_a_record_from_before_machines_had_names(portal):  # noqa: F811
    [number] = portal.add_lab({**_example('aws'), 'name': 'Old Lab',
                               'hosts': _example('aws')['hosts'][:1]}, backend='proxmox',
                              template_name='Old Lab', vm_name='student-student-web')
    [lab] = portal.get('student', '/api/labs')['labs']
    assert [host['name'] for host in lab['hosts']] == ['machine']
    job_id = portal.destroy([number], lambda progress: Ended('unconfirmed', 'unreachable'))
    assert 'student-student' not in json.dumps([lab, portal.seen('student', job_id)])
