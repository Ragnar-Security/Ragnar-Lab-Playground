"""The VPN page in its modes, as the server sends it. What its two buttons do is
in tests/integration/test_student_pages.py."""

import re
from html import unescape

import pytest

from app.models import User, db

KEY = 'hskey-auth-never-in-the-page'


@pytest.fixture
def vpn_page(app):
    """Returns the page for a student with the settings and the key of a test."""
    def open_page(key=KEY, **settings):
        app.config.update(settings)
        with app.app_context():
            user = User(login_id='student01', session_version=1, password_hash='unused', headscale_key=key)
            db.session.add(user)
            db.session.commit()
            user_id = user.id
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=user_id, session_version=1)
        return client.get('/vpn').get_data(as_text=True)
    return open_page


def _text(html):
    return ' '.join(unescape(re.sub(r'<[^>]*>', ' ', html)).split())


def test_the_key_is_offered_but_never_sent_with_the_page(vpn_page):
    html = vpn_page(VPN_MODE='headscale', VPN_LOGIN_SERVER='https://vpn.example.edu')
    assert KEY not in html
    assert ('sudo tailscale up --login-server=https://vpn.example.edu --auth-key= hidden --accept-routes'
            in _text(html))
    assert 'js/pages/vpn.js' in html


def test_without_a_login_server_the_command_has_none(vpn_page):
    html = vpn_page(VPN_MODE='headscale', VPN_LOGIN_SERVER='')
    assert 'sudo tailscale up --auth-key=' in _text(html)


def test_an_account_without_a_key_is_told_whom_to_ask(vpn_page):
    html = vpn_page(key=None, VPN_MODE='headscale')
    assert 'Your account has no key yet. Ask your instructor.' in _text(html)
    assert '--auth-key' not in html and 'js/pages/vpn.js' not in html


def test_another_vpn_is_described_in_the_words_of_the_operator(vpn_page):
    html = vpn_page(VPN_MODE='external', VPN_NAME='the <b>campus</b> VPN',
                    VPN_INSTRUCTIONS='Install the client.\n\nSign in & connect.',
                    VPN_INSTRUCTIONS_URL='https://vpn.example.edu/how?a=1&b=2')
    assert 'Connect to the <b>campus</b> VPN before you use them.' in _text(html)
    assert '<b>campus' not in html
    assert re.findall(r'<p class="prose">([^<]*)</p>', html)[-2:] == ['Install the client.', 'Sign in &amp; connect.']
    link = re.search(r'<a [^>]*id="vpn-instructions-link"[^>]*>', html).group(0)
    assert 'href="https://vpn.example.edu/how?a=1&amp;b=2"' in link and 'rel="noopener noreferrer"' in link
    assert 'tailscale' not in html.lower() and KEY not in html


def test_another_vpn_without_instructions_shows_only_its_name(vpn_page):
    html = vpn_page(VPN_MODE='external', VPN_NAME='the campus VPN', VPN_INSTRUCTIONS='',
                    VPN_INSTRUCTIONS_URL='')
    assert 'Connect to the campus VPN' in _text(html)
    assert 'vpn-instructions' not in html


# Catches a help text that sends people to a VPN that does not exist.
def test_the_help_for_desktops_knows_whether_there_is_a_vpn(app):
    with app.test_request_context():
        for mode, has_vpn in (('headscale', True), ('external', True), ('none', False)):
            app.config['VPN_MODE'] = mode
            text = _text(app.jinja_env.get_template('partials/rdp_help.html').render(vpn_mode=mode))
            assert ('Connect to the VPN first.' in text, 'from the course network' in text) == (has_vpn, not has_vpn)
