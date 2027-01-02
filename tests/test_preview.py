"""The preview of the pages (tests/preview): it starts, every example can be looked
at by whom it is for, and it reaches nothing outside. In a process of its own,
because it changes its environment for good."""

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
app = create_preview_app()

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
for login in ('student', 'staff'):
    clients[login] = app.test_client()
    answer = clients[login].post('/auth/login', data={'login_id': login, 'password': login})
    assert answer.get_json()['success']
clock, later = time.time, 0
time.time = lambda: clock() + later
answers = []
for login, method, path, page, *data in json.load(sys.stdin):
    if login == 'wait':
        later += method
        continue
    form, body = (*data, None, None)[:2]
    answer = clients[login].open(path, method=method, data=form, json=body,
                                 headers={'Referer': f'http://localhost{page}'})
    answers.append([answer.status_code,
                    answer.get_json() if answer.is_json else answer.get_data(as_text=True)])
json.dump(answers, sys.stdout)
"""
ROOT = Path(__file__).resolve().parent.parent


def _visit(*requests, folder=ROOT, **environment):
    """The (status, answer) of each (login, method, path, page that asks, form, JSON).
    ('wait', seconds, '', '') lets time pass."""
    done = subprocess.run([sys.executable, '-c', VISIT], input=json.dumps(requests), text=True,
                          capture_output=True, encoding='utf-8', timeout=120, cwd=folder,
                          env={**os.environ, **environment})
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_it_shows_data_without_being_asked_for_an_example():
    jobs, labs, all_jobs, all_labs, offer, machines, game, pages = _visit(
        ('student', 'GET', '/api/jobs', '/labs'),
        ('student', 'GET', '/api/labs?scope=mine', '/labs'),
        ('staff', 'GET', '/api/jobs?scope=all', '/machines'),
        ('staff', 'GET', '/api/labs?scope=all', '/machines'),
        ('student', 'GET', '/templates', '/launch'),
        ('staff', 'GET', '/admin/vms?status=active', '/machines'),
        ('student', 'GET', '/koth/api/state', '/koth'),
        ('student', 'GET', '/labs', '/'))
    check(jobs[1]['jobs'], [JOB])
    check(labs[1]['labs'], [LAB])
    check(all_jobs[1]['jobs'], [STAFF_JOB])
    check(all_labs[1]['labs'], [STAFF_LAB])
    assert jobs[1]['jobs'] and labs[1]['labs'] and all_jobs[1]['unsettled']
    assert offer[1] == case('templates', 'student')['answer']
    assert len(game[1]['teams']) == 3

    # The machines page puts both lists together by the number of the record.
    records = {record['id']: record for record in machines[1]['vms']}
    hosts = [(host, lab) for lab in all_labs[1]['labs'] for host in lab['hosts']]
    assert sorted(records) == sorted(host['staff']['record_id'] for host, _lab in hosts)
    for host, lab in hosts:
        record = records[host['staff']['record_id']]
        assert record['template_name'].endswith(f"{lab['name']}/{host['name']}")
        assert (record['vmid'], record['node']) == (host['staff']['vmid'], host['staff']['node'])
        assert lab['launch'] in (record['deployment_id'], f"record-{record['id']}")
    # The status bar counts in the database what the page lists.
    assert f"{len(labs[1]['labs'])} labs" in pages[1]


def _with_scope(path, example):
    return f'{path}?scope=all' if example['scope'] == 'all' else path


def test_each_example_can_be_looked_at():
    requests, expected = [], []
    for file, part, path in (('jobs', 'job', '/api/jobs'), ('labs', 'lab', '/api/labs')):
        for name, example in cases(file).items():
            requests.append((example['viewer'], 'GET', _with_scope(path, example), f'/labs?case={name}'))
            expected.append((200, file, [example[part]]))
    for name, example in cases('unsettled').items():
        requests.append(('staff', 'GET', '/api/jobs?scope=all', f'/machines?case={name}'))
        expected.append((200, 'unsettled', [example['unsettled']]))
    for file in ('refusals', 'answers'):
        for name, example in cases(file).items():
            for line in example['request']:
                method, path = line.split()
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
    requests += [('student', 'POST', '/create', '/launch?case=launch_accepted_staff'),
                 ('staff', 'POST', '/create', '/launch?case=replacement_offer'),
                 ('staff', 'GET', '/api/jobs', '/labs?case=jobs_all')]
    for request, (status, answer) in zip(requests, _visit(*requests)):
        assert status == 403 and set(answer) == {'success', 'error'}, request


def _follow(login, page, *changes, seconds):
    """The jobs and labs that `login` sees on /labs so long after the changes."""
    requests, waited = [(login, *change, page) if len(change) == 2 else
                        (login, *change[:2], page, change[2]) for change in changes], 0
    for second in seconds:
        requests += [('wait', second - waited, '', ''), (login, 'GET', '/api/jobs', '/labs'),
                     (login, 'GET', '/api/labs', '/labs')]
        waited = second
    answers = _visit(*requests)
    lists = answers[len(changes):]
    return answers[:len(changes)], [
        (jobs[1]['jobs'], labs[1]['labs']) for jobs, labs in zip(lists[::2], lists[1::2])]


@pytest.mark.parametrize('name', [
    name for name, sequence in cases('sequences').items() if 'refusal' not in sequence])
def test_a_change_can_be_followed_to_its_end(name):
    sequence = case('sequences', name)
    accepted = case('answers', sequence['answer'])
    method, path = accepted['request'][0].split()
    [(status, answer)], seen = _follow(
        sequence['viewer'], '/launch', (method, path),
        seconds=[frame['after'] + 1 for frame in sequence['then']])
    assert (status, answer) == (202, accepted['answer'])
    for frame, (jobs, labs) in zip(sequence['then'], seen, strict=True):
        assert jobs == [case('jobs', job)['job'] for job in frame['jobs']]
        assert labs == [case('labs', lab)['lab'] for lab in frame['labs']]
        assert [job['id'] for job in jobs] == [answer['job']['id']]


# Catches a request that only has examples of refusals, and so no answer at all
# when nobody asks for one of them.
def test_every_request_has_an_answer_without_an_example():
    requests = sorted({
        (login, *line.replace('<id>', 'x').replace('<deployment_id>', 'x').split(), '/machines')
        for file in ('refusals', 'answers') for example in cases(file).values()
        for line in example['request'] for login in ('student', 'staff')})
    for request, (status, _answer) in zip(requests, _visit(*requests), strict=True):
        assert status < 500, request
    [(_status, listed)] = _visit(('staff', 'GET', '/admin/vms?status=active', '/machines'))
    [first] = [machine for machine in listed['vms'] if machine['id'] == 1]
    machine = {'machines': [{name: first[name] for name in ('id', 'vmid', 'launch')}], 'minutes': 60}
    [(status, answer)] = _visit(('staff', 'POST', '/admin/bulk-extend', '/machines', None, machine))
    assert status == 200 and answer['extended'] == 1


def test_a_replacement_needs_the_confirmation_of_its_offer():
    offer = case('refusals', 'replacement_offer')['answer']
    form = {'deployment_group': 'Linux Basics'}
    confirmed = {**form, 'replacement_confirmation': offer['replacement_confirmation']}
    answers, seen = _follow(
        'student', '/launch?case=replacement_offer', ('POST', '/create', form),
        ('POST', '/create', {**form, 'replacement_confirmation': 'of another offer'}),
        ('POST', '/create', confirmed), seconds=(1, 9, 21))
    assert answers[0] == [409, offer]
    assert answers[1][0] == 409 and answers[1][1]['replacement_confirmation'] != (
        offer['replacement_confirmation'])
    assert answers[2] == [202, case('answers', 'replacement_accepted')['answer']]
    assert [[job['state'] for job in jobs] for jobs, _labs in seen] == [['running'], ['done'], ['done']]
    assert [len(labs) for _jobs, labs in seen] == [1, 2, 1]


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
