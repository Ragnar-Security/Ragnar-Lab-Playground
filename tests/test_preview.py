"""The preview of the pages (tests/preview): it starts, labs can be launched and
destroyed on its pretend servers, every example can be looked at by whom it is
for, and it reaches nothing outside. In a process of its own, because it changes
its environment for good."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.lab_api import JOB, LAB, STAFF_JOB, STAFF_LAB, case, cases, check

VISIT = """
import json, sys, time
from tests.preview.app import create_preview_app
app = create_preview_app(pace=0)

@app.route('/reach/<path:address>')
def reach(address):
    # Like most of the portal, it goes on when something does not answer.
    import requests
    try:
        requests.get(f'http://{address}', timeout=2)
    except requests.RequestException:
        pass
    return 'went on'

clients = {'nobody': app.test_client()}
for login in ('student', 'staff', 'newcomer'):
    clients[login] = app.test_client()
    answer = clients[login].post('/auth/login', data={'login_id': login, 'password': login})
    assert answer.get_json()['success']
answers = []
for login, method, path, page, *data in json.load(sys.stdin):
    form, body = (*data, None, None)[:2]
    def ask():
        answer = clients[login].open(path, method=method, data=form, json=body,
                                     headers={'Referer': f'http://localhost{page}'})
        return [answer.status_code,
                answer.get_json() if answer.is_json else answer.get_data(as_text=True)]
    answers.append(ask())
    while path == '/api/jobs' and not page and any(
            job['state'] == 'running' for job in answers[-1][1]['jobs']):
        time.sleep(0.05)
        answers[-1] = ask()
json.dump(answers, sys.stdout)
"""
ROOT = Path(__file__).resolve().parent.parent


def _visit(*requests, folder=ROOT, **environment):
    """The (status, answer) of each (login, method, path, page that asks, form, JSON).
    /api/jobs without a page is the answer when no job runs any more."""
    done = subprocess.run([sys.executable, '-c', VISIT], input=json.dumps(requests), text=True,
                          capture_output=True, encoding='utf-8', timeout=120, cwd=folder,
                          env={**os.environ, **environment})
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_it_leaves_nothing_behind(tmp_path):
    done = subprocess.run(
        [sys.executable, '-c', 'from tests.preview import app; app.create_preview_app(pace=0); print(app.DATA)'],
        capture_output=True, text=True, timeout=120, cwd=ROOT, env={**os.environ, 'TMPDIR': str(tmp_path)})
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith(str(tmp_path)) and list(tmp_path.iterdir()) == []


def test_it_shows_the_labs_of_its_people():
    labs, all_jobs, all_labs, offer, machines, game, pages = _visit(
        ('student', 'GET', '/api/labs?scope=mine', '/labs'),
        ('staff', 'GET', '/api/jobs?scope=all', '/machines'),
        ('staff', 'GET', '/api/labs?scope=all', '/machines'),
        ('student', 'GET', '/templates', '/launch'),
        ('staff', 'GET', '/admin/vms?status=active', '/machines'),
        ('student', 'GET', '/koth/api/state', '/koth'),
        ('student', 'GET', '/labs', '/'))
    check(labs[1]['labs'], [LAB])
    check(all_labs[1]['labs'], [STAFF_LAB])
    assert labs[1]['labs'] and all_jobs[1]['unsettled']
    assert offer[1] == case('templates', 'student')['answer']
    assert len(game[1]['teams']) == 3

    # The machines page puts both lists together by the number of the record.
    records = {record['id'] for record in machines[1]['vms']}
    assert records == {host['staff']['record_id'] for lab in all_labs[1]['labs'] for host in lab['hosts']}
    # The status bar counts what the page lists.
    assert f"{len(labs[1]['labs'])} labs" in pages[1]


def _launch(lab):
    """What "newcomer" sees of a launch when it has ended."""
    (status, answer), jobs, labs = _visit(
        ('newcomer', 'POST', '/create', '/launch', {'deployment_group': lab}),
        ('newcomer', 'GET', '/api/jobs', ''), ('newcomer', 'GET', '/api/labs', '/labs'))
    assert status in (200, 202), answer
    [job] = jobs[1]['jobs']
    check(job, JOB)
    return job, labs[1]['labs']


# One lab for each place, and the ones of several places.
@pytest.mark.parametrize('name', ['Pivot Lab', 'Small Domain', 'Active Recon', 'Cloud Database', 'Linux Basics'])
def test_a_lab_really_starts(name):
    job, [lab] = _launch(name)
    assert (job['state'], lab['name'], lab['launch']) == ('done', name, job['launch'])


def test_one_lab_always_fails_and_one_is_not_confirmed():
    job, labs = _launch('Faulty Server')
    assert (job['state'], labs) == ('failed', [])
    assert 'db01 did not start' in job['message'] and job['retry']
    job, labs = _launch('Silent Server')
    assert (job['state'], labs) == ('unconfirmed', [])


def test_a_lab_can_be_destroyed():
    launch = next(lab for lab in cases('labs').values() if lab['lab']['name'] == 'Pivot Lab'
                  and lab['scope'] == 'mine')['lab']['launch']
    accepted, jobs, labs = _visit(
        ('student', 'POST', '/destroy', '/labs', {'launch': launch}),
        ('student', 'GET', '/api/jobs', ''), ('student', 'GET', '/api/labs', '/labs'))
    assert accepted[0] == 202 and [job['state'] for job in jobs[1]['jobs']] == ['done']
    assert launch not in [lab['launch'] for lab in labs[1]['labs']]


def _with_scope(path, example):
    return f'{path}?scope=all' if example['scope'] == 'all' else path


def test_each_example_can_be_looked_at():
    requests, expected = [], []
    for file, part, path in (('jobs', 'job', '/api/jobs'), ('labs', 'lab', '/api/labs')):
        for name, example in cases(file).items():
            requests.append((example['viewer'], 'GET', _with_scope(path, example), f'/labs?case={name}'))
            expected.append((200, file, [example[part]]))
    for name, example in cases('terminals').items():
        for number, terminal in enumerate(example['snapshots'], 1):
            requests.append((example['viewer'], 'GET', '/api/jobs', f'/labs?case={name}.{number}'))
            expected.append((200, 'terminals', [terminal]))
    for name, example in cases('unsettled').items():
        requests.append(('staff', 'GET', '/api/jobs?scope=all', f'/machines?case={name}'))
        expected.append((200, 'unsettled', [example['unsettled']]))
    for name, example in cases('refusals').items():
        for line in example['request']:
            method, path = line.split()
            # The portal itself refuses this one.
            if name == 'staff_only' and method == 'GET':
                continue
            login = ('staff' if example['viewer'] == 'staff' or '/admin/' in path
                     and example['viewer'] == 'everyone' else 'student')
            requests.append((login, method, path, f'/launch?case={name}'))
            expected.append((example['status'], None, example['answer']))
    for request, (status, answer), (wanted_status, part, wanted) in zip(
            requests, _visit(*requests), expected):
        assert status == wanted_status, (request, answer)
        assert (answer if part is None else answer[part]) == wanted, request


# Catches the preview showing a page something that the portal never would.
def test_nobody_gets_an_example_for_somebody_else():
    requests = []
    for file, path in (('jobs', '/api/jobs'), ('labs', '/api/labs'), ('templates', '/templates')):
        for name, example in cases(file).items():
            other = {'staff': 'student', 'student': 'staff'}.get(example['viewer'])
            # Names that staff have another example of.
            if other and not (other == 'staff' and name in cases('unsettled')):
                requests.append((other, 'GET', path, f'/labs?case={name}'))
            if example.get('scope') == 'all':
                requests.append(('staff', 'GET', path, f'/labs?case={name}'))
    for name in ('launched_by_staff', 'labs'):
        login = 'staff' if name == 'launched_by_staff' else 'student'
        requests.append((login, 'GET', '/api/labs?scope=all', f'/machines?case={name}'))
    requests += [('student', 'POST', '/create', '/launch?case=choose_who_for'),
                 ('staff', 'POST', '/create', '/launch?case=replacement_offer')]
    for request, (status, answer) in zip(requests, _visit(*requests)):
        assert status == 403 and set(answer) == {'success', 'error'}, request


# Catches an example that is changed, or a change that the preview makes while it
# shows an example.
def test_nothing_changes_on_a_page_with_an_example():
    launch = case('labs', 'up')['lab']['launch']
    offer = case('refusals', 'replacement_offer')['answer']
    *changes, labs = _visit(
        ('student', 'POST', '/destroy', '/labs?case=up', {'launch': launch}),
        ('student', 'POST', '/create', '/launch?case=replacement_offer',
         {'deployment_group': 'Linux Basics', 'replacement_confirmation': offer['replacement_confirmation']}),
        ('student', 'GET', '/api/labs', '/labs'))
    for status, answer in changes:
        assert (status, answer['error']) == (409, 'This is an example. Nothing was changed.')
    assert launch in [lab['launch'] for lab in labs[1]['labs']]


@pytest.mark.parametrize('login, path, asking, status', [
    ('nobody', '/api/labs', '/labs', 401), ('student', '/api/labs?scope=all', '/machines', 403),
    ('student', '/api/labs', '/labs?case=no-such-example', 404),
    ('staff', '/preview/cases', '/', 200),
    # The page brings its own example of that name.
    ('staff', '/templates', '/settings?case=no-such-example', 200),
    ('staff', '/templates', '/access?case=no-such-example', 200)])
def test_who_gets_an_answer(login, path, asking, status):
    assert _visit((login, 'GET', path, asking))[0][0] == status


# ---- Nothing outside ---------------------------------------------------------

@pytest.fixture
def checkout(tmp_path):
    """The repository as an operator has it, with settings of a real site. The
    addresses belong to nobody."""
    for name in ('app', 'tests', 'templates', 'static', 'scripts'):
        (tmp_path / name).symlink_to(ROOT / name)
    (tmp_path / '.env').write_text('\n'.join((
        'PROXMOX_HOST=192.0.2.10', 'PROXMOX_PASSWORD=from-the-file', 'SITE_NAME=Real Site',
        'SMTP_SERVER=192.0.2.11', 'SMTP_PORT=25', 'ALERT_WEBHOOK_URL=http://192.0.2.12/hook')))
    return tmp_path


def test_settings_of_an_operator_are_ignored(checkout):
    [(_status, page)] = _visit(('staff', 'GET', '/labs', '/'), folder=checkout, SITE_ORG='Real Org')
    assert 'Lab Playground' in page and 'Real Site' not in page and 'Real Org' not in page


# The two buttons that leave the portal without going through its backends, and
# the pages that ask the Proxmox server itself.
def test_what_staff_can_press_stays_inside(checkout):
    alerts, game, nodes, order, labs, machine = _visit(
        ('staff', 'POST', '/admin/test-alerts', '/settings'),
        ('staff', 'GET', '/koth/api/games/current', '/admin/koth'),
        ('staff', 'GET', '/nodes/resources', '/settings'),
        ('staff', 'GET', '/admin/deploy-order', '/settings'),
        ('staff', 'GET', '/api/labs?scope=all', '/settings'),
        ('staff', 'GET', '/api/vms/9001', '/machines'),
        folder=checkout, PROXMOX_HOST='192.0.2.10', ALERT_WEBHOOK_URL='http://192.0.2.12/hook')
    assert alerts[1]['success'] and {channel['status'] for channel in alerts[1]['results'].values()} == {'sent'}
    assert {node['node'] for node in nodes[1]['nodes']} == {'node1', 'node2'}
    assert order[1]['nodes'].keys() == {'node1', 'node2'}
    assert labs[1]['success'] and machine[1]['vm']['ip_addresses'] == ['10.101.4.12']
    game_id = game[1]['game']['id']
    [(status, refreshed)] = _visit(
        ('staff', 'POST', f'/koth/api/games/{game_id}/refresh-ips', '/admin/koth'), folder=checkout)
    assert status == 200 and refreshed['updated'] == 1
    assert all(box['ips'] for box in refreshed['boxes'])


@pytest.mark.parametrize('address', ['192.0.2.10', 'proxmox.example.edu:8006', '127.0.0.1:8006'])
def test_a_connection_to_anywhere_else_is_an_error(address):
    [(status, answer)] = _visit(('staff', 'GET', f'/reach/{address}', '/'))
    assert status == 500 and 'The preview tried to reach' in answer['error']
    assert address.partition(':')[0] in answer['error']
