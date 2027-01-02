"""People, groups and settings in a browser: what staff can do there, what
happens when the portal refuses or does not answer, and that names from others
stay text."""

import json
import re

import pytest
from playwright.sync_api import Page, expect

from app.models import StudentGroup, StudentGroupMember, User, db
from tests.integration.live_portal import (  # noqa: F401  (fixtures)
    STUDENT, Portal, no_test_stack, page_errors, portal,
)

IMG_PAYLOAD = '<img src=x onerror=window.__xss=1>'
SVG_PAYLOAD = '"><svg onload=window.__xss=1>'


def _open(page: Page, portal: Portal, path: str):
    portal.sign_in(page)
    page.goto(portal.url + path)


def _serve(page: Page, pattern: str, body: dict, status: int = 200):
    page.route(pattern, lambda route: route.fulfill(status=status, json=body))


def _lose_answer(route):
    """The portal does the work, but its answer never arrives."""
    route.fetch()
    route.fulfill(status=502, body='gateway')


def _requests(page: Page, method: str, part: str):
    sent = []
    page.on('request', lambda request: sent.append(request)
            if request.method == method and part in request.url else None)
    return sent


def _assert_inert(page: Page):
    # Each caller first checks that the payload's literal text is on the page,
    # so the view has rendered it. Parsed as markup, a payload would instead be
    # an element with its handler; the portal has no inline handler anywhere.
    expect(page.locator('[onerror], [onload]')).to_have_count(0)
    assert page.evaluate('window.__xss') is None, 'payload executed'


def _dialog(page: Page):
    return page.get_by_role('dialog').last


def _notice(page: Page):
    return page.locator('#notice')


# ---- People ------------------------------------------------------------------

def _row(page: Page, login: str):
    return page.locator('#people tbody tr').filter(
        has=page.get_by_role('button', name=f'manage {login}', exact=True))


def _stored(portal: Portal, login: str):
    with portal.app.app_context():
        user = User.query.filter_by(login_id=login).one()
        return user.is_admin, user.disabled


def test_staff_filter_people_and_change_role_and_state(page: Page, portal: Portal):
    _open(page, portal, '/people')
    expect(page.locator('#people-counts')).to_have_text('1 student, 1 staff')

    page.keyboard.press('/')
    page.keyboard.type('sam sam')
    expect(page.locator('#people tbody tr')).to_have_count(1)
    page.get_by_role('button', name=f'manage {STUDENT[0]}').click()
    _dialog(page).get_by_label('role').select_option('staff')
    _dialog(page).get_by_label('state').select_option('disabled')
    _dialog(page).get_by_role('button', name='Save').click()

    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(_notice(page)).to_contain_text(f'Saved {STUDENT[0]}.')
    expect(_row(page, STUDENT[0])).to_contain_text('staff, disabled')
    expect(page.get_by_role('button', name=f'manage {STUDENT[0]}')).to_be_focused()
    assert _stored(portal, STUDENT[0]) == (True, True)


def test_an_account_can_be_managed_with_the_keyboard(page: Page, portal: Portal):
    _open(page, portal, '/people')
    expect(page.locator('#people tbody tr')).to_have_count(2)
    page.keyboard.press('/')
    page.keyboard.type('sam')
    page.keyboard.press('Tab')
    page.keyboard.press('Enter')
    expect(_dialog(page).get_by_label('role')).to_be_focused()
    page.keyboard.press('ArrowDown')
    for _ in ('state', 'create link', 'cancel', 'save'):
        page.keyboard.press('Tab')
    page.keyboard.press('Enter')

    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(page.get_by_role('button', name=f'manage {STUDENT[0]}')).to_be_focused()
    assert _stored(portal, STUDENT[0]) == (True, False)


def test_staff_cannot_change_their_own_role_or_state(page: Page, portal: Portal):
    _open(page, portal, '/people')
    page.get_by_role('button', name='manage staff', exact=True).click()
    expect(_dialog(page).get_by_label('role')).to_be_disabled()
    expect(_dialog(page).get_by_label('state')).to_be_disabled()
    expect(_dialog(page).get_by_role('button', name='Save')).to_have_count(0)


def test_a_refused_change_stays_in_the_dialog(page: Page, portal: Portal):
    page.route(re.compile(r'/admin/students/\d+$'), lambda route: route.fulfill(
        status=409, json={'success': False, 'error': 'Not today <b>.'}))
    _open(page, portal, '/people')
    page.get_by_role('button', name=f'manage {STUDENT[0]}').click()
    _dialog(page).get_by_label('role').select_option('staff')
    _dialog(page).get_by_role('button', name='Save').click()
    expect(_dialog(page).get_by_role('alert')).to_have_text('Not today <b>.')
    expect(_dialog(page).get_by_role('button', name='Save')).to_be_enabled()


# Catches a change that is sent twice, or called failed, because the answer got lost.
@pytest.mark.parametrize('is_made', [True, False])
def test_a_lost_answer_to_a_change_is_checked_and_never_repeated(page: Page, portal: Portal, is_made):
    sent = []

    def lose(route):
        sent.append(route.request)
        if is_made:
            route.fetch()
        route.fulfill(status=502, body='gateway')

    page.route(re.compile(r'/admin/students/\d+$'), lose)
    _open(page, portal, '/people')
    page.get_by_role('button', name=f'manage {STUDENT[0]}').click()
    _dialog(page).get_by_label('state').select_option('disabled')
    _dialog(page).get_by_role('button', name='Save').click()

    if is_made:
        expect(page.get_by_role('dialog')).to_have_count(0)
        expect(_row(page, STUDENT[0])).to_contain_text('disabled')
    else:
        # One look cannot tell that it will not happen, so nothing invites a retry.
        expect(_dialog(page).get_by_role('alert')).to_contain_text('It may have worked')
        expect(_dialog(page).get_by_role('button', name='Save')).to_be_disabled()
    assert len(sent) == 1


# Catches "not done" for a change that was made, because something else about
# the account has changed meanwhile.
def test_a_lost_answer_is_judged_by_what_was_sent(page: Page, portal: Portal):
    def lose(route):
        route.fetch()
        with portal.app.app_context():
            User.query.filter_by(login_id=STUDENT[0]).one().is_admin = True
            db.session.commit()
        route.fulfill(status=502, body='gateway')

    page.route(re.compile(r'/admin/students/\d+$'), lose)
    _open(page, portal, '/people')
    page.get_by_role('button', name=f'manage {STUDENT[0]}').click()
    _dialog(page).get_by_label('state').select_option('disabled')
    _dialog(page).get_by_role('button', name='Save').click()

    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(_row(page, STUDENT[0])).to_contain_text('staff, disabled')


# Where the browser does not let the page copy, the link is still within reach
# of the keyboard.
def test_a_reset_link_can_be_selected_with_the_keyboard(page: Page, portal: Portal):
    _open(page, portal, '/people')
    page.get_by_role('button', name=f'manage {STUDENT[0]}').click()
    page.get_by_role('button', name='Create reset link').click()
    page.get_by_role('button', name='Create link').click()
    field = _dialog(page).get_by_label('reset link', exact=True)
    expect(field).to_be_focused()
    expect(field).to_have_attribute('readonly', '')
    assert field.evaluate('field => field.value.includes("#token=") '
                          '&& field.selectionStart === 0 && field.selectionEnd === field.value.length')
    page.keyboard.press('Tab')
    page.keyboard.press('Shift+Tab')
    expect(field).to_be_focused()


def test_a_reset_link_whose_answer_got_lost_can_be_asked_again(page: Page, portal: Portal):
    page.route('**/reset-link', lambda route: route.abort(), times=1)
    _open(page, portal, '/people')
    page.get_by_role('button', name=f'manage {STUDENT[0]}').click()
    page.get_by_role('button', name='Create reset link').click()
    page.get_by_role('button', name='Create link').click()
    expect(_dialog(page)).to_contain_text('it cannot be shown')

    page.get_by_role('button', name='Create a new link').click()
    page.get_by_role('button', name='Create link').click()
    expect(_dialog(page).get_by_label('reset link', exact=True)).to_have_value(re.compile('#token='))


def test_the_people_page_shows_names_as_text(page: Page, portal: Portal):
    _serve(page, '**/admin/students/full', {'success': True, 'students': [{
        'id': 7, 'login_id': IMG_PAYLOAD, 'full_name': SVG_PAYLOAD, 'email': IMG_PAYLOAD,
        'is_admin': False, 'disabled': False, 'last_login': None,
        'entry_vlan_tag': 1, 'internal_vlan_tag': 2, 'active_vm_count': 0,
    }]})
    _open(page, portal, '/people')
    table = page.locator('#people')
    expect(table).to_contain_text(IMG_PAYLOAD)
    expect(table).to_contain_text(SVG_PAYLOAD)
    table.get_by_role('button', name=re.compile('^manage')).click()
    expect(_dialog(page)).to_contain_text(SVG_PAYLOAD)
    expect(_dialog(page)).to_contain_text(IMG_PAYLOAD)
    _assert_inert(page)


# ---- Groups ------------------------------------------------------------------

def _group_button(page: Page, slug: str):
    return page.locator('#groups .lab').filter(has_text=slug)


def _detail(page: Page):
    return page.locator('.launch__detail')


def _members(portal: Portal, slug: str):
    with portal.app.app_context():
        group = StudentGroup.query.filter_by(name=slug).one_or_none()
        if group is None:
            return None
        return sorted(member.user.login_id for member in
                      StudentGroupMember.query.filter_by(group_id=group.id))


def test_staff_create_a_group_and_see_a_refusal(page: Page, portal: Portal):
    _open(page, portal, '/groups')
    expect(page.locator('#groups')).to_contain_text('There are no groups yet.')

    page.get_by_role('button', name='New group').click()
    _dialog(page).get_by_label('slug').fill('team-1')
    _dialog(page).get_by_role('button', name='Create').click()
    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(_group_button(page, 'team-1')).to_have_attribute('aria-current', 'true')
    expect(_detail(page).get_by_role('heading')).to_have_text('team-1')

    page.get_by_role('button', name='New group').click()
    _dialog(page).get_by_label('slug').fill('team-1')
    _dialog(page).get_by_role('button', name='Create').click()
    expect(_dialog(page).get_by_role('alert')).to_contain_text('already exists')


def test_a_group_created_without_an_answer_is_found(page: Page, portal: Portal):
    page.route('**/admin/groups', lambda route: _lose_answer(route)
               if route.request.method == 'POST' else route.continue_())
    sent = _requests(page, 'POST', '/admin/groups')
    _open(page, portal, '/groups')
    page.get_by_role('button', name='New group').click()
    _dialog(page).get_by_label('slug').fill('team-1')
    _dialog(page).get_by_role('button', name='Create').click()
    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(_group_button(page, 'team-1')).to_be_visible()
    assert len(sent) == 1


# Catches the locked VLAN fields being sent as a change, which the portal refuses
# while the group has machines.
def test_a_group_with_machines_is_saved_without_its_vlans(page: Page, portal: Portal):
    portal.group('team-1', 'Team One', machines=2)
    sent = _requests(page, 'PUT', '/admin/groups/')
    _open(page, portal, '/groups')
    page.get_by_role('button', name='Edit').click()
    expect(_dialog(page).get_by_label('entry VLAN')).to_be_disabled()
    expect(_dialog(page).get_by_label('internal VLAN')).to_be_disabled()
    _dialog(page).get_by_label('name').fill('Renamed')
    _dialog(page).get_by_role('button', name='Save').click()

    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(_detail(page).get_by_role('heading')).to_have_text('Renamed')
    assert json.loads(sent[0].post_data) == {'display_name': 'Renamed'}


def test_a_group_without_machines_is_saved_with_its_vlans(page: Page, portal: Portal):
    portal.group('team-1', 'Team One', vlan=350)
    sent = _requests(page, 'PUT', '/admin/groups/')
    _open(page, portal, '/groups')
    page.get_by_role('button', name='Edit').click()
    entry = _dialog(page).get_by_label('entry VLAN')
    entry.fill(str(int(entry.input_value()) + 1))
    _dialog(page).get_by_role('button', name='Save').click()

    expect(page.get_by_role('dialog')).to_have_count(0)
    assert json.loads(sent[0].post_data) == {'entry_vlan_tag': 351}


# Catches an edit that undoes what another administrator did while the dialog was open.
def test_an_edit_leaves_what_others_changed_meanwhile(page: Page, portal: Portal):
    group_id = portal.group('team-1', 'Team One')
    _open(page, portal, '/groups')
    page.get_by_role('button', name='Edit').click()
    with portal.app.app_context():
        db.session.get(StudentGroup, group_id).display_name = 'Renamed by another'
        db.session.commit()
    _dialog(page).get_by_label('description').fill('My description')
    _dialog(page).get_by_role('button', name='Save').click()

    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(_detail(page).get_by_role('heading')).to_have_text('Renamed by another')
    expect(_detail(page)).to_contain_text('My description')


def test_saving_an_unchanged_group_sends_nothing(page: Page, portal: Portal):
    portal.group('team-1', 'Team One')
    sent = _requests(page, 'PUT', '/admin/groups/')
    _open(page, portal, '/groups')
    page.get_by_role('button', name='Edit').click()
    _dialog(page).get_by_role('button', name='Save').click()

    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(_notice(page)).to_contain_text('Nothing was changed.')
    assert not sent


# Catches "Destroy" offered again with the count from before some machines were
# destroyed.
def test_a_delete_that_only_partly_worked_starts_over(page: Page, portal: Portal):
    group_id = portal.group('team-1', 'Team One', machines=2)
    sent = []

    def answer(route):
        sent.append(route.request.url.partition('?')[2])
        if sent[-1]:
            route.fulfill(status=500, json={'error': 'Cascade destroy partially failed: 1 VM(s) left.',
                                            'failed_vmids': [1]})
        else:
            route.fulfill(status=409, json={'error': 'Group has active VMs.', 'active_vm_count': 2,
                                            'stranded_vm_count': 0})

    page.route(re.compile(rf'/admin/groups/{group_id}(\?.*)?$'), lambda route: answer(route)
               if route.request.method == 'DELETE' else route.continue_())
    _open(page, portal, '/groups')
    page.get_by_role('button', name='Delete').click()
    _dialog(page).get_by_role('button', name='Delete').click()
    _dialog(page).get_by_role('button', name='Destroy and delete').click()

    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(_notice(page)).to_contain_text('partially failed: 1 VM(s) left.')

    page.get_by_role('button', name='Delete').click()
    _dialog(page).get_by_role('button', name='Delete').click()
    expect(_dialog(page)).to_contain_text('Destroy its machines too?')
    assert sent == ['', 'confirm_destroy=1', '']


def test_deleting_a_group_without_machines_asks_once(page: Page, portal: Portal):
    portal.group('team-1', 'Team One')
    portal.group('team-2', 'Team Two', vlan=360)
    _open(page, portal, '/groups')
    page.get_by_role('button', name='Delete').click()
    expect(_dialog(page)).to_contain_text('Team One (team-1) is deleted.')
    _dialog(page).get_by_role('button', name='Delete').click()

    expect(_notice(page)).to_contain_text('Group Team One deleted.')
    expect(_detail(page).get_by_role('heading')).to_be_focused()
    expect(_group_button(page, 'team-1')).to_have_count(0)
    expect(_group_button(page, 'team-2')).to_have_attribute('aria-current', 'true')
    assert _members(portal, 'team-1') is None


def test_deleting_a_group_with_machines_asks_a_second_time(page: Page, portal: Portal):
    group_id = portal.group('team-1', 'Team One', machines=1)
    sent = []

    def answer(route):
        sent.append(route.request.url)
        if 'confirm_destroy=1' in route.request.url:
            route.fulfill(json={'deleted': True, 'active_vms_destroyed': 2, 'stranded_vms_destroyed': 1})
        else:
            route.fulfill(status=409, json={'error': 'Group has active VMs.', 'active_vm_count': 2,
                                            'stranded_vm_count': 1})

    page.route(re.compile(rf'/admin/groups/{group_id}(\?.*)?$'), lambda route: answer(route)
               if route.request.method == 'DELETE' else route.continue_())
    _open(page, portal, '/groups')
    page.get_by_role('button', name='Delete').click()
    _dialog(page).get_by_role('button', name='Delete').click()
    expect(_dialog(page)).to_contain_text('Its 3 machines are destroyed')
    assert len(sent) == 1

    _dialog(page).get_by_role('button', name='Destroy and delete').click()
    expect(page.get_by_role('dialog')).to_have_count(0)
    assert len(sent) == 2 and sent[1].endswith('?confirm_destroy=1')


# Catches a refusal that no confirmation can lift being offered as "destroy 0 machines?".
def test_a_delete_refused_for_another_reason_asks_nothing_more(page: Page, portal: Portal):
    group_id = portal.group('team-1')
    page.route(f'**/admin/groups/{group_id}', lambda route: route.fulfill(
        status=409, json={'error': 'A deploy for this group is in progress.'})
        if route.request.method == 'DELETE' else route.continue_())
    _open(page, portal, '/groups')
    page.get_by_role('button', name='Delete').click()
    _dialog(page).get_by_role('button', name='Delete').click()
    expect(_dialog(page).get_by_role('alert')).to_have_text('A deploy for this group is in progress.')
    expect(page.get_by_role('dialog')).to_have_count(1)


def test_staff_add_and_remove_members(page: Page, portal: Portal):
    portal.group('team-1')
    _open(page, portal, '/groups')
    expect(_detail(page)).to_contain_text('This group has no members.')
    field = page.get_by_label('Add a person')

    field.fill('nobody')
    field.press('Enter')
    expect(_detail(page).get_by_role('alert')).to_contain_text("no user with login_id='nobody'")

    field.fill(f'  {STUDENT[0].upper()} ')
    field.press('Enter')
    expect(_detail(page).locator('tbody tr')).to_contain_text(STUDENT[0])
    expect(field).to_have_value('')
    expect(field).to_be_focused()
    expect(_group_button(page, 'team-1')).to_contain_text('1 person')

    page.get_by_role('button', name=f'remove {STUDENT[0]}').click()
    expect(_detail(page)).to_contain_text('This group has no members.')
    assert _members(portal, 'team-1') == []


def test_removing_a_member_of_a_group_with_machines_warns(page: Page, portal: Portal):
    portal.group('team-1', 'Team One', members=[STUDENT[0]], machines=2)
    _open(page, portal, '/groups')
    page.get_by_role('button', name=f'remove {STUDENT[0]}').click()
    expect(_dialog(page)).to_contain_text('can then no longer reach the 2 machines of Team One')
    _dialog(page).get_by_role('button', name='Cancel').click()
    assert _members(portal, 'team-1') == [STUDENT[0]]

    page.get_by_role('button', name=f'remove {STUDENT[0]}').click()
    _dialog(page).get_by_role('button', name='Remove').click()
    expect(_detail(page)).to_contain_text('This group has no members.')
    assert _members(portal, 'team-1') == []


# Catches an answer about one group that is shown, or typed over, in another.
def test_the_answer_to_an_add_stays_with_its_group(page: Page, portal: Portal):
    portal.group('team-1', 'Team One')
    portal.group('team-2', 'Team Two', vlan=360)
    held = []
    page.route(re.compile(r'/admin/groups/\d+/members$'), lambda route: held.append(route)
               if route.request.method == 'POST' else route.continue_())
    _open(page, portal, '/groups')
    field = page.get_by_label('Add a person')
    field.fill('nobody')
    field.press('Enter')
    expect(_detail(page).get_by_role('button', name='add the person')).to_be_disabled()

    _group_button(page, 'team-2').click()
    expect(_detail(page).get_by_role('heading')).to_have_text('Team Two')
    field.fill(STUDENT[0])
    held[0].continue_()

    expect(_notice(page)).to_contain_text('Team One')
    expect(_notice(page)).to_contain_text("no user with login_id='nobody'")
    expect(field).to_have_value(STUDENT[0])
    expect(_detail(page).get_by_role('alert')).to_be_empty()


def _upload(page: Page, text: str):
    page.get_by_role('button', name='Upload YAML').click()
    _dialog(page).get_by_label('file').set_input_files(
        files=[{'name': 'groups.yaml', 'mimeType': 'text/yaml', 'buffer': text.encode()}])
    _dialog(page).get_by_role('button', name='Preview').click()


def test_staff_preview_and_apply_a_yaml_plan(page: Page, portal: Portal):
    portal.group('team-1', 'Old name')
    _open(page, portal, '/groups')
    _upload(page, f'groups:\n'
                  f'  - name: team-1\n    display_name: New name\n'
                  f'  - name: team-2\n    display_name: Team Two\n    members: [{STUDENT[0]}, ghost]\n')
    plan = page.locator('#plan')
    expect(plan.get_by_role('heading')).to_have_text('Plan from groups.yaml')
    expect(plan.locator('tbody tr').filter(has_text='team-2')).to_contain_text('add')
    expect(plan.locator('tbody tr').filter(has_text='team-1')).to_contain_text('update')
    expect(plan).to_contain_text('is not a user or whitelisted student')
    assert _members(portal, 'team-2') is None

    plan.get_by_role('button', name='Apply changes').click()
    _dialog(page).get_by_role('button', name='Apply').click()
    expect(_notice(page)).to_contain_text('Applied: 1 created, 1 updated.')
    expect(plan).to_be_hidden()
    expect(_group_button(page, 'team-2')).to_be_visible()
    assert _members(portal, 'team-2') == [STUDENT[0]]


# Catches a member who was added after the preview being removed unseen.
def test_a_plan_that_changed_since_the_preview_is_shown_again(page: Page, portal: Portal):
    portal.group('team-1', 'Old name')
    group_id = portal.group('team-2', 'Team Two', vlan=360)
    _open(page, portal, '/groups')
    _upload(page, 'groups:\n'
                  '  - name: team-1\n    display_name: New name\n'
                  '  - name: team-2\n    display_name: Team Two\n')
    plan = page.locator('#plan')
    expect(plan.locator('tbody tr')).to_have_count(1)
    with portal.app.app_context():
        student = User.query.filter_by(login_id=STUDENT[0]).one()
        db.session.add(StudentGroupMember(group_id=group_id, user_id=student.id))
        db.session.commit()

    plan.get_by_role('button', name='Apply changes').click()
    _dialog(page).get_by_role('button', name='Apply').click()
    expect(_notice(page)).to_contain_text('have changed since this preview')
    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(plan.locator('tbody tr')).to_have_count(2)
    assert _members(portal, 'team-2') == [STUDENT[0]]

    plan.get_by_role('button', name='Apply changes').click()
    _dialog(page).get_by_role('button', name='Apply').click()
    expect(_notice(page)).to_contain_text('Applied: 0 created, 2 updated.')
    assert _members(portal, 'team-2') == []


def test_a_yaml_file_with_errors_cannot_be_applied(page: Page, portal: Portal):
    _open(page, portal, '/groups')
    _upload(page, 'not: groups\n')
    expect(_dialog(page).get_by_role('alert')).to_have_text('"groups" must be a list')
    _dialog(page).get_by_role('button', name='Cancel').click()

    _upload(page, 'groups:\n  - name: Bad Slug\n    display_name: x\n')
    plan = page.locator('#plan')
    expect(plan).to_contain_text('slug must match')
    expect(plan.get_by_role('button', name='Apply changes')).to_have_count(0)
    plan.get_by_role('button', name='Discard').click()
    expect(plan).to_be_hidden()


def test_group_views_show_names_as_text(page: Page, portal: Portal):
    portal.sign_in(page)
    created = page.request.post(f'{portal.url}/admin/groups', data={
        'name': 'xss', 'display_name': IMG_PAYLOAD, 'description': SVG_PAYLOAD})
    assert created.status == 201, created.text()
    group_id = created.json()['group']['id']
    _serve(page, f'**/admin/groups/{group_id}/members', {'members': [{
        'user_id': 4, 'user_login_id': IMG_PAYLOAD, 'user_full_name': SVG_PAYLOAD}]})
    _serve(page, '**/admin/groups/yaml/preview', {
        'plan_token': 'x', 'errors': [IMG_PAYLOAD], 'warnings': [SVG_PAYLOAD], 'diff': {
            'groups_to_add': [{'name': SVG_PAYLOAD, 'display_name': IMG_PAYLOAD,
                               'entry_vlan_tag': 1, 'internal_vlan_tag': 2}],
            'groups_to_update': [], 'members_to_set_by_group': {SVG_PAYLOAD: [IMG_PAYLOAD]}}})
    page.goto(f'{portal.url}/groups')

    expect(page.locator('#groups .lab')).to_contain_text(IMG_PAYLOAD)
    detail = _detail(page)
    expect(detail.get_by_role('heading')).to_have_text(IMG_PAYLOAD)
    expect(detail).to_contain_text(SVG_PAYLOAD)
    expect(detail.locator('tbody')).to_contain_text(IMG_PAYLOAD)
    page.get_by_role('button', name='Edit').click()
    expect(_dialog(page).get_by_label('name')).to_have_value(IMG_PAYLOAD)
    expect(_dialog(page).get_by_label('description')).to_have_value(SVG_PAYLOAD)
    _dialog(page).get_by_role('button', name='Cancel').click()
    _upload(page, 'groups: []\n')
    expect(page.locator('#plan')).to_contain_text(IMG_PAYLOAD)
    expect(page.locator('#plan')).to_contain_text(SVG_PAYLOAD)
    _assert_inert(page)


# Catches a phone that shows list and details at once, or a Back button that
# leaves the page instead of returning to the list.
def test_on_a_phone_the_list_and_the_details_take_turns(page: Page, portal: Portal):
    portal.group('team-1', 'Team One')
    portal.group('team-2', 'Team Two', vlan=360)
    page.set_viewport_size({'width': 390, 'height': 844})
    _open(page, portal, '/groups')
    expect(_group_button(page, 'team-1')).to_be_visible()
    expect(_detail(page)).to_be_hidden()

    _group_button(page, 'team-2').click()
    expect(page).to_have_url(re.compile(r'#group=\d+$'))
    expect(_detail(page).get_by_role('heading')).to_be_focused()
    expect(_detail(page).get_by_role('heading')).to_have_text('Team Two')
    expect(_group_button(page, 'team-1')).to_be_hidden()

    page.go_back()
    expect(_group_button(page, 'team-1')).to_be_visible()
    expect(_detail(page)).to_be_hidden()

    _group_button(page, 'team-1').click()
    page.get_by_role('link', name='All groups').click()
    expect(_group_button(page, 'team-1')).to_be_focused()

    # Deleting the open group leads back to the list.
    _group_button(page, 'team-1').click()
    page.get_by_role('button', name='Delete').click()
    _dialog(page).get_by_role('button', name='Delete').click()
    expect(_group_button(page, 'team-2')).to_be_focused()
    expect(_detail(page)).to_be_hidden()


# ---- Settings ----------------------------------------------------------------

def test_test_alerts_list_each_channel(page: Page, portal: Portal):
    sent = []

    def answer(route):
        sent.append(route.request.post_data)
        route.fulfill(json={'success': False, 'results': {
            'file': {'status': 'sent'}, 'database': {'status': 'sent'},
            'email': {'status': 'skipped', 'error': 'Not requested'},
            'webhook': {'status': 'failed', 'error': IMG_PAYLOAD}}})

    page.route('**/admin/test-alerts', answer)
    _open(page, portal, '/settings')
    page.get_by_label('Email').uncheck()
    page.get_by_role('button', name='Send test').click()

    results = page.locator('#alert-results')
    expect(results.locator('tbody tr')).to_have_count(3)
    expect(results.locator('tbody tr').filter(has_text='webhook')).to_contain_text('failed')
    expect(results).to_contain_text(IMG_PAYLOAD)
    expect(results).to_contain_text('Not every channel sent the test.')
    assert re.search(r'name="test_email"\r\n\r\nfalse', sent[0])
    assert re.search(r'name="test_webhook"\r\n\r\ntrue', sent[0])
    _assert_inert(page)

    page.get_by_label('Webhook').uncheck()
    page.get_by_role('button', name='Send test').click()
    expect(results).to_have_text('Choose email, webhook or both.')
    assert len(sent) == 1


def test_the_catalog_errors_are_listed_as_text(page: Page, portal: Portal):
    _serve(page, '**/templates', {'success': True, 'deployment_groups': [],
                                  'config_errors': [IMG_PAYLOAD], 'config_notes': [SVG_PAYLOAD]})
    _open(page, portal, '/settings')
    catalog = page.locator('#catalog')
    expect(catalog).to_contain_text(IMG_PAYLOAD)
    expect(catalog).to_contain_text(SVG_PAYLOAD)
    _assert_inert(page)


# Catches "no errors" on the page when the portal has said nothing of the kind.
@pytest.mark.parametrize('answer, words', [
    ({'success': False, 'error': 'An unexpected error occurred'}, 'An unexpected error occurred'),
    ({'success': True, 'deployment_groups': []}, 'did not say whether the catalog has errors'),
])
def test_an_unknown_catalog_is_not_called_clean(page: Page, portal: Portal, answer, words):
    page.route('**/templates', lambda route: route.fulfill(json=answer), times=1)
    _open(page, portal, '/settings')
    catalog = page.locator('#catalog')
    expect(catalog).to_contain_text(words)
    expect(catalog).not_to_contain_text('has no errors')
    catalog.get_by_role('button', name='Try again').click()
    expect(catalog).to_contain_text('The lab catalog has no errors.')


def test_a_page_that_cannot_load_offers_to_try_again(page: Page, portal: Portal):
    page.route('**/admin/students/full', lambda route: route.abort(), times=1)
    _open(page, portal, '/people')
    expect(page.locator('#people')).to_contain_text('The portal did not answer.')
    page.get_by_role('button', name='Try again').click()
    expect(page.locator('#people')).to_contain_text(STUDENT[0])
