"""The preview of the pages (tests/preview): it starts, and every example can be
looked at. In a process of its own, because it sets up its own environment."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.lab_api import JOB, LAB, STAFF_JOB, STAFF_LAB, case, cases, check

VISIT = """
import json, sys
from tests.preview.app import create_preview_app
clients = {}
app = create_preview_app()
for login in ('student', 'staff'):
    clients[login] = app.test_client()
    assert clients[login].post('/auth/login', data={'login_id': login, 'password': login}).get_json()['success']
clients['nobody'] = app.test_client()
answers = []
for login, method, path, page in json.load(sys.stdin):
    answer = clients[login].open(path, method=method, headers={'Referer': f'http://localhost{page}'})
    answers.append([answer.status_code, answer.get_json() if answer.is_json else answer.get_data(as_text=True)])
json.dump(answers, sys.stdout)
"""


def _visit(*requests):
    """The (status, answer) of each (login, method, path, page that asks)."""
    done = subprocess.run([sys.executable, '-c', VISIT], input=json.dumps(requests), text=True,
                          capture_output=True, encoding='utf-8', timeout=120,
                          cwd=Path(__file__).resolve().parent.parent)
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


def test_each_example_can_be_looked_at():
    requests, expected = [], []
    for file, part, path in (('jobs', 'job', '/api/jobs'), ('labs', 'lab', '/api/labs')):
        for name, example in cases(file).items():
            requests.append((example['viewer'], 'GET', path, f'/labs?case={name}'))
            expected.append([200, {'success': True, file: [example[part]]}])
    for file in ('refusals', 'answers'):
        for name, example in cases(file).items():
            for line in example['request']:
                method, path = line.split()
                requests.append((example['viewer'], method, path, f'/launch?case={name}'))
                expected.append([example['status'], example['answer']])
    answers = _visit(*requests)
    for request, answer, wanted in zip(requests, answers, expected):
        assert answer == wanted, request


@pytest.mark.parametrize('login, path, status', [
    ('nobody', '/api/labs', 401), ('student', '/api/labs?scope=all', 403),
    ('student', '/api/labs?case=no-such-example', 404), ('staff', '/preview/cases', 200)])
def test_who_gets_an_answer(login, path, status):
    assert _visit((login, 'GET', path, '/'))[0][0] == status
