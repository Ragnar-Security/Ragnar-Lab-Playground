"""The staff pages in a browser: what staff can do there, what happens when the
portal refuses or does not answer, and that names from others stay text.

What the portal says about labs and jobs is decided by each test, with the
examples in tests/fixtures/lab_api."""

import json
import re
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Page, expect

from app.models import StudentGroup, StudentGroupMember, StudentLabAssignment, User, VMRecord, db
from tests.integration.live_portal import (  # noqa: F401  (fixtures)
    STUDENT, Portal, no_test_stack, portal,
)
from tests.lab_api import case
from tests.terminals import boxes_of, only_new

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


# ---- Machines ----------------------------------------------------------------

JOBS_ALL = re.compile(r'/api/jobs\?scope=all')
LABS = re.compile(r'/api/labs\?')


def _two_labs(portal: Portal):
    """Machines 1, 2 and 3 of student01, and 13 of student02; returns the facts
    about them that GET /api/labs has."""
    up, masked = case('labs', 'all_up')['lab'], case('labs', 'all_masked')['lab']
    up['staff']['owner'], masked['staff']['owner'] = 'student01', 'student02'
    masked['hosts'] = [host for host in masked['hosts'] if host['staff']['record_id'] == 13]
    for lab in (up, masked):
        for host in lab['hosts']:
            portal.machine(host['staff']['record_id'], lab['staff']['owner'],
                           f"{lab['name']}/{host['name']}", deployment_id=lab['launch'])
    return [up, masked]


def _under_way(page: Page, labs=(), jobs=(), unsettled=()):
    """Answers what the portal cannot yet. The test may change the returned
    lists; the page asks for them again."""
    state = {'jobs': list(jobs), 'unsettled': list(unsettled)}
    page.route(LABS, lambda route: route.fulfill(json={'success': True, 'labs': list(labs)}))

    def jobs_and_terminals(route):
        after = parse_qs(urlsplit(route.request.url).query).get('after', [])
        route.fulfill(json={'success': True, **state, 'terminals': only_new(boxes_of(state['jobs']), after)})
    page.route(JOBS_ALL, jobs_and_terminals)
    return state


def _machine_row(page: Page, record_id: int):
    return page.locator(f'#machines tr[data-key^="{record_id}/"]')


def _tick(page: Page, record_id: int):
    page.locator(f'#machines [data-select^="{record_id}/"]').check()


def _reload_lists(page: Page):
    """As when somebody comes back to the tab."""
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")


def _remove(portal: Portal, record_id: int):
    with portal.app.app_context():
        record = db.session.get(VMRecord, record_id)
        record.destroyed, record.destroyed_at = True, datetime.now()
        db.session.commit()


def _sent_ids(page: Page):
    """Answers destroys, and collects the ids of each."""
    sent = []

    def answer(route):
        sent.append([machine['id'] for machine in json.loads(route.request.post_data)['machines']])
        route.fulfill(status=202, json=case('answers', 'bulk_destroy_accepted')['answer'])

    page.route('**/admin/bulk-destroy', answer)
    return sent


def test_machines_are_listed_at_once_and_completed_when_the_labs_arrive(page: Page, portal: Portal):
    labs = _two_labs(portal)
    held = []
    page.route(LABS, lambda route: held.append(route))
    page.route(JOBS_ALL, lambda route: route.fulfill(
        json={'success': True, 'jobs': [], 'terminals': [], 'unsettled': []}))
    _open(page, portal, '/machines')
    expect(_machine_row(page, 1)).to_contain_text('student01')
    expect(page.locator('#machines-counts')).to_have_text('4 machines, 2 owners')
    expect(_machine_row(page, 1)).not_to_contain_text('10.101.4.12')

    held[0].fulfill(json={'success': True, 'labs': labs})
    expect(_machine_row(page, 1)).to_contain_text('10.101.4.12')
    expect(page.locator('#machines-counts')).to_have_text('4 up, 2 owners')


def test_the_machine_list_can_be_filtered(page: Page, portal: Portal):
    _under_way(page, _two_labs(portal))
    _open(page, portal, '/machines')
    expect(page.locator('#machines tbody tr')).to_have_count(4)
    page.keyboard.press('/')
    page.keyboard.type('owner:student02 lab:small')
    expect(page.locator('#machines tbody tr')).to_have_count(1)
    page.get_by_role('searchbox').fill('nothing at all')
    expect(page.locator('#machines')).to_contain_text('No machine matches this filter.')


def test_two_machines_of_two_owners_are_destroyed_with_their_ids_only(page: Page, portal: Portal):
    state = _under_way(page, _two_labs(portal))
    sent = _sent_ids(page)
    _open(page, portal, '/machines')
    expect(_machine_row(page, 13)).to_contain_text('student02')
    _tick(page, 1)
    _tick(page, 13)
    expect(page.locator('#selected-count')).to_have_text('2 selected')

    page.get_by_role('button', name='Destroy', exact=True).click()
    expect(_dialog(page).get_by_role('heading')).to_have_text('Destroy 2 machines?')
    expect(_dialog(page)).to_contain_text('2 machines of 2 owners')
    expect(_dialog(page)).to_contain_text('attacker of student01')
    expect(_dialog(page)).to_contain_text('attacker of student02')
    assert not sent
    state['jobs'] = [case('jobs', 'staff_bulk_running')['job']]
    _dialog(page).get_by_role('button', name='Destroy').click()

    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(page.locator('#machine-jobs')).to_contain_text('3 machines')
    assert [sorted(ids) for ids in sent] == [[1, 13]]
    expect(page.locator('#selected-actions')).to_be_hidden()


# Catches a tick that stays on a row and so moves to another machine, and a
# machine that is gone but still counted.
def test_a_tick_stays_with_its_machine(page: Page, portal: Portal):
    _under_way(page, _two_labs(portal))
    sent = _sent_ids(page)
    _open(page, portal, '/machines')
    _tick(page, 2)
    _tick(page, 13)
    _remove(portal, 13)
    portal.machine(20, 'student00')   # newer, so it stands first now
    _reload_lists(page)

    expect(_machine_row(page, 20)).to_be_visible()
    expect(page.locator('#selected-count')).to_have_text('1 selected')
    expect(page.locator('#machines input:checked')).to_have_count(1)
    expect(page.locator('#machines [data-select^="2/"]')).to_be_checked()
    page.get_by_role('button', name='Destroy', exact=True).click()
    _dialog(page).get_by_role('button', name='Destroy').click()
    expect(page.get_by_role('dialog')).to_have_count(0)
    assert sent == [[2]]


def test_a_filter_that_hides_a_ticked_machine_unticks_it(page: Page, portal: Portal):
    _under_way(page, _two_labs(portal))
    _open(page, portal, '/machines')
    page.get_by_label('select all shown').check()
    expect(page.locator('#selected-count')).to_have_text('4 selected')
    page.get_by_role('searchbox').fill('owner:student02')
    expect(page.locator('#selected-count')).to_have_text('1 selected')
    page.get_by_role('searchbox').fill('')
    expect(page.locator('#machines input:checked')).to_have_count(1)


def test_a_confirmation_is_about_the_machine_it_was_opened_for(page: Page, portal: Portal):
    _under_way(page, _two_labs(portal))
    sent = _sent_ids(page)
    _open(page, portal, '/machines')
    page.get_by_role('button', name='destroy attacker of student01').click()
    expect(_dialog(page)).to_contain_text('attacker of student01')
    _remove(portal, 1)
    portal.machine(20, 'student00')
    _reload_lists(page)
    expect(_machine_row(page, 20)).to_be_attached()
    _dialog(page).get_by_role('button', name='Destroy').click()
    expect(page.get_by_role('dialog')).to_have_count(0)
    assert sent == [[1]]


def _replace(portal: Portal, record_id: int):
    """Another lab gets the row of this machine, as after a destroy and a launch."""
    with portal.app.app_context():
        record = db.session.get(VMRecord, record_id)
        record.vmid, record.deployment_id, record.student_name = 9900, 'f' * 32, 'student09'
        db.session.commit()


# Catches a tick or an open question that passes to the machine which has the row
# of the chosen one now.
@pytest.mark.parametrize('action', ['destroy', 'extend'])
def test_a_machine_that_has_taken_the_row_of_another_is_left_alone(page: Page, portal: Portal, action):
    _under_way(page, _two_labs(portal))
    _open(page, portal, '/machines')
    _tick(page, 1)
    _tick(page, 2)
    page.locator('#selected-actions').get_by_role('button', name=action.title()).click()
    _replace(portal, 1)
    before = _expiry(portal, 1), _expiry(portal, 2)
    _dialog(page).get_by_role('button', name=action.title()).click()

    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(_notice(page)).to_contain_text('1 of 2 is not there any more. Nothing was done.')
    expect(_machine_row(page, 1)).to_contain_text('student09')
    expect(page.locator('#selected-count')).to_have_text('1 selected')
    expect(page.locator('#machines [data-select^="2/"]')).to_be_checked()
    assert (_expiry(portal, 1), _expiry(portal, 2)) == before


def _expiry(portal: Portal, record_id: int):
    with portal.app.app_context():
        return db.session.get(VMRecord, record_id).expires_at


def test_extending_adds_a_day(page: Page, portal: Portal):
    _under_way(page, _two_labs(portal))
    _open(page, portal, '/machines')
    before = _expiry(portal, 1), _expiry(portal, 2)
    page.get_by_role('button', name='extend attacker of student01').click()
    expect(_dialog(page).get_by_role('heading')).to_have_text('Extend 1 machine by 24 hours?')
    _dialog(page).get_by_role('button', name='Extend').click()
    expect(_notice(page)).to_contain_text('Extended 1 machine by 24 hours.')
    assert (_expiry(portal, 1), _expiry(portal, 2)) == (before[0] + timedelta(days=1), before[1])


# Extending twice adds two days, so a lost answer must not lead to a second send.
def test_a_lost_answer_to_extend_is_not_repeated(page: Page, portal: Portal):
    _under_way(page, _two_labs(portal))
    sent = _requests(page, 'POST', '/admin/bulk-extend')
    page.route('**/admin/bulk-extend', _lose_answer)
    _open(page, portal, '/machines')
    before = _expiry(portal, 1)
    page.get_by_role('button', name='extend attacker of student01').click()
    _dialog(page).get_by_role('button', name='Extend').click()
    expect(_dialog(page).get_by_role('alert')).to_contain_text('did not confirm')
    expect(_dialog(page).get_by_role('button', name='Extend')).to_be_disabled()
    _dialog(page).get_by_role('button', name='Close').click()
    expect(_notice(page)).to_contain_text('The portal did not confirm the change.')
    assert len(sent) == 1 and _expiry(portal, 1) == before + timedelta(days=1)


# A later end may be somebody else's doing: it says nothing about a request that
# never arrived.
def test_a_later_end_is_not_taken_for_an_answer(page: Page, portal: Portal):
    _under_way(page, _two_labs(portal))

    def lost_on_the_way(route):
        with portal.app.app_context():
            db.session.get(VMRecord, 1).expires_at += timedelta(days=1)
            db.session.commit()
        route.fulfill(status=504, body='Gateway Time-out')

    page.route('**/admin/bulk-extend', lost_on_the_way)
    _open(page, portal, '/machines')
    page.get_by_role('button', name='extend attacker of student01').click()
    _dialog(page).get_by_role('button', name='Extend').click()
    expect(_dialog(page).get_by_role('alert')).to_contain_text('did not confirm')
    _dialog(page).get_by_role('button', name='Close').click()
    expect(_notice(page)).not_to_contain_text('Extended')


def test_removed_machines_are_listed_without_actions(page: Page, portal: Portal):
    _under_way(page, _two_labs(portal))
    _remove(portal, 13)
    _open(page, portal, '/machines')
    page.get_by_label('removed').check()
    expect(page.locator('#machines tbody tr')).to_have_count(1)
    expect(_machine_row(page, 13)).to_contain_text('student02')
    expect(page.locator('#machines button, #machines input')).to_have_count(0)
    expect(page.locator('#selection')).to_be_hidden()


def test_a_job_can_be_hidden_started_again_and_reported(page: Page, portal: Portal):
    job = case('jobs', 'staff_failed')['job']
    state = _under_way(page, jobs=[job])
    sent = []

    def hide(route):
        sent.append('hide')
        state['jobs'] = []
        route.fulfill(json={'success': True})

    def create(route):
        sent.append(route.request.post_data)
        route.fulfill(status=202, json=case('answers', 'launch_accepted_staff')['answer'])

    page.route(f"**/api/terminals/{job['terminal']}/hide", hide)
    page.route('**/create', create)
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
    _open(page, portal, '/machines')
    jobs = page.locator('#machine-jobs')
    expect(jobs).to_contain_text(job['staff']['detail'])

    jobs.get_by_role('button', name=f"copy report of what happened to {job['lab']}").click()
    expect(jobs.get_by_role('button', name=f"copy report of what happened to {job['lab']}")).to_have_text('copied')
    assert job['id'] in page.evaluate('navigator.clipboard.readText()')

    jobs.get_by_role('button', name=f"Try again: {job['lab']}").click()
    expect(jobs.get_by_role('button', name=f"Hide {job['lab']}")).to_be_enabled()
    for name, value in job['retry'].items():
        assert f'name="{name}"\r\n\r\n{value}' in sent[0]

    jobs.get_by_role('button', name=f"Hide {job['lab']}").click()
    expect(jobs).to_be_empty()
    assert sent[1] == 'hide'


# Catches a list that still shows machines after their destroy has ended.
def test_the_list_is_loaded_again_when_a_job_ends(page: Page, portal: Portal):
    state = _under_way(page, _two_labs(portal), jobs=[case('jobs', 'staff_bulk_running')['job']])
    _open(page, portal, '/machines')
    expect(_machine_row(page, 13)).to_be_visible()
    _remove(portal, 13)
    state['jobs'] = [case('jobs', 'staff_bulk_done')['job']]
    expect(_machine_row(page, 13)).to_have_count(0, timeout=8000)
    expect(page.locator('#machine-jobs')).to_be_empty()


def test_clearing_an_unsettled_launch_asks_first_and_names_place_and_number(page: Page, portal: Portal):
    launch = case('unsettled', 'not_provable')['unsettled']
    state = _under_way(page, unsettled=[launch])
    sent = []

    def clear(route):
        sent.append(route.request.url)
        state['unsettled'] = []
        route.fulfill(json={'success': True})

    page.route('**/admin/unsettled/*/clear', clear)
    _open(page, portal, '/machines')
    page.get_by_role('button', name=f"clear {launch['lab']} of {launch['owner']}").click()
    expect(_dialog(page)).to_contain_text(
        f"Check at Proxmox that no machine with number 9107 on {launch['machines'][0]['node']} exists.")
    _dialog(page).get_by_role('button', name='Cancel').click()
    assert not sent

    page.get_by_role('button', name=f"clear {launch['lab']} of {launch['owner']}").click()
    _dialog(page).get_by_role('button', name='Clear').click()
    expect(_notice(page)).to_contain_text(f"{launch['owner']} can launch again")
    expect(page.locator('#machine-jobs')).to_be_empty()
    assert sent[0].endswith(f"/admin/unsettled/{launch['deployment']}/clear")


def test_a_launch_that_somebody_else_has_cleared_leaves_the_list(page: Page, portal: Portal):
    launch = case('unsettled', 'not_provable')['unsettled']
    state = _under_way(page, unsettled=[launch])

    def already_gone(route):
        state['unsettled'] = []
        route.fulfill(status=404, json={'success': False, 'error': 'There is no such launch.'})

    page.route('**/admin/unsettled/*/clear', already_gone)
    _open(page, portal, '/machines')
    page.get_by_role('button', name=f"clear {launch['lab']} of {launch['owner']}").click()
    _dialog(page).get_by_role('button', name='Clear').click()
    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(_notice(page)).to_contain_text('settled meanwhile')
    expect(page.locator('#machine-jobs')).to_be_empty()


# The list of jobs may fail right after the portal has taken the request on.
def test_an_accepted_destroy_is_shown_when_the_jobs_cannot_be_read(page: Page, portal: Portal):
    _under_way(page, _two_labs(portal))
    accepted = case('answers', 'bulk_destroy_accepted')['answer']
    _open(page, portal, '/machines')
    page.get_by_role('button', name='destroy attacker of student01').click()
    page.route(JOBS_ALL, lambda route: route.fulfill(status=500, body='broken'))
    page.route('**/admin/bulk-destroy', lambda route: route.fulfill(status=202, json=accepted))
    _dialog(page).get_by_role('button', name='Destroy').click()
    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(page.locator('#machine-jobs')).to_contain_text(accepted['job']['lab'])
    expect(page.locator('#machines-problem')).to_contain_text('What is under way could not be loaded.')


def test_the_machines_page_shows_names_as_text(page: Page, portal: Portal):
    portal.machine(1, IMG_PAYLOAD, f'{SVG_PAYLOAD}/{IMG_PAYLOAD}')
    job = case('jobs', 'staff_failed')['job']
    job['lab'], job['staff']['detail'] = IMG_PAYLOAD, SVG_PAYLOAD
    launch = case('unsettled', 'not_provable')['unsettled']
    launch['lab'], launch['owner'], launch['last_look'] = IMG_PAYLOAD, SVG_PAYLOAD, IMG_PAYLOAD
    _under_way(page, jobs=[job], unsettled=[launch])
    _open(page, portal, '/machines')
    expect(page.locator('#machines')).to_contain_text(IMG_PAYLOAD)
    expect(page.locator('#machines')).to_contain_text(SVG_PAYLOAD)
    expect(page.locator('#machine-jobs')).to_contain_text(SVG_PAYLOAD)
    page.get_by_role('button', name=re.compile('^destroy ')).click()
    expect(_dialog(page)).to_contain_text(SVG_PAYLOAD)
    _assert_inert(page)


def test_a_list_that_cannot_be_completed_says_so(page: Page, portal: Portal):
    _two_labs(portal)
    page.route(LABS, lambda route: route.abort())
    page.route(JOBS_ALL, lambda route: route.abort())
    _open(page, portal, '/machines')
    expect(_machine_row(page, 1)).to_contain_text('student01')
    expect(page.locator('#machines-problem')).to_contain_text('Addresses, states and times could not be loaded.')
    expect(page.locator('#machines-problem')).to_contain_text('What is under way could not be loaded.')


# ---- Access ------------------------------------------------------------------

def _offer(page: Page, *labs):
    page.route('**/templates', lambda route: route.fulfill(json={'success': True, 'deployment_groups': [
        {'display_name': name, 'group_mode': False, 'koth_mode': False, 'admin_only': False}
        for name in labs]}))


def _chosen(portal: Portal, lab: str):
    with portal.app.app_context():
        return sorted(one.user.login_id for one in
                      StudentLabAssignment.query.filter_by(deployment_group_name=lab))


def _choose(portal: Portal, lab: str, *logins):
    with portal.app.app_context():
        for login in logins:
            user = User.query.filter_by(login_id=login).one()
            db.session.add(StudentLabAssignment(user_id=user.id, deployment_group_name=lab))
        db.session.commit()


def _change(page: Page, lab: str):
    page.get_by_role('button', name=f'change {lab}').click()


def _save(page: Page):
    _dialog(page).get_by_role('button', name='Save').click()


def _lab_row(page: Page, lab: str):
    return page.locator('#access tbody tr').filter(
        has=page.get_by_role('button', name=f'change {lab}', exact=True))


def test_staff_open_a_lab_to_chosen_people(page: Page, portal: Portal):
    portal.account('student02', 'student-pass-2', full_name='Robin Test')
    _offer(page, 'Pivot', 'Recon')
    _open(page, portal, '/access')
    expect(_lab_row(page, 'Pivot')).to_contain_text('everyone')
    _change(page, 'Pivot')
    expect(_dialog(page).get_by_label('Sam Sample')).to_be_hidden()
    _dialog(page).get_by_label('chosen people').check()
    expect(_dialog(page)).to_contain_text('Everyone else stops seeing this lab. Running labs stay.')

    find = _dialog(page).get_by_role('searchbox', name='find a person')
    find.fill('robin')
    expect(_dialog(page).get_by_label('Sam Sample')).to_be_hidden()
    find.press('Enter')
    expect(page.get_by_role('dialog')).to_have_count(1)
    _dialog(page).get_by_label('Robin Test').check()
    _save(page)

    expect(_notice(page)).to_contain_text('Saved who can launch Pivot.')
    expect(_lab_row(page, 'Pivot')).to_contain_text('Robin Test')
    expect(page.get_by_role('button', name='change Pivot')).to_be_focused()
    assert _chosen(portal, 'Pivot') == ['student02'] and _chosen(portal, 'Recon') == []


# Two people at two screens: the second must not build on a list that is gone,
# or the lab could end up open to everyone without anybody having asked for it.
def test_a_change_made_from_an_old_list_saves_nothing_and_shows_the_new_one(page: Page, portal: Portal):
    portal.account('student02', 'student-pass-2', full_name='Robin Test')
    portal.account('student03', 'student-pass-3', full_name='Kim Placeholder')
    _choose(portal, 'Pivot', STUDENT[0])
    _offer(page, 'Pivot')
    _open(page, portal, '/access')
    _change(page, 'Pivot')
    _choose(portal, 'Pivot', 'student03')
    _dialog(page).get_by_label('Sam Sample').uncheck()
    _dialog(page).get_by_label('Robin Test').check()
    _save(page)

    expect(_dialog(page)).to_contain_text('Somebody else has changed this meanwhile.')
    expect(_dialog(page).get_by_label('Kim Placeholder')).to_be_checked()
    expect(_dialog(page).get_by_label('Robin Test')).not_to_be_checked()
    assert _chosen(portal, 'Pivot') == [STUDENT[0], 'student03']

    _dialog(page).get_by_label('Robin Test').check()
    _save(page)
    expect(_notice(page)).to_contain_text('Saved who can launch Pivot.')
    assert _chosen(portal, 'Pivot') == [STUDENT[0], 'student02', 'student03']


def test_a_refused_change_saves_nothing(page: Page, portal: Portal):
    portal.account('student02', 'student-pass-2', full_name='Robin Test', disabled=True)
    _choose(portal, 'Pivot', STUDENT[0])
    _offer(page, 'Pivot')
    _open(page, portal, '/access')
    _change(page, 'Pivot')
    _dialog(page).get_by_label('Sam Sample').uncheck()
    _dialog(page).get_by_label('Robin Test').check()
    expect(_dialog(page)).to_contain_text('student02, disabled')
    _save(page)
    expect(_dialog(page).get_by_role('alert')).to_have_text('Unknown or disabled accounts: student02')
    assert _chosen(portal, 'Pivot') == [STUDENT[0]]


def test_choosing_nobody_is_refused(page: Page, portal: Portal):
    _choose(portal, 'Pivot', STUDENT[0])
    _offer(page, 'Pivot')
    _open(page, portal, '/access')
    _change(page, 'Pivot')
    _dialog(page).get_by_label('Sam Sample').uncheck()
    _save(page)
    expect(_dialog(page).get_by_role('alert')).to_contain_text('Choose at least one person')
    assert _chosen(portal, 'Pivot') == [STUDENT[0]]


def test_opening_a_lab_to_everyone_is_asked_again(page: Page, portal: Portal):
    _choose(portal, 'Pivot', STUDENT[0])
    _offer(page, 'Pivot')
    _open(page, portal, '/access')
    _change(page, 'Pivot')
    _dialog(page).get_by_label('everyone').check()
    _save(page)
    expect(_dialog(page)).to_contain_text('Everyone can launch Pivot again. The list of 1 chosen person is removed.')
    _dialog(page).get_by_role('button', name='Cancel').click()
    assert _chosen(portal, 'Pivot') == [STUDENT[0]]

    _change(page, 'Pivot')
    _dialog(page).get_by_label('everyone').check()
    _save(page)
    _dialog(page).get_by_role('button', name='Open to everyone').click()
    expect(_lab_row(page, 'Pivot')).to_contain_text('everyone')
    assert _chosen(portal, 'Pivot') == []


def test_a_lab_that_somebody_was_added_to_is_not_opened(page: Page, portal: Portal):
    portal.account('student02', 'student-pass-2', full_name='Robin Test')
    _choose(portal, 'Pivot', STUDENT[0])
    _offer(page, 'Pivot')
    _open(page, portal, '/access')
    _change(page, 'Pivot')
    _dialog(page).get_by_label('everyone').check()
    _save(page)
    expect(_dialog(page)).to_contain_text('The list of 1 chosen person is removed.')
    _choose(portal, 'Pivot', 'student02')
    _dialog(page).get_by_role('button', name='Open to everyone').click()

    expect(_dialog(page)).to_contain_text('Somebody else has changed this meanwhile.')
    expect(_dialog(page).get_by_label('Robin Test')).to_be_checked()
    assert _chosen(portal, 'Pivot') == [STUDENT[0], 'student02']


def test_a_lab_for_staff_only_loses_its_assignments_without_a_promise(page: Page, portal: Portal):
    _choose(portal, 'Secret', STUDENT[0])
    page.route('**/templates', lambda route: route.fulfill(json={'success': True, 'deployment_groups': [
        {'display_name': 'Secret', 'group_mode': False, 'koth_mode': False, 'admin_only': True}]}))
    _open(page, portal, '/access')
    _change(page, 'Secret')
    _dialog(page).get_by_label('none', exact=True).check()
    _save(page)
    expect(_dialog(page)).to_contain_text('Secret stays for staff only.')
    _dialog(page).get_by_role('button', name='Remove saved assignments').click()
    expect(_notice(page)).to_contain_text('Saved the assignments of Secret.')
    assert _chosen(portal, 'Secret') == []


def test_a_lost_answer_about_access_is_checked(page: Page, portal: Portal):
    _offer(page, 'Pivot')
    sent = _requests(page, 'PUT', '/admin/assignments/lab')
    page.route('**/admin/assignments/lab', _lose_answer)
    _open(page, portal, '/access')
    _change(page, 'Pivot')
    _dialog(page).get_by_label('chosen people').check()
    _dialog(page).get_by_label('Sam Sample').check()
    _save(page)
    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(_lab_row(page, 'Pivot')).to_contain_text('Sam Sample')
    assert len(sent) == 1


def test_the_access_page_shows_names_as_text(page: Page, portal: Portal):
    portal.account('student02', 'student-pass-2', full_name=SVG_PAYLOAD)
    _choose(portal, IMG_PAYLOAD, 'student02')
    _offer(page, IMG_PAYLOAD)
    _open(page, portal, '/access')
    expect(page.locator('#access')).to_contain_text(IMG_PAYLOAD)
    expect(page.locator('#access')).to_contain_text(SVG_PAYLOAD)
    page.get_by_role('button', name=re.compile('^change ')).click()
    expect(_dialog(page)).to_contain_text(IMG_PAYLOAD)
    expect(_dialog(page)).to_contain_text(SVG_PAYLOAD)
    _assert_inert(page)


# ---- Where labs run ----------------------------------------------------------

def _order_answer(**values):
    return {'success': True, 'orders': [], 'nodes': None, 'backends': [], 'catalog_errors': [],
            'catalog_notes': [], 'days': 7, 'counts': [], 'live': [], 'unsettled': [], 'events': [],
            **values}


def test_where_labs_run_is_absent_without_a_deploy_order(page: Page, portal: Portal):
    _open(page, portal, '/settings')
    expect(page.locator('#catalog')).not_to_contain_text('Loading.')
    expect(page.get_by_role('heading', name='Where labs run')).to_have_count(0)


def test_where_labs_run_shows_the_order_and_leads_to_the_machines(page: Page, portal: Portal):
    _serve(page, '**/admin/deploy-order', _order_answer(
        orders=[{'name': IMG_PAYLOAD, 'on_unavailable': 'next', 'tiers': [
            {'tier': 1, 'backend': 'Proxmox', 'state': 'up',
             'uses': [{'unit': 'machines', 'used': 3, 'limit': 10}]}]}],
        unsettled=[{'vmid': 9001, 'backend': 'proxmox', 'owner': 'student01', 'lab': 'Lab/vm',
                    'since': '2027-01-01T08:00:00-05:00'}]))
    _open(page, portal, '/settings')
    panel = page.locator('#deploy-order')
    expect(panel).to_contain_text('3 of 10 machines')
    expect(panel).to_contain_text(IMG_PAYLOAD)
    _assert_inert(page)
    panel.get_by_role('link', name='See the machines page').click()
    expect(page).to_have_url(f'{portal.url}/machines')


def test_an_order_that_cannot_be_read_says_why(page: Page, portal: Portal):
    page.route('**/admin/deploy-order', lambda route: route.fulfill(
        status=503, json={'success': False, 'error': 'The lab catalog cannot be read.'}), times=1)
    _open(page, portal, '/settings')
    panel = page.locator('#deploy-order')
    expect(panel).to_contain_text('The lab catalog cannot be read.')
    panel.get_by_role('button', name='Try again').click()
    expect(page.get_by_role('heading', name='Where labs run')).to_have_count(0)


# ---- When no answer comes ----------------------------------------------------
# Red only for what the portal has said. Amber for no answer ("connection") and
# for what the portal cannot tell ("note").

def _assert_not_red(place):
    expect(place.locator('.warn').first).to_be_visible()
    expect(place.locator('.bad')).to_have_count(0)


LAST_SEEN = re.compile(r'What you see was last seen at \d\d:\d\d\.')


def _choose_sam(page: Page):
    _change(page, 'Pivot')
    _dialog(page).get_by_label('chosen people').check()
    _dialog(page).get_by_label('Sam Sample').check()


def test_a_change_while_offline_is_not_sent_and_not_called_an_error(page: Page, portal: Portal):
    _offer(page, 'Pivot')
    sent = _requests(page, 'PUT', '/admin/assignments/lab')
    _open(page, portal, '/access')
    _choose_sam(page)
    page.context.set_offline(True)
    _save(page)

    alert = _dialog(page).get_by_role('alert')
    expect(alert).to_have_text('This device is offline, so nothing was sent.')
    _assert_not_red(alert)
    expect(_dialog(page).get_by_role('button', name='Save')).to_be_enabled()
    assert not sent and _chosen(portal, 'Pivot') == []


@pytest.mark.parametrize('can_read_again', [True, False])
def test_a_lost_change_is_amber_and_says_what_to_do(page: Page, portal: Portal, can_read_again):
    _offer(page, 'Pivot')
    _open(page, portal, '/access')
    _choose_sam(page)
    page.route('**/admin/assignments/lab', lambda route: route.fulfill(status=504, body='Gateway Time-out'))
    if not can_read_again:
        page.route('**/admin/assignments', lambda route: route.abort())
    _save(page)
    alert = _dialog(page).get_by_role('alert')
    expect(alert).to_contain_text('look before you try again')
    _assert_not_red(alert)
    _dialog(page).get_by_role('button', name='Close').click()

    notice = _notice(page)
    expect(notice).to_contain_text('Check the lab below before you change it again.')
    _assert_not_red(notice)
    if can_read_again:
        expect(notice).to_contain_text('The portal did not confirm the change.')
        expect(notice.locator('.warn')).to_have_text('note')
    else:
        expect(notice).to_contain_text('The portal did not answer. The change may have been made.')
        expect(notice.locator('.warn')).to_have_text('connection')
        # The list stays, and says how old it is.
        expect(page.locator('#access-problem')).to_contain_text(LAST_SEEN)
        expect(_lab_row(page, 'Pivot')).to_be_visible()


def test_people_that_cannot_be_read_again_stay_listed(page: Page, portal: Portal):
    _open(page, portal, '/people')
    page.get_by_role('button', name=f'manage {STUDENT[0]}').click()
    _dialog(page).get_by_label('state').select_option('disabled')
    page.route('**/admin/students/full', lambda route: route.abort())
    _dialog(page).get_by_role('button', name='Save').click()

    expect(_notice(page)).to_contain_text(f'Saved {STUDENT[0]}.')
    problem = page.locator('#people-problem')
    expect(problem).to_contain_text('The portal did not answer.')
    expect(problem).to_contain_text(LAST_SEEN)
    _assert_not_red(problem)
    expect(_row(page, STUDENT[0])).to_be_visible()

    page.unroute('**/admin/students/full')
    problem.get_by_role('button', name='Try again').click()
    expect(problem).to_be_empty()
    expect(_row(page, STUDENT[0])).to_contain_text('disabled')


def test_groups_after_a_lost_change_stay_listed_and_are_amber(page: Page, portal: Portal):
    portal.group('team-1', 'Team One', members=[STUDENT[0]])
    _open(page, portal, '/groups')
    expect(_detail(page).locator('tbody tr')).to_contain_text(STUDENT[0])
    page.route(re.compile(r'/admin/groups/\d+/members/\d+$'),
               lambda route: route.fulfill(status=504, body='Gateway Time-out'))
    page.route('**/admin/groups', lambda route: route.abort())
    page.get_by_role('button', name=f'remove {STUDENT[0]}').click()

    notice = _notice(page)
    expect(notice).to_contain_text('The change may have been made. Check the members below.')
    expect(notice.locator('.warn')).to_have_text('connection')
    problem = page.locator('#groups-problem')
    expect(problem).to_contain_text(LAST_SEEN)
    _assert_not_red(problem)
    expect(_group_button(page, 'team-1')).to_be_visible()


def test_a_test_alert_while_offline_is_not_called_an_error(page: Page, portal: Portal):
    _open(page, portal, '/settings')
    expect(page.locator('#catalog')).not_to_contain_text('Loading')
    page.context.set_offline(True)
    page.get_by_role('button', name='Send test').click()

    results = page.locator('#alert-results')
    expect(results).to_have_text('This device is offline, so nothing was sent.')
    _assert_not_red(results)


def test_machines_that_cannot_be_read_again_stay_with_their_time(page: Page, portal: Portal):
    _under_way(page, _two_labs(portal))
    _open(page, portal, '/machines')
    expect(_machine_row(page, 1)).to_contain_text('student01')
    problem = page.locator('#machines-problem')
    expect(problem).to_be_empty()

    page.route('**/admin/vms*', lambda route: route.abort())
    page.route(JOBS_ALL, lambda route: route.abort())
    # The browser says the connection changed: the page asks at once.
    page.evaluate("window.dispatchEvent(new Event('online'))")

    expect(problem).to_contain_text(LAST_SEEN)
    expect(problem).to_contain_text('This page is checking by itself.')
    expect(problem.locator('.warn')).to_have_text('connection')
    _assert_not_red(problem)
    expect(_machine_row(page, 1)).to_contain_text('student01')
