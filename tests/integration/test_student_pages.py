"""Launching, watching and ending labs in a browser.

The pages come from the test stack. What the portal says about labs and jobs is
decided by each test, with the examples in tests/fixtures/lab_api, because the
test stack has no lab server. So a test can also lose an answer, delay it, or
let another device change something."""

import re
import threading

import pytest
from playwright.sync_api import Error, Page, expect
from werkzeug.serving import make_server

from app.models import User, db
from tests.lab_api import case

STUDENT = ('teststudent', 'student-pass-123')
STAFF = ('admin', 'testadmin123')
NO_ANSWER = 'No answer from the portal. Checking whether it worked.'


def _job(name, **changes):
    return {**case('jobs', name)['job'], **changes}


def _lab(name, **changes):
    return {**case('labs', name)['lab'], **changes}


class Portal:
    """What the portal answers in a test, and which changes it was sent."""

    def __init__(self, page, base_url):
        self.page = page
        self.url = base_url
        self.jobs = []
        self.labs = []
        self.offer = case('templates', 'student')['answer']
        self.answers = {}  # path: (status, answer), or a function of the route
        self.changes = []  # (path, fields)
        self.reads = []    # paths
        self.is_away = False
        page.route(re.compile(r'/(api/(jobs|labs)|templates)(\?.*)?$'), self._read)
        page.route(re.compile(r'/(create|destroy|extend|api/jobs/\w+/dismiss)$'), self._change)

    def _read(self, route):
        path = re.sub(r'^https?://[^/]+|\?.*$', '', route.request.url)
        self.reads.append(path)
        if self.is_away:
            route.abort()
        elif path == '/templates':
            route.fulfill(json=self.offer)
        else:
            name = path.rpartition('/')[2]
            route.fulfill(json={'success': True, name: getattr(self, name)})

    def _change(self, route):
        path = re.sub(r'^https?://[^/]+', '', route.request.url)
        fields = dict(re.findall(r'name="([^"]+)"\r\n\r\n(.*?)\r\n--', route.request.post_data or '', re.S))
        self.changes.append((path, fields))
        answer = self.answers[path]
        if callable(answer):
            answer(route)
        else:
            route.fulfill(status=answer[0], json=answer[1])

    def open(self, path, account=STUDENT):
        login, password = account
        answer = self.page.request.post(f'{self.url}/auth/login',
                                        form={'login_id': login, 'password': password})
        assert answer.json()['success'], answer.text()
        self.page.goto(self.url + path)

    def wait(self, seconds):
        """Let this much time pass for the scripts of the page."""
        self.page.clock.run_for(seconds * 1000)


@pytest.fixture
def portal(page: Page, base_url: str):
    page.clock.install()
    return Portal(page, base_url)


@pytest.fixture(autouse=True)
def page_errors(page: Page):
    """No test passes while a script of the page breaks."""
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    yield
    assert not errors


def _panel(page, name):
    return page.locator('#labs .panel').filter(has=page.get_by_role('heading', name=name, exact=True))


def _steps(page):
    return page.locator('.log__line')


def _launch(page):
    return page.locator('[data-action="launch"]')


def _accept_launch(portal, job=None):
    job = job or _job('running_check')

    def accept(route):
        portal.jobs = [job]
        route.fulfill(status=202, json={'success': True, 'job': job})
    return accept


# ---- From launch to a running lab --------------------------------------------

def test_a_launch_shows_its_steps_and_then_the_lab(page: Page, portal: Portal):
    portal.answers['/create'] = _accept_launch(portal)
    portal.open('/launch')
    _launch(page).click()
    expect(page).to_have_url(f'{portal.url}/labs')
    expect(_panel(page, 'Pivot Lab')).to_contain_text('starting')
    expect(_steps(page).first).to_contain_text('now')
    assert portal.changes == [('/create', {'deployment_group': 'Pivot Lab'})]

    started = _job('running_check')
    portal.jobs = [_job('running_create', id=started['id'])]
    portal.wait(3)
    expect(_steps(page).first).to_contain_text('done')
    expect(page.locator('.path__host', has_text='attacker')).to_contain_text('started')

    portal.jobs = [_job('done', id=started['id'])]
    portal.labs = [_lab('up')]
    portal.wait(5)
    expect(page.locator('#notice')).to_contain_text('Pivot Lab is in your list')
    expect(_panel(page, 'Pivot Lab')).to_have_count(1)
    expect(_panel(page, 'Pivot Lab')).to_contain_text('10.101.4.12')
    expect(page.locator('#lab-summary')).to_have_text(re.compile(r'1 lab, next ends in\s+03:57'))


# Catches a log that is written again, which a screen reader reads from the start.
def test_steps_change_in_place(page: Page, portal: Portal):
    portal.jobs = [_job('running_check')]
    portal.open('/labs')
    expect(_steps(page)).to_have_count(6)
    page.evaluate("document.querySelectorAll('.log__line').forEach((line) => { line.isOld = true; })")
    portal.jobs = [_job('running_cleanup', id=_job('running_check')['id'])]
    portal.wait(3)
    expect(_steps(page).last).to_contain_text('remove what was created')
    old = page.evaluate("[...document.querySelectorAll('.log__line')].map((line) => line.isOld === true)")
    assert old == [True] * 5 + [False]


def test_a_launch_that_was_done_at_once_says_so(page: Page, portal: Portal):
    job = _job('done_already_there')
    portal.labs = [_lab('ends_soon')]
    portal.answers['/create'] = lambda route: (
        setattr(portal, 'jobs', [job]), route.fulfill(json={'success': True, 'job': job}))
    portal.open('/launch')
    _launch(page).click()
    expect(page.locator('#notice')).to_contain_text('was there already')
    page.reload()
    expect(_panel(page, 'Windows Desktop')).to_be_visible()
    expect(page.locator('#notice')).to_be_empty()


# ---- Lost answers ------------------------------------------------------------

def test_a_launch_whose_answer_is_lost_is_found_and_never_repeated(page: Page, portal: Portal):
    def lose(route):
        route.abort()
    portal.answers['/create'] = lose
    portal.jobs = [_job('failed')]  # an earlier launch of the same lab is no sign
    portal.open('/launch')
    _launch(page).click()
    expect(page.get_by_role('alert')).to_have_text(NO_ANSWER)
    expect(_launch(page)).to_be_disabled()
    portal.jobs = [_job('running_create'), _job('failed')]
    portal.wait(3)
    expect(page).to_have_url(f'{portal.url}/labs')
    expect(page.locator('#labs .panel').first).to_contain_text('starting')
    assert len(portal.changes) == 1


def test_a_launch_that_left_no_sign_can_be_tried_again(page: Page, portal: Portal):
    portal.answers['/create'] = lambda route: route.fulfill(status=502, body='gateway')
    portal.open('/launch')
    _launch(page).click()
    expect(page.get_by_role('alert')).to_have_text(NO_ANSWER)
    for _ in range(17):
        portal.wait(2)
        page.wait_for_timeout(50)
    expect(page.get_by_role('alert')).to_have_text('The portal shows no launch. You can try again.')
    expect(_launch(page)).to_be_enabled()
    assert len(portal.changes) == 1


def test_nothing_is_sent_while_the_portal_does_not_answer(page: Page, portal: Portal):
    portal.open('/launch')
    expect(_launch(page)).to_be_visible()
    portal.is_away = True
    _launch(page).click()
    expect(page.get_by_role('alert')).to_contain_text('Nothing was launched.')
    assert portal.changes == []


# Catches a page that calls a launch failed because the phone lost its connection.
def test_a_lost_poll_keeps_the_steps(page: Page, portal: Portal):
    portal.jobs = [_job('running_create')]
    portal.labs = [_lab('recon')]
    portal.open('/labs')
    expect(_steps(page)).to_have_count(6)
    before = _steps(page).all_inner_texts()
    portal.is_away = True
    portal.wait(31)
    problem = page.locator('#labs [role="status"]')
    expect(problem).to_contain_text('The portal does not answer.')
    assert _steps(page).all_inner_texts() == before
    expect(_panel(page, 'Active Recon')).to_be_visible()
    expect(page.locator('#labs')).not_to_contain_text('failed')
    expect(page.locator('#labs')).not_to_contain_text('did not start')
    portal.is_away = False
    portal.wait(31)
    expect(problem).to_be_empty()


def test_a_lost_destroy_finds_its_job(page: Page, portal: Portal):
    job = _job('destroy_running')
    portal.labs = [_lab('up', launch=job['launch'])]
    portal.answers['/destroy'] = lambda route: route.abort()
    portal.open('/labs')
    page.get_by_role('button', name='Destroy Pivot Lab').click()
    page.get_by_role('dialog').get_by_role('button', name='Destroy').click()
    expect(page.locator('#notice')).to_contain_text(NO_ANSWER)
    expect(page.get_by_role('button', name='Destroy Pivot Lab')).to_be_disabled()
    portal.jobs = [job]
    portal.wait(3)
    expect(_panel(page, 'Pivot Lab')).to_contain_text('destroying')
    expect(page.locator('#notice')).to_be_empty()
    assert len(portal.changes) == 1


def test_a_lost_destroy_without_a_sign_gives_the_button_back(page: Page, portal: Portal):
    portal.labs = [_lab('up')]
    portal.answers['/destroy'] = lambda route: route.abort()
    portal.open('/labs')
    page.get_by_role('button', name='Destroy Pivot Lab').click()
    page.get_by_role('dialog').get_by_role('button', name='Destroy').click()
    expect(page.locator('#notice')).to_contain_text(NO_ANSWER)
    page.wait_for_timeout(200)
    portal.wait(31)
    expect(page.locator('#notice')).to_contain_text('You can try again.')
    expect(page.get_by_role('button', name='Destroy Pivot Lab')).to_be_enabled()
    assert len(portal.changes) == 1


def test_a_lost_extension_is_seen_in_the_time(page: Page, portal: Portal):
    portal.labs = [_lab('ends_soon')]
    portal.answers['/extend'] = lambda route: route.abort()
    portal.open('/labs')
    page.get_by_role('button', name='Extend Windows Desktop').click()
    expect(page.locator('#notice')).to_contain_text(NO_ANSWER)
    portal.labs = [_lab('ends_soon', seconds_left=9700, can_extend=False)]
    portal.wait(3)
    expect(page.locator('#notice')).to_contain_text('Windows Desktop has more time.')
    assert portal.changes == [('/extend', {'launch': _lab('ends_soon')['launch']})]


# ---- What happens elsewhere ---------------------------------------------------

def test_changes_on_another_device_show_up(page: Page, portal: Portal):
    portal.labs = [_lab('ends_soon'), _lab('recon')]
    portal.open('/labs')
    expect(_panel(page, 'Windows Desktop')).to_contain_text('ends soon')
    portal.labs = [_lab('ends_soon', seconds_left=9700, can_extend=False)]
    portal.wait(31)
    expect(_panel(page, 'Active Recon')).to_have_count(0)
    expect(_panel(page, 'Windows Desktop')).to_contain_text(re.compile(r'02:4\d:\d\d left'))
    expect(_panel(page, 'Windows Desktop')).not_to_contain_text('ends soon')


# Catches a launch that leaves the page without a word.
def test_a_launch_that_is_settled_after_all_is_reported(page: Page, portal: Portal):
    portal.jobs = [_job('unconfirmed_not_recorded')]
    portal.open('/labs')
    expect(_panel(page, 'Pivot Lab')).to_contain_text('not confirmed')
    portal.jobs = [_job('done', id=_job('unconfirmed_not_recorded')['id'])]
    portal.labs = [_lab('up')]
    portal.wait(31)
    expect(page.locator('#notice')).to_contain_text('Pivot Lab is in your list')
    expect(_panel(page, 'Pivot Lab')).to_contain_text('10.101.4.12')


def test_an_old_answer_that_arrives_late_is_ignored(page: Page, portal: Portal):
    portal.labs = [_lab('up')]
    portal.open('/labs')
    expect(_panel(page, 'Pivot Lab')).to_be_visible()
    held = []
    page.route('**/api/labs', lambda route: held.append(route), times=1)
    page.get_by_role('button', name='Reload').click()
    page.wait_for_timeout(300)
    assert len(held) == 1
    portal.labs = [_lab('recon')]
    page.get_by_role('button', name='Reload').click()
    expect(_panel(page, 'Active Recon')).to_be_visible()
    try:
        held[0].fulfill(json={'success': True, 'labs': [_lab('ends_soon')]})
    except Error:
        pass  # The page has cancelled the request.
    page.wait_for_timeout(200)
    expect(_panel(page, 'Active Recon')).to_be_visible()
    expect(_panel(page, 'Windows Desktop')).to_have_count(0)


def test_a_hidden_tab_asks_nothing_and_catches_up(page: Page, portal: Portal):
    portal.jobs = [_job('running_create')]
    portal.open('/labs')
    expect(_steps(page)).to_have_count(6)
    page.evaluate("""() => {
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => window.isHidden });
      window.setHidden = (isHidden) => {
        window.isHidden = isHidden;
        document.dispatchEvent(new Event('visibilitychange'));
      };
      window.setHidden(true);
    }""")
    page.wait_for_timeout(200)
    portal.reads.clear()
    portal.wait(120)
    assert portal.reads == []
    portal.jobs = []
    portal.labs = [_lab('up')]
    page.evaluate('window.setHidden(false)')
    expect(_panel(page, 'Pivot Lab')).to_contain_text('10.101.4.12')


# ---- Ending, extending, trying again ------------------------------------------

def test_destroy_asks_first_and_names_the_launch(page: Page, portal: Portal):
    lab = _lab('group_through')
    job = _job('destroy_running', lab='Team Lab', launch=lab['launch'])
    portal.labs = [lab]
    portal.answers['/destroy'] = lambda route: (
        setattr(portal, 'jobs', [job]), route.fulfill(status=202, json={'success': True, 'job': job}))
    portal.open('/labs')
    button = page.get_by_role('button', name='Destroy Team Lab')
    button.click()
    dialog = page.get_by_role('dialog')
    expect(dialog).to_contain_text('Its 2 machines and everything on them will be deleted, for everyone in Team One.')
    dialog.get_by_role('button', name='Cancel').click()
    expect(button).to_be_focused()
    assert portal.changes == []

    button.click()
    dialog.get_by_role('button', name='Destroy').click()
    expect(_panel(page, 'Team Lab')).to_have_count(1)
    expect(_panel(page, 'Team Lab')).to_contain_text('destroying')
    expect(page.get_by_role('heading', name='Team Lab')).to_be_focused()
    assert portal.changes == [('/destroy', {'launch': lab['launch']})]

    portal.jobs = [_job('destroy_done', id=job['id'], lab='Team Lab', launch=lab['launch'])]
    portal.labs = []
    portal.wait(3)
    expect(page.locator('#notice')).to_contain_text('Team Lab is gone.')
    expect(page.locator('#labs')).to_contain_text('You have no labs.')
    expect(page.locator('#lab-summary')).to_have_text('no labs')


def test_a_refused_change_shows_the_reason(page: Page, portal: Portal):
    gone = case('refusals', 'launch_gone')
    portal.labs = [_lab('ends_soon')]
    portal.answers['/extend'] = (gone['status'], gone['answer'])
    portal.open('/labs')
    page.get_by_role('button', name='Extend Windows Desktop').click()
    expect(page.locator('#notice')).to_contain_text('This lab is already gone.')


def test_try_again_sends_the_same_form(page: Page, portal: Portal):
    portal.jobs = [_job('staff_failed')]
    portal.answers['/create'] = _accept_launch(portal)
    portal.open('/labs', STAFF)
    page.get_by_role('button', name='Try again').click()
    expect(page.locator('#labs')).to_contain_text('starting')
    assert portal.changes == [('/create', _job('staff_failed')['retry'])]


def test_a_failed_launch_can_be_reported_and_hidden(page: Page, portal: Portal):
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
    job = _job('failed')
    portal.jobs = [job]
    portal.answers[f'/api/jobs/{job["id"]}/dismiss'] = lambda route: (
        setattr(portal, 'jobs', []), route.fulfill(json={'success': True}))
    portal.open('/labs')
    page.get_by_role('button', name='copy report').click()
    expect(page.get_by_role('button', name='copy report')).to_have_text('copied')
    report = page.evaluate('navigator.clipboard.readText()')
    assert job['id'] in report and 'create web01 and start it: no answer' in report
    page.get_by_role('button', name='Hide').click()
    expect(page.locator('#labs')).to_contain_text('You have no labs.')


# ---- The replacement ---------------------------------------------------------

def test_a_replacement_starts_only_after_the_question(page: Page, portal: Portal):
    offer = case('refusals', 'replacement_offer')['answer']

    def answer(route):
        if len(portal.changes) < 3:
            route.fulfill(status=409, json=offer)
        else:
            _accept_launch(portal)(route)
    portal.answers['/create'] = answer
    portal.open('/launch')
    _launch(page).click()
    dialog = page.get_by_role('dialog')
    expect(dialog).to_contain_text(offer['error'])
    dialog.get_by_role('button', name='Cancel').click()
    expect(_launch(page)).to_be_enabled()
    assert len(portal.changes) == 1

    _launch(page).click()
    dialog.get_by_role('button', name='Start the replacement').click()
    expect(page).to_have_url(f'{portal.url}/labs')
    assert portal.changes[1:] == [
        ('/create', {'deployment_group': 'Pivot Lab'}),
        ('/create', {'deployment_group': 'Pivot Lab',
                     'replacement_confirmation': offer['replacement_confirmation']})]


@pytest.mark.parametrize('name, has_link', [('paused_by_game', False), ('launch_in_progress', True)])
def test_a_refused_launch_says_why_above_the_button(page: Page, portal: Portal, name, has_link):
    refusal = case('refusals', name)
    portal.answers['/create'] = (refusal['status'], refusal['answer'])
    portal.open('/launch')
    _launch(page).click()
    expect(page.get_by_role('alert')).to_contain_text(refusal['answer']['error'])
    expect(page.get_by_role('alert').get_by_role('link')).to_have_count(1 if has_link else 0)
    expect(_launch(page)).to_be_enabled()


# ---- Who a group lab is for (staff) -------------------------------------------

class TestLaunchChoice:
    """Staff say for whom they launch a lab for groups. Nothing is chosen for
    them, because a guess would put a lab on the networks of the wrong people."""

    @pytest.fixture(autouse=True)
    def open_launch_page(self, page: Page, portal: Portal):
        self.account = {'login_id': 'admin', 'entry_vlan_tag': 1100, 'internal_vlan_tag': 2100}
        page.route('**/auth/me', lambda route: route.fulfill(json={'success': True, 'user': self.account}))
        page.route('**/admin/groups', lambda route: route.fulfill(json={'groups': [
            {'name': 'team-1', 'display_name': '<b>Team</b> One'}]}))
        portal.offer = case('templates', 'staff')['answer']
        portal.answers['/create'] = _accept_launch(portal)
        self.open = lambda lab: portal.open(f'/launch#lab={lab.replace(" ", "+")}', STAFF)

    def test_nothing_is_chosen_until_the_administrator_chooses(self, page: Page, portal: Portal):
        self.open('Team Lab')
        expect(page.get_by_role('radio', checked=True)).to_have_count(0)
        _launch(page).click()
        expect(page.get_by_role('alert')).to_contain_text('Choose who this lab is for')
        page.get_by_text('a group', exact=True).click()
        _launch(page).click()
        expect(page.get_by_role('alert')).to_contain_text('Choose the student group this lab is for.')
        assert portal.changes == []

        page.get_by_label('student group').select_option(label='<b>Team</b> One (team-1)')
        _launch(page).click()
        expect(page).to_have_url(f'{portal.url}/labs')
        assert portal.changes == [('/create', {
            'deployment_group': 'Team Lab', 'deploy_for': 'group', 'group_slug': 'team-1'})]

    def test_a_choice_does_not_carry_over_to_another_lab(self, page: Page, portal: Portal):
        self.open('Team Lab')
        page.get_by_text('just me', exact=True).click()
        expect(page.get_by_role('radio', checked=True)).to_have_count(1)
        page.locator('.lab', has_text='Staff Demo').click()
        expect(page.locator('#lab-detail h2')).to_have_text('Staff Demo')
        expect(page.get_by_role('radio', checked=True)).to_have_count(0)
        page.get_by_text('just me', exact=True).click()
        _launch(page).click()
        expect(page).to_have_url(f'{portal.url}/labs')
        assert portal.changes == [('/create', {'deployment_group': 'Staff Demo', 'deploy_for': 'me'})]

    def test_an_account_without_networks_cannot_choose_just_me(self, page: Page):
        self.account = {'login_id': 'admin', 'entry_vlan_tag': None, 'internal_vlan_tag': None}
        self.open('Team Lab')
        expect(page.get_by_text('Your account has no lab networks of its own.')).to_be_visible()
        expect(page.get_by_role('radio', name='just me')).to_be_disabled()
        expect(page.get_by_role('radio', name='a group')).to_be_enabled()


# ---- Keyboard, phone, desktops, names -----------------------------------------

def test_the_whole_flow_by_keyboard(page: Page, portal: Portal):
    lab = _lab('recon')
    portal.answers['/create'] = _accept_launch(portal, _job('running_cloud'))
    destroying = _job('destroy_running_cloud', launch=lab['launch'])
    portal.answers['/destroy'] = lambda route: (
        setattr(portal, 'jobs', [destroying]),
        route.fulfill(status=202, json={'success': True, 'job': destroying}))
    portal.open('/launch')
    expect(_launch(page)).to_be_visible()
    page.keyboard.press('/')
    page.keyboard.type('recon')
    expect(page.locator('.lab')).to_have_count(1)
    page.keyboard.press('Tab')
    page.keyboard.press('Enter')
    expect(page.locator('#lab-detail h2')).to_have_text('Active Recon')
    page.keyboard.press('Tab')
    expect(_launch(page)).to_be_focused()
    page.keyboard.press('Enter')
    expect(page).to_have_url(f'{portal.url}/labs')
    assert portal.changes == [('/create', {'deployment_group': 'Active Recon'})]

    expect(_panel(page, 'Active Recon')).to_contain_text('starting')
    portal.jobs, portal.labs = [_job('done', id=_job('running_cloud')['id'])], [lab]
    portal.wait(5)
    button = page.get_by_role('button', name='Destroy Active Recon')
    expect(button).to_be_visible()
    button.focus()
    page.keyboard.press('Enter')
    expect(page.get_by_role('dialog')).to_be_visible()
    page.keyboard.press('Escape')
    expect(button).to_be_focused()
    page.keyboard.press('Enter')
    page.keyboard.press('Tab')
    page.keyboard.press('Enter')
    expect(_panel(page, 'Active Recon')).to_contain_text('destroying')


# Catches a page that takes the focus away with each answer of the portal.
def test_the_focus_survives_new_answers(page: Page, portal: Portal):
    portal.labs = [_lab('recon'), _lab('up')]
    portal.open('/labs')
    button = page.get_by_role('button', name='copy ssh student@10.101.4.12')
    button.focus()
    portal.labs = [_lab('up', seconds_left=900)]
    portal.wait(31)
    expect(_panel(page, 'Active Recon')).to_have_count(0)
    expect(button).to_be_focused()


def test_on_a_phone_the_back_button_leads_to_the_list(page: Page, portal: Portal):
    page.set_viewport_size({'width': 390, 'height': 844})
    portal.open('/launch')
    entry = page.locator('.lab', has_text='Small Domain')
    expect(_launch(page)).to_be_hidden()
    entry.click()
    expect(page.locator('#lab-detail h2')).to_be_focused()
    expect(entry).to_be_hidden()
    page.go_back()
    expect(entry).to_be_focused()
    entry.click()
    page.get_by_role('button', name='All labs').click()
    expect(entry).to_be_visible()
    expect(_launch(page)).to_be_hidden()
    page.goto(f'{portal.url}/launch#lab=Small+Domain')
    page.reload()
    expect(_launch(page)).to_be_visible()


def test_a_desktop_gives_its_file_and_its_help(page: Page, portal: Portal):
    lab = _lab('masked')
    lab['hosts'][1]['connect']['username'] = None
    portal.labs = [_lab('ends_soon'), lab]
    portal.open('/labs')
    files = []
    for name in ('open .rdp desktop', 'open .rdp srv01'):
        with page.expect_download() as download:
            page.get_by_role('button', name=name).click()
        assert download.value.suggested_filename == 'lab.rdp'
        files.append(download.value.path().read_bytes().decode().split('\r\n'))
    assert files[0] == ['full address:s:10.101.4.21', 'username:s:student', 'redirectdrives:i:1',
                        'audiomode:i:2', 'authentication level:i:2', 'screen mode id:i:2']
    assert files[1][:2] == ['full address:s:10.201.4.21:3390', 'redirectdrives:i:1']

    page.get_by_role('button', name='how to connect desktop').click()
    dialog = page.get_by_role('dialog')
    for text in ('10.101.4.21', 'mstsc /v:10.101.4.21', 'xfreerdp3 /u:student /v:10.101.4.21'):
        expect(dialog).to_contain_text(text)
    dialog.get_by_role('button', name='Close').click()
    page.get_by_role('button', name='how to connect srv01').click()
    expect(dialog).to_contain_text('xfreerdp3 /u:USER /v:10.201.4.21:3390')
    expect(dialog).not_to_contain_text('student')


def test_before_a_launch_the_help_has_no_address(page: Page, portal: Portal):
    portal.open('/launch#lab=Windows+Desktop')
    page.get_by_role('button', name='how to connect').click()
    dialog = page.get_by_role('dialog')
    expect(dialog).to_contain_text('shown on My labs once the lab runs')
    expect(dialog.get_by_role('button', name='copy the address')).to_be_hidden()


def test_hostile_names_stay_text(page: Page, portal: Portal):
    portal.jobs = [_job('hostile_name')]
    portal.labs = [_lab('hostile_name')]
    name = _lab('hostile_name')['name']
    for path in ('/launch', '/labs'):
        portal.open(path)
        expect(page.get_by_text(name).first).to_be_visible()
        expect(page.locator('main [onerror], main [onclick]')).to_have_count(0)
        expect(page).not_to_have_title('broken')


def test_a_phone_never_scrolls_sideways(page: Page, portal: Portal):
    page.set_viewport_size({'width': 360, 'height': 740})
    portal.jobs = [_job('long_name')]
    portal.labs = [_lab('long_name'), _lab('masked')]
    for path in ('/launch', f'/launch#lab={_lab("long_name")["name"]}', '/labs'):
        portal.open(path)
        expect(page.get_by_text(re.compile('^Extraordinarily')).first).to_be_attached()
        assert page.evaluate('document.documentElement.scrollWidth') == 360


# ---- The VPN key ---------------------------------------------------------------

KEY = 'hskey-auth-example'


@pytest.fixture
def portal_with_a_key(app):
    """A portal of its own: nobody on the test stack has a VPN key."""
    app.config.update(SESSION_COOKIE_SECURE=False, VPN_MODE='headscale', VPN_LOGIN_SERVER='https://vpn.example.edu')
    with app.app_context():
        user = User(login_id='student01', session_version=1, headscale_key=KEY)
        user.set_password('student-pass-1')
        db.session.add(user)
        db.session.commit()
    server = make_server('127.0.0.1', 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{server.server_port}'
    server.shutdown()
    thread.join()


# Catches a key that somebody can read over a shoulder, in a saved page or in a log.
def test_the_vpn_key_is_fetched_only_when_asked_for(page: Page, portal_with_a_key):
    url = portal_with_a_key
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
    console, asked = [], []
    page.on('console', lambda message: console.append(message.text))
    page.on('request', lambda request: asked.append(request.url))
    page.request.post(f'{url}/auth/login', form={'login_id': 'student01', 'password': 'student-pass-1'})
    page.goto(f'{url}/vpn', wait_until='networkidle')
    assert KEY not in page.content()
    assert not [address for address in asked if 'auth/me' in address]

    page.get_by_role('button', name='copy the command with the key').click()
    expect(page.get_by_role('button', name='copy the command with the key')).to_have_text('copied')
    assert page.evaluate('navigator.clipboard.readText()') == (
        f'sudo tailscale up --login-server=https://vpn.example.edu --auth-key={KEY} --accept-routes')
    assert KEY not in page.content()

    page.get_by_role('button', name='show the key').click()
    expect(page.locator('#vpn-join code')).to_contain_text(f'--auth-key={KEY} --accept-routes')
    page.get_by_role('button', name='hide the key').click()
    assert KEY not in page.content()
    assert not [text for text in console + asked + [page.url] if KEY in text]


def test_a_key_that_cannot_be_fetched_is_an_error_text(page: Page, portal_with_a_key):
    url = portal_with_a_key
    page.request.post(f'{url}/auth/login', form={'login_id': 'student01', 'password': 'student-pass-1'})
    page.goto(f'{url}/vpn')
    page.route('**/auth/me', lambda route: route.abort())
    page.get_by_role('button', name='show the key').click()
    expect(page.locator('#vpn-problem')).to_contain_text('The portal did not answer.')
    expect(page.locator('#vpn-join code')).to_contain_text('hidden')
