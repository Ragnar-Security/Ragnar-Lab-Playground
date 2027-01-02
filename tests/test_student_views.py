"""What the pages for launching and watching labs show, run in Node on the
examples in tests/fixtures/lab_api: the network path, the terminal, the jobs, My
labs, and the labs to launch."""

import re
import shlex
import shutil
import subprocess
from html import unescape

import pytest

from tests.js_views import clock_time, render_view
from tests.lab_api import case, cases
from tests.terminals import box_of_job, boxes_of


def _text(markup):
    """What a person reads: no tags, entities resolved, single spaces."""
    return ' '.join(unescape(re.sub(r'<[^>]*>', ' ', markup)).split())


def _job(name):
    return case('jobs', name)['job']


def _job_view(name, **options):
    job = _job(name)
    return render_view('jobs', 'jobView', job, {'terminal': _keyed(box_of_job(job)), **options})


def _keyed(box):
    """As pages/terminals.js keeps it."""
    return {**box, 'lines': [{**line, 'key': line['n']} for line in box['lines']]}


def _lines(markup):
    """The lines of each terminal, with every space that is in them."""
    return [unescape(re.sub(r'<[^>]*>', '', line)) for line in re.findall(
        r'<div class="terminal__line[^>]*>(.*?)</div>', markup, re.S)]


def _stops(markup):
    """(stands apart, [(host, second line, classes)]) of each stop of a path."""
    return [('path__stop--apart' in stop, [
        (_text(name), _text(line), classes) for classes, name, line in re.findall(
            r'<span class="(path__host[^"]*)">([^<]*)(?:<small[^>]*>([^<]*)</small>)?</span>', stop)])
        for stop in re.findall(r'<li class="path__stop.*?</li>', markup, re.S)]


# ---- Path --------------------------------------------------------------------

def _path(lab_name, file='labs', part='lab'):
    example = case(file, lab_name)[part]
    return _stops(render_view('path', 'pathView', example['path'], example['hosts']))


def test_a_running_lab_shows_the_way_to_each_address():
    you, outer, inner = _path('up')
    assert you == (False, [('you', 'vpn', 'path__host')])
    assert outer == (False, [('attacker', '10.101.4.12', 'path__host path__host--target'),
                             ('web01', '10.101.4.13', 'path__host')])
    assert inner == (False, [('files', '10.201.4.11', 'path__host')])


def test_a_router_and_a_site_without_a_vpn():
    assert _path('recon')[1] == (False, [('router', 'us-east1', 'path__host')])
    assert _path('no_vpn')[0] == (False, [('you', '', 'path__host')])


# Catches a line that claims a way between two networks where nobody knows one.
def test_no_line_leads_to_hosts_without_a_known_way():
    assert [apart for apart, _hosts in _path('cloud_two_networks')] == [False, False, True]
    assert [apart for apart, _hosts in _path('legacy_networks')] == [False, True]


def test_before_a_launch_a_host_names_its_network_only_if_it_is_known():
    def second_lines(lab_name):
        path = case('labs', lab_name)['lab']['path']
        return [line for _apart, hosts in _stops(render_view('path', 'pathView', path, []))[1:]
                for _name, line, _classes in hosts]

    assert second_lines('up') == ['external', 'external', 'internal']
    assert second_lines('legacy_networks') == ['', '']


# Catches "up" for a machine that only was there once, or whose place is silent.
@pytest.mark.parametrize('lab_name, host, word', [
    ('no_address', 'web01', 'no address yet'), ('partly', 'files', 'off'),
    ('broken', 'srv01', 'problem'), ('unreachable', 'app01', 'unknown')])
def test_a_host_that_is_not_known_to_be_up_shows_its_state(lab_name, host, word):
    found = {name: line for _apart, hosts in _path(lab_name) for name, line, _classes in hosts}
    assert found[host] == word


def test_start_requested_is_not_started():
    hosts = {name: (line, 'pending' in classes) for _apart, stop in
             _path('running_start_requested', 'jobs', 'job') for name, line, classes in stop}
    assert hosts['attacker'] == ('started', False)
    assert hosts['web01'] == ('start requested', True)


def test_more_networks_than_today_are_drawn_from_the_data():
    path = [{'kind': 'you', 'note': None}] + [
        {'kind': 'hosts', 'network': network, 'joined': joined, 'hosts': [{'name': network, 'entry': False}]}
        for network, joined in (('entry', True), ('internal', True), ('core', True), ('vault', False))]
    stops = _stops(render_view('path', 'pathView', path, []))
    assert [hosts[0][1] for _apart, hosts in stops] == ['', 'external', 'internal', 'core', 'vault']
    assert [apart for apart, _hosts in stops] == [False, False, False, False, True]


def test_an_empty_path_is_nothing():
    assert render_view('path', 'pathView', [], []) == ''


# Catches a map that loses its hosts, or calls them up, after the lab is gone.
def test_the_map_stays_after_the_end():
    def hosts(name):
        return [(line, 'pending' in classes) for _apart, stop in _stops(_job_view(name))[1:]
                for _name, line, classes in stop]
    assert hosts('destroy_done_several') == [('gone', True)] * 3
    assert hosts('failed') == [('external', True), ('external', True), ('internal', True)]


# ---- Terminal ----------------------------------------------------------------

def _terminal(lines, **options):
    return render_view('terminal', 'terminalView', {
        'id': 'a', 'lab': 'Pivot Lab', 'lines': [{**line, 'key': line['n']} for line in lines], **options})


def _clock(instant):
    return clock_time(instant)


def test_the_text_of_a_lab():
    lines = case('terminals', 'story')['snapshots'][-1]['lines']
    text = _lines(_terminal(lines))
    began, extended = lines[0]['at'], lines[14]['at']
    assert text[:4] == [f'{_clock(began)}  student $ launch Pivot Lab',
                        '00:00  [ ok ]  checked the lab',
                        '00:01  [ ok ]  reserved a place for 3 machines',
                        '00:01  [ .. ]  create attacker and start it']
    assert text[10] == f'01:37  [ ok ]  Pivot Lab runs until {_clock(lines[10]["until"])}'
    assert text[14] == f'{_clock(extended)}  student $ extend Pivot Lab'
    assert text[15] == f'00:00  [ ok ]  extended by 4 hours, runs until {_clock(lines[15]["until"])}'
    assert text[-1] == '00:43  [ ok ]  Pivot Lab is gone'


# The day depends on the line, not on today, or the text would change overnight.
def test_an_end_on_another_day_names_the_day():
    line = {'n': 1, 'kind': 'ok', 'at': '2027-01-30T12:00:00+00:00', 'seconds': 0, 'who': None,
            'text': 'runs', 'until': '2027-02-02T12:00:00+00:00'}
    assert _lines(_terminal([line])) == [f'00:00  [ ok ]  runs until Feb 2, {_clock(line["until"])}']


# The promise of the terminal. Catches a word that depends on what comes later.
@pytest.mark.parametrize('name', cases('terminals'))
def test_what_was_written_is_the_beginning_of_everything_after_it(name):
    before = []
    for box in case('terminals', name)['snapshots']:
        text = _lines(_terminal(box['lines'], isBusy=not box['ended']))
        assert len(text) == len(box['lines']) and text[:len(before)] == before
        before = text


def test_each_kind_of_line_has_its_mark():
    lines = [{'n': number, 'kind': kind, 'at': '2027-01-01T10:00:00-05:00', 'seconds': 3700, 'who': None,
              'text': 'x', 'until': None}
             for number, kind in enumerate(('begin', 'ok', 'fail', 'unclear', 'note', 'later_version'), 1)]
    markup = _terminal(lines)
    assert [line[10:16] for line in _lines(markup)] == [
        '[ .. ]', '[ ok ]', '[fail]', '[ ?? ]', '[info]', '[info]']
    assert _lines(markup)[0] == '01:01:40  [ .. ]  x'
    assert re.findall(r'<span class="(\w+)" role="img" aria-label="(\w[^"]*):">', markup)[:4] == [
        ('soft', 'begins'), ('ok', 'done'), ('bad', 'failed'), ('warn', 'not clear')]


def test_somebody_whose_name_is_not_for_everyone_has_a_neutral_word():
    lines = case('terminals', 'launched_by_a_mate')['snapshots'][-1]['lines']
    prompts = [line[7:] for line in _lines(_terminal(lines)) if ' $ ' in line]
    assert prompts == ['someone $ launch Team Lab', 'student $ extend Team Lab']


# Catches a name from the catalog that writes a line of its own.
def test_a_name_cannot_begin_another_line():
    line = {'n': 1, 'kind': 'ok', 'at': '2027-01-01T10:00:00-05:00', 'seconds': 0, 'who': None, 'until': None,
            'text': 'created a\r\n00:01  [ ok ]  <b>box'}
    markup = _terminal([line])
    assert _lines(markup) == ['00:00  [ ok ]  created a 00:01 [ ok ] <b>box'] and '<b>' not in markup


def test_only_a_terminal_in_which_something_runs_has_a_cursor():
    assert 'terminal--busy' in _job_view('running_create')
    for name in ('failed', 'unconfirmed_restarted', 'destroy_done'):
        assert 'terminal--busy' not in _job_view(name)


# ---- Jobs --------------------------------------------------------------------

@pytest.mark.parametrize('name, headline', [
    ('running_create', 'starting 00:01:12 so far'),
    ('running_group', 'starting 00:00:31 so far, for Team One'),
    ('running_cleanup', 'did not start 00:02:23 so far'),
    ('destroy_running', 'destroying 00:00:31 so far'),
    ('done', 'started took 01:37'),
    ('destroy_done', 'destroyed took 00:52'),
    ('failed', 'did not start stopped after 02:31'),
    ('failed_cleared', 'did not start stopped after 01:30:10'),
    ('destroy_not_ours', 'not destroyed stopped after 00:03'),
    ('unconfirmed_restarted', 'not confirmed'),
    ('destroy_unconfirmed', 'not confirmed that it is gone')])
def test_the_head_says_what_is_going_on(name, headline):
    assert _text(re.search(r'<p class="soft">(.*?)</p>', _job_view(name), re.S).group(1)) == headline


# Catches "failed" for something that nobody knows.
@pytest.mark.parametrize('name', ['unconfirmed_restarted', 'unconfirmed_not_recorded', 'destroy_unconfirmed'])
def test_a_job_that_is_not_confirmed_never_says_failed(name):
    text = _text(_job_view(name))
    assert '[ ?? ]' in text and not re.search('fail', text, re.I)


def _actions(markup):
    return re.findall(r'data-action="(retry|hide|terminal-copy)"\s+(?:data-(?:job|terminal)="([^"]+)")?', markup)


def test_buttons_are_for_whoever_may_use_them():
    job = _job('failed')
    assert _actions(_job_view('failed')) == [
        ('retry', job['id']), ('hide', job['terminal']), ('terminal-copy', '')]
    mate = _job('failed_by_a_mate')
    assert _actions(_job_view('failed_by_a_mate', terminal=_keyed({**box_of_job(mate), 'can_hide': False}))) == [
        ('terminal-copy', '')]
    assert _actions(_job_view('running_create')) == [('terminal-copy', '')]


def test_while_a_button_of_a_job_works_none_can_be_pressed():
    assert len(re.findall(r'<button[^>]*\bdisabled\b', _job_view('failed', isBusy=True))) == 2


def test_an_unconfirmed_launch_says_when_it_is_settled():
    when = clock_time(_job('unconfirmed_waits')['next_look'])
    assert f'not confirmed settled at {when} at the earliest' in _text(_job_view('unconfirmed_waits'))
    assert 'at the earliest' not in _text(_job_view('unconfirmed_not_recorded'))


def test_details_for_staff_are_shown_only_where_the_portal_sends_them():
    detail = _job('staff_failed')['staff']['detail']
    markup = _job_view('staff_failed')
    assert detail in unescape(markup) and detail not in '\n'.join(_lines(markup))
    assert 'started by' not in _job_view('failed')
    assert 'owner' not in _job_view('staff_bulk_running')


# The rest of the report is the text of the terminal.
def test_a_report_begins_with_what_it_is_about():
    job = _job('failed_by_a_mate')
    [title] = re.findall(r'data-report="([^"]*)"', _job_view('failed_by_a_mate'))
    assert title == f'Team Lab for Team One, launch of 2027-01-01T10:00:00-05:00, job {job["id"]}'
    for name in ('failed', 'unconfirmed_restarted'):
        assert 'copy report' in _text(_job_view(name))
    assert 'data-report' not in _job_view('running_create')


# ---- Names from others -------------------------------------------------------

HOSTILE_LAB = "<img src=x onerror=\"document.title='broken'\"> & 'Co'"
HOSTILE_HOST = '<b onclick="x">box'


def test_hostile_names_stay_text():
    markup = _job_view('hostile_name')
    lab = case('labs', 'hostile_name')['lab']
    path = render_view('path', 'pathView', lab['path'], lab['hosts'])
    for part in (markup, path):
        assert '<img' not in part and '<b ' not in part
    assert HOSTILE_LAB in _text(markup) and HOSTILE_HOST in _text(path)
    assert HOSTILE_HOST in '\n'.join(_lines(markup))


# ---- Running labs ------------------------------------------------------------

def _lab(name):
    return case('labs', name)['lab']


def _labs_page(jobs=(), labs=(), terminals=None, **state):
    """My labs. Without `terminals`, those of the jobs."""
    if terminals is None and jobs is not None:
        terminals = boxes_of(jobs)
    return render_view('labs', 'labsPage', {
        'jobs': jobs, 'labs': labs, 'terminals': terminals and [_keyed(box) for box in terminals], **state})


def _lab_view(name, **state):
    return _labs_page(labs=[_lab(name)], **state)


def _headline(markup):
    return _text(re.search(r'<p class="soft">(.*?)</p>', markup, re.S).group(1))


def _rows(markup):
    """(host, address, start here) of each row."""
    return [tuple(_text(cell) for cell in re.findall(r'<td[^>]*>(.*?)</td>', row, re.S))
            for row in re.findall(r'<tr role="row" class=""[^>]*>(.*?)</tr>', markup, re.S)]


@pytest.mark.parametrize('name, headline', [
    ('up', 'up 03:57:41 left'),
    ('ends_soon', 'up 00:42:10 left, ends soon'),
    ('no_address', 'up 07:59:50 left'),
    ('partly', 'partly up 03:57:41 left'),
    ('off', 'off 03:57:41 left'),
    ('unreachable', 'unknown 03:57:41 left'),
    ('expired', 'time is up, being removed'),
    ('replaced', 'unknown , replaced'),
    ('staff_managed', 'up 02:30:00 left, for Team One, managed by staff'),
    ('all_leftover', 'being removed'),
    ('all_game', 'up until the game ends')])
def test_every_state_of_a_lab_has_its_word(name, headline):
    assert _headline(_lab_view(name)) == headline


def test_each_host_has_its_address_and_its_first_command():
    assert _rows(_lab_view('up')) == [
        ('attacker', '10.101.4.12', 'ssh student@10.101.4.12 copy'),
        ('web01', '10.101.4.13', 'http://10.101.4.13:8080/ open copy'),
        ('files', '10.201.4.11 internal', 'No login known.')]


# Catches a guessed command, and "up" for a machine nobody has seen running.
@pytest.mark.parametrize('name, host, address, start', [
    ('cloud_two_networks', 'db01', '172.20.112.5 internal', 'Login with ssh.'),
    ('no_address', 'web01', 'no address yet', 'A website (http).'),
    ('off', 'desktop', 'off', 'Login with rdp as student.'),
    ('unreachable', 'app01', '172.20.12.5 unknown', 'ssh student@172.20.12.5 -p 2222 copy'),
    ('broken', 'srv01', 'problem internal', 'This machine has a problem. Tell your instructor.'),
    ('masked', 'dc01', '10.201.4.xxx internal', 'The address is hidden in this lab.'),
    ('group_through', 'srv01', '10.161.1.9 internal', 'ssh student@10.161.1.9 copy from gateway'),
    ('legacy_networks', 'srv01', '10.161.1.9', 'ssh student@10.161.1.9 copy')])
def test_what_is_not_known_is_said(name, host, address, start):
    assert {row[0]: row[1:] for row in _rows(_lab_view(name))}[host] == (address, start)


def test_a_desktop_offers_its_file_whatever_the_first_command_is():
    start = _rows(_lab_view('ends_soon'))[0][2]
    assert start == 'nmap -Pn 10.101.4.21 copy open .rdp copy address how to connect'
    assert 'open .rdp' not in _lab_view('off')


def test_what_the_portal_says_about_the_place_is_shown():
    lab = _lab('replaced')
    text = _text(_lab_view('replaced'))
    for notice in lab['notices']:
        assert notice['text'] in text
    assert _lab('access_note')['access_note'] in _text(_lab_view('access_note'))


def _lab_buttons(markup):
    """{action: is switched off} of the buttons in the head of a lab."""
    return {action: re.search(r'\sdisabled\b', button) is not None for button, action in re.findall(
        r'(<button[^>]*data-action="(extend|destroy)"[^>]*>)', markup)}


def test_only_possible_changes_are_offered():
    assert _lab_buttons(_lab_view('up')) == {'extend': True, 'destroy': False}
    assert _lab_buttons(_lab_view('ends_soon')) == {'extend': False, 'destroy': False}
    assert _lab_buttons(_lab_view('ends_soon', busy={_lab('ends_soon')['launch']: 'extend'})
                        ) == {'extend': True, 'destroy': True}
    for name in ('staff_managed', 'replaced'):
        assert _lab_buttons(_lab_view(name)) == {}


def _panels(markup):
    return re.findall(r'<section class="panel" data-key="([^"]*)"', markup)


def _main_button(markup):
    buttons = re.findall(r'<button class="button button--main"[^>]*aria-label="([^"]*)"', markup)
    assert len(buttons) <= 1 and markup.count('data-shortcut="Enter"') == len(buttons)
    return buttons[0] if buttons else None


# Catches a panel that jumps while somebody reads it.
def test_the_panels_are_in_the_order_of_the_portal():
    jobs = [_job(name) for name in ('failed', 'unconfirmed_restarted', 'running_cloud')]
    labs = [_lab('ends_soon'), _lab('up')]
    boxes = [box_of_job(jobs[1]), {**box_of_job(_job('done')), 'id': _lab('up')['terminal']}, box_of_job(jobs[2]),
             box_of_job(jobs[0])]
    # A lab from before the portal kept its text has no terminal, and is listed all the same.
    assert _panels(_labs_page(jobs=jobs, labs=labs, terminals=boxes)) == [
        f'lab-{one}' for one in [box['id'] for box in boxes] + [_lab('ends_soon')['terminal']]]


def test_a_page_has_one_main_action():
    labs = [_lab(name) for name in ('up', 'long_name', 'hostile_name', 'ends_soon')]
    assert _main_button(_labs_page(labs=labs)) == 'Extend ' + HOSTILE_LAB.replace('&', '&amp;').replace(
        '<', '&lt;').replace('>', '&gt;').replace('"', '&quot;').replace("'", '&#39;')
    assert _main_button(_labs_page(labs=labs, jobs=[_job('failed')])) == 'Try again: Pivot Lab'
    assert _main_button(_labs_page(labs=[_lab('up')])) is None


def _life():
    """(job, lab, number of lines) from the launch of a lab to its end."""
    lab = _lab('up')
    destroying = {**_job('destroy_running'), 'launch': lab['launch'], 'terminal': lab['terminal']}
    return [(_job('running_create'), None, 6), (_job('running_recorded'), lab, 8), (_job('done'), None, 11),
            (_job('done'), lab, 13), (_job('done'), lab, 16), (destroying, lab, 18), (destroying, None, 20),
            ({**destroying, 'state': 'done', 'seconds': 43}, lab, 24),
            ({**destroying, 'state': 'done', 'seconds': 43}, None, 24)]


def _story(lines):
    """The terminal of the example "story" when it has so many lines."""
    return next(box for box in case('terminals', 'story')['snapshots'] if len(box['lines']) == lines)


# Catches a second panel, a text that starts over, and a lab that seems to run after
# its end, because one of the two lists is older than the other.
def test_a_lab_has_one_panel_from_its_launch_until_after_its_end():
    heads, tables, before = [], [], []
    for job, lab, lines in _life():
        box = _story(lines)
        markup = _labs_page(jobs=[job], labs=[lab] if lab else [], terminals=[box])
        assert _panels(markup) == [f'lab-{box["id"]}'] and 'class="path"' in markup
        text = _lines(markup)
        assert text[:len(before)] == before
        before = text
        heads.append(re.sub(r' 0\d:.*', '', _headline(markup)))
        tables.append('<table' in markup)
    assert heads == ['starting', 'starting', 'started took', 'up', 'up', 'destroying', 'destroying',
                     'destroyed took', 'destroyed took']
    assert tables == [False, False, False, True, True, False, False, False, False]


def test_the_parts_of_a_panel_are_in_order():
    markup = _labs_page(jobs=[_job('done')], labs=[_lab('up')], terminals=[_story(16)])
    places = [markup.index(part) for part in ('panel__head', 'class="path"', 'class="terminal', '<table')]
    assert places == sorted(places)


def test_an_end_without_a_job_is_an_end():
    box = case('terminals', 'time_is_up')['snapshots'][-1]
    for jobs in ([], [{**_job('done'), 'terminal': box['id']}]):
        markup = _labs_page(jobs=jobs, labs=[_lab('ends_soon')], terminals=[box])
        assert _headline(markup) == 'gone' and '<table' not in markup
        assert 'Hide Windows Desktop' in markup


# Catches "gone" for a lab that one answer has left out.
def test_a_lab_that_is_only_not_listed_is_not_called_gone():
    box = _story(16)
    assert _headline(_labs_page(terminals=[box])) == 'not in the list right now'


def test_a_destroy_that_did_not_work_leaves_the_lab_usable():
    lab = _lab('ends_soon')
    for state, words in (('failed', 'not destroyed'), ('unconfirmed', 'not confirmed that it is gone')):
        job = {**_job('destroy_not_ours'), 'state': state, 'launch': lab['launch'], 'terminal': lab['terminal']}
        markup = _labs_page(jobs=[job], labs=[lab])
        assert _headline(markup).endswith(f', {words}') and '<table' in markup
        assert _lab_buttons(markup) == {'extend': False, 'destroy': False}


def test_a_launch_that_did_not_work_says_whom_to_ask():
    for name in ('failed', 'unconfirmed_not_recorded'):
        assert 'href="mailto:help@example.edu"' in _labs_page(jobs=[_job(name)], contact='help@example.edu')
        assert 'Help: room 3 &lt;b&gt;' in _labs_page(jobs=[_job(name)], contact='room 3 <b>')
        assert 'Help:' not in _labs_page(jobs=[_job(name)])
    assert 'Help:' not in _labs_page(jobs=[_job('running_create')], contact='room 3')


# Catches "You have no labs" while the portal has not said so.
def test_no_labs_is_said_only_when_the_portal_has_answered():
    assert 'You have no labs.' in _text(_labs_page())
    for jobs, labs in ((None, None), ([], None), (None, [])):
        text = _text(_labs_page(jobs=jobs, labs=labs))
        assert text == 'Loading your labs.'
        problem = {'text': 'No answer.', 'kind': 'connection'}
        assert _text(_labs_page(jobs=jobs, labs=labs, problem=problem)) == 'connection No answer.'
    assert 'You have no labs.' not in _labs_page(jobs=[_job('failed')])


# Catches old data that looks like new data, and a missing answer in red.
def test_what_is_on_the_page_without_a_connection_says_when_it_was_seen():
    markup = _labs_page(jobs=[_job('running_create')], labs=[_lab('recon')], lastSeen='21:14',
                        problem={'text': 'The portal did not answer.', 'kind': 'connection'})
    assert 'starting 00:01:12 so far , last seen 21:14' in _text(markup)
    assert re.search(r'up 03:\d\d:\d\d left , last seen 21:14', _text(markup))
    assert '<span class="warn">connection</span>' in markup and 'class="bad"' not in markup
    assert '<span class="bad">error</span>' in _labs_page(problem={'text': 'Broken.', 'kind': 'bad'})
    assert 'last seen' not in _labs_page(jobs=[_job('running_create')], labs=[_lab('up')])

# ---- Remote Desktop: the file itself is in tests/integration/test_student_pages.py

def _desktop_row(**changes):
    lab = _lab('ends_soon')
    host = lab['hosts'][0]
    host['connect'].update({key: changes.pop(key) for key in ('port', 'username') if key in changes})
    host.update(changes)
    return _rows(_labs_page(labs=[lab]))[0][2]


# Catches a value from the catalog that adds a line to the file.
@pytest.mark.parametrize('changes', [
    {'username': 'x\r\nalternate shell:s:evil'}, {'address': '10.0.0.1\nx'}, {'address': 'evil.example'},
    {'port': 0}, {'port': 65536}, {'port': 33.5}])
def test_a_value_that_could_change_the_rdp_file_gives_none(changes):
    start = _desktop_row(**changes)
    assert 'No .rdp file: ' in start
    assert 'open .rdp' not in start and 'how to connect' not in start


def test_a_hidden_or_missing_address_gives_no_rdp_file():
    for changes in ({'address': '10.101.4.xxx', 'masked': True}, {'address': None}):
        assert '.rdp' not in _desktop_row(**changes)


# ---- Commands ----------------------------------------------------------------

WORDS = ['student', 'a b', "it's", '"x"', 'DOMAIN\\Alice Smith', '$HOME', '`id`', '$(id)', 'a;b', '*', '~', '#x',
         '!x', 'a&b|c>d', '', "'", 'M\u00fcller']


# Catches a user name that a shell takes apart or runs.
@pytest.mark.skipif(shutil.which('sh') is None, reason='needs a POSIX shell')
@pytest.mark.parametrize('word', WORDS)
def test_a_shell_reads_a_quoted_value_as_it_was(word):
    quoted = render_view('shell', 'shellQuote', word)
    assert quoted == shlex.quote(word)
    read = subprocess.run(['sh', '-c', f"printf '[%s]' /u:{quoted}"], capture_output=True, text=True, encoding='utf-8')
    assert read.stdout == f'[/u:{word}]'


@pytest.mark.parametrize('word', ['a\nb', 'a\rb', 'a\tb', '\x1b[2J', '\x7f', '\x9b'])
def test_a_control_character_gives_no_command(word):
    assert render_view('shell', 'shellQuote', word) == 'null'
    assert render_view('rdp', 'linuxCommand', '10.0.0.1', word) == 'null'


def test_the_command_for_linux_is_one_line_a_shell_understands():
    assert render_view('rdp', 'linuxCommand', '10.0.0.1:3390', 'DOMAIN\\Alice Smith') == (
        "xfreerdp3 /u:'DOMAIN\\Alice Smith' /v:10.0.0.1:3390 /dynamic-resolution +clipboard")
    assert render_view('rdp', 'linuxCommand', None, None) == (
        'xfreerdp3 /u:USER /v:ADDRESS /dynamic-resolution +clipboard')


# ---- Launch ------------------------------------------------------------------

def _offer(name, viewer='student'):
    return next(lab for lab in case('templates', viewer)['answer']['deployment_groups']
                if lab['display_name'] == name)


def _detail(name, viewer='student', **state):
    return render_view('launch', 'labDetail', {
        'lab': _offer(name, viewer), 'position': 3, 'isStaff': viewer == 'staff', 'hasNetworks': True, 'choice': None,
        'groups': [{'name': 'team-1', 'display_name': '<b>One'}], 'groupSlug': '', 'groupsError': None,
        'message': None, 'isSending': False, **state})


def _facts(markup):
    return dict(zip(*[[_text(part) for part in re.findall(rf'<{tag}>(.*?)</{tag}>', markup, re.S)]
                      for tag in ('dt', 'dd')]))


def test_the_list_says_what_each_lab_is():
    labs = case('templates', 'student')['answer']['deployment_groups']
    entries = [_text(entry) for entry in re.findall(r'<li .*?</li>', render_view(
        'launch', 'labList', {'labs': labs, 'filter': '', 'chosen': 0}), re.S)]
    assert entries[0] == '> Pivot Lab Reach a server that your own machine cannot see. 3 hosts proxmox 8h'
    assert '> Active Recon Scan one server and find everything it offers. 1 host gcp 4h' in entries
    # A lab that may run in several places: a student is not told where.
    assert '> Linux Basics One Linux machine to practise on. 1 host 3d' in entries


def test_the_filter_looks_for_every_word():
    def found(text):
        markup = render_view('launch', 'labList', {
            'labs': case('templates', 'student')['answer']['deployment_groups'], 'filter': text, 'chosen': -1})
        labs = case('templates', 'student')['answer']['deployment_groups']
        return [labs[int(position)]['display_name'] for position in re.findall(
            r'data-lab="([^"]*)"', markup)] or _text(markup)

    assert found(' WINDOWS  desktop') == ['Windows Desktop']
    assert found('domain administrator') == ['Small Domain']
    assert found('<b> none') == 'No lab matches "<b> none".'


def test_no_labs_to_launch():
    assert _text(render_view('launch', 'labList', {'labs': [], 'filter': '', 'chosen': -1})
                 ) == 'There is nothing for you to launch yet.'
    assert _detail('Pivot Lab', lab=None) == ''


def test_the_details_of_one_machine_and_of_several():
    assert _facts(_detail('Active Recon')) == {
        'runs on': 'Google Cloud, e2-medium', 'time': '4 hours, can be extended by 2 hours', 'login': 'none'}
    several = _detail('Pivot Lab')
    assert _facts(several)['runs on'] == 'Proxmox'
    assert 'machines attacker 4 GB memory, 2 cores web01 2 GB memory, 1 core files' in _text(several)
    assert 'runs on' not in _facts(_detail('Linux Basics'))
    assert _facts(_detail('Team Lab'))['for'] == 'your group'


def test_staff_see_every_place_a_machine_may_get():
    assert 'workstation Proxmox, 2 GB memory, 2 cores; or AWS, t3.small' in _text(_detail('Linux Basics', 'staff'))
    assert _facts(_detail('Staff Demo', 'staff'))['open to'] == 'staff only'


def test_a_desktop_explains_how_to_connect():
    assert 'data-dialog="rdp-help"' in _detail('Windows Desktop')
    assert 'data-dialog' not in _detail('Active Recon')


def _options(markup):
    """{value: (is off, is chosen)} of the question who a lab is for."""
    return {value: (' disabled' in rest, ' checked' in rest) for value, rest in re.findall(
        r'name="deploy_for" value="(\w+)"([^>]*)>', markup)}


def test_only_staff_say_who_a_group_lab_is_for():
    assert _options(_detail('Team Lab')) == {}
    assert _options(_detail('Pivot Lab', 'staff')) == {}
    assert _options(_detail('Team Lab', 'staff')) == {'me': (False, False), 'group': (False, False)}


def test_an_obstacle_is_named():
    no_networks = _detail('Team Lab', 'staff', hasNetworks=False)
    assert _options(no_networks)['me'] == (True, False)
    assert 'Your account has no lab networks of its own.' in _text(no_networks)
    assert 'This lab needs a student group.' in _text(_detail('Arena', 'staff'))


def test_a_group_is_picked_from_a_list():
    markup = _detail('Team Lab', 'staff', choice='group')
    assert _options(markup)['group'] == (False, True)
    assert 'choose a group <b>One (team-1)' in _text(markup) and '<b>One' not in markup
    assert 'group-slug' not in _detail('Team Lab', 'staff', choice='me')


def test_the_launch_button_and_the_message_above_it():
    busy = _detail('Pivot Lab', isSending=True)
    assert re.search(r'data-action="launch"[^>]*disabled', busy) and 'Launching' in _text(busy)
    refused = _detail('Pivot Lab', message={'text': '<b>no', 'kind': 'bad', 'link': '/labs#job=7'})
    assert '&lt;b&gt;no' in refused and 'href="/labs#job=7"' in refused and '<span class="bad">error</span>' in refused
    lost = _detail('Pivot Lab', message={'text': 'No answer.', 'kind': 'connection', 'link': None})
    assert '<span class="warn">connection</span>' in lost and 'href=' not in lost


# ---- Every example, and names from others ------------------------------------

def test_every_example_is_shown_without_a_gap():
    for name, example in cases('labs').items():
        markup = _labs_page(labs=[example['lab']])
        assert not re.search(r'undefined|null|NaN|\[object', markup), name
    for name, example in cases('jobs').items():
        markup = _job_view(name) + _labs_page(jobs=[example['job']])
        assert not re.search(r'undefined|null|NaN|\[object', markup), name
    for viewer in ('student', 'staff'):
        for lab in case('templates', viewer)['answer']['deployment_groups']:
            markup = _detail(lab['display_name'], viewer)
            assert not re.search(r'undefined|null|NaN|\[object', markup), lab['display_name']


def test_hostile_names_stay_text_in_labs_and_offers():
    offers = case('templates', 'student')['answer']['deployment_groups']
    for markup in (_lab_view('hostile_name'), _detail(HOSTILE_LAB),
                   render_view('launch', 'labList', {'labs': offers, 'filter': '', 'chosen': -1})):
        assert HOSTILE_LAB in _text(markup)
        assert not re.search(r'<(img|script|i|b)[ >]', markup)
