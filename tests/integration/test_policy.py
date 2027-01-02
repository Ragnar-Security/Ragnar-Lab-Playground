"""The content security policy in a real browser: it stops what it is for, and
nothing that a page needs.

Every browser test fails on an error in the console, which is where a browser
says what the policy has stopped. What is not an ordinary part of a page has a
test of its own. Here: fonts, the clipboard, and a link to another site. In
other files, with the same policy:

- the .rdp file     test_student_pages.py, test_a_desktop_gives_its_file_and_its_help
- the event stream  test_game_pages.py, test_an_open_page_follows_the_game_and_the_switches
- a reset link      test_account_pages.py, test_a_reset_link_is_shown_once_and_works_once
- a reset by SIS user ID   the same, test_self_service_reset_sets_a_password_that_works
"""

from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from tests.integration.live_portal import (  # noqa: F401  (fixtures)
    STUDENT, Portal, no_test_stack, portal,
)


# Proves that the policy is on, and that the tests see what it stops.
def test_what_is_written_into_a_page_does_not_run(page: Page, portal: Portal, console_errors):
    portal.open(page, '/launch', STUDENT)
    page.evaluate("""() => {
        for (const part of ['<button id="inline" onclick="window.ran = 1">press</button>',
                            '<p style="color: red">text</p>',
                            '<img src="http://elsewhere.invalid/picture.png">']) {
            document.querySelector('main').insertAdjacentHTML('beforeend', part);
        }
        const script = document.createElement('script');
        script.textContent = 'window.ran = 1';
        document.head.append(script);
        document.getElementById('inline').click();
    }""")
    page.wait_for_timeout(300)
    assert page.evaluate('window.ran') is None
    stopped = [error for error in console_errors if 'Content Security Policy' in error]
    for directive, number in (('script-src', 2), ('style-src', 1), ('img-src', 1)):
        assert sum(directive in error for error in stopped) >= number, console_errors
    console_errors.clear()


def test_the_fonts_come_from_the_portal(page: Page, portal: Portal):
    loaded = []
    page.on('response', lambda answer: loaded.append((urlsplit(answer.url).netloc, answer.status))
            if answer.url.endswith('.woff2') else None)
    portal.open(page, '/launch', STUDENT)
    for name in ('JetBrains Mono', 'IBM Plex Sans'):
        page.evaluate('font => document.fonts.load(font)', f'16px "{name}"')
        assert page.evaluate("""name => [...document.fonts].some((face) =>
            face.family.replaceAll('"', '') === name && face.status === 'loaded')""", name), name
    assert set(loaded) == {(urlsplit(portal.url).netloc, 200)}


def test_copying_puts_the_text_on_the_clipboard(page: Page, portal: Portal):
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=portal.url)
    portal.app.config['VPN_MODE'] = 'headscale'
    portal.open(page, '/vpn', STUDENT)
    copy = page.get_by_role('button', name='copy').first
    copy.click()
    expect(copy).to_have_text('copied')
    assert page.evaluate('navigator.clipboard.readText()') == (
        'curl -fsSL https://tailscale.com/install.sh | sh')


def test_the_link_to_the_vpn_of_the_operator_opens(page: Page, portal: Portal):
    portal.app.config.update(VPN_MODE='external', VPN_NAME='the campus VPN',
                             VPN_INSTRUCTIONS_URL='http://guide.example.edu/vpn')
    page.context.route('http://guide.example.edu/**', lambda route: route.fulfill(
        content_type='text/html', body='<h1>How to connect</h1>'))
    portal.open(page, '/vpn', STUDENT)
    with page.expect_popup() as opened:
        page.get_by_role('link', name='How to connect to the campus VPN').click()
    expect(opened.value.get_by_role('heading')).to_have_text('How to connect')
