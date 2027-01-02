"""Launching, watching and ending labs in a browser.

The pages come from the test stack. What the portal says about labs and jobs is
decided by each test, with the examples in tests/fixtures/lab_api, because the
test stack has no lab server. So a test can also lose an answer, delay it, or
let another device change something."""

import re
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Error, Page, expect

from tests.integration import live_portal
from tests.integration.live_portal import serving
from tests.lab_api import case
from tests.terminals import boxes_of, only_new

STUDENT = ('teststudent', 'student-pass-123')
STAFF = ('admin', 'testadmin123')
CHECKING = 'This page is checking by itself.'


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
        self.boxes = None  # the terminals, if not simply those of the jobs
        self.offer = case('templates', 'student')['answer']
        self.answers = {}  # path: (status, answer), or a function of the route
        self.changes = []  # (path, fields)
        self.reads = []    # paths
        self.is_away = False
        page.route(re.compile(r'/(api/(jobs|labs)|templates)(\?.*)?$'), self._read)
        page.route(re.compile(r'/(create|destroy|extend|api/terminals/\w+/hide)$'), self._change)

    def _read(self, route):
        path = re.sub(r'^https?://[^/]+|\?.*$', '', route.request.url)
        self.reads.append(path)
        if self.is_away:
            route.abort()
        elif path == '/templates':
            route.fulfill(json=self.offer)
        else:
            name = path.rpartition('/')[2]
            answer = {'success': True, name: getattr(self, name)}
            if name == 'jobs':
                after = parse_qs(urlsplit(route.request.url).query).get('after', [])
                self.asked_after = after
                answer['terminals'] = only_new(boxes_of(self.jobs) if self.boxes is None else self.boxes, after)
            route.fulfill(json=answer)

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

    def wait_with_answers(self, seconds):
        """The same in small steps, so that each question gets its answer."""
        for _ in range(seconds // 2 + 1):
            self.wait(2)
            self.page.wait_for_timeout(30)

    def go_offline(self):
        self.is_away = True
        self.page.context.set_offline(True)

    def come_back(self):
        self.is_away = False
        self.page.context.set_offline(False)

    def sent(self, path):
        """The fields of each change sent to `path`, without the key that a launch
        carries; `keys` collects those."""
        fields = [dict(fields) for where, fields in self.changes if where == path]
        self.keys = [one.pop('request_key', None) for one in fields]
        return fields


@pytest.fixture
def portal(page: Page, base_url: str):
    page.clock.install()
    return Portal(page, base_url)


def _panel(page, name):
    return page.locator('#labs .panel').filter(has=page.get_by_role('heading', name=name, exact=True))


def _lines(page):
    return page.locator('.terminal__line')


def _text(panel):
    """Everything in the terminal of a panel, as a person could copy it."""
    return panel.locator('.terminal__line').evaluate_all('(lines) => lines.map((line) => line.textContent)')


def _launch(page):
    return page.locator('[data-action="launch"]')


def _accept_launch(portal, job=None):
    job = job or _job('running_check')

    def accept(route):
        job['request_key'] = portal.changes[-1][1]['request_key']
        portal.jobs = [job]
        route.fulfill(status=202, json={'success': True, 'job': job})
    return accept


# ---- From launch to a running lab --------------------------------------------

def test_a_launch_shows_what_happens_and_then_the_lab(page: Page, portal: Portal):
    portal.answers['/create'] = _accept_launch(portal)
    portal.open('/launch')
    _launch(page).click()
    expect(page).to_have_url(f'{portal.url}/labs')
    expect(_panel(page, 'Pivot Lab')).to_contain_text('starting')
    expect(_lines(page).first).to_contain_text('launch Pivot Lab')
    expect(_lines(page).last).to_contain_text('[ .. ]  check the lab')
    assert portal.sent('/create') == [{'deployment_group': 'Pivot Lab'}]
    assert re.fullmatch('[0-9a-f]{32}', portal.keys[0])

    started = _job('running_check')
    portal.jobs = [_job('running_create', id=started['id'])]
    portal.wait(3)
    expect(_panel(page, 'Pivot Lab')).to_contain_text('create web01 and start it')
    expect(page.locator('.path__host', has_text='attacker')).to_contain_text('started')

    portal.labs = [_lab('up')]
    portal.jobs = [_job('done', id=started['id'], launch=portal.labs[0]['launch'])]
    portal.wait(5)
    expect(_panel(page, 'Pivot Lab')).to_have_count(1)
    expect(_panel(page, 'Pivot Lab')).to_contain_text('10.101.4.12')
    expect(page.locator('#lab-summary')).to_have_text(re.compile(r'1 lab, next ends in\s+03:57'))


# The launch writes into the terminal of the lab that runs already.
def test_a_launch_that_finds_its_lab_running_leads_to_it(page: Page, portal: Portal):
    portal.labs = [_lab('recon'), _lab('ends_soon')]
    job = _job('done_already_there')
    portal.answers['/create'] = lambda route: (
        setattr(portal, 'jobs', [job]), route.fulfill(json={'success': True, 'job': job}))
    portal.open('/launch')
    _launch(page).click()
    expect(page.get_by_role('heading', name='Windows Desktop')).to_be_focused()
    expect(_panel(page, 'Windows Desktop')).to_have_count(1)
    expect(_panel(page, 'Windows Desktop')).to_contain_text('10.101.4.21')


# ---- The terminal ------------------------------------------------------------

def _story(portal, lines, job=None, **changes):
    """Let the portal tell the life of a lab up to the moment with so many lines."""
    portal.boxes = [box for box in case('terminals', 'story')['snapshots'] if len(box['lines']) == lines]
    portal.jobs = [_job(job, launch=_lab('up')['launch'], terminal=_lab('up')['terminal'], **changes)] if job else []


# The promise of the page. Every step of it is a way in which a text got lost or was
# written anew before: another list, a reload, a lost connection, another browser.
def test_the_text_of_a_lab_only_grows(page: Page, portal: Portal, browser):
    panel, texts = _panel(page, 'Pivot Lab'), []

    def expect_more(last, window=panel):
        expect(window.locator('.terminal__line').last).to_contain_text(last)
        text = _text(window)
        for before in texts:
            assert text[:len(before)] == before
        texts.append(text)

    _story(portal, 6, 'running_create')
    portal.open('/labs')
    expect_more('create files and start it')
    page.evaluate("document.querySelectorAll('.terminal__line').forEach((line) => { line.isOld = true; })")
    _story(portal, 8, 'running_create')
    portal.wait(5)
    expect_more('created web01')
    # Not one line was written again, which a screen reader would read again.
    assert page.evaluate("[...document.querySelectorAll('.terminal__line')].map((line) => line.isOld === true)"
                         ) == [True] * 6 + [False] * 2
    assert portal.asked_after == [f'{_lab("up")["terminal"]}:6']
    page.reload()
    expect_more('created web01')
    portal.labs = [{**_lab('up'), 'can_extend': True}]
    _story(portal, 13, 'done')
    portal.wait(5)
    expect(panel.locator('tbody tr')).to_have_count(3)
    expect_more('web01 has 10.101.4.13')

    def extend(route):
        _story(portal, 16, 'done')
        route.fulfill(json=case('answers', 'extended')['answer'])
    portal.answers['/extend'] = extend
    page.get_by_role('button', name='Extend Pivot Lab').click()
    expect_more('extended by 4 hours, runs until')

    def destroy(route):
        _story(portal, 18, 'destroy_running')
        route.fulfill(status=202, json={'success': True, 'job': portal.jobs[0]})
    portal.answers['/destroy'] = destroy
    _destroy(page)
    expect(panel).to_contain_text('destroying')
    expect_more('delete attacker')
    portal.labs = []
    _story(portal, 24, 'destroy_done')
    portal.wait(3)
    expect(panel).to_contain_text('destroyed')
    expect_more('Pivot Lab is gone')
    expect(panel).to_have_count(1)
    expect(panel.locator('table')).to_have_count(0)

    context = browser.new_context()
    other = context.new_page()
    other.clock.install()
    elsewhere = Portal(other, portal.url)
    elsewhere.boxes, elsewhere.jobs = portal.boxes, portal.jobs
    elsewhere.open('/labs')
    expect_more('Pivot Lab is gone', _panel(other, 'Pivot Lab'))
    assert texts[-1] == texts[-2]
    context.close()


@pytest.mark.parametrize('story, job', [('failed', 'failed'), ('settled_later', 'unconfirmed_restarted')])
def test_the_text_also_grows_when_a_launch_does_not_work(page: Page, portal: Portal, story, job):
    before = []
    for number, box in enumerate(case('terminals', story)['snapshots']):
        portal.boxes = [box]
        portal.jobs = [_job('failed' if box['ended'] else job if number else 'running_create',
                            id=_job(job)['id'], terminal=box['id'])]
        if number:
            portal.wait(31)
        else:
            portal.open('/labs')
        expect(_lines(page)).to_have_count(len(box['lines']))
        text = _text(_panel(page, 'Pivot Lab'))
        assert text[:len(before)] == before
        before = text
    expect(_lines(page).last).to_contain_text('[fail]  Pivot Lab did not start')


# The lines about the connection are in the text where it was lost, and push nothing
# away. They are only for this browser.
def test_a_lost_connection_writes_one_line_and_its_return_another(page: Page, portal: Portal):
    panel = _panel(page, 'Pivot Lab')
    _story(portal, 6, 'running_create')
    portal.open('/labs')
    expect(_lines(page)).to_have_count(6)
    before = _text(panel)
    portal.go_offline()
    expect(_lines(page)).to_have_count(7)
    portal.wait_with_answers(40)
    lost = _text(panel)
    assert lost[:6] == before
    assert re.fullmatch(r' {7}\[wait]  this device is offline since \d\d:\d\d; this page is checking by itself', lost[6])
    _expect_connection(panel)
    _story(portal, 8, 'running_create')
    portal.come_back()
    expect(_lines(page)).to_have_count(10)
    back = _text(panel)
    assert back[:7] == lost
    assert re.fullmatch(r' {7}\[ ok ]  connected again at \d\d:\d\d', back[7])
    assert back[8:] == ['00:58  [ ok ]  created attacker and told it to start',
                        '01:01  [ ok ]  created web01 and told it to start']
    page.reload()
    expect(_lines(page)).to_have_count(8)
    assert _text(panel) == before + back[8:]


def test_the_terminal_follows_its_end_unless_somebody_reads(page: Page, portal: Portal):
    lines = page.locator('.terminal__lines')
    to_the_end = page.get_by_role('button', name='to the end')

    def is_at_the_end():
        return lines.evaluate('(box) => box.scrollHeight - box.scrollTop - box.clientHeight < 2')
    _story(portal, 16, 'done')
    portal.open('/labs')
    expect(_lines(page)).to_have_count(16)
    assert is_at_the_end()
    expect(to_the_end).to_be_hidden()
    _story(portal, 18, 'destroy_running')
    portal.wait(31)
    expect(_lines(page)).to_have_count(18)
    assert is_at_the_end()

    lines.evaluate('(box) => { box.scrollTop = 30; }')
    expect(to_the_end).to_be_visible()
    _story(portal, 20, 'destroy_running')
    portal.wait(5)
    expect(_lines(page)).to_have_count(20)
    assert lines.evaluate('(box) => box.scrollTop') == 30
    to_the_end.click()
    expect(to_the_end).to_be_hidden()
    expect(lines).to_be_focused()
    assert is_at_the_end()
    _story(portal, 24, 'destroy_done')
    portal.wait(5)
    expect(_lines(page)).to_have_count(24)
    assert is_at_the_end()
    page.set_viewport_size({'width': 360, 'height': 740})
    page.wait_for_timeout(100)
    assert is_at_the_end()


def test_the_whole_text_can_be_copied(page: Page, portal: Portal):
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
    _story(portal, 24)
    portal.open('/labs')
    button = page.get_by_role('button', name='copy of what happened to Pivot Lab')
    button.click()
    expect(button).to_have_text('copied')
    copied = page.evaluate('navigator.clipboard.readText()')
    assert copied.replace('\r\n', '\n').split('\n') == _text(_panel(page, 'Pivot Lab'))
    selected = page.evaluate("""() => {
      getSelection().selectAllChildren(document.querySelector('.terminal__lines'));
      return getSelection().toString();
    }""")
    assert selected.strip().split('\n') == _text(_panel(page, 'Pivot Lab'))


# Catches a page that asks for every line again every two seconds.
def test_the_page_asks_only_for_what_is_new(page: Page, portal: Portal):
    portal.jobs = [_job('running_create'), _job('failed')]
    portal.open('/labs')
    expect(page.locator('#labs .panel')).to_have_count(2)
    count = _lines(page).count()
    portal.wait(5)
    page.wait_for_timeout(100)
    assert portal.asked_after == [f'{box["id"]}:{len(box["lines"])}' for box in boxes_of(portal.jobs)]
    expect(_lines(page)).to_have_count(count)


# ---- No connection, and failure ------------------------------------------------
#
# Red and "error" are for what the portal says. A missing answer is amber, says
# what may have happened, and is replaced by what the page finds out.

def _expect_connection(place, *texts):
    """`place` says that only the answer is missing, and calls nothing a failure."""
    for text in texts:
        expect(place).to_contain_text(text)
    expect(place.locator('.warn')).not_to_have_count(0)
    expect(place.locator('.bad')).to_have_count(0)
    expect(place).not_to_contain_text(re.compile('fail|error', re.I))


def _message(page):
    return page.locator('#lab-detail [role="alert"]')


def _lose(route):
    route.abort()


def _begin_without_saying_how_it_stands(route):
    """As answer_to_start() in app/lab_job_view.py does when it cannot say."""
    route.fulfill(status=500, json={'job_id': 'x', 'message': 'This has begun.'})


def _hang(route):
    """Neither an answer nor an end of the connection."""


def test_offline_before_a_launch_sends_nothing_and_says_so(page: Page, portal: Portal):
    portal.answers['/create'] = _accept_launch(portal)
    portal.open('/launch')
    expect(_launch(page)).to_be_visible()
    portal.go_offline()
    _launch(page).click()
    _expect_connection(_message(page), 'This device is offline, so nothing was sent.')
    expect(_launch(page)).to_be_enabled()
    portal.come_back()
    expect(_message(page).locator('.prose')).to_have_text('This device is online again. Nothing was launched, so try again.')
    assert portal.changes == []
    _launch(page).click()
    expect(page).to_have_url(f'{portal.url}/labs')


def test_offline_before_a_change_sends_nothing_and_says_so(page: Page, portal: Portal):
    portal.labs = [_lab('ends_soon')]
    portal.open('/labs')
    expect(_panel(page, 'Windows Desktop')).to_be_visible()
    portal.go_offline()
    page.get_by_role('button', name='Extend Windows Desktop').click()
    _expect_connection(page.locator('#notice'), 'connection', 'This device is offline, so nothing was sent.')
    portal.come_back()
    expect(page.locator('#notice')).to_contain_text('This device is online again.')
    expect(page.get_by_role('button', name='Extend Windows Desktop')).to_be_enabled()
    assert portal.changes == []


@pytest.mark.parametrize('lose', [
    _lose, _hang, _begin_without_saying_how_it_stands,
    lambda route: route.fulfill(status=502, body='gateway')])
def test_a_launch_whose_answer_is_lost_is_found_and_never_repeated(page: Page, portal: Portal, lose):
    portal.answers['/create'] = lose
    portal.jobs = [_job('failed')]
    portal.open('/launch')
    _launch(page).click()
    expect(_launch(page)).to_be_disabled()
    page.wait_for_timeout(100)
    if lose is _hang:
        portal.wait(31)
    _expect_connection(_message(page), 'The portal did not answer.', 'Pivot Lab may have started.', CHECKING)
    expect(_message(page).get_by_role('link', name='Open My labs')).to_be_visible()
    portal.sent('/create')
    portal.jobs = [_job('running_create', request_key=portal.keys[0]), _job('failed')]
    portal.wait(3)
    expect(page).to_have_url(f'{portal.url}/labs')
    expect(page.locator('#labs .panel').first).to_contain_text('starting')
    assert len(portal.changes) == 1


# Catches staff who launch for one group and are shown the launch of another.
def test_the_launch_of_somebody_else_is_not_taken_for_the_lost_one(page: Page, portal: Portal):
    portal.answers['/create'] = _lose
    portal.open('/launch')
    _launch(page).click()
    _expect_connection(_message(page), CHECKING)
    portal.jobs = [_job('running_create', request_key=None), _job('running_group', lab='Pivot Lab')]
    portal.wait_with_answers(34)
    expect(page).to_have_url(f'{portal.url}/launch')
    expect(_message(page)).to_contain_text(
        'The portal answers, but it shows no launch from here. Look at My labs before you try again.')
    expect(_message(page).locator('.bad')).to_have_count(0)
    expect(_launch(page)).to_be_enabled()
    assert len(portal.changes) == 1


# Catches a verdict from a page that has not reached the portal at all.
def test_a_lost_launch_is_checked_until_the_portal_answers(page: Page, portal: Portal):
    def lose(route):
        portal.go_offline()
        route.abort()
    portal.answers['/create'] = lose
    portal.open('/launch')
    _launch(page).click()
    _expect_connection(_message(page), 'This device is offline.', 'Pivot Lab may have started.', CHECKING)
    portal.wait_with_answers(90)
    _expect_connection(_message(page), 'This device is offline.', CHECKING)
    portal.sent('/create')
    portal.jobs = [_job('running_create', request_key=portal.keys[0])]
    portal.come_back()  # No time passes: the page asks at once.
    expect(page).to_have_url(f'{portal.url}/labs')
    assert len(portal.changes) == 1


def test_a_failure_is_red_and_says_what_is_left(page: Page, portal: Portal):
    portal.jobs = [_job('failed')]
    portal.open('/labs')
    panel = _panel(page, 'Pivot Lab')
    expect(panel.locator('.panel__head .bad')).to_have_text('did not start')
    expect(panel).to_contain_text('no answer from the server it runs on. Nothing is left running')
    expect(page.locator('#notice')).to_be_empty()


# Catches a page that calls a launch failed because the phone lost its connection.
def test_what_is_on_the_page_stays_while_the_portal_does_not_answer(page: Page, portal: Portal):
    portal.jobs = [_job('running_create')]
    portal.labs = [_lab('recon')]
    portal.open('/labs')
    expect(_lines(page)).to_have_count(6)
    expect(_panel(page, 'Active Recon')).to_be_visible()
    expect(page.locator('#labs')).not_to_contain_text('last seen')
    before = _text(_panel(page, 'Pivot Lab'))
    time_left = page.locator('#labs [data-seconds-left]').last
    was_left = time_left.inner_text()

    portal.go_offline()
    line = page.locator('#labs > [role="status"]')
    _expect_connection(line, 'This device is offline.', CHECKING)
    expect(line).to_contain_text(re.compile(r'What you see was last seen at \d\d:\d\d\.'))
    for name in ('Pivot Lab', 'Active Recon'):
        expect(_panel(page, name).locator('.panel__head')).to_contain_text(re.compile(r', last seen \d\d:\d\d'))
    portal.wait_with_answers(20)
    assert _text(_panel(page, 'Pivot Lab'))[:-1] == before
    assert time_left.inner_text() != was_left
    _expect_connection(page.locator('#labs'))

    portal.come_back()
    expect(line).to_be_empty()
    expect(page.locator('#labs')).not_to_contain_text('last seen')


def test_a_portal_that_does_not_answer_is_not_called_offline(page: Page, portal: Portal):
    portal.labs = [_lab('recon')]
    portal.open('/labs')
    expect(_panel(page, 'Active Recon')).to_be_visible()
    portal.is_away = True
    page.get_by_role('button', name='Reload').click()
    _expect_connection(page.locator('#labs > [role="status"]'), 'The portal did not answer.')


def _destroy(page):
    page.get_by_role('button', name='Destroy Pivot Lab').click()
    page.get_by_role('dialog').get_by_role('button', name='Destroy').click()


@pytest.mark.parametrize('lose', [_lose, _hang, _begin_without_saying_how_it_stands])
def test_a_lost_destroy_finds_its_job(page: Page, portal: Portal, lose):
    job = _job('destroy_running')
    portal.labs = [_lab('up', launch=job['launch'], terminal=job['terminal'])]
    portal.answers['/destroy'] = lose
    portal.open('/labs')
    _destroy(page)
    expect(page.get_by_role('button', name='Destroy Pivot Lab')).to_be_disabled()
    page.wait_for_timeout(100)
    if lose is _hang:
        portal.wait(31)
    _expect_connection(page.locator('#notice'), 'The portal may be destroying Pivot Lab.', CHECKING)
    portal.jobs = [job]
    portal.wait(3)
    expect(_panel(page, 'Pivot Lab')).to_contain_text('destroying')
    expect(page.locator('#notice')).to_contain_text('Pivot Lab is being destroyed.')
    assert len(portal.changes) == 1


def test_a_lost_destroy_without_a_sign_gives_the_button_back(page: Page, portal: Portal):
    portal.labs = [_lab('up')]
    portal.answers['/destroy'] = _lose
    portal.open('/labs')
    _destroy(page)
    _expect_connection(page.locator('#notice'), CHECKING)
    portal.wait_with_answers(34)
    expect(page.locator('#notice')).to_contain_text(
        'The portal answers, but it still lists Pivot Lab and is not destroying it. You can try again.')
    expect(page.locator('#notice .warn')).to_have_text('note')
    expect(page.get_by_role('button', name='Destroy Pivot Lab')).to_be_enabled()
    assert len(portal.changes) == 1


# The server of a lab can leave its machine out of an answer once. Catches a lab
# that vanishes, and a page that says there are none, while nobody knows.
def test_a_lab_stays_until_three_lists_in_a_row_lack_it(page: Page, portal: Portal):
    lab, panel = _lab('up'), _panel(page, 'Pivot Lab')
    portal.labs = [lab]
    portal.answers['/destroy'] = _lose
    portal.open('/labs')
    expect(panel).not_to_contain_text('checking')
    _destroy(page)
    _expect_connection(page.locator('#notice'), CHECKING)

    def lists(number, labs):
        portal.labs, wanted = labs, portal.reads.count('/api/labs') + number
        while portal.reads.count('/api/labs') < wanted:
            portal.wait_with_answers(0)

    def expect_it_is_checked():
        expect(panel).to_contain_text('left, checking')
        expect(page.get_by_role('button', name='Destroy Pivot Lab')).to_be_disabled()
        expect(page.locator('#labs')).not_to_contain_text('You have no labs')
    lists(2, [])
    expect_it_is_checked()
    lists(1, [lab])
    expect_it_is_checked()
    lists(2, [])
    # A question without an answer says nothing about the lab.
    portal.is_away = True
    portal.wait_with_answers(20)
    expect_it_is_checked()
    portal.is_away = False
    lists(1, [])
    expect(panel).to_have_count(0)
    expect(page.locator('#notice')).to_contain_text('Pivot Lab is not in the list any more.')
    expect(page.locator('#labs')).to_contain_text('You have no labs')
    assert len(portal.changes) == 1


def test_a_lost_change_is_checked_as_soon_as_the_connection_is_back(page: Page, portal: Portal):
    def lose(route):
        portal.go_offline()
        route.abort()
    portal.labs = [_lab('ends_soon')]
    portal.answers['/extend'] = lose
    portal.open('/labs')
    page.get_by_role('button', name='Extend Windows Desktop').click()
    _expect_connection(page.locator('#notice'), 'This device is offline.', 'Windows Desktop may have more time.')
    portal.wait_with_answers(60)
    _expect_connection(page.locator('#notice'), 'This device is offline.')
    portal.labs = [_lab('ends_soon', seconds_left=9700, can_extend=False)]
    portal.come_back()
    expect(page.locator('#notice')).to_contain_text('Windows Desktop has more time.')
    assert portal.changes == [('/extend', {'launch': _lab('ends_soon')['launch']})]


def test_a_hide_without_an_answer_gives_up(page: Page, portal: Portal):
    job = _job('failed')
    portal.jobs = [job]
    portal.answers[f'/api/terminals/{job["terminal"]}/hide'] = _hang
    portal.open('/labs')
    page.get_by_role('button', name='Hide').click()
    page.wait_for_timeout(100)
    portal.wait(31)
    _expect_connection(page.locator('#notice'), 'If it is still here afterwards, hide it again.')


def _hide_tab(page, is_hidden):
    page.evaluate("""(isHidden) => {
      window.isHidden = isHidden;
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => window.isHidden });
      document.dispatchEvent(new Event('visibilitychange'));
    }""", is_hidden)


def test_a_hidden_tab_does_not_look_for_a_lost_change(page: Page, portal: Portal):
    portal.answers['/create'] = _hang
    portal.open('/launch')
    _launch(page).click()
    page.wait_for_timeout(100)
    _hide_tab(page, True)
    portal.reads.clear()
    portal.wait_with_answers(70)
    _expect_connection(_message(page), CHECKING)
    assert portal.reads == []
    portal.sent('/create')
    portal.jobs = [_job('running_create', request_key=portal.keys[0])]
    _hide_tab(page, False)
    expect(page).to_have_url(f'{portal.url}/labs')


def test_a_hidden_tab_does_not_start_to_ask_after_a_lost_answer(page: Page, portal: Portal):
    portal.labs = [_lab('ends_soon')]
    portal.answers['/extend'] = _hang
    portal.open('/labs')
    page.get_by_role('button', name='Extend Windows Desktop').click()
    page.wait_for_timeout(100)
    _hide_tab(page, True)
    portal.reads.clear()
    portal.wait_with_answers(40)
    expect(page.locator('#notice')).to_contain_text(CHECKING)
    assert portal.reads == []


# Catches every open tab asking a portal in trouble every two seconds.
def test_errors_make_the_page_ask_less_often(page: Page, portal: Portal):
    portal.jobs = [_job('running_check')]
    portal.open('/labs')
    expect(_lines(page)).to_have_count(2)
    portal.is_away = True
    portal.wait_with_answers(4)
    portal.reads.clear()
    portal.wait_with_answers(60)
    assert 2 <= portal.reads.count('/api/jobs') <= 5


def test_several_jobs_that_end_at_once_reload_the_labs_once(page: Page, portal: Portal):
    jobs = [_job('running_create'), _job('running_ordered'), _job('running_cloud')]
    portal.jobs = jobs
    portal.open('/labs')
    expect(page.locator('#labs .panel')).to_have_count(3)
    page.wait_for_timeout(200)
    portal.reads.clear()
    portal.jobs = [_job('failed', id=job['id'], terminal=job['terminal']) for job in jobs]
    portal.wait(5)
    expect(page.locator('#labs .panel').first).to_contain_text('did not start')
    page.wait_for_timeout(200)
    assert portal.reads.count('/api/labs') == 1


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


def test_a_launch_that_is_settled_after_all_is_reported(page: Page, portal: Portal):
    portal.jobs = [_job('unconfirmed_not_recorded')]
    portal.open('/labs')
    expect(_panel(page, 'Pivot Lab')).to_contain_text('not confirmed')
    portal.labs = [_lab('up')]
    portal.jobs = [_job('done', id=_job('unconfirmed_not_recorded')['id'], launch=portal.labs[0]['launch'])]
    portal.wait(31)
    expect(_panel(page, 'Pivot Lab').filter(has_text='10.101.4.12')).to_have_count(1)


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
    expect(_lines(page)).to_have_count(6)
    _hide_tab(page, True)
    page.wait_for_timeout(200)
    portal.reads.clear()
    portal.wait(120)
    assert portal.reads == []
    portal.jobs = []
    portal.labs = [_lab('up')]
    _hide_tab(page, False)
    expect(_panel(page, 'Pivot Lab')).to_contain_text('10.101.4.12')


@pytest.mark.parametrize('name, is_soon', [
    ('no_address', True), ('unknown', True), ('up', False), ('unreachable', False)])
def test_a_machine_that_is_coming_up_is_looked_at_more_often(page: Page, portal: Portal, name, is_soon):
    portal.labs = [_lab(name)]
    portal.open('/labs')
    expect(page.locator('#labs .panel')).to_have_count(1)
    page.wait_for_timeout(100)
    portal.reads.clear()
    portal.wait(12)
    page.wait_for_timeout(100)
    assert ('/api/labs' in portal.reads) == is_soon


# ---- Ending, extending, trying again ------------------------------------------

def test_destroy_asks_first_and_names_the_launch(page: Page, portal: Portal):
    lab = _lab('group_through')
    job = _job('destroy_running', lab='Team Lab', launch=lab['launch'], terminal=lab['terminal'])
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

    portal.jobs = [_job('destroy_done', id=job['id'], lab='Team Lab', launch=lab['launch'], terminal=lab['terminal'])]
    portal.labs = []
    portal.wait(3)
    expect(_panel(page, 'Team Lab')).to_contain_text('destroyed')
    portal.answers[f'/api/terminals/{lab["terminal"]}/hide'] = lambda route: (
        setattr(portal, 'jobs', []), route.fulfill(json={'success': True}))
    page.get_by_role('button', name='Hide Team Lab').click()
    expect(page.locator('#labs')).to_contain_text('You have no labs.')
    expect(page.locator('#lab-summary')).to_have_text('no labs')


# Catches an answer that reaches the lab somebody has launched under the same name
# while the question was open, or another one of the list.
def test_the_answer_is_for_the_launch_the_question_was_about(page: Page, portal: Portal):
    asked, other = _lab('up', launch='a' * 32, terminal='a' * 32), _lab('recon')
    portal.labs = [asked, other]
    portal.answers['/destroy'] = (404, case('refusals', 'launch_gone')['answer'])
    portal.open('/labs')
    page.get_by_role('button', name='Destroy Pivot Lab').click()
    portal.labs = [other, _lab('up', launch='b' * 32, terminal='b' * 32)]
    portal.wait(31)
    expect(page.locator('#labs h2').first).to_have_text('Active Recon')
    page.get_by_role('dialog').get_by_role('button', name='Destroy').dblclick()
    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(page.locator('#notice')).to_contain_text('is no longer available to you')
    assert portal.changes == [('/destroy', {'launch': 'a' * 32})]


# Catches a question that only the browser itself can ask: a view inside another app
# shows no such question and answers it with no.
def test_destroy_asks_without_the_help_of_the_browser(page: Page, portal: Portal):
    page.add_init_script('window.confirm = () => false; window.alert = () => {};')
    portal.labs = [_lab('up')]
    portal.answers['/destroy'] = (404, case('refusals', 'launch_gone')['answer'])
    portal.open('/labs')
    _destroy(page)
    expect(page.locator('#notice')).to_contain_text('is no longer available to you')
    assert portal.sent('/destroy') == [{'launch': _lab('up')['launch']}]


def test_a_refused_change_shows_the_reason(page: Page, portal: Portal):
    gone = case('refusals', 'launch_gone')
    portal.labs = [_lab('ends_soon')]
    portal.answers['/extend'] = (gone['status'], gone['answer'])
    portal.open('/labs')
    page.get_by_role('button', name='Extend Windows Desktop').click()
    # The portal says the same about a lab that somebody else has taken over.
    expect(page.locator('#notice')).to_contain_text(
        'This launch of Windows Desktop is no longer available to you.')
    expect(page.locator('#notice .bad')).to_have_text('error')


def test_try_again_sends_the_same_form(page: Page, portal: Portal):
    portal.jobs = [_job('staff_failed')]
    portal.answers['/create'] = _accept_launch(portal)
    portal.open('/labs', STAFF)
    page.get_by_role('button', name='Try again').click()
    expect(page.locator('#labs')).to_contain_text('starting')
    assert portal.sent('/create') == [_job('staff_failed')['retry']]


def test_a_failed_launch_can_be_reported_and_hidden(page: Page, portal: Portal):
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
    job = _job('failed')
    portal.jobs = [job]
    portal.answers[f'/api/terminals/{job["terminal"]}/hide'] = lambda route: (
        setattr(portal, 'jobs', []), route.fulfill(json={'success': True}))
    portal.open('/labs')
    page.get_by_role('button', name='copy report').click()
    expect(page.get_by_role('button', name='copy report')).to_have_text('copied')
    title, *lines = page.evaluate('navigator.clipboard.readText()').replace('\r\n', '\n').split('\n')
    assert job['id'] in title and lines == _text(_panel(page, 'Pivot Lab'))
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
    assert portal.sent('/create')[1:] == [
        {'deployment_group': 'Pivot Lab'},
        {'deployment_group': 'Pivot Lab', 'replacement_confirmation': offer['replacement_confirmation']}]


@pytest.mark.parametrize('name, has_link', [('paused_by_game', False), ('launch_in_progress', True)])
def test_a_refused_launch_says_why_above_the_button(page: Page, portal: Portal, name, has_link):
    refusal = case('refusals', name)
    portal.answers['/create'] = (refusal['status'], refusal['answer'])
    portal.open('/launch')
    _launch(page).click()
    expect(page.get_by_role('alert')).to_contain_text(refusal['answer']['error'])
    expect(_message(page).locator('.bad')).to_have_text('error')
    link = page.get_by_role('alert').get_by_role('link')
    expect(link).to_have_count(1 if has_link else 0)
    if has_link:
        # Not to the list: to the job that is in the way.
        job = refusal['answer']['job']
        portal.jobs = [_job('failed'), job]
        link.click()
        expect(page.locator(f'#lab-{job["terminal"]}')).to_be_focused()
        return
    expect(_launch(page)).to_be_enabled()


# ---- Who a group lab is for (staff) -------------------------------------------

class TestLaunchChoice:
    """Staff say for whom they launch a lab for groups. Nothing is chosen for
    them, because a guess would put a lab on the networks of the wrong people."""

    @pytest.fixture(autouse=True)
    def open_launch_page(self, page: Page, portal: Portal):
        self.account = {'login_id': 'admin', 'entry_vlan_tag': 1100, 'internal_vlan_tag': 2100}
        page.route('**/auth/me', lambda route: route.fulfill(json={'success': True, 'user': self.account}))
        self.groups = [{'name': 'team-1', 'display_name': '<b>Team</b> One'}]
        page.route('**/admin/groups', lambda route: route.fulfill(json={'groups': self.groups}))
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
        assert portal.sent('/create') == [{
            'deployment_group': 'Team Lab', 'deploy_for': 'group', 'group_slug': 'team-1'}]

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
        assert portal.sent('/create') == [{'deployment_group': 'Staff Demo', 'deploy_for': 'me'}]

    # Catches a list of groups from this morning.
    def test_the_groups_are_loaded_each_time_somebody_chooses_one(self, page: Page):
        self.open('Team Lab')
        page.get_by_text('a group', exact=True).click()
        picker = page.get_by_label('student group')
        picker.select_option('team-1')
        self.groups = [{'name': 'team-2', 'display_name': 'Team Two'}]
        page.get_by_text('just me', exact=True).click()
        page.get_by_text('a group', exact=True).click()
        expect(picker.locator('option')).to_have_text(['choose a group', 'Team Two (team-2)'])
        expect(picker).to_have_value('')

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
    destroying = _job('destroy_running_cloud', launch=lab['launch'], terminal=lab['terminal'])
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
    assert portal.sent('/create') == [{'deployment_group': 'Active Recon'}]

    expect(_panel(page, 'Active Recon')).to_contain_text('starting')
    portal.jobs, portal.labs = [_job('done', id=_job('running_cloud')['id'], launch=lab['launch'])], [lab]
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


# Catches a button that opens another lab than the one it names: an attribute
# turns the end of a line into another one.
def test_labs_whose_names_look_alike_to_the_browser_stay_apart(page: Page, portal: Portal):
    template = portal.offer['deployment_groups'][0]
    portal.offer['deployment_groups'] = [
        {**template, 'display_name': 'Lab\nA', 'description': 'first'},
        {**template, 'display_name': 'Lab\rA', 'description': 'second'}]
    portal.open('/launch')
    for name in ('second', 'first'):
        page.locator('.lab', has_text=name).click()
        expect(page.locator('#lab-detail .launch__about')).to_have_text(name)
        expect(page.locator('.lab[aria-current]')).to_contain_text(name)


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


# Catches the focus on the button of another machine, whose row has moved up.
def test_the_focus_stays_on_the_same_machine(page: Page, portal: Portal):
    lab = _lab('group_through')
    portal.labs = [lab]
    portal.open('/labs')
    button = page.get_by_role('button', name='copy ssh student@10.161.1.9')
    button.focus()
    lab['hosts'].reverse()
    portal.wait(31)
    expect(page.locator('#labs tbody tr').first).to_contain_text('srv01')
    expect(button).to_be_focused()
    lab['hosts'].pop()
    portal.wait(31)
    expect(page.locator('#labs tbody tr')).to_have_count(1)
    expect(button).to_be_focused()


# Catches "Try again" that turns into "Hide" under the finger.
def test_a_button_that_is_gone_gives_the_focus_to_the_heading(page: Page, portal: Portal):
    portal.jobs = [_job('failed')]
    portal.open('/labs')
    page.get_by_role('button', name='Try again').focus()
    portal.jobs = [_job('failed', retry=None)]
    portal.wait(31)
    expect(page.get_by_role('button', name='Try again')).to_have_count(0)
    expect(page.get_by_role('heading', name='Pivot Lab')).to_be_focused()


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


# Catches a dialog that goes on naming the address of a machine that is gone.
@pytest.mark.parametrize('address, sentence', [
    (None, 'desktop of Windows Desktop is not there any more, so its help was closed.'),
    ('10.101.4.99', 'The login of desktop has changed, so its help was closed.')])
def test_the_help_closes_when_it_is_not_true_any_more(page: Page, portal: Portal, address, sentence):
    lab = _lab('ends_soon')
    portal.labs = [lab, _lab('recon')]
    portal.open('/labs')
    page.get_by_role('button', name='how to connect desktop').click()
    dialog = page.locator('#rdp-help')
    expect(dialog).to_contain_text('10.101.4.21')
    portal.labs = [_lab('recon')]
    if address:
        lab['hosts'][0]['address'] = address
        portal.labs.append(lab)
    portal.wait(31)
    expect(dialog).to_be_hidden()
    assert '10.101.4.21' not in dialog.text_content()
    expect(page.locator('#notice')).to_contain_text(sentence)
    expect(page.get_by_role('heading', level=1)).to_be_focused()


# Catches "xfreerdp3 /u:DOMAIN\\Alice Smith", which a shell reads as something else.
def test_the_command_in_the_help_is_quoted(page: Page, portal: Portal):
    lab = _lab('ends_soon')
    lab['hosts'][0]['connect']['username'] = 'DOMAIN\\Alice Smith'
    portal.labs = [lab]
    portal.open('/labs')
    page.get_by_role('button', name='how to connect desktop').click()
    expect(page.locator('#rdp-help')).to_contain_text("xfreerdp3 /u:'DOMAIN\\Alice Smith' /v:10.101.4.21 ")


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
    app.config.update(VPN_MODE='headscale', VPN_LOGIN_SERVER='https://vpn.example.edu')
    with serving(app) as url:
        live_portal.Portal(app, url).account(*live_portal.STUDENT, headscale_key=KEY)
        yield url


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


# Catches a key that comes back to the page after it was hidden.
def test_a_key_that_arrives_late_is_not_shown(page: Page, portal_with_a_key):
    url = portal_with_a_key
    page.request.post(f'{url}/auth/login', form={'login_id': 'student01', 'password': 'student-pass-1'})
    held = []
    page.route('**/auth/me', lambda route: held.append(route))
    page.goto(f'{url}/vpn')
    show = page.locator('#vpn-join [data-part="show"]')
    for _ in range(3):
        show.click()
    page.wait_for_timeout(200)
    assert len(held) == 1  # one request at a time
    held.pop().continue_()
    expect(page.locator('#vpn-join code')).to_contain_text(KEY)

    page.locator('#vpn-join [data-part="copy"]').click()
    page.wait_for_timeout(200)
    show.click()
    expect(page.locator('#vpn-join code')).to_contain_text('hidden')
    try:
        held.pop().continue_()
    except Error:
        pass  # The page has cancelled the request.
    page.wait_for_timeout(300)
    assert KEY not in page.content()

    show.click()
    page.wait_for_timeout(200)
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }))")
    try:
        held.pop().continue_()
    except Error:
        pass
    page.wait_for_timeout(300)
    assert KEY not in page.content()
    expect(show).to_have_text('show')


def test_a_key_that_cannot_be_fetched_is_a_matter_of_the_connection(page: Page, portal_with_a_key):
    url = portal_with_a_key
    page.request.post(f'{url}/auth/login', form={'login_id': 'student01', 'password': 'student-pass-1'})
    page.goto(f'{url}/vpn')
    page.route('**/auth/me', lambda route: route.abort())
    page.get_by_role('button', name='show the key').click()
    expect(page.locator('#vpn-problem')).to_contain_text('The portal did not answer.')
    expect(page.locator('#vpn-problem')).to_have_class('hint warn')
    expect(page.locator('#vpn-join code')).to_contain_text('hidden')
