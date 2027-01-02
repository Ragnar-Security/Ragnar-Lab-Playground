"""From the browser to the lab server and back, with nothing in between replaced:
the pages, the portal as a process of its own (portal_process.py) and a pretend
Proxmox server behind its real API (proxmox_server.py). Here the portal is killed
in the middle of its work and started again.

The portal runs on SQLite with threads. With KOTH_TEST_MYSQL_URL, which names a
disposable MySQL 8 server as for the *_mysql.py tests, it runs as in production:
gunicorn with its one gevent worker, and MySQL. Then run these tests one after the
other (without -n): a second portal on this computer waits until the first ends.
"""

import os
import re
import signal
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
import requests
import yaml
from playwright.sync_api import Page, expect
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app import create_app
from app.models import db
from tests.integration import live_portal
from tests.integration.live_portal import no_test_stack  # noqa: F401  (a fixture)
from tests.integration.proxmox_server import ProxmoxServer
from tests.test_network_protection import record_verified_protection

ROOT = Path(__file__).resolve().parents[2]
SERVER_URL = os.getenv('KOTH_TEST_MYSQL_URL')
STUDENT, MATE = ('student01', 'student-pass-1'), ('student02', 'student-pass-2')
# Milliseconds. The portal and the page both ask again every few seconds.
SOON = 30_000


def _machine(name, number, **values):
    return {'name': name, 'type': 'qemu', 'memory': 1024, 'cores': 1, 'storage': 10,
            'entry_point': True, 'connect': {'protocol': 'ssh', 'port': 22, 'username': 'student'},
            'template_locations': {'node1': number}, **values}


CATALOG = {'deployment_groups': [
    {'display_name': name, 'description': 'For this test.', 'enabled': True, 'uptime_minutes': 60,
     'extend_time_minutes': 30, 'templates': machines, **values}
    for name, machines, values in (
        ('Pivot Lab', [_machine('attacker', 7101), _machine('files', 7102, entry_point=False)], {}),
        ('Team Lab', [_machine('gateway', 7103)], {'group_mode': True}),
        ('Anywhere', [_machine('box', 7104, aws={'image_id': 'ami-1', 'instance_type': 't3.small'})],
         {'deploy_order': [{'backend': 'proxmox'}, {'backend': 'aws', 'max_vms': 5}]}))]}


class WholePortal(live_portal.Portal):
    """`app` is used for its database only: the portal that answers is another
    process."""

    def __init__(self, app, environment, log):
        super().__init__(app, None)
        self._environment, self._log = environment, log
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            self._port = probe.getsockname()[1]
        self.url = f'http://127.0.0.1:{self._port}'
        self._process = None

    def prepare_database(self):
        """As the start script of the image does."""
        subprocess.run([sys.executable, 'scripts/init_db.py'], cwd=ROOT, env=self._environment,
                       stdout=self._log, stderr=self._log, check=True)

    def start(self):
        command = [sys.executable, '-m', 'tests.integration.portal_process', str(self._port)]
        if SERVER_URL:
            command = [sys.executable, '-m', 'gunicorn', '-c', 'gunicorn.conf.py', '-b',
                       f'127.0.0.1:{self._port}', 'tests.integration.portal_process:production()']
        self._process = subprocess.Popen(
            command, cwd=ROOT, env=self._environment, stdout=self._log, stderr=self._log,
            start_new_session=True)
        for _ in range(300):
            assert self._process.poll() is None, 'the portal has ended'
            try:
                if requests.get(f'{self.url}/auth/health', timeout=2).ok:
                    return
            except requests.RequestException:
                pass
            time.sleep(0.1)
        pytest.fail('the portal does not answer')

    def kill(self):
        """Ends it at once, as when its computer fails."""
        os.killpg(self._process.pid, signal.SIGKILL)
        self._process.wait()


@pytest.fixture
def proxmox():
    with ProxmoxServer() as server:
        for group in CATALOG['deployment_groups']:
            for machine in group['templates']:
                server.cluster.add_guest(machine['template_locations']['node1'],
                                         f"template-{machine['name']}", template=1)
        server.cluster.pace = 0.1
        yield server


@pytest.fixture
def database(tmp_path):
    if not SERVER_URL:
        yield f'sqlite:///{tmp_path}/portal.db'
        return
    name = f'whole_portal_{uuid.uuid4().hex[:12]}'
    server = create_engine(SERVER_URL)
    with server.begin() as connection:
        connection.execute(text(f'CREATE DATABASE {name} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci'))
    yield make_url(SERVER_URL).set(database=name).render_as_string(hide_password=False)
    with server.begin() as connection:
        connection.execute(text(f'DROP DATABASE {name}'))
    server.dispose()


@pytest.fixture
def portal(proxmox, database, tmp_path):
    catalog = tmp_path / 'templates.yaml'
    catalog.write_text(yaml.safe_dump(CATALOG), encoding='utf-8')
    environment = {name: value for name, value in os.environ.items()
                   if name in ('PATH', 'HOME', 'LANG', 'TZ', 'TMPDIR', 'LD_LIBRARY_PATH')}
    environment.update({
        'PYTHON_DOTENV_DISABLED': '1', 'FLASK_ENV': 'production' if SERVER_URL else 'development',
        'DATABASE_URL': database, 'TEMPLATES_FILE': str(catalog),
        'UNTRACKED_SURVIVORS_FILE': str(tmp_path / 'survivors.jsonl'),
        'SEED_ADMIN_ACCOUNT': 'false',
        # The same after a restart, so people stay signed in.
        'SECRET_KEY': 'a-secret-key-for-this-test-only-0123456789abcdef', 'SESSION_COOKIE_SECURE': 'false',
        'PROXMOX_HOST': f'127.0.0.1:{proxmox.port}', 'PROXMOX_PASSWORD': 'pretend-password-of-the-test',
        'PROXMOX_VERIFY_SSL': 'false', 'ENABLED_BACKENDS': 'proxmox,aws', 'LAB_SITE_ID': 'test',
        'AWS_REGION': 'us-east-1', 'AWS_AVAILABILITY_ZONE': 'us-east-1a', 'AWS_LAB_VPC_ID': 'vpc-1',
        'AWS_MAX_VMS': '5'})
    app = create_app(testing=True, test_config={'SQLALCHEMY_DATABASE_URI': database})
    log_file = tmp_path / 'portal.log'
    with log_file.open('w') as log:
        running = WholePortal(app, environment, log)
        running.prepare_database()
        for number, account in enumerate((STUDENT, MATE)):
            running.account(*account, entry_vlan_tag=101 + number, internal_vlan_tag=201 + number)
        running.group('team-1', 'Team One', [STUDENT[0], MATE[0]], vlan=350)
        with app.app_context():
            record_verified_protection([450])
        running.start()
        try:
            yield running
        finally:
            running.kill()
            with app.app_context():
                db.session.remove()
                db.engine.dispose()
    print(log_file.read_text()[-20_000:])


@pytest.fixture
def second_page(browser):
    """A window of somebody else, on another device."""
    context = browser.new_context()
    yield context.new_page()
    context.close()


def _panel(page, name):
    return page.locator('#labs .panel').filter(has=page.get_by_role('heading', name=name, exact=True))


class Text:
    """The terminal of a lab, in every window that somebody has open. Whatever was
    read once has to stay the beginning of everything that is read later."""

    def __init__(self, lab):
        self.lab, self.lines = lab, []

    def read(self, page, until):
        """Wait for a line with the text `until`, and return all lines."""
        found = _panel(page, self.lab).locator('.terminal__line')
        expect(found.filter(has_text=until).last).to_be_visible(timeout=2 * SOON)
        text = found.evaluate_all('(lines) => lines.map((line) => line.textContent)')
        # Without what the page itself says about its connection: only this window has that.
        text = [line for line in text if not line.startswith(' ')]
        shorter, longer = sorted((self.lines, text), key=len)
        assert longer[:len(shorter)] == shorter
        self.lines = max(self.lines, text, key=len)
        return text


def _launch(page, portal, lab):
    page.goto(f'{portal.url}/launch#lab={lab.replace(" ", "+")}')
    page.reload()
    page.locator('[data-action="launch"]').click()


def _destroy(page, lab):
    page.get_by_role('button', name=f'Destroy {lab}').click()
    page.get_by_role('dialog').get_by_role('button', name='Destroy').click()


def _expect_running(page, lab):
    """The lab is listed with its address, and nothing is under way."""
    panel = _panel(page, lab)
    expect(panel.get_by_role('button', name=f'Destroy {lab}')).to_be_enabled(timeout=SOON)
    expect(panel.locator('td.host__address').first).to_have_text(
        re.compile(r'^\s*10\.\d+\.\d+\.\d+'), timeout=SOON)


def _expect_destroyed(page, lab):
    expect(_panel(page, lab).locator('.panel__head')).to_contain_text('destroyed', timeout=2 * SOON)
    expect(_panel(page, lab).locator('table')).to_have_count(0)


# Catches a machine that nobody knows of, an owner who can never launch again, and
# a page that calls something failed while nobody knows.
def test_a_portal_that_dies_during_a_launch(page: Page, portal: WholePortal, proxmox: ProxmoxServer):
    portal.sign_in(page, STUDENT)
    text = Text('Pivot Lab')
    with proxmox.hold('clone') as wait_for_request:
        _launch(page, portal, 'Pivot Lab')
        expect(page).to_have_url(f'{portal.url}/labs')
        text.read(page, '[ .. ]  create attacker and start it')
        wait_for_request()
        portal.kill()
        expect(page.locator('#labs .warn', has_text='connection')).to_be_visible(timeout=SOON)
        expect(_panel(page, 'Pivot Lab')).to_contain_text('last seen')
        text.read(page, '[wait]')
        expect(page.locator('#labs')).not_to_contain_text(re.compile('fail|did not start', re.I))

        portal.start()
        panel = _panel(page, 'Pivot Lab')
        expect(panel).to_contain_text('not confirmed', timeout=SOON)
        text.read(page, '[ ?? ]  The portal restarted while Pivot Lab was being created.')
        # Until then the person cannot launch anything.
        other = page.context.new_page()
        _launch(other, portal, 'Pivot Lab')
        expect(other.get_by_role('alert')).to_contain_text('The portal finds out by itself')
        other.close()

    # Only now does the server create the machines that the dead portal asked for.
    # A page on which nothing runs asks every 30 seconds.
    expect(panel).to_contain_text('did not start', timeout=2 * SOON)
    text.read(page, 'Nothing is left running')
    page.reload()
    assert text.read(page, 'Nothing is left running')[-1].endswith('so you can try again.')
    assert proxmox.machines() == []

    page.get_by_role('button', name='Try again').click()
    _expect_running(page, 'Pivot Lab')
    assert proxmox.machines() == ['student-student01-attacker', 'student-student01-files']


def test_a_portal_that_dies_during_a_destroy(page: Page, portal: WholePortal, proxmox: ProxmoxServer):
    portal.sign_in(page, STUDENT)
    _launch(page, portal, 'Pivot Lab')
    _expect_running(page, 'Pivot Lab')
    with proxmox.hold('DELETE') as wait_for_request:
        _destroy(page, 'Pivot Lab')
        expect(_panel(page, 'Pivot Lab')).to_contain_text('destroying')
        wait_for_request()
        portal.kill()
        portal.start()
        expect(_panel(page, 'Pivot Lab')).to_contain_text('destroying', timeout=SOON)
    _expect_destroyed(page, 'Pivot Lab')
    assert proxmox.machines() == []


# The whole life of a lab. Catches a text that begins again with an extension, a
# destroy, a reload, another window or another process of the portal.
def test_the_text_of_a_lab_from_its_launch_to_its_end(page: Page, second_page: Page, portal: WholePortal,
                                                      proxmox: ProxmoxServer):
    portal.sign_in(page, STUDENT)
    text = Text('Pivot Lab')
    with proxmox.hold('clone') as wait_for_request:
        _launch(page, portal, 'Pivot Lab')
        wait_for_request()
        text.read(page, '[ .. ]  create attacker and start it')
        page.reload()
        text.read(page, '[ .. ]  create attacker and start it')
    _expect_running(page, 'Pivot Lab')
    text.read(page, 'attacker has 10.')
    page.get_by_role('button', name='Extend Pivot Lab').click()
    text.read(page, 'extended by 30 minutes, runs until')

    portal.kill()
    portal.start()
    portal.sign_in(second_page, STUDENT)
    second_page.goto(f'{portal.url}/labs')
    text.read(second_page, 'extended by 30 minutes')
    with proxmox.hold('DELETE') as wait_for_request:
        _destroy(second_page, 'Pivot Lab')
        wait_for_request()
        text.read(second_page, '[ .. ]  delete')
        portal.kill()
        portal.start()
    _expect_destroyed(second_page, 'Pivot Lab')
    text.read(second_page, 'Pivot Lab is gone')
    page.reload()
    assert text.read(page, 'Pivot Lab is gone') == text.lines
    assert [line.partition(' $ ')[2] for line in text.lines if ' $ ' in line] == [
        'launch Pivot Lab', 'extend Pivot Lab', 'destroy Pivot Lab']

    page.get_by_role('button', name='Hide Pivot Lab').click()
    expect(page.get_by_text('You have no labs.')).to_be_visible()
    second_page.reload()
    expect(second_page.get_by_text('You have no labs.')).to_be_visible()


def test_two_people_and_one_lab_of_their_group(page: Page, second_page: Page, portal: WholePortal,
                                               proxmox: ProxmoxServer):
    portal.sign_in(page, STUDENT)
    portal.sign_in(second_page, MATE)
    with proxmox.hold('clone') as wait_for_request:
        _launch(page, portal, 'Team Lab')
        wait_for_request()
        second_page.goto(f'{portal.url}/labs')
        for window in (page, second_page):
            expect(_panel(window, 'Team Lab')).to_contain_text('starting')
            expect(_panel(window, 'Team Lab')).to_contain_text('for Team One')
        # The other one cannot launch it a second time, and is shown the first.
        other = second_page.context.new_page()
        _launch(other, portal, 'Team Lab')
        expect(other.get_by_role('alert').get_by_role('link', name='Open My labs')).to_be_visible()
        other.close()
    for window in (page, second_page):
        _expect_running(window, 'Team Lab')

    _destroy(second_page, 'Team Lab')
    _expect_destroyed(second_page, 'Team Lab')
    # This window was not told. It asks by itself every 30 seconds.
    _expect_destroyed(page, 'Team Lab')
    # Each of them reads the own login only.
    for window, prompts in ((page, ['student01 $ launch', 'someone $ destroy']),
                            (second_page, ['someone $ launch', 'student02 $ destroy'])):
        text = Text('Team Lab').read(window, 'Team Lab is gone')
        assert [line[7:] for line in text if ' $ ' in line] == [f'{prompt} Team Lab' for prompt in prompts]
    assert proxmox.machines() == []


def test_a_refused_launch_and_a_replacement(page: Page, portal: WholePortal, proxmox: ProxmoxServer):
    portal.sign_in(page, STUDENT)
    _launch(page, portal, 'Anywhere')
    _expect_running(page, 'Anywhere')
    _launch(page, portal, 'Pivot Lab')
    expect(page.get_by_role('alert')).to_contain_text('You already have an active deployment group.')
    assert proxmox.machines() == ['student-student01-box']

    proxmox.switch_off()
    for _ in range(30):
        # The portal needs a moment to notice.
        _launch(page, portal, 'Anywhere')
        question = page.get_by_role('dialog')
        expect(question.or_(page.get_by_role('alert').locator('.notice')).first).to_be_visible(timeout=SOON)
        if question.is_visible():
            break
        time.sleep(1)
    expect(question).to_contain_text('You can start a replacement somewhere else.')
    question.get_by_role('button', name='Start the replacement').click()
    expect(page).to_have_url(f'{portal.url}/labs', timeout=SOON)
    expect(page.get_by_role('button', name='Destroy Anywhere')).to_have_count(1, timeout=SOON)
    expect(_panel(page, 'Anywhere')).to_have_count(2)
    expect(page.locator('#labs')).to_contain_text('replaced')

    proxmox.switch_on()
    # The old one leaves no machine, and its text stays until somebody hides it.
    old = _panel(page, 'Anywhere').filter(has_text='Anywhere was removed')
    expect(old.locator('.panel__head')).to_contain_text('gone', timeout=2 * SOON)
    old.get_by_role('button', name='Hide Anywhere').click()
    expect(_panel(page, 'Anywhere')).to_have_count(1)
    _expect_running(page, 'Anywhere')
    assert proxmox.machines() == []


def test_the_whole_way_on_a_phone(browser, portal: WholePortal, proxmox: ProxmoxServer):
    context = browser.new_context(viewport={'width': 360, 'height': 740}, has_touch=True, is_mobile=True)
    page = context.new_page()

    def fits():
        return page.evaluate('document.documentElement.scrollWidth') == 360
    page.goto(f'{portal.url}/labs')
    page.get_by_label('login id').fill(STUDENT[0])
    page.get_by_label('password').fill(STUDENT[1])
    page.get_by_role('button', name='Sign in').tap()
    expect(page.get_by_text('You have no labs.')).to_be_visible()
    page.get_by_role('link', name='Launch one').tap()
    page.locator('.lab', has_text='Pivot Lab').tap()
    with proxmox.hold('clone'):
        page.get_by_role('button', name='Launch', exact=False).last.tap()
        expect(_panel(page, 'Pivot Lab')).to_contain_text('starting')
        assert fits()
    _expect_running(page, 'Pivot Lab')
    assert fits()
    page.get_by_role('button', name='Destroy Pivot Lab').tap()
    page.get_by_role('dialog').get_by_role('button', name='Destroy').tap()
    _expect_destroyed(page, 'Pivot Lab')
    assert fits() and proxmox.machines() == []
    context.close()
