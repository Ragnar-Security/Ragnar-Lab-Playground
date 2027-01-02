"""The examples in tests/fixtures/lab_api: each has the agreed shape, every
state has one, and none says something that cannot be true."""

import copy
import importlib
import json
import re
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from app.lab_topology import common_networks, path_of
from tests.lab_api import (
    JOB, LAB, LAB_HOST, OFFER, REFUSAL, STAFF_JOB, STAFF_LAB, STAFF_OFFER, TERMINAL, UNSETTLED,
    case, cases, check, instant)

# Not imported from the preview, which sets up the environment for itself.
CATALOG = Path(__file__).resolve().parent / 'preview' / 'catalog.yaml'

ANSWERS = {
    'jobs': {'success': {True}, 'jobs': [JOB], 'terminals': [TERMINAL]},
    'jobs_all': {'success': {True}, 'jobs': [STAFF_JOB], 'terminals': [TERMINAL],
                 'unsettled': [UNSETTLED]},
    'labs': {'success': {True}, 'labs': [LAB]},
    'labs_all': {'success': {True}, 'labs': [STAFF_LAB]},
    'launch_accepted': {'success': {True}, 'job': JOB},
    'launch_accepted_staff': {'success': {True}, 'job': STAFF_JOB},
    'replacement_accepted': {'success': {True}, 'job': JOB},
    'launch_done_at_once': {'success': {True}, 'job': JOB},
    'destroy_accepted': {'success': {True}, 'job': JOB},
    'destroy_accepted_staff': {'success': {True}, 'job': STAFF_JOB},
    'bulk_destroy_accepted': {'success': {True}, 'job': STAFF_JOB},
    'extended': {'success': {True}, 'output': str, 'extended_count': int, 'new_expiration': instant},
    'hidden': {'success': {True}},
    'cleared': {'success': {True}},
}


def _shape(file, name, example):
    if file == 'jobs':
        return STAFF_JOB if example['viewer'] == 'staff' else JOB
    if file == 'labs':
        return STAFF_LAB if example['scope'] == 'all' else LAB
    if file == 'templates':
        return STAFF_OFFER if example['viewer'] == 'staff' else OFFER
    if file == 'terminals':
        return [TERMINAL]
    return {'refusals': REFUSAL, 'unsettled': UNSETTLED}.get(file) or ANSWERS[name]


def _example(file, example):
    """The part of an example that the portal would send."""
    return example[{'jobs': 'job', 'labs': 'lab', 'unsettled': 'unsettled',
                    'terminals': 'snapshots'}.get(file, 'answer')]


FILES = ('jobs', 'labs', 'templates', 'refusals', 'answers', 'unsettled', 'terminals')
EXAMPLES = [pytest.param(file, name, id=f'{file}-{name}') for file in FILES for name in cases(file)]
JOBS = {name: example['job'] for name, example in cases('jobs').items()}
TERMINALS = {name: example['snapshots'] for name, example in cases('terminals').items()}
LABS = {name: example['lab'] for name, example in cases('labs').items()}


@pytest.mark.parametrize('file, name', EXAMPLES)
def test_each_example_has_the_agreed_shape(file, name):
    example = case(file, name)
    check(_example(file, example), _shape(file, name, example))
    assert example['shows'].endswith('.')
    assert example['viewer'] in ('student', 'staff', 'everyone')
    if file in ('jobs', 'labs', 'terminals'):
        assert example['scope'] in ('mine', 'all')
    if file in ('answers', 'refusals'):
        for request in example['request']:
            assert re.fullmatch(r'(GET|POST) /\S+', request)
        assert example['status'] >= (200 if file == 'answers' else 400) or (
            # Refusals that the portal has always sent with this status.
            example['status'] == 200)


def _objects(value, at=()):
    """Every object inside `value`, with the way to it."""
    if isinstance(value, dict):
        yield at
        for key, part in value.items():
            yield from _objects(part, at + (key,))
    elif isinstance(value, list):
        for index, part in enumerate(value):
            yield from _objects(part, at + (index,))


# The check is what keeps the two sides together, so it has to be able to fail.
@pytest.mark.parametrize('file, name', [
    ('jobs', 'staff_failed'), ('labs', 'all_up'), ('unsettled', 'not_listed'),
    ('terminals', 'failed')])
def test_the_check_rejects_a_missing_and_an_extra_key_anywhere(file, name):
    example = case(file, name)
    value, shape = _example(file, example), _shape(file, name, example)
    tried = 0
    for way in _objects(value):
        for key in [*_at(value, way), None]:
            # Form fields that only staff have may be missing.
            if key in ('deploy_for', 'group_slug'):
                continue
            changed = copy.deepcopy(value)
            if key is None:
                _at(changed, way)['surprise'] = 1
            else:
                del _at(changed, way)[key]
            with pytest.raises(AssertionError):
                check(changed, shape)
            tried += 1
    assert tried > 5


def _at(value, way):
    for key in way:
        value = value[key]
    return value


@pytest.mark.parametrize('change', [
    {'seconds': '72'}, {'seconds': True}, {'terminal': None}, {'state': 'started'}, {'group': 7},
    {'started_at': '2027-01-01T10:00:00'}, {'hosts': {}}, {'path': [{'kind': 'you', 'note': ''}]}])
def test_the_check_rejects_a_wrong_value(change):
    check(JOBS['running_create'], JOB)
    with pytest.raises(AssertionError):
        check({**JOBS['running_create'], **change}, JOB)


# ---- Everything has an example -----------------------------------------------

def test_every_state_has_an_example():
    jobs, labs = list(JOBS.values()), list(LABS.values())
    assert {job['state'] for job in jobs} == JOB['state']
    assert {(job['kind'], job['state']) for job in jobs} == {
        (kind, state) for kind in JOB['kind'] for state in JOB['state']}
    assert {step['state'] for job in jobs for step in job['steps']} == JOB['steps'][0]['state']
    assert {host['state'] for job in jobs for host in job['hosts']} == JOB['hosts'][0]['state']
    assert {lab['state'] for lab in labs} == LAB['state']
    hosts = [host for lab in labs for host in lab['hosts']]
    assert {host['state'] for host in hosts} == LAB_HOST['state']
    assert {notice['kind'] for lab in labs for notice in lab['notices']} == LAB['notices'][0]['kind']
    assert {host['start']['kind'] for host in hosts if host['start']} == {
        'ssh', 'rdp', 'http', 'https', 'custom'}
    assert {host['connect'] and host['connect']['protocol'] for host in hosts} == {
        'ssh', 'rdp', 'http', 'https', 'none', None}


# Every sentence that a student can read as the reason of a step or a job.
def test_every_reason_has_an_example():
    told = json.dumps([JOBS, cases('refusals')])
    for sentence in (
            'all lab capacity is in use right now', 'no answer from the server it runs on',
            'staff have to fix a problem first; they have been told', 'it did not start',
            'it did not become ready in time', 'another lab already uses the same machine names',
            'the portal restarted', 'nothing was changed',
            'the portal does not know yet whether it was saved', 'Staff checked this launch',
            'could not be removed yet; the portal keeps trying',
            'still in use or not answering; the portal removes it later',
            'not the one that was launched, so it was left alone',
            'the portal does not know whether this was finished',
            'an error the portal did not expect'):
        assert sentence in told, sentence


# ---- Nothing in them is false ------------------------------------------------

def _drawn_from(hosts, path):
    router = next((stop['note'] for stop in path if stop['kind'] == 'router'), None)
    return path_of(hosts, router=router, vpn_mode='headscale' if path[0]['note'] else 'none')


@pytest.mark.parametrize('name', LABS)
def test_a_lab_agrees_with_itself(name):
    lab = LABS[name]
    hosts = lab['hosts']
    assert lab['path'] == _drawn_from(hosts, lab['path'])
    assert (lab['seconds_left'] is None) is lab['until_game_ends']
    if lab['can_extend']:
        assert 0 < lab['seconds_left'] < 3600

    bridges = [host['name'] for host in hosts if set(host['networks'] or ()) == {'entry', 'internal'}]
    runs = [host['state'] in ('up', 'no_address') for host in hosts]
    expected = ('unknown' if all(host['state'] == 'unknown' for host in hosts)
                else 'up' if all(runs) else 'partly' if any(runs) else 'off')
    assert lab['state'] in (expected, 'being_removed')
    for host in hosts:
        if host['through'] is not None:
            assert host['networks'] == ['internal'] and host['through'] == bridges[0] and lab['group']
        if host['state'] == 'up':
            assert host['address']
        if host['state'] in ('no_address', 'off', 'broken'):
            assert host['address'] is None
        # No command without an address that somebody can use.
        if host['address'] is None or host['masked']:
            assert host['start'] is None
        elif host['start']:
            assert host['address'] in host['start']['command']
        assert host['masked'] is bool(host['address'] and host['address'].endswith('.xxx'))


@pytest.mark.parametrize('name', JOBS)
def test_a_job_agrees_with_itself(name):
    job = JOBS[name]
    states = [step['state'] for step in job['steps']]
    if job['state'] == 'running':
        assert 'running' in states
    else:
        assert 'waiting' not in states
        # Only the search for what became of a launch goes on after its end.
        assert 'running' not in states or job['state'] == 'unconfirmed'
    assert (job['message'] is None) is (job['state'] in ('running', 'done'))
    for step in job['steps']:
        assert (step['at'] is None) is (step['state'] in ('waiting', 'skipped'))
        assert step['at'] is None or step['at'] <= job['seconds']
        assert step['state'] not in ('failed', 'unknown') or step['reason']
    # Trying again makes no sense while an earlier try is not settled.
    assert job['retry'] is None or (job['kind'], job['state']) == ('launch', 'failed')
    if job['hosts']:
        assert job['kind'] == 'launch' and job['state'] in ('running', 'done')
        assert [host['name'] for host in job['hosts']] == _names_on(job['path'], job['hosts'])
    if job['kind'] == 'launch':
        # Known from the moment the lab is recorded, just before the end.
        assert job['launch'] is not None if job['state'] == 'done' else (
            job['launch'] is None or (job['state'], states[-1]) == ('running', 'running'))


@pytest.mark.parametrize('name', TERMINALS)
def test_a_terminal_only_grows(name):
    before = []
    for box in TERMINALS[name]:
        lines = box['lines']
        assert lines[:len(before)] == before and len(lines) > len(before)
        assert [line['n'] for line in lines] == list(range(1, len(lines) + 1))
        assert lines[0]['kind'] == 'prompt'
        began = None
        for line in lines:
            at = datetime.fromisoformat(line['at'])
            if line['kind'] == 'prompt':
                began = at
            else:
                assert line['who'] is None
            assert line['seconds'] == (at - began).total_seconds()
            assert line['until'] is None or line['kind'] == 'ok'
        assert [line['at'] for line in lines] == sorted(line['at'] for line in lines)
        assert box['ended'] or not box['can_hide']
        before = lines
    first = TERMINALS[name][0]
    assert all((box['id'], box['lab']) == (first['id'], first['lab']) for box in TERMINALS[name])


def test_a_job_and_its_lab_have_the_same_terminal():
    known = {lab['launch']: lab['terminal'] for lab in LABS.values()}
    for job in JOBS.values():
        if job['launch'] in known:
            assert job['terminal'] == known[job['launch']]
        elif job['kind'] == 'launch':
            assert job['terminal'] == job['id']


def _names_on(path, hosts):
    """The hosts of the path, in the order of the catalog."""
    drawn = {host['name'] for stop in path if stop['kind'] == 'hosts' for host in stop['hosts']}
    return [host['name'] for host in hosts if host['name'] in drawn]


def test_machines_from_before_the_column_are_never_a_bridge():
    for name in ('legacy_networks', 'legacy_record', 'all_legacy'):
        lab = LABS[name]
        [stop] = [stop for stop in lab['path'] if stop['kind'] == 'hosts']
        assert stop['network'] is None and stop['joined'] is False
        assert all(host['networks'] is None and host['through'] is None for host in lab['hosts'])
    assert LABS['legacy_record']['launch'].startswith('record-')


# The same lab is in the preview for its owner and for staff.
def test_a_lab_is_the_same_for_its_owner_and_for_staff():
    both = [(mine, LABS[f'all_{mine}' if f'all_{mine}' in LABS else name])
            for mine, name in (('up', 'all_up'), ('ends_soon', ''), ('recon', ''),
                               ('group_through', 'all_group'), ('staff_managed', 'all_managed'),
                               ('long_name', ''), ('hostile_name', ''))]
    for mine, for_staff in both:
        lab = copy.deepcopy(for_staff)
        del lab['staff']
        for host in lab['hosts']:
            del host['staff']
        if mine == 'staff_managed':
            lab['can_destroy'] = False
        assert lab == LABS[mine]


# ---- What a student may read -------------------------------------------------

# Catches an example that teaches a page, or the server, to tell students what
# only staff may know.
def test_nothing_for_students_names_a_machine_of_a_server():
    for file in FILES:
        for name, example in cases(file).items():
            if example['viewer'] == 'staff':
                continue
            told = json.dumps(_example(file, example))
            for secret in (r'vmid', r'\bnode\d', r'"node"', r'"staff"', r'student-\w', r'group-team',
                           r'student0\d', r'HTTPS?Connection', r'"tier"', r'admin_only', r'config_'):
                assert not re.search(secret, told), (file, name, secret)


def test_students_see_no_place_of_a_lab_with_a_deploy_order():
    ordered = {name for name, group in _catalog().items() if 'deploy_order' in group}
    told = [example for file in FILES for example in cases(file).values()
            if example['viewer'] != 'staff'
            and any(lab in json.dumps(_example(file, example)) for lab in ordered)]
    assert len(told) > 8
    for example in told:
        if 'answer' in example and 'deployment_groups' in example['answer']:
            labs = [lab for lab in example['answer']['deployment_groups']
                    if lab['display_name'] in ordered]
        else:
            labs = [value for value in example.values() if isinstance(value, dict)]
        text = json.dumps(labs)
        for place in ('AWS', 'Proxmox', 'Google', 'aws', 'proxmox', 'router',
                      'prepare the network', 'backend'):
            assert place not in text, (example['shows'], place)


# Catches networks that are only right for one of the places.
def test_networks_that_depend_on_the_place_are_not_known():
    service = _catalog()['Linux Service']['templates'][0]
    assert common_networks(service, ['proxmox']) != common_networks(service, ['aws'])
    shown = [LABS['deploy_order_differs'], JOBS['running_deploy_order_differs'],
             *(lab for viewer in ('student', 'staff')
               for lab in case('templates', viewer)['answer']['deployment_groups']
               if lab['display_name'] == 'Linux Service')]
    assert len(shown) == 4
    for lab in shown:
        [stop] = [stop for stop in lab['path'] if stop['kind'] == 'hosts' and stop['network'] is None]
        assert stop['joined'] is False and [host['name'] for host in stop['hosts']] == ['service01']
    # Once it runs, staff see what it has.
    assert LABS['all_deploy_order_differs']['hosts'][0]['networks'] == ['entry']


def _catalog():
    groups = yaml.safe_load(CATALOG.read_text(encoding='utf-8'))['deployment_groups']
    return {group['display_name']: group for group in groups}


# ---- The labs on offer -------------------------------------------------------

@pytest.fixture
def offered(app, monkeypatch):
    """GET /templates for the catalog of the preview, by viewer."""
    from app import template_manager
    from app.models import StudentGroup, StudentGroupMember, User, db

    monkeypatch.setattr(template_manager, 'TEMPLATES_FILE', str(CATALOG))
    for name, value in (('ENABLED_BACKENDS', ('proxmox', 'aws', 'gcp')),
                        ('AWS_REGION', 'us-east-1'), ('AWS_ROUTER_INSTANCE_ID', ''),
                        ('GCP_REGION', 'us-east1'), ('GCP_ROUTER_INSTANCE', 'router'),
                        ('VPN_MODE', 'headscale')):
        monkeypatch.setattr(importlib.import_module('app.config'), name, value)
    monkeypatch.setitem(app.config, 'VPN_MODE', 'headscale')

    def answer(viewer):
        with app.app_context():
            user = User(login_id=viewer, is_admin=viewer == 'staff', session_version=1,
                        password_hash='unused')
            group = StudentGroup(name=f'group-of-{viewer}', display_name='A group')
            db.session.add_all([user, group])
            db.session.flush()
            db.session.add(StudentGroupMember(group_id=group.id, user_id=user.id))
            db.session.commit()
            user_id = user.id
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=user_id, session_version=1)
        return client.get('/templates').get_json()
    return answer


@pytest.mark.parametrize('viewer', ['student', 'staff'])
def test_the_offer_is_what_the_portal_says_about_the_catalog(offered, viewer):
    answer = offered(viewer)
    check(answer, STAFF_OFFER if viewer == 'staff' else OFFER)
    assert answer == case('templates', viewer)['answer']


def test_nobody_reads_the_catalog_without_signing_in(app):
    answer = app.test_client().get('/templates')
    refusal = case('refusals', 'signed_out')
    assert (answer.status_code, answer.get_json()) == (refusal['status'], refusal['answer'])


# Catches the sizes of the first place, which tell a student that it is the first
# one, when the other places do not fit the lab.
def test_an_order_with_one_place_left_says_as_little(offered, monkeypatch):
    monkeypatch.setattr(importlib.import_module('app.config'), 'VPN_MODE', 'external')
    from app.routes import templates
    catalog = {'deploy_order': [{'backend': 'proxmox'}, {'backend': 'aws'}],
               'deployment_groups': [_catalog()['Linux Basics'] | {'display_name': 'One Place'}]}
    del catalog['deployment_groups'][0]['deploy_order']
    monkeypatch.setattr(templates, 'load_template_config', lambda: catalog)
    [lab] = offered('student')['deployment_groups']
    assert lab['runs_on'] is None and lab['templates'][0]['type'] is None
    assert lab['templates'][0]['memory'] is None
