"""One round of King of the Hill in the preview, as its visitor plays it: the
portal checks the pretend hosts by itself, and two rivals play against you. In a
process of its own, because the preview changes its environment for good."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

SERVE = """
from werkzeug.serving import make_server
from tests.preview import app as preview
portal = preview.create_preview_app()
preview.scenarios.live_game.start(portal, preview._in_a_thread)
server = make_server('127.0.0.1', 0, portal, threaded=True)
print(f'ready http://127.0.0.1:{server.server_port}', flush=True)
server.serve_forever()
"""
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(name='ensure_server')
def no_test_stack():
    """Replaces the check for the shared test stack in conftest.py."""


@pytest.fixture
def preview(tmp_path):
    """The address of a preview that has just started."""
    with open(tmp_path / 'log', 'w+', encoding='utf-8') as log:
        process = subprocess.Popen([sys.executable, '-c', SERVE], cwd=ROOT, text=True, stderr=log,
                                   stdout=subprocess.PIPE, env={**os.environ, 'TMPDIR': str(tmp_path)})
        try:
            line = process.stdout.readline()
            log.seek(0)
            assert line.startswith('ready '), log.read()
            yield line.split()[1]
        finally:
            process.terminate()
            process.wait(timeout=10)


def _sign_in(page, url, login, path):
    answer = page.context.request.post(f'{url}/auth/login', form={'login_id': login, 'password': login})
    assert answer.json()['success'], answer.text()
    page.goto(url + path)


def test_a_visitor_plays_a_round(page: Page, browser, preview):
    staff = browser.new_context().new_page()
    _sign_in(staff, preview, 'staff', '/admin/koth')
    # The same checks, only more often than every 12 seconds
    staff.get_by_label('check the hosts every (seconds)').fill('2')
    staff.get_by_role('button', name='Save').click()
    expect(staff.locator('#notice')).to_contain_text('The scoring was saved.')

    _sign_in(page, preview, 'player', '/koth')
    expect(page.locator('#koth-connection')).to_have_text('live')
    hosts = page.locator('.zone--network .host')
    expect(hosts).to_have_count(5)
    # The rivals have begun.
    expect(hosts.filter(has_text=re.compile('Team (Two|Three)'))).not_to_have_count(0, timeout=20_000)
    page.get_by_role('button', name='show your token').click()
    token = page.locator('#koth-token code').inner_text()
    name = hosts.filter(has_text='nobody').first.get_by_role('heading').inner_text()

    on_the_hosts = page.context.new_page()
    on_the_hosts.goto(f'{preview}/koth')
    on_the_hosts.get_by_role('link', name='Pretend hosts').click()
    on_the_hosts.get_by_label('host', exact=True).select_option(label=name)
    on_the_hosts.get_by_label('token of your team').fill(token)
    on_the_hosts.get_by_role('button', name='Write the claim file').click()
    expect(on_the_hosts.locator('main .notice')).to_contain_text(f'Your token is in the claim file of {name}.')

    mine = hosts.filter(has=page.get_by_role('heading', name=name, exact=True))
    expect(mine).to_contain_text('Team One', timeout=10_000)
    expect(page.locator('#koth-events li').filter(has_text=f'took {name}')).to_contain_text('Team One')
    score = page.locator('#koth-score .is-mine')
    expect(score).not_to_contain_text(re.compile(r'\b0\.0'), timeout=10_000)

    value = on_the_hosts.locator('tr', has_text='first steps').locator('code').inner_text()
    page.get_by_label('submit a flag').fill(value)
    page.keyboard.press('Enter')
    expect(page.locator('#koth-flag-result')).to_have_text('Accepted: first steps, +10.')

    # What staff change in another browser is on the page at once.
    staff.get_by_label('Show the hosts to players').uncheck()
    expect(page.locator('#koth-hosts')).to_contain_text('Staff have hidden the hosts.')
    staff.context.close()
