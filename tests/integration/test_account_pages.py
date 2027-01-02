"""Signing in, registering and resetting a password, in a browser: the forms
against the real routes, and the link an administrator hands out."""

import re

import pytest
from playwright.sync_api import Page, expect

from tests.integration.live_portal import (  # noqa: F401  (fixtures)
    STAFF, STUDENT, Portal, no_test_stack, portal,
)

NEW_PASSWORD = 'link-reset-pass-9'


def _fill_sign_in(page: Page, login: str, password: str):
    page.get_by_label('login id').fill(login)
    page.get_by_label('password').fill(password)
    page.get_by_role('button', name='Sign in').click()


def _alert(page: Page):
    return page.get_by_role('alert')


def _posts(page: Page, path: str):
    """The requests the page sends to `path`, collected from now on."""
    sent = []
    page.on('request', lambda request: sent.append(request)
            if request.method == 'POST' and request.url.endswith(path) else None)
    return sent


# ---- Sign in -----------------------------------------------------------------

def test_signing_in_leads_to_the_page_that_was_asked_for(page: Page, portal: Portal):
    page.goto(f'{portal.url}/people')
    expect(page).to_have_url(f'{portal.url}/?next=/people')
    expect(page.get_by_role('heading', name='Lab Playground')).to_be_visible()

    _fill_sign_in(page, STAFF[0], 'wrong-password')
    expect(_alert(page)).to_have_text('Invalid login ID or password')

    _fill_sign_in(page, *STAFF)
    expect(page).to_have_url(f'{portal.url}/people')


def test_a_sign_in_without_an_answer_says_so_and_can_be_tried_again(page: Page, portal: Portal):
    page.route('**/auth/login', lambda route: route.abort())
    page.goto(portal.url)
    _fill_sign_in(page, *STUDENT)
    expect(_alert(page)).to_have_text('The portal did not answer. Check your connection and try again.')
    # No answer is no error: amber, not red.
    expect(_alert(page)).to_have_class(re.compile(r'\bwarn\b'))
    expect(page.get_by_role('button', name='Sign in')).to_be_enabled()


def test_a_sign_in_while_offline_is_not_sent(page: Page, portal: Portal):
    page.goto(portal.url)
    page.context.set_offline(True)
    _fill_sign_in(page, *STUDENT)
    expect(_alert(page)).to_have_text('This device is offline, so nothing was sent.')
    expect(_alert(page)).to_have_class(re.compile(r'\bwarn\b'))


def test_without_self_service_the_sign_in_form_says_whom_to_ask(page: Page, portal: Portal):
    portal.app.config['SELF_SERVICE_PASSWORD_RESET'] = False
    page.goto(portal.url)
    expect(page.get_by_text('Ask an administrator for a password reset link.')).to_be_visible()
    expect(page.get_by_role('link', name='Forgot password')).to_have_count(0)

    page.goto(f'{portal.url}/reset-password')
    expect(page.get_by_text('Self-service password reset is turned off')).to_be_visible()
    expect(page.locator('input[type="password"]:visible')).to_have_count(0)


# Catches a password in the address bar, the history and the log of the server
# when the script of the page is blocked or has not arrived.
@pytest.mark.parametrize('path, form', [
    ('/', '#signin-form'), ('/register', '#register-form'),
    ('/reset-password', '#reset-form'), ('/reset-password', '#link-form'),
])
def test_without_the_script_no_password_reaches_an_address(browser, portal: Portal, path, form):
    context = browser.new_context(java_script_enabled=False)
    try:
        page = context.new_page()
        addresses = []
        page.on('request', lambda request: addresses.append(request.url))
        page.goto(portal.url + path)
        expect(page.locator(f'{form} button[type="submit"]')).to_be_disabled()
        # Even a form that is sent all the same keeps its fields out of the address.
        page.locator(form).evaluate("""form => {
            for (const field of form.querySelectorAll('input')) field.value = '123456789';
        }""")
        with page.expect_navigation():
            page.locator(form).evaluate('form => form.submit()')
        assert not [address for address in addresses if '123456789' in address or 'password=' in address]
    finally:
        context.close()


# Read from the HTML itself: a browser that a test has switched scripts off in
# still treats <noscript> as it does with them.
def test_without_the_script_the_pages_say_why(page: Page, portal: Portal):
    for path in ('/', '/register', '/reset-password'):
        html = page.request.get(portal.url + path).text()
        assert re.search(r'<noscript><p[^>]*>This page needs JavaScript\.', html), path


# A second submit does not need a button: a script or an extension can send it.
def test_a_form_that_is_on_its_way_is_not_sent_again(page: Page, portal: Portal):
    held = []
    page.route('**/auth/login', lambda route: held.append(route))
    page.goto(portal.url)
    page.get_by_label('login id').fill(STUDENT[0])
    page.get_by_label('password').fill(STUDENT[1])
    expect(page.get_by_role('button', name='Sign in')).to_be_enabled()
    page.locator('#signin-form').evaluate('form => { form.requestSubmit(); form.requestSubmit(); }')
    page.wait_for_timeout(300)
    assert len(held) == 1
    held[0].continue_()
    expect(page).to_have_url(f'{portal.url}/launch')


def test_signing_out_ends_the_session_and_leads_to_the_form(page: Page, portal: Portal):
    portal.open(page, '/labs', STUDENT)
    page.locator('.statusbar').get_by_role('button', name='sign out').click()
    expect(page.get_by_label('login id')).to_be_visible()
    page.goto(f'{portal.url}/labs')
    expect(page).to_have_url(f'{portal.url}/?next=/labs')


# ---- Register ----------------------------------------------------------------

def _fill_registration(page: Page, login, sis, password, again=None):
    page.get_by_label('login id').fill(login)
    page.get_by_label('SIS user ID').fill(sis)
    page.get_by_label('password', exact=True).fill(password)
    page.get_by_label('password again').fill(again or password)
    page.get_by_role('button', name='Create account').click()


def test_registering_signs_in_and_says_so(page: Page, portal: Portal):
    portal.roster('newstudent', '123456789')
    sent = _posts(page, '/auth/register')
    page.goto(f'{portal.url}/register')

    _fill_registration(page, 'newstudent', '123456789', 'password-1', again='password-2')
    expect(_alert(page)).to_have_text('The two passwords are not the same.')
    assert not sent

    _fill_registration(page, 'newstudent', '123456789', 'password-1')
    expect(page.get_by_role('status')).to_have_text('Your account is ready, and you are signed in.')
    expect(page).to_have_url(f'{portal.url}/launch')


# Catches a page that says more about which accounts exist than the portal does.
def test_a_refused_registration_shows_only_what_the_portal_says(page: Page, portal: Portal):
    portal.roster(STUDENT[0], '123456789')
    page.goto(f'{portal.url}/register')
    messages = []
    for login, sis in (('nobody', '123456789'), (STUDENT[0], '123456789')):
        with page.expect_response('**/auth/register') as answer:
            _fill_registration(page, login, sis, 'password-1')
        expect(_alert(page)).to_have_text(answer.value.json()['error'])
        messages.append(_alert(page).inner_text())
    assert messages[0] == messages[1]


def test_a_registration_without_an_answer_warns_that_the_account_may_exist(page: Page, portal: Portal):
    page.route('**/auth/register', lambda route: route.fulfill(status=502, body='gateway'))
    page.goto(f'{portal.url}/register')
    _fill_registration(page, 'newstudent', '123456789', 'password-1')
    expect(_alert(page)).to_contain_text('Your account may exist now')


# ---- Reset -------------------------------------------------------------------

def test_self_service_reset_sets_a_password_that_works(page: Page, portal: Portal):
    portal.roster(STUDENT[0], '123456789')
    page.goto(portal.url)
    page.get_by_role('link', name='Forgot password').click()

    form = page.locator('form:visible')
    form.get_by_label('login id').fill(STUDENT[0])
    form.get_by_label('SIS user ID').fill('123456789')
    _fill_new_password(page, NEW_PASSWORD)
    page.get_by_role('button', name='Reset password').click()
    expect(page.get_by_role('status')).to_have_text('Your new password is set. Sign in with it.')

    expect(page).to_have_url(f'{portal.url}/')
    _fill_sign_in(page, STUDENT[0], NEW_PASSWORD)
    expect(page).to_have_url(f'{portal.url}/launch')


# ---- A link from an administrator --------------------------------------------

def _create_link(page: Page, portal: Portal, login: str) -> str:
    page.goto(f'{portal.url}/people')
    page.get_by_role('button', name=f'manage {login}').click()
    page.get_by_role('button', name='Create reset link').click()
    page.get_by_role('button', name='Create link').click()
    link = page.get_by_role('dialog').get_by_label('reset link', exact=True)
    expect(link).to_have_value(re.compile('#token='))
    return link.input_value()


def _fill_new_password(page: Page, password: str):
    """Both fields of the visible form; the other one is on the page, hidden."""
    form = page.locator('form:visible')
    form.get_by_label('new password', exact=True).fill(password)
    form.get_by_label('new password again').fill(password)


def _set_new_password(student: Page, url: str, password: str):
    # Another address first: a change of the fragment alone loads nothing.
    student.goto('about:blank')
    student.goto(url)
    _fill_new_password(student, password)
    student.get_by_role('button', name='Set password').click()


def test_a_reset_link_is_shown_once_and_works_once(page: Page, browser, portal: Portal):
    portal.sign_in(page)
    logged = []
    page.on('console', lambda message: logged.append(message.text))
    link = _create_link(page, portal, STUDENT[0])
    assert link.startswith(f'{portal.url}/reset-password#token=') and '?' not in link
    token = link.split('#token=')[1]

    page.get_by_role('button', name='Close').click()
    # Gone from the page, not only out of sight: the dialog empties and removes
    # itself just after it has closed.
    expect(page.locator('dialog[aria-labelledby^="dialog-"]')).to_have_count(0)
    assert token not in page.content()
    expect(page.get_by_role('button', name=f'manage {STUDENT[0]}')).to_be_focused()
    assert not any(token in text for text in logged)

    context = browser.new_context()
    try:
        student = context.new_page()
        _set_new_password(student, link, NEW_PASSWORD)
        # Read once, then gone from the address bar and the history.
        assert '#token=' not in student.url
        expect(student.get_by_role('status')).to_have_text('Your new password is set. Sign in with it.')
        expect(student).to_have_url(f'{portal.url}/')
        _fill_sign_in(student, STUDENT[0], NEW_PASSWORD)
        expect(student).to_have_url(f'{portal.url}/launch')

        student.context.clear_cookies()
        _set_new_password(student, link, 'replayed-pass-7')
        expect(student.locator('#link-form').get_by_role('alert')).to_have_text(re.compile('already used'))
    finally:
        context.close()


# Catches a page that says "sign in with it" and then opens the labs of somebody
# else, who is signed in here.
def test_a_link_for_another_account_says_who_is_signed_in(page: Page, portal: Portal):
    portal.sign_in(page)
    _set_new_password(page, _create_link(page, portal, STUDENT[0]), NEW_PASSWORD)
    expect(page.get_by_role('status')).to_have_text(
        f'The new password is set. You are still signed in as {STAFF[0]}: sign out to use it.')
    page.wait_for_timeout(2500)
    assert page.url == f'{portal.url}/reset-password'
    page.get_by_role('button', name='Sign out').click()
    expect(page).to_have_url(f'{portal.url}/')
    _fill_sign_in(page, STUDENT[0], NEW_PASSWORD)
    expect(page).to_have_url(f'{portal.url}/launch')


# Signing out first must not lose the token, which only the page knows.
def test_somebody_else_can_be_signed_out_before_the_link_is_used(page: Page, portal: Portal):
    portal.sign_in(page)
    link = _create_link(page, portal, STUDENT[0])
    page.goto('about:blank')
    page.goto(link)
    expect(page.locator('#signed-in')).to_contain_text(f'You are signed in as {STAFF[0]}.')
    page.get_by_role('button', name='Sign out').click()
    expect(page.locator('#signed-in')).to_be_hidden()
    _fill_new_password(page, NEW_PASSWORD)
    page.get_by_role('button', name='Set password').click()
    expect(page.get_by_role('status')).to_have_text('Your new password is set. Sign in with it.')
    expect(page).to_have_url(f'{portal.url}/')


# The token must not reach another address: no Referer, and it travels only in
# the body of the request.
def test_the_token_of_a_link_stays_out_of_addresses(page: Page, portal: Portal):
    requests = []
    page.on('request', lambda request: requests.append(request))
    page.goto(f'{portal.url}/reset-password#token=a-token-nobody-issued')
    _fill_new_password(page, NEW_PASSWORD)
    page.get_by_role('button', name='Set password').click()
    expect(_alert(page)).to_contain_text('invalid, expired, or already used')

    assert page.url == f'{portal.url}/reset-password'
    for request in requests[1:]:
        assert 'a-token-nobody-issued' not in request.url
        assert 'a-token-nobody-issued' not in request.headers.get('referer', '')
    assert any('a-token-nobody-issued' in (request.post_data or '') for request in requests)
    expect(page.locator('meta[name="referrer"]')).to_have_attribute('content', 'no-referrer')


# A second link opened in the same tab changes only the fragment, so nothing
# is loaded again.
def test_a_second_link_in_the_same_tab_replaces_the_first(page: Page, portal: Portal):
    page.goto(f'{portal.url}/reset-password')
    page.goto(f'{portal.url}/reset-password#token=first-token')
    expect(page.locator('#link-form')).to_be_visible()
    page.goto(f'{portal.url}/reset-password#token=second-token')
    expect(page).to_have_url(f'{portal.url}/reset-password')

    _fill_new_password(page, NEW_PASSWORD)
    with page.expect_request('**/auth/reset-password/link') as sent:
        page.get_by_role('button', name='Set password').click()
    assert sent.value.post_data_json['token'] == 'second-token'


# ---- Keyboard ----------------------------------------------------------------

def test_signing_in_needs_only_the_keyboard(page: Page, portal: Portal):
    page.goto(portal.url)
    expect(page.get_by_label('login id')).to_be_focused()
    page.keyboard.type(STUDENT[0])
    page.keyboard.press('Tab')
    page.keyboard.type(STUDENT[1])
    page.keyboard.press('Enter')
    expect(page).to_have_url(f'{portal.url}/launch')


@pytest.mark.parametrize('path', ['/', '/register', '/reset-password'])
def test_account_pages_fit_a_phone(page: Page, portal: Portal, path: str):
    page.set_viewport_size({'width': 360, 'height': 740})
    page.goto(portal.url + path)
    assert page.evaluate('document.documentElement.scrollWidth <= 360')
