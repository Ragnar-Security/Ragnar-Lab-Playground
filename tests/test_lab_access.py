"""Who may see a deployment group on the launch page, and who may deploy it.

/templates and /create answer from one rule, so a student cannot deploy a lab
the launch page hides from them by posting its display name: a disabled lab,
a staff-only lab, a lab assigned to other students, a group-mode lab while in
no group, or a KoTH arena's boxes. Admins keep what they could already do.
"""

from datetime import timedelta

import pytest
from sqlalchemy import event

from app.models import db, KothTeam, StudentLabAssignment, User, VMRecord
from app.template_manager import validate_template_config
from tests.launches import key_of_lab
from tests.test_admin_only_groups import (  # noqa: F401  (portal is a fixture)
    _koth_game, _lock_with, _post, _template_names, catalog, ordinary_lab,
    portal, solo_lab, staff_lab,
)


NOT_AVAILABLE = 'This lab is not available to you.'


def _disabled_lab():
    lab = solo_lab('Disabled Lab')
    lab['enabled'] = False
    return lab


def _koth_lab():
    lab = solo_lab('Arena Lab')
    lab['koth_mode'] = True
    return lab


CATALOG = catalog(
    solo_lab('Open Lab'),
    solo_lab('Assigned Lab'),
    _disabled_lab(),
    _koth_lab(),
    ordinary_lab('Group Lab'),
    staff_lab('Staff Lab'),
)

LABS = ('Open Lab', 'Assigned Lab', 'Disabled Lab', 'Arena Lab', 'Group Lab',
        'Staff Lab', 'No Such Lab')

# Labs each student may see and deploy. 'Assigned Lab' is assigned to member
# only; member is in team-a, outsider in team-b, loner in no group.
STUDENT_LABS = {
    'member': {'Open Lab', 'Assigned Lab', 'Group Lab'},
    'outsider': {'Open Lab', 'Group Lab'},
    'loner': {'Open Lab'},
}


@pytest.fixture
def lab_portal(portal):
    portal.set_catalog(CATALOG)
    with portal.app.app_context():
        db.session.add(StudentLabAssignment(
            user_id=portal.ids['member'], deployment_group_name='Assigned Lab'))
        db.session.commit()
    return portal


def _create(portal, login, lab):
    form = {'deployment_group': lab}
    if login == 'admin' and lab in ('Group Lab', 'Staff Lab'):
        form['group_slug'] = 'team-a'
    return _post(portal.client(login), '/create', **form)


def _deployed(portal, lab):
    with portal.app.app_context():
        return VMRecord.query.filter(
            VMRecord.template_name.like(f'{lab}/%')).count()


# Catches /create deploying a lab the launch page hides from the student, or
# refusing one it shows: the two routes must agree for every student and lab,
# and a refusal must read the same whether the lab is hidden or missing.
@pytest.mark.parametrize('lab', LABS)
@pytest.mark.parametrize('login', sorted(STUDENT_LABS))
def test_listing_and_create_agree_for_students(lab_portal, login, lab):
    allowed = lab in STUDENT_LABS[login]
    assert (lab in _template_names(lab_portal.client(login))) is allowed

    status, body = _create(lab_portal, login, lab)
    if allowed:
        assert (status, body.get('success')) == (200, True), body
        assert _deployed(lab_portal, lab) > 0
    else:
        assert (status, body) == (403, {'success': False, 'error': NOT_AVAILABLE})
        assert lab_portal.clones() == []
        assert _deployed(lab_portal, lab) == 0


# Catches the fix taking anything from admins: they list every enabled lab
# and deploy every lab they could deploy before, disabled and KoTH included.
@pytest.mark.parametrize('lab', LABS)
def test_admin_keeps_listing_and_create(lab_portal, lab):
    listed = lab not in ('Disabled Lab', 'No Such Lab')
    assert (lab in _template_names(lab_portal.client('admin'))) is listed

    status, body = _create(lab_portal, 'admin', lab)
    if lab == 'No Such Lab':
        assert body == {'success': False,
                        'error': 'Deployment group No Such Lab not found'}
    else:
        assert (status, body.get('success')) == (200, True), body
        assert _deployed(lab_portal, lab) > 0


# Catches the names and machines of the labs being told to whoever asks.
def test_nothing_is_listed_without_signing_in(lab_portal):
    answer = lab_portal.client().get('/templates')
    assert answer.status_code == 401 and 'Open Lab' not in answer.get_data(as_text=True)


# Catches the shared rule drifting from the table both routes are held to.
@pytest.mark.parametrize('login', sorted(STUDENT_LABS) + ['admin'])
def test_lab_access_rule_matches_table(lab_portal, login):
    from app.lab_access import LabAccess

    with lab_portal.app.app_context():
        access = LabAccess(db.session.get(User, lab_portal.ids[login]), CATALOG)
        allowed = {group['display_name'] for group in access.groups()}
    if login == 'admin':
        assert allowed == set(LABS) - {'No Such Lab'}
    else:
        assert allowed == STUDENT_LABS[login]


# --- display names are unique, ignoring case --------------------------------

COLLIDING = [('Exam', 'EXAM'), ('Exam', 'Exam')]


# Catches a catalog with two groups one name could mean passing validation:
# assignment rows match names case-insensitively on MySQL.
@pytest.mark.parametrize('first,second', COLLIDING, ids=['case', 'exact'])
def test_catalog_refuses_colliding_display_names(first, second):
    errors, _warnings = validate_template_config(
        catalog(solo_lab(first), solo_lab(second), solo_lab('Other')))
    collisions = [error for error in errors if 'Other' not in error
                  and 'display name' in error]
    assert collisions == [
        f"deployment_group {second!r}: display name collides with {first!r} "
        "(display names must be unique, ignoring case)"]


# Catches a request acting on one of two groups a name could mean: neither is
# listed or deployed, for students or admins, until the catalog is fixed.
@pytest.mark.parametrize('first,second', COLLIDING, ids=['case', 'exact'])
def test_colliding_display_names_are_neither_listed_nor_deployed(portal, first, second):
    portal.set_catalog(catalog(solo_lab(first), solo_lab(second), solo_lab('Other')))
    assert _template_names(portal.client('loner')) == {'Other'}
    assert 'Other' in _template_names(portal.client('admin'))
    for name in {first, second}:
        status, body = _post(portal.client('loner'), '/create', deployment_group=name)
        assert (status, body) == (403, {'success': False, 'error': NOT_AVAILABLE})
        status, body = _post(portal.client('admin'), '/create', deployment_group=name)
        assert body['success'] is False
        assert 'display names must be unique, ignoring case' in body['error']
    assert portal.clones() == []


# --- the refusal is not an existence oracle ---------------------------------

def _statements(portal, login, lab):
    seen = []
    with portal.app.app_context():
        engine = db.engine

    def record(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, 'before_cursor_execute', record)
    try:
        status, body = _create(portal, login, lab)
    finally:
        event.remove(engine, 'before_cursor_execute', record)
    assert (status, body) == (403, {'success': False, 'error': NOT_AVAILABLE})
    return seen


# Catches a refusal doing different database work for a hidden lab than for
# a missing one, which a student could time to learn which names exist.
@pytest.mark.parametrize('lab', ['Assigned Lab', 'Disabled Lab', 'Arena Lab',
                                 'Staff Lab'])
def test_hidden_and_missing_labs_do_the_same_database_work(lab_portal, lab):
    assert (_statements(lab_portal, 'outsider', lab)
            == _statements(lab_portal, 'outsider', 'No Such Lab'))


def _arena_game(portal):
    """An active game on Arena Lab in which team-a plays."""
    game_id = _koth_game(portal, name='g', status='active', is_active=True,
                         group='Arena Lab')
    with portal.app.app_context():
        db.session.add(KothTeam(game_id=game_id, student_group_id=portal.ids['team-a'],
                                color='red', submission_token='tok-A',
                                display_name='A'))
        db.session.commit()
    return game_id


# Catches the player page naming the arena's deployment group, which a
# student could then post to /create.
def test_player_state_omits_deployment_group_name(lab_portal):
    _arena_game(lab_portal)
    response = lab_portal.client('member').get('/koth/api/state')
    assert response.status_code == 200
    assert 'deployment_group_name' not in response.get_json()['game']
    assert b'Arena Lab' not in response.data


# --- access decided again under the deploy lock -----------------------------

def _assign_to_member():
    db.session.add(StudentLabAssignment(
        user_id=db.session.query(User.id).filter_by(login_id='member').scalar(),
        deployment_group_name='Open Lab'))
    db.session.commit()


# Catches a deploy going ahead on access decided before the lock: a lab
# assigned to someone else, or disabled, while the request waited.
@pytest.mark.parametrize('change', ['assigned', 'disabled'])
def test_access_rechecked_under_deploy_lock(lab_portal, monkeypatch, change):
    def while_waiting():
        if change == 'assigned':
            with lab_portal.app.app_context():
                _assign_to_member()
        else:
            disabled = catalog(*CATALOG['deployment_groups'])
            disabled['deployment_groups'][0]['enabled'] = False
            lab_portal.set_catalog(disabled)

    _lock_with(monkeypatch, while_waiting)
    status, body = _create(lab_portal, 'loner', 'Open Lab')
    assert (status, body) == (403, {'success': False, 'error': NOT_AVAILABLE})
    assert lab_portal.clones() == []
    assert _deployed(lab_portal, 'Open Lab') == 0


# --- Extend and Destroy act on one exact deployment -------------------------

def _own_record(portal, *, vmid=880, template_name='Open Lab/box', login='loner',
                koth_game_id=None):
    """A live individual record `login` created; the guest expires in 30 minutes."""
    record_id = portal.add_record(
        vmid=vmid, vm_name='loner-box', template_name=template_name,
        created_by=login, student_name=login)
    with portal.app.app_context():
        row = VMRecord.query.filter_by(vmid=record_id).one()
        row.owner_group_id = None
        row.koth_game_id = koth_game_id
        db.session.commit()
    return vmid


# Catches a KoTH box being extended or destroyed through a player's own lab
# controls, here a player who deployed the game as an admin and was demoted.
@pytest.mark.parametrize('url', ['/extend', '/destroy'])
def test_student_cannot_extend_or_destroy_koth_records(lab_portal, url):
    game_id = _arena_game(lab_portal)
    vmid = _own_record(lab_portal, template_name='Arena Lab/box', login='member',
                       koth_game_id=game_id)
    before = lab_portal.record(vmid)
    status, body = _post(lab_portal.client('member'), url,
                         launch=key_of_lab(lab_portal.app, 'Arena Lab'))
    assert body['success'] is False, body
    assert lab_portal.record(vmid) == before
    assert vmid in lab_portal.fake.guests and lab_portal.deletes() == []


# Catches a key that is not exactly the launch's selecting it: as a pattern, in
# other letters, or as the name of the lab.
@pytest.mark.parametrize('url', ['/extend', '/destroy'])
@pytest.mark.parametrize('key', ['abcdef%', 'ABCDEF' + '0' * 26, 'Open Lab', 'record-1'])
def test_a_launch_is_named_by_its_exact_key(lab_portal, url, key):
    vmid = _own_record(lab_portal)
    with lab_portal.app.app_context():
        VMRecord.query.filter_by(vmid=vmid).one().deployment_id = 'abcdef' + '0' * 26
        db.session.commit()
    before = lab_portal.record(vmid)
    status, body = _post(lab_portal.client('loner'), url, launch=key)
    assert (status, body) == (404, {'success': False, 'error': 'This lab is already gone.'})
    assert lab_portal.record(vmid) == before
    assert vmid in lab_portal.fake.guests and lab_portal.deletes() == []


# Catches the extension length coming from anything but the selected
# deployment's own catalog group.
def test_extend_uses_the_selected_deployments_group(lab_portal):
    extended = catalog(*CATALOG['deployment_groups'])
    extended['deployment_groups'][0]['extend_time_minutes'] = 45
    lab_portal.set_catalog(extended)
    vmid = _own_record(lab_portal)
    before = lab_portal.record(vmid)['expires_at']
    status, body = _post(lab_portal.client('loner'), '/extend',
                         launch=key_of_lab(lab_portal.app, 'Open Lab'))
    assert body['success'] is True, body
    assert lab_portal.record(vmid)['expires_at'] - before == timedelta(minutes=45)
