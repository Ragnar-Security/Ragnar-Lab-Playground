"""Who may see a deployment group on the launch page, and who may deploy it.

/templates and /create answer from one rule, so a student cannot deploy a lab
the launch page hides from them by posting its display name: a disabled lab,
a staff-only lab, a lab assigned to other students, a group-mode lab while in
no group, or a KoTH arena's boxes. Admins keep what they could already do.
"""

import pytest

from app.models import db, StudentLabAssignment, User, VMRecord
from tests.test_admin_only_groups import (  # noqa: F401  (portal is a fixture)
    _post, _template_names, catalog, ordinary_lab, portal, solo_lab, staff_lab,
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


# Catches an anonymous visitor being shown labs a logged-in student without
# assignments or a group would not see.
def test_anonymous_listing_shows_only_open_labs(lab_portal):
    assert _template_names(lab_portal.client()) == {'Open Lab'}


# Catches the shared rule drifting from the table both routes are held to.
@pytest.mark.parametrize('login', sorted(STUDENT_LABS) + ['admin'])
def test_lab_access_rule_matches_table(lab_portal, login):
    from app.lab_access import LabAccess

    with lab_portal.app.app_context():
        access = LabAccess(db.session.get(User, lab_portal.ids[login]))
        allowed = {group['display_name'] for group in CATALOG['deployment_groups']
                   if access.allows(group)}
    if login == 'admin':
        assert allowed == set(LABS) - {'No Such Lab'}
    else:
        assert allowed == STUDENT_LABS[login]
