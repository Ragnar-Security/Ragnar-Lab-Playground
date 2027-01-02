"""What the portal tells people who are no administrators, route by route.

Every GET route without a number in its address is in the tables below: a new one
fails test_every_route_is_listed_here until somebody has decided what a student
may read there.
"""

import pytest

from app.lab_jobs import Ended
from app.models import (
    StudentGroup, StudentGroupMember, StudentLabAssignment, User, VMRecord, db)
from tests.lab_api import JOB, LAB, OFFER, TERMINAL, cases, check
from tests.lab_portal import portal, recorded  # noqa: F401

LABS = {name: example['lab'] for name, example in cases('labs').items()}
RAW_ERROR = 'RAW-ERROR https://node1:8006/api2/json'
REAL_ADDRESS = '10.201.4.77'

# A machine of one's own, as the documented API has always shown it
RECORD_KEYS = {
    'id', 'vmid', 'vm_name', 'vm_type', 'node', 'backend', 'provider_id', 'deployment_id',
    'network_slot', 'template_name', 'student_name', 'memory', 'cores', 'storage', 'ip_address',
    'created_at', 'expires_at', 'is_entry_point', 'owner_group_id', 'destroyed', 'destroyed_at',
    'deletion_retry_count', 'deletion_last_attempt_at', 'deletion_alert_sent'}


def _only_known_keys(answer):
    assert set(answer) == {'success', 'count', 'vms'}
    assert all(set(record) == RECORD_KEYS for record in answer['vms'])


JSON_ROUTES = {
    '/api/jobs': lambda answer: check(answer, {
        'success': {True}, 'jobs': [JOB], 'terminals': [TERMINAL]}),
    '/api/labs': lambda answer: check(answer, {'success': {True}, 'labs': [LAB]}),
    '/api/vms': _only_known_keys,
    '/templates': lambda answer: check(answer, OFFER),
}
ADMIN_ROUTES = {
    '/access', '/admin/assignments', '/admin/deploy-order', '/admin/groups', '/admin/koth',
    '/admin/students', '/admin/students/full', '/admin/vms', '/groups', '/koth/api/_diag',
    '/koth/api/games/current', '/machines', '/nodes/resources', '/people', '/settings'}
# Pages, and answers about the account itself or a game (tests/test_koth_*.py)
OTHER_ROUTES = {
    '/', '/auth/check', '/auth/health', '/auth/me', '/koth', '/koth/api/my-team',
    '/koth/api/state', '/labs', '/launch', '/register', '/reset-password',
    '/time-remaining', '/vpn'}
NEVER_ENDING = {'/koth/api/stream'}


def _get_routes(app):
    return {rule.rule for rule in app.url_map.iter_rules()
            if 'GET' in rule.methods and not rule.arguments}


def test_every_route_is_listed_here(app):
    assert _get_routes(app) == (
        set(JSON_ROUTES) | ADMIN_ROUTES | OTHER_ROUTES | NEVER_ENDING)


@pytest.fixture
def world(portal):  # noqa: F811
    """student     owner of a lab with a hidden address, member of team-1
    student02   member of team-1, the only one with access to Team Lab
    student03   somebody else, in team-2
    student04   has left team-1, where he had launched the lab of the group
    staff02     was an administrator, and launched for himself and the group
    """
    def fail(progress):
        return Ended('failed', 'unreachable', RAW_ERROR)
    jobs = {
        'student': portal.launch('Pivot Lab', fail),
        'student02 for the group': portal.launch('Team Lab', fail, starter='student02',
                                                 group='team-1'),
        'staff02 for the group': portal.launch('Staff Demo', fail, starter='staff02',
                                               group='team-1', choice='group', staff_only=True),
        'staff02': portal.launch('Staff Demo', fail, starter='staff02', choice='me',
                                 staff_only=True),
        'student03': portal.launch('Cloud Database', fail, starter='student03')}
    portal.add_lab(LABS['masked'], owner='student', first_id=1)
    portal.add_lab({**LABS['up'], 'launch': 'b' * 32}, owner='student02', first_id=11)
    portal.add_lab({**LABS['ends_soon'], 'launch': 'c' * 32}, owner='student03', first_id=21)
    portal.add_lab({**LABS['staff_managed'], 'group': None, 'name': 'Staff Demo',
                    'launch': 'd' * 32}, owner='staff02', first_id=31)
    with portal.app.app_context():
        team = StudentGroup.query.filter_by(name='team-1').one()
        VMRecord.query.filter_by(id=21).update({
            'owner_group_id': team.id, 'student_name': 'team-1', 'template_name': 'Arcade/desktop',
            'created_by_user_id': portal.user_id('student04'), 'vm_name': 'group-team-1-desktop'})
        User.query.filter_by(login_id='staff02').update({'is_admin': False})
        db.session.add(StudentLabAssignment(
            user_id=portal.user_id('student02'), deployment_group_name='Team Lab'))
        db.session.commit()
    return jobs


# What nobody of them may read anywhere, and what only some may
NOBODY = ('RAW-ERROR', REAL_ADDRESS, 'Staff Demo', 'student-staff02')
HIDDEN = {
    'student': ('Team Lab', 'student02', 'student03', 'student04', 'Cloud Database did', 'b' * 32),
    'student02': ('student03', 'student04', 'student-student-', 'Cloud Database did'),
    'student03': ('Team Lab', 'student02', 'student04', 'Arcade', 'b' * 32, 'c' * 32, 'team-1'),
    'student04': ('Team Lab', 'student02', 'student03', 'Arcade', 'b' * 32, 'c' * 32, 'team-1',
                  'student-student-'),
    'staff02': ('Team Lab', 'student02', 'student03', 'student04', 'Arcade', 'b' * 32, 'c' * 32,
                'd' * 32, 'team-1'),
}


@pytest.mark.parametrize('login', HIDDEN)
def test_what_each_of_them_reads(portal, world, login):  # noqa: F811
    client = portal.client(login)
    for route in sorted(_get_routes(portal.app) - NEVER_ENDING):
        answer = client.get(route)
        text = answer.get_data(as_text=True)
        for secret in (*NOBODY, *HIDDEN[login]):
            assert secret not in text, (route, secret)
        if route in ADMIN_ROUTES:
            assert answer.status_code == 403, route
        elif route in JSON_ROUTES:
            assert answer.status_code == 200
            JSON_ROUTES[route](answer.get_json())
        else:
            assert answer.status_code < 500, route


# So that the test above cannot pass because there is nothing to read.
def test_each_of_them_reads_what_is_theirs(portal, world):  # noqa: F811
    def read(login):
        jobs = {job['id'] for job in portal.get(login, '/api/jobs')['jobs']}
        return ({name for name, job_id in world.items() if job_id in jobs},
                {lab['name'] for lab in portal.get(login, '/api/labs')['labs']})
    assert read('student') == ({'student'}, {'Small Domain', 'Arcade'})
    assert read('student02') == ({'student02 for the group'}, {'Pivot Lab', 'Arcade'})
    assert read('student03') == ({'student03'}, set())
    assert read('student04') == (set(), set())
    assert read('staff02') == (set(), set())
    with portal.app.app_context():
        User.query.filter_by(login_id='staff02').update({'is_admin': True})
        db.session.commit()
    assert read('staff02') == ({'staff02 for the group', 'staff02'}, {'Staff Demo'})


@pytest.mark.parametrize('path', ['/api/vms/{}', '/time-remaining?vm_id={}'])
def test_numbers_that_exist_look_like_those_that_do_not(portal, world, path):  # noqa: F811
    client = portal.client('student')
    assert client.get(path.format(9001)).status_code == 200
    unknown, others = (client.get(path.format(vmid)) for vmid in (9999, 9011))
    assert unknown.status_code == others.status_code == 404
    assert unknown.get_data(as_text=True).replace('9999', '9011') == others.get_data(as_text=True)


def test_a_lab_that_staff_run_is_there_for_its_members_to_use(portal):  # noqa: F811
    portal.add_lab(LABS['staff_managed'], owner='team-1')
    portal.launch('Staff Demo', recorded, starter='staff', group='team-1', staff_only=True)
    [lab] = portal.get('student', '/api/labs')['labs']
    assert lab['managed_by_staff'] and not lab['can_extend'] and not lab['can_destroy']
    assert portal.get('student', '/api/jobs')['jobs'] == []
    with portal.app.app_context():
        StudentGroupMember.query.delete()
        db.session.commit()
    assert portal.get('student', '/api/labs')['labs'] == []


# Catches a VPN key, or the page of one person, that a shared computer or a proxy
# has kept.
def test_answers_about_an_account_are_kept_by_nobody(portal):  # noqa: F811
    client = portal.client('student')
    for answer in (client.get('/auth/me'), client.get('/auth/check'), client.post(
            '/auth/login', data={'login_id': 'student', 'password': 'wrong'})):
        assert answer.headers['Cache-Control'] == 'private, no-store'
