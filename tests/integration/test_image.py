"""The image of the portal, as docker-compose.test.yml starts it: the forms, the
database that its start script prepares, and the pages of each role. What the
pages do is in the other files."""

import pytest
from playwright.sync_api import Page, expect

STAFF = ('admin', 'testadmin123')
STUDENT = ('teststudent', 'student-pass-123')
OF_EVERYONE = ('launch', 'labs', 'vpn', 'koth')
OF_STAFF = ('machines', 'people', 'groups', 'access', 'settings')


def _sign_in(page: Page, base_url: str, account):
    page.goto(base_url)
    page.get_by_label('login id').fill(account[0])
    page.get_by_label('password').fill(account[1])
    page.get_by_role('button', name='Sign in').click()


@pytest.mark.parametrize('account, names', [
    (STUDENT, OF_EVERYONE), (STAFF, OF_EVERYONE + OF_STAFF)], ids=['student', 'staff'])
def test_each_role_signs_in_and_opens_its_pages(page: Page, base_url: str, account, names):
    _sign_in(page, base_url, account)
    expect(page).to_have_url(f'{base_url}/launch')
    tabs = page.locator('.topbar .tab')
    expect(tabs).to_have_count(len(names))
    for number in range(len(names)):
        tabs.nth(number).click()
        expect(tabs.nth(number)).to_have_attribute('aria-current', 'page')
        expect(page.locator('h1')).to_be_visible()
    # Nobody has launched anything here, and every page has come this far
    # without an error in its console.
    page.goto(f'{base_url}/labs')
    expect(page.get_by_text('You have no labs.')).to_be_visible()

    page.locator('.statusbar').get_by_role('button', name='sign out').click()
    expect(page.get_by_label('login id')).to_be_visible()
    page.goto(f'{base_url}/labs')
    expect(page).to_have_url(f'{base_url}/?next=/labs')


def test_staff_find_the_accounts_of_the_start_script(page: Page, base_url: str):
    _sign_in(page, base_url, STAFF)
    expect(page).to_have_url(f'{base_url}/launch')
    page.goto(f'{base_url}/people')
    for login, _password in (STAFF, STUDENT):
        expect(page.get_by_role('button', name=f'manage {login}', exact=True)).to_be_visible()
    page.goto(f'{base_url}/machines')
    expect(page.get_by_text('No machines are running.')).to_be_visible()
    assert page.request.get(f'{base_url}/admin/assignments').json()['success'] is True


def test_students_are_refused_by_the_staff_requests(page: Page, base_url: str):
    _sign_in(page, base_url, STUDENT)
    expect(page).to_have_url(f'{base_url}/launch')
    assert page.request.get(f'{base_url}/admin/students').status == 403
    assert page.goto(f'{base_url}/people').status == 403


def test_a_wrong_password_is_refused(page: Page, base_url: str):
    _sign_in(page, base_url, ('nobody', 'wrong-password'))
    expect(page.get_by_role('alert')).to_have_text('Invalid login ID or password')
