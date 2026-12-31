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
    NodeMemoryReservation, User, VMIDReservation, VMRecord, db,
)
from app.routes.vm_creation import (
    ACCOUNT_CHANGED, CHOOSE_GROUP, CHOOSE_ONE, CHOOSE_WHO_FOR, NEEDS_GROUP,
    NO_OWN_NETWORKS, SELF_LAUNCH_STAFF_ONLY, STAFF_LAB_RUNNING,
)
from app.template_manager import validate_template_config
from tests.backends.fake_backend import registered_fake_backend
from tests.backends.test_lifecycle_dispatch import run_one_expiry_pass
from tests.test_admin_only_groups import (  # noqa: F401  (portal is a fixture)
    NOT_AVAILABLE, _clear_vlans, _listed_cards, _listed_vmids, _lock_with, _post,
    catalog, machine, ordinary_lab, portal, solo_lab, staff_lab,
)
from tests.test_deploy_order_deploy import clock, deploy, world  # noqa: F401  (fixtures)


def _launch(portal, lab='Staff Lab', login='admin', **form):
    return _post(portal.client(login), '/create', deployment_group=lab,
                 **(form or {'deploy_for': 'me'}))


def _live(portal, **filters):
    with portal.app.app_context():
        return [{'vmid': r.vmid, 'name': r.vm_name, 'owner': r.student_name,
                 'group': r.owner_group_id, 'staff': r.staff_managed,
                 'creator': r.created_by_user_id, 'expires_at': r.expires_at}
                for r in VMRecord.query.filter_by(destroyed=False, **filters)
                .order_by(VMRecord.id)]


def _own_card(login='admin', lab='Staff Lab'):
    return {'deployment_group': lab, 'student_name': login, 'deployment_scope': 'individual'}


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
        assert _listed_vmids(portal.client('member')) == set()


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
# staff-only one, by writing the request by hand.
@pytest.mark.parametrize('login,lab,error', [
    ('member', 'Ordinary Lab', SELF_LAUNCH_STAFF_ONLY),
    ('member', 'Staff Lab', NOT_AVAILABLE),
    ('loner', 'Ordinary Lab', NOT_AVAILABLE),
    ('loner', 'Staff Lab', NOT_AVAILABLE),
])
@pytest.mark.parametrize('extra', [{}, {'group_slug': 'team-b'}, {'is_admin': 'true'}])
def test_a_forged_student_request_is_refused(portal, login, lab, error, extra):  # noqa: F811
    assert _launch(portal, lab, login, deploy_for='me', **extra) == (
        403, {'success': False, 'error': error})
    assert portal.clones() == [] and _live(portal) == []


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

    _status, body = _launch(portal, 'Solo Lab', login)

    assert body == {'success': False, 'error': error}
    assert portal.clones() == [] and _live(portal) == []


# --- while it runs -------------------------------------------------------------------

def test_the_administrator_extends_and_destroys_only_their_own_copy(portal):  # noqa: F811
    group_copy = portal.staff_record()
    before = portal.record(group_copy)
    assert _launch(portal)[1]['success'] is True
    [own] = _live(portal, owner_group_id=None)
    admin = portal.client('admin')
    [card] = [card for card in _listed_cards(admin) if card['deployment_scope'] == 'individual']
    assert [vm['vmid'] for vm in card['vms']] == [own['vmid']] and 'read_only' not in card
    assert admin.get(f"/api/vms/{own['vmid']}").get_json()['vm']['status'] == 'running'

    # Extending is possible in the last hour, as for every lab.
    assert _post(admin, '/extend', **_own_card())[1]['success'] is True
    [extended] = _live(portal, owner_group_id=None)
    assert extended['expires_at'] == own['expires_at'] + timedelta(minutes=30)
    assert _post(admin, '/destroy', **_own_card())[1]['success'] is True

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
        assert _listed_cards(student) == []
        assert student.get('/api/vms').get_json()['vms'] == []
        assert student.get(f'/api/vms/{vmid}').status_code == 403
        assert student.get(f'/time-remaining?vm_id={vmid}').status_code == 403
        for url in ('/extend', '/destroy'):
            assert 'No VMs found' in _post(student, url, **_own_card(lab=lab))[1]['error']
    assert _live(portal) == before and vmid in portal.fake.guests


# --- a second launch -------------------------------------------------------------------

def test_launching_again_keeps_the_running_copy(portal):  # noqa: F811
    assert _launch(portal)[1]['success'] is True

    status, body = _launch(portal)

    assert (status, body['success'], body.get('already_deployed')) == (200, True, True)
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


# Catches a personal copy taking over the machine of another lab of the same
# administrator, whose machines carry the same names.
def test_a_machine_name_in_use_is_left_alone(portal):  # noqa: F811
    portal.set_catalog(catalog(staff_lab(), solo_lab(
        machines=[machine('target', entry_point=True)])))
    assert _launch(portal, 'Solo Lab')[1]['success'] is True
    before = _live(portal)

    status, body = _launch(portal)

    assert status == 409 and 'student-admin-target' in body['error']
    assert _live(portal) == before and portal.deletes() == []


# --- the account loses the role -----------------------------------------------------------

def _hidden_from_the_former_administrator(portal, own):
    former = portal.client('admin')
    assert _listed_cards(former) == []
    for active in ('true', 'false'):
        assert former.get(f'/api/vms?active={active}').get_json()['vms'] == []
    assert former.get(f"/api/vms/{own['vmid']}").status_code == 403
    assert former.get(f"/time-remaining?vm_id={own['vmid']}").status_code == 403
    for url in ('/extend', '/destroy'):
        status, body = _post(former, url, **_own_card())
        assert (status, body['error']) == (
            200, 'No VMs found in deployment group "Staff Lab"')
    # Nothing starts beside it on the same networks.
    assert _launch(portal, 'Solo Lab') == (409, {'success': False, 'error': STAFF_LAB_RUNNING})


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
    [card] = _listed_cards(other)
    assert [vm['vmid'] for vm in card['vms']] == [own['vmid']] and 'read_only' not in card
    assert own['vmid'] in {vm['vmid'] for vm in
                           other.get('/admin/vms').get_json()['vms']}
    # What the card's Destroy button sends.
    assert _post(other, '/destroy', **_own_card())[1]['success'] is True
    assert _live(portal) == [] and own['vmid'] not in portal.fake.guests
    assert _launch(portal, 'Solo Lab')[1]['success'] is True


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
    assert [card['group_name'] for card in _listed_cards(former)] == ['Ordinary Lab']
    assert _post(former, '/destroy', **_own_card(lab='Ordinary Lab'))[1]['success'] is True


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
    assert _listed_vmids(portal.client('other-admin')) == {own['vmid']}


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
    status, body = deploy(world.user('second', admin=True), 'Staff', deploy_for='me')
    assert status == 503 and 'All lab capacity is in use' in body['error']
    assert world.records() == [('boss', 'proxmox', 1, False)]
    assert world.aws.creates == 0
