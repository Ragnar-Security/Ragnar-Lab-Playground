"""An administrator launches a group-mode lab just for themselves.

The lab runs on the administrator's own networks as an individual lab. A
staff-only lab launched this way keeps its staff bit, and no account that is
not an administrator's ever sees or reaches it, the former administrator's
own included.
"""

import threading
from datetime import datetime, timedelta

import pytest
from sqlalchemy import update

from app.models import (
    NodeMemoryReservation, StudentGroupMember, StudentWhitelist, User, VMIDReservation,
    VMRecord, db,
)
from app.routes.vm_creation import (
    ACCOUNT_CHANGED, CHOICE_IS_STAFF_ONLY, CHOOSE_GROUP, CHOOSE_ONE, CHOOSE_WHO_FOR,
    LAB_CHANGED, NEEDS_GROUP, NETWORKS_OF_ANOTHER, NO_OWN_NETWORKS, STAFF_LAB_RUNNING,
)
from app.template_manager import validate_template_config
from tests.backends.fake_backend import registered_fake_backend
from tests.backends.test_lifecycle_dispatch import run_one_expiry_pass
from tests.launches import job_of, key_of_lab, reason_of
from tests.test_admin_only_groups import (  # noqa: F401  (portal is a fixture)
    LAUNCH_GONE, NOT_AVAILABLE, _listed_labs, _lock_with, _post,
    catalog, machine, ordinary_lab, portal, solo_lab, staff_lab,
)
from tests.test_deploy_order_deploy import clock, deploy, world  # noqa: F401  (fixtures)


def _launch(portal, lab='Staff Lab', login='admin', **form):
    return _post(portal.client(login), '/create', deployment_group=lab,
                 **(form or {'deploy_for': 'me'}))


def _launch_plainly(portal, lab, login):
    """What the form sends for a student, and for every individual lab."""
    return _post(portal.client(login), '/create', deployment_group=lab)


def _live(portal, **filters):
    with portal.app.app_context():
        return [{'vmid': r.vmid, 'name': r.vm_name, 'owner': r.student_name,
                 'group': r.owner_group_id, 'staff': r.staff_managed,
                 'creator': r.created_by_user_id, 'expires_at': r.expires_at}
                for r in VMRecord.query.filter_by(destroyed=False, **filters)
                .order_by(VMRecord.id)]


def _own_launch(portal, lab='Staff Lab'):
    return {'launch': key_of_lab(portal.app, lab, 'admin', in_group=False)}


def _demote(portal, login='admin'):
    """Another administrator takes the role away on the Students page."""
    with portal.app.app_context():
        other = User(login_id='other-admin', is_admin=True, session_version=1)
        other.set_password('Correct-Horse-9')
        db.session.add(other)
        db.session.commit()
        portal.ids['other-admin'] = other.id
    answer = portal.client('other-admin').put(
        f'/admin/students/{portal.ids[login]}', json={'is_admin': False})
    assert answer.get_json()['success'] is True


# --- what a launch makes ---------------------------------------------------------

@pytest.mark.parametrize('lab,machine_name,staff', [
    ('Staff Lab', 'target', True), ('Ordinary Lab', 'entry', False)])
def test_the_lab_runs_on_the_administrators_own_networks(
        portal, lab, machine_name, staff):  # noqa: F811
    status, body = _launch(portal, lab)

    assert status == 200 and body['success'] is True, body
    [record] = _live(portal)
    assert record['name'] == f'student-admin-{machine_name}'
    assert (record['owner'], record['creator']) == ('admin', portal.ids['admin'])
    assert (record['group'], record['staff']) == (None, staff)
    # uptime_minutes of the lab.
    assert record['expires_at'] <= datetime.now() + timedelta(minutes=60)
    assert 'tag=103' in portal.fake.guests[record['vmid']]['config']['net0']


# Catches a cloud lab landing on another owner's network slot.
def test_a_cloud_lab_uses_the_administrators_own_slot(portal):  # noqa: F811
    block = {'image': 'projects/example/global/images/lab', 'machine_type': 'e2-medium'}
    portal.set_catalog(catalog(staff_lab(
        machines=[{'name': 'target', 'entry_point': True, 'gcp': block}], backend='gcp')))

    with registered_fake_backend('gcp') as cloud:
        status, body = _launch(portal)
        assert status == 200 and body['success'] is True, body
        [record] = _live(portal, backend='gcp')
        assert cloud.slot_networks == {103}
        assert (record['group'], record['staff']) == (None, True)
        assert _listed_labs(portal.client('member')) == {}


# --- the choice --------------------------------------------------------------------

# Catches a lab landing somewhere the administrator never said.
@pytest.mark.parametrize('form,error', [
    ({'deploy_for': ''}, CHOOSE_WHO_FOR),
    ({'deploy_for': 'everyone'}, CHOOSE_WHO_FOR),
    ({'deploy_for': 'everyone', 'group_slug': 'team-a'}, CHOOSE_WHO_FOR),
    ({'deploy_for': 'group'}, CHOOSE_GROUP),
    ({'deploy_for': 'me', 'group_slug': 'team-a'}, CHOOSE_ONE),
])
@pytest.mark.parametrize('lab', ['Staff Lab', 'Ordinary Lab'])
def test_a_launch_without_one_clear_choice_is_refused(portal, lab, form, error):  # noqa: F811
    assert _launch(portal, lab, **form) == (400, {'success': False, 'error': error})
    assert portal.clones() == [] and _live(portal) == []


def test_the_refusal_names_both_options():
    assert 'student group' in CHOOSE_WHO_FOR and 'just you' in CHOOSE_WHO_FOR


def test_a_named_group_still_gets_the_lab(portal):  # noqa: F811
    for form in ({'group_slug': 'team-a'}, {'group_slug': 'team-b', 'deploy_for': 'group'}):
        assert _launch(portal, **form)[1]['success'] is True
    assert [record['group'] for record in _live(portal)] == [
        portal.ids['team-a'], portal.ids['team-b']]


# Catches a student getting a personal copy of a group lab, or any copy of a
# staff-only one, by writing the request by hand, and an answer that differs
# between labs or groups that exist and those that do not.
@pytest.mark.parametrize('login', ['member', 'loner'])
@pytest.mark.parametrize('lab', ['Ordinary Lab', 'Staff Lab', 'Solo Lab', 'No Such Lab'])
@pytest.mark.parametrize('form', [
    {'deploy_for': 'me'}, {'deploy_for': 'me', 'is_admin': 'true'},
    {'deploy_for': 'group', 'group_slug': 'team-b'},
    {'group_slug': 'team-a'}, {'group_slug': 'no-such-team'},
])
def test_a_forged_student_request_is_refused(portal, login, lab, form):  # noqa: F811
    assert _launch(portal, lab, login, **form) == (
        403, {'success': False, 'error': CHOICE_IS_STAFF_ONLY})
    assert portal.clones() == [] and _live(portal) == []


# Catches the refusal above reaching a student who chose nothing.
@pytest.mark.parametrize('form', [
    {}, {'deploy_for': '', 'group_slug': ''}], ids=['absent', 'empty'])
def test_a_student_launch_without_a_choice_runs_for_their_group(portal, form):  # noqa: F811
    status, body = _post(portal.client('member'), '/create',
                         deployment_group='Ordinary Lab', **form)

    assert status == 200 and body['success'] is True, body
    assert [record['group'] for record in _live(portal)] == [portal.ids['team-a']]


@pytest.mark.parametrize('missing', ['entry_vlan_tag', 'internal_vlan_tag'])
def test_an_administrator_without_networks_is_told_so(portal, missing):  # noqa: F811
    with portal.app.app_context():
        setattr(db.session.get(User, portal.ids['admin']), missing, None)
        db.session.commit()

    assert _launch(portal) == (409, {'success': False, 'error': NO_OWN_NETWORKS})
    assert portal.clones() == []
    assert _launch(portal, group_slug='team-a')[1]['success'] is True


@pytest.mark.parametrize('lab', [
    staff_lab(requires_group=True), ordinary_lab(name='Staff Lab') | {'koth_mode': True},
], ids=['requires_group', 'arena'])
def test_a_lab_for_several_people_needs_a_group(portal, lab):  # noqa: F811
    portal.set_catalog(catalog(lab, ordinary_lab()))

    assert _launch(portal) == (400, {'success': False, 'error': NEEDS_GROUP})
    assert portal.clones() == []
    listed = {group['display_name']: group.get('self_launch') for group in
              portal.client('admin').get('/templates').get_json()['deployment_groups']}
    assert listed == {'Staff Lab': None, 'Ordinary Lab': True}


def test_a_valid_requires_group_is_no_catalog_problem(portal):  # noqa: F811
    with portal.app.app_context():
        assert validate_template_config(catalog(staff_lab(requires_group=True))) == ([], [])


# Catches a lab meant for a group being handed to one person because
# group_mode is missing, also a student who is in no group.
@pytest.mark.parametrize('login', ['loner', 'member', 'admin'])
@pytest.mark.parametrize('lab,error', [
    (solo_lab() | {'requires_group': True},
     "deployment_group 'Solo Lab': requires_group: true requires group_mode: true"),
    (solo_lab() | {'requires_group': 'yes'},
     "deployment_group 'Solo Lab': requires_group must be true or false"),
], ids=['individual', 'malformed'])
def test_an_invalid_requires_group_starts_nothing(portal, login, lab, error):  # noqa: F811
    portal.set_catalog(catalog(lab))
    with portal.app.app_context():
        assert validate_template_config(catalog(lab))[0] == [error]

    _status, body = _launch_plainly(portal, 'Solo Lab', login)

    assert body == {'success': False, 'error': error}
    assert portal.clones() == [] and _live(portal) == []


# Catches a quoted or numeric group_mode, which are both true to Python,
# passing for the literal true that requires_group asks for.
@pytest.mark.parametrize('value', ['false', 1])
def test_requires_group_needs_a_literal_group_mode(portal, value):  # noqa: F811
    lab = ordinary_lab() | {'requires_group': True, 'group_mode': value}
    error = "deployment_group 'Ordinary Lab': requires_group: true requires group_mode: true"
    portal.set_catalog(catalog(lab))
    with portal.app.app_context():
        assert error in validate_template_config(catalog(lab))[0]

    for login, form in (('member', {'deploy_for': ''}), ('admin', {'group_slug': 'team-a'})):
        assert _launch(portal, 'Ordinary Lab', login, **form)[1] == {
            'success': False, 'error': error}
    assert portal.clones() == [] and _live(portal) == []


# Catches a launch that goes on under settings the operator has just replaced:
# a lab for several people started for one, or a lab that is now staff-only
# started without its staff mark.
@pytest.mark.parametrize('before,after,form', [
    (staff_lab(), staff_lab(requires_group=True), {'deploy_for': 'me'}),
    (ordinary_lab(name='Staff Lab'), staff_lab(), {'deploy_for': 'me'}),
    (ordinary_lab(name='Staff Lab'), staff_lab(), {'group_slug': 'team-a'}),
    (staff_lab(), ordinary_lab(name='Staff Lab'), {'group_slug': 'team-a'}),
    (ordinary_lab(name='Staff Lab'), solo_lab(name='Staff Lab'), {'group_slug': 'team-a'}),
    (ordinary_lab(name='Staff Lab') | {'admin_only': False},
     ordinary_lab(name='Staff Lab') | {'admin_only': 0}, {'deploy_for': 'me'}),
], ids=['needs-group', 'staff-only-me', 'staff-only-group', 'no-longer-staff', 'individual',
        'malformed'])
def test_settings_changed_before_the_lock_start_nothing(
        portal, monkeypatch, before, after, form):  # noqa: F811
    portal.set_catalog(catalog(before))
    _lock_with(monkeypatch, lambda: portal.set_catalog(catalog(after)))

    assert _launch(portal, **form) == (409, {'success': False, 'error': LAB_CHANGED})
    assert portal.fake.calls == [] and _live(portal) == []


# Catches an unrelated edit of the catalog refusing a launch.
def test_an_edit_that_changes_nobodys_access_does_not_stop_a_launch(
        portal, monkeypatch):  # noqa: F811
    edited = staff_lab(requires_group=False) | {'description': 'new text'}
    _lock_with(monkeypatch, lambda: portal.set_catalog(catalog(edited)))

    assert _launch(portal)[1]['success'] is True


# --- while it runs -------------------------------------------------------------------

def test_the_administrator_extends_and_destroys_only_their_own_copy(portal):  # noqa: F811
    group_copy = portal.staff_record()
    before = portal.record(group_copy)
    assert _launch(portal)[1]['success'] is True
    [own] = _live(portal, owner_group_id=None)
    admin = portal.client('admin')
    [lab] = _listed_labs(admin).values()
    assert (lab['launch'], lab['can_destroy']) == (_own_launch(portal)['launch'], True)
    assert admin.get(f"/api/vms/{own['vmid']}").get_json()['vm']['status'] == 'running'

    # Extending is possible in the last hour, as for every lab.
    assert _post(admin, '/extend', **_own_launch(portal))[1]['success'] is True
    [extended] = _live(portal, owner_group_id=None)
    assert extended['expires_at'] == own['expires_at'] + timedelta(minutes=30)
    assert _post(admin, '/destroy', **_own_launch(portal))[1]['success'] is True

    assert own['vmid'] not in portal.fake.guests
    assert portal.record(group_copy) == before and group_copy in portal.fake.guests


def test_an_expired_copy_is_destroyed(portal):  # noqa: F811
    assert _launch(portal)[1]['success'] is True
    [own] = _live(portal)
    with portal.app.app_context():
        VMRecord.query.update({'expires_at': datetime.now() - timedelta(seconds=1)})
        db.session.commit()

    run_one_expiry_pass(portal.app)

    assert _live(portal) == [] and own['vmid'] not in portal.fake.guests


@pytest.mark.parametrize('lab', ['Staff Lab', 'Ordinary Lab'])
def test_no_student_sees_or_changes_the_copy(portal, lab):  # noqa: F811
    assert _launch(portal, lab)[1]['success'] is True
    before = _live(portal)
    vmid = before[0]['vmid']
    for login in ('member', 'outsider', 'loner'):
        student = portal.client(login)
        assert _listed_labs(student) == {}
        assert student.get('/api/vms').get_json()['vms'] == []
        assert student.get(f'/api/vms/{vmid}').status_code == 404
        assert student.get(f'/time-remaining?vm_id={vmid}').status_code == 404
        for url in ('/extend', '/destroy'):
            assert _post(student, url, **_own_launch(portal, lab)) == (
                404, {'success': False, 'error': LAUNCH_GONE})
    assert _live(portal) == before and vmid in portal.fake.guests


# --- a second launch -------------------------------------------------------------------

def test_launching_again_keeps_the_running_copy(portal):  # noqa: F811
    assert _launch(portal)[1]['success'] is True

    status, body = _launch(portal)

    assert (status, body['success']) == (200, True)
    assert body['job']['launch'] == _own_launch(portal)['launch']
    assert len(portal.clones()) == 1 and len(_live(portal)) == 1


def test_two_launches_at_once_make_one_copy(portal):  # noqa: F811
    cloning, release = threading.Event(), threading.Event()

    def hold_first_clone(_newid):
        cloning.set()
        assert release.wait(10)

    portal.fake.before_clone = hold_first_clone
    results = []
    worker = threading.Thread(target=lambda: results.append(_launch(portal)))
    worker.start()
    try:
        assert cloning.wait(10)
        status, body = _launch(portal)
        assert status == 409 and 'already in progress' in body['error']
    finally:
        release.set()
        worker.join(10)
    assert results[0][1]['success'] is True
    assert len(portal.clones()) == 1


# Catches a copy for oneself and one for a group standing in each other's way.
@pytest.mark.parametrize('first,second', [
    ({'deploy_for': 'me'}, {'group_slug': 'team-a'}),
    ({'group_slug': 'team-a'}, {'deploy_for': 'me'}),
], ids=['me-first', 'group-first'])
def test_a_copy_for_oneself_and_one_for_a_group_at_once(portal, first, second):  # noqa: F811
    cloning, release = threading.Event(), threading.Event()

    def hold_first_clone(_newid):
        if not cloning.is_set():
            cloning.set()
            assert release.wait(20)

    portal.fake.before_clone = hold_first_clone
    results = []
    worker = threading.Thread(target=lambda: results.append(_launch(portal, **first)))
    worker.start()
    try:
        assert cloning.wait(10)
        status, body = _launch(portal, **second)
        assert status == 200 and body['success'] is True, body
    finally:
        release.set()
        worker.join(20)

    assert results[0][1]['success'] is True, results
    assert {(record['name'], record['group']) for record in _live(portal)} == {
        ('student-admin-target', None), ('group-team-a-target', portal.ids['team-a'])}
    assert len(portal.clones()) == 2


# Catches a personal copy taking over the machine of another lab of the same
# administrator, whose machines carry the same names.
def test_a_machine_name_in_use_is_left_alone(portal):  # noqa: F811
    portal.set_catalog(catalog(staff_lab(), solo_lab(
        machines=[machine('target', entry_point=True)])))
    assert _launch(portal, 'Solo Lab')[1]['success'] is True
    before = _live(portal)

    _status, body = _launch(portal)

    assert reason_of(portal.app, body) == 'name_taken'
    assert 'student-admin-target' in job_of(portal.app, body).detail
    assert _live(portal) == before and portal.deletes() == []


# --- the account loses the role -----------------------------------------------------------

def _hidden_from_the_former_administrator(portal, own):
    former = portal.client('admin')
    assert _listed_labs(former) == {}
    for active in ('true', 'false'):
        assert former.get(f'/api/vms?active={active}').get_json()['vms'] == []
    assert former.get(f"/api/vms/{own['vmid']}").status_code == 404
    assert former.get(f"/time-remaining?vm_id={own['vmid']}").status_code == 404
    for url in ('/extend', '/destroy'):
        assert _post(former, url, **_own_launch(portal)) == (
            404, {'success': False, 'error': LAUNCH_GONE})
    # Nothing starts beside it on the same networks.
    assert _launch_plainly(portal, 'Solo Lab', 'admin') == (
        409, {'success': False, 'error': STAFF_LAB_RUNNING})


# Catches a staff lab that nobody can see or remove any more, and one that is
# taken away before its time.
def test_other_administrators_keep_the_staff_lab_of_a_former_one(portal):  # noqa: F811
    assert _launch(portal)[1]['success'] is True
    before = [own] = _live(portal)
    _demote(portal)
    _hidden_from_the_former_administrator(portal, own)

    run_one_expiry_pass(portal.app)
    assert _live(portal) == before and own['vmid'] in portal.fake.guests

    other = portal.client('other-admin')
    [lab] = _listed_labs(other, scope='all').values()
    assert [host['staff']['vmid'] for host in lab['hosts']] == [own['vmid']]
    assert lab['can_destroy']
    assert own['vmid'] in {vm['vmid'] for vm in
                           other.get('/admin/vms').get_json()['vms']}
    assert _post(other, '/destroy', **_own_launch(portal))[1]['success'] is True
    assert _live(portal) == [] and own['vmid'] not in portal.fake.guests
    assert _launch_plainly(portal, 'Solo Lab', 'admin')[1]['success'] is True


def test_the_staff_lab_of_a_former_administrator_ends_at_its_expiry(portal):  # noqa: F811
    assert _launch(portal)[1]['success'] is True
    [own] = _live(portal)
    _demote(portal)
    with portal.app.app_context():
        VMRecord.query.update({'expires_at': datetime.now() - timedelta(seconds=1)})
        db.session.commit()

    run_one_expiry_pass(portal.app)

    assert _live(portal) == [] and own['vmid'] not in portal.fake.guests


def test_an_ordinary_lab_stays_with_the_account(portal):  # noqa: F811
    assert _launch(portal, 'Ordinary Lab')[1]['success'] is True

    _demote(portal)
    run_one_expiry_pass(portal.app)

    former = portal.client('admin')
    assert set(_listed_labs(former)) == {'Ordinary Lab'}
    assert _post(former, '/destroy', **_own_launch(portal, 'Ordinary Lab'))[1]['success'] is True


# Catches a launch that finishes after the role is gone and shows up in the
# account's own list.
def test_a_role_lost_during_the_launch_hides_the_lab(portal):  # noqa: F811
    demoted = []

    def lose_role(_newid):
        if not demoted:
            demoted.append(True)
            _demote(portal)

    portal.fake.before_clone = lose_role
    _launch(portal)
    assert demoted
    [own] = _live(portal)
    _hidden_from_the_former_administrator(portal, own)
    [lab] = _listed_labs(portal.client('other-admin'), scope='all').values()
    assert [host['staff']['vmid'] for host in lab['hosts']] == [own['vmid']]


# Catches a form opened as an administrator, and sent after the role is gone,
# starting the lab for the account's own group instead of the chosen one.
def test_a_group_named_before_the_role_was_lost_gets_nothing(portal):  # noqa: F811
    with portal.app.app_context():
        db.session.add(StudentGroupMember(
            group_id=portal.ids['team-a'], user_id=portal.ids['admin']))
        db.session.commit()
    _demote(portal)

    for form in ({'deploy_for': 'group', 'group_slug': 'team-b'}, {'group_slug': 'team-b'}):
        assert _launch(portal, 'Ordinary Lab', **form) == (
            403, {'success': False, 'error': CHOICE_IS_STAFF_ONLY})
    assert portal.clones() == [] and _live(portal) == []


def test_a_role_lost_before_the_launch_starts_nothing(portal, monkeypatch):  # noqa: F811
    def lose_role():
        with db.engine.begin() as conn:
            conn.execute(update(User.__table__).where(
                User.__table__.c.id == portal.ids['admin']).values(is_admin=False))

    _lock_with(monkeypatch, lose_role)
    assert _launch(portal, 'Staff Lab') == (403, {'success': False, 'error': NOT_AVAILABLE})
    with portal.app.app_context():
        db.session.get(User, portal.ids['admin']).is_admin = True
        db.session.commit()
    assert _launch(portal, 'Ordinary Lab') == (
        409, {'success': False, 'error': ACCOUNT_CHANGED})
    assert portal.clones() == []


# --- with a deploy order ----------------------------------------------------------------------

def test_a_deploy_order_counts_and_places_the_copy(world):  # noqa: F811
    world.lab('Staff', group_mode=True, admin_only=True)
    world.order('proxmox', 'aws', proxmox={'max_vms': 2})
    boss = world.user('boss', admin=True)
    world.fill('proxmox', 1)

    assert deploy(boss, 'Staff', deploy_for='me')[1]['success'] is True
    assert world.records() == [('boss', 'proxmox', 1, False)]
    with world.app.app_context():
        assert NodeMemoryReservation.query.count() == VMIDReservation.query.count() == 0
        assert VMRecord.query.filter_by(student_name='boss').one().staff_managed is True

    # The copy takes a place like any lab, and a full order refuses the next.
    # Group labs have no cloud tier, for one person either.
    body = deploy(world.user('second', admin=True), 'Staff', deploy_for='me')[1]
    assert world.why(body) == 'no_place'
    assert world.records() == [('boss', 'proxmox', 1, False)]
    assert world.aws.creates == 0


# --- what must survive a second launch ---------------------------------------------------

PAIR_LAB = [machine('target', entry_point=True), machine('helper')]


# Catches a repeated launch deleting the machines the administrator works on,
# because the lab gained a machine or one of them is gone.
@pytest.mark.parametrize('lab', ['Staff Lab', 'Solo Lab'])
@pytest.mark.parametrize('change', ['machine added', 'machine lost'])
def test_launching_an_incomplete_copy_again_keeps_its_machines(
        portal, lab, change):  # noqa: F811
    make = staff_lab if lab == 'Staff Lab' else solo_lab
    first = PAIR_LAB[:1] if change == 'machine added' else PAIR_LAB
    form = {'deploy_for': 'me'} if lab == 'Staff Lab' else {'deploy_for': ''}
    portal.set_catalog(catalog(make(machines=first)))
    assert _launch(portal, lab, **form)[1]['success'] is True
    before = _live(portal)
    if change == 'machine added':
        portal.set_catalog(catalog(make(machines=PAIR_LAB)))
    else:
        [helper] = [vm['vmid'] for vm in before if vm['name'].endswith('helper')]
        del portal.fake.guests[helper]
    running = set(portal.fake.guests)
    clones = len(portal.clones())

    _status, body = _launch(portal, lab, **form)

    assert reason_of(portal.app, body) == 'copy_incomplete'
    assert 'destroy it first, then launch the lab again' in body['error']
    assert body['job']['staff']['detail'] == 'Still there: student-admin-target'
    assert _live(portal) == before and portal.deletes() == []
    assert set(portal.fake.guests) == running and len(portal.clones()) == clones


# --- whose networks they are ---------------------------------------------------------------

# Catches a lab starting on networks that the roster gives to somebody else,
# who can reach them over the VPN. Losing the role does not free the networks.
@pytest.mark.parametrize('pair', [(103, 250), (150, 203)], ids=['entry', 'internal'])
@pytest.mark.parametrize('lab', ['Staff Lab', 'Solo Lab'])
def test_networks_that_belong_to_a_student_take_no_lab(portal, pair, lab):  # noqa: F811
    with portal.app.app_context():
        db.session.add(StudentWhitelist(
            login_id='newcomer', entry_vlan_tag=pair[0], internal_vlan_tag=pair[1]))
        db.session.commit()

    form = {'deploy_for': 'me'} if lab == 'Staff Lab' else {'deploy_for': ''}
    assert _launch(portal, lab, **form) == (
        409, {'success': False, 'error': NETWORKS_OF_ANOTHER})
    assert portal.clones() == []
    assert _launch(portal, group_slug='team-a')[1]['success'] is True
    clones = len(portal.clones())
    _demote(portal)
    assert _launch_plainly(portal, 'Solo Lab', 'admin') == (
        409, {'success': False, 'error': NETWORKS_OF_ANOTHER})
    assert len(portal.clones()) == clones


# Catches a launch on networks that were taken away from the account while the
# request waited, and that somebody else may have by now.
@pytest.mark.parametrize('tags', [
    {'entry_vlan_tag': None, 'internal_vlan_tag': None},
    {'entry_vlan_tag': 110}, {'internal_vlan_tag': 210}], ids=['none', 'entry', 'internal'])
@pytest.mark.parametrize('login, lab', [('admin', 'Staff Lab'), ('loner', 'Solo Lab')])
def test_networks_changed_before_the_lock_start_nothing(
        portal, monkeypatch, login, lab, tags):  # noqa: F811
    def change():
        with db.engine.begin() as conn:
            conn.execute(update(User.__table__).where(
                User.__table__.c.id == portal.ids[login]).values(**tags))

    _lock_with(monkeypatch, change)
    form = {'deploy_for': 'me'} if lab == 'Staff Lab' else {'deploy_for': ''}
    answer = (_launch(portal, lab, login, **form) if login == 'admin'
              else _launch_plainly(portal, lab, login))
    assert answer == (409, {'success': False, 'error': ACCOUNT_CHANGED})
    assert portal.clones() == [] and _live(portal) == []


def test_the_own_roster_row_is_no_conflict(portal):  # noqa: F811
    with portal.app.app_context():
        db.session.add(StudentWhitelist(
            login_id='admin', entry_vlan_tag=103, internal_vlan_tag=203))
        db.session.commit()

    assert _launch(portal)[1]['success'] is True
