"""What the pages for launching and watching labs show, run in Node on the
examples in tests/fixtures/lab_api: the network path, the jobs, running labs, and
the labs to launch."""

import re
import shlex
import shutil
import subprocess
from html import unescape

import pytest

from tests.js_views import clock_time, render_view
from tests.lab_api import case, cases


def _text(markup):
    """What a person reads: no tags, entities resolved, single spaces."""
    return ' '.join(unescape(re.sub(r'<[^>]*>', ' ', markup)).split())


def _job(name):
    return case('jobs', name)['job']


def _job_view(name, **options):
    return render_view('jobs', 'jobView', _job(name), options)


def _lines(markup):
    """(word, step) of each line of a log."""
    return [tuple(_text(part) for part in line) for line in re.findall(
        r'<li class="log__line[^>]*>\s*<time>[^<]*</time>\s*(<span.*?</span>)\s*(<span>.*?)</li>',
        markup, re.S)]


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


# ---- Jobs --------------------------------------------------------------------

def test_every_job_has_its_word():
    words = {'running': 'running', 'done': 'done', 'failed': 'failed', 'unconfirmed': 'not confirmed'}
    for name, example in cases('jobs').items():
        assert render_view('jobs', 'jobWord', example['job']) == words[example['job']['state']], name


@pytest.mark.parametrize('name, headline', [
    ('running_create', 'starting 00:01:12 so far'),
    ('running_group', 'starting 00:00:31 so far, for Team One'),
    ('running_cleanup', 'did not start 00:02:23 so far'),
    ('destroy_running', 'destroying 00:00:31 so far'),
    ('done', 'done took 01:37'),
    ('failed', 'did not start stopped after 02:31'),
    ('failed_cleared', 'did not start stopped after 01:30:10'),
    ('destroy_not_ours', 'not destroyed stopped after 00:03'),
    ('unconfirmed_restarted', 'not confirmed'),
    ('destroy_unconfirmed', 'not confirmed')])
def test_the_head_says_what_is_going_on(name, headline):
    assert _text(re.search(r'<p class="soft">(.*?)</p>', _job_view(name), re.S).group(1)) == headline


def test_the_steps_are_those_of_the_portal():
    markup = _job_view('running_create')
    assert _lines(markup) == [
        ('done', 'check the lab'), ('done', 'reserve a place for 3 machines'),
        ('done', 'create attacker and start it'), ('now', 'create web01 and start it'),
        ('now', 'create files and start it'), ('next', 'save the lab and start its clock')]
    assert markup.count('log__cursor') == 2
    assert 'role="log"' in markup


# Catches a step that will never run announced as the next one.
def test_skipped_steps_are_not_shown():
    assert _lines(_job_view('failed'))[-1] == ('done', 'remove what was created')
    assert ('failed', 'create web01 and start it: no answer from the server it runs on'
            ) in _lines(_job_view('failed'))
    assert _lines(_job_view('failed_not_begun')) == []
    assert 'role="log"' not in _job_view('failed')


# Catches "failed" for something that nobody knows.
@pytest.mark.parametrize('name', ['unconfirmed_restarted', 'unconfirmed_not_recorded', 'destroy_unconfirmed'])
def test_a_job_that_is_not_confirmed_never_says_failed(name):
    job = _job(name)
    assert 'failed' in [step['state'] for step in job['steps']]
    for text in (_text(_job_view(name)), render_view('jobs', 'jobReport', job)):
        assert 'unclear' in text
        assert 'failed' not in text


# The job can be done all the same: what it was for has happened.
def test_a_step_that_nobody_knows_the_end_of_is_unclear():
    assert _lines(_job_view('destroy_done_unclear'))[-1] == (
        'unclear', 'remove the network: the portal does not know whether this was finished')
    assert 'unclear  remove the network' in render_view('jobs', 'jobReport', _job('destroy_done_unclear'))


def test_what_the_portal_does_later_is_not_called_done():
    assert _lines(_job_view('destroy_done'))[-1] == (
        'later', 'remove the network: still in use or not answering; the portal removes it later')


# Catches the path of machines that are being removed or were never there.
def test_the_path_is_shown_only_while_the_portal_knows_the_hosts():
    shown = {name for name, example in cases('jobs').items()
             if 'class="path"' in render_view('jobs', 'jobView', example['job'])}
    assert shown == {name for name, example in cases('jobs').items() if example['job']['hosts']}


def _actions(markup):
    return re.findall(r'data-action="([^"]+)"\s+data-job="([^"]+)"', markup)


def test_buttons_are_for_whoever_may_use_them():
    job = _job('failed')
    assert _actions(_job_view('failed')) == [
        ('retry', job['id']), ('dismiss', job['id']), ('copy-report', job['id'])]
    assert [action for action, _id in _actions(_job_view('failed_by_a_mate'))] == ['copy-report']
    assert [action for action, _id in _actions(_job_view('unconfirmed_restarted'))] == ['copy-report']
    assert _actions(_job_view('running_create')) == []


def test_only_the_job_that_the_page_chooses_has_the_main_action():
    assert 'button--main' not in _job_view('failed')
    main = _job_view('failed', isMain=True)
    assert main.count('button--main') == main.count('data-shortcut="Enter"') == 1
    busy = _job_view('failed', isBusy=True)
    assert len(re.findall(r'<button[^>]*\bdisabled\b', busy)) == 2


def test_an_unconfirmed_launch_says_when_it_can_be_tried_again():
    for name, when in (
            ('unconfirmed_waits', f", at {clock_time(_job('unconfirmed_waits')['next_look'])} at the earliest"),
            ('unconfirmed_not_recorded', '')):
        assert f'You can launch again when this is settled{when}.' in _text(_job_view(name)), name
    assert 'launch again' not in _text(_job_view('destroy_unconfirmed'))


def test_details_for_staff_are_shown_only_where_the_portal_sends_them():
    detail = _job('staff_failed')['staff']['detail']
    assert detail in unescape(_job_view('staff_failed'))
    assert detail not in render_view('jobs', 'jobReport', _job('staff_failed'))
    assert 'started by' not in _job_view('failed')
    assert 'owner' not in _job_view('staff_bulk_running')


def test_a_job_that_did_not_work_says_whom_to_ask():
    def shown(name, **state):
        return render_view('jobs', 'jobView', _job(name), state)
    for name in ('failed', 'unconfirmed_not_recorded'):
        assert 'href="mailto:help@example.edu"' in shown(name, contact='help@example.edu')
        assert 'Help: room 3 &lt;b&gt;' in shown(name, contact='room 3 <b>')
        assert 'Help:' not in shown(name)
    assert 'Help:' not in shown('running_create', contact='room 3')


def test_the_report_has_what_an_instructor_needs():
    job = _job('failed_by_a_mate')
    report = render_view('jobs', 'jobReport', job)
    assert report.splitlines() == [
        'lab:     Team Lab (for Team One)',
        f'job:     launch {job["id"]}',
        'started: 2027-01-01T10:00:00-05:00',
        'state:   failed',
        'message: Team Lab did not start: srv01 did not start. Nothing is left running.',
        '',
        '00:00    done     check the lab',
        '00:01    done     reserve a place for 2 machines',
        '00:02    done     create gateway and start it',
        '00:02    failed   create srv01 and start it: it did not start',
        '02:01    done     remove what was created',
        '         skipped  save the lab and start its clock']


# ---- Names from others -------------------------------------------------------

HOSTILE_LAB = "<img src=x onerror=\"document.title='broken'\"> & 'Co'"
HOSTILE_HOST = '<b onclick="x">box'


def test_hostile_names_stay_text():
    job = _job('hostile_name')
    markup = _job_view('hostile_name')
    lab = case('labs', 'hostile_name')['lab']
    path = render_view('path', 'pathView', lab['path'], lab['hosts'])
    for part in (markup, path):
        assert '<img' not in part and '<b ' not in part
    assert HOSTILE_LAB in _text(markup) and HOSTILE_HOST in _text(path)
    # The report is copied as plain text, not put on the page.
    assert HOSTILE_HOST in render_view('jobs', 'jobReport', job)


# ---- Running labs ------------------------------------------------------------

def _lab(name):
    return case('labs', name)['lab']


def _lab_view(name, **options):
    return render_view('labs', 'labView', _lab(name), options)


def _labs_page(**state):
    return render_view('labs', 'labsPage', {'jobs': [], 'labs': [], **state})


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
    assert _lab_buttons(_lab_view('ends_soon', busy='extend')) == {'extend': True, 'destroy': True}
    for name in ('staff_managed', 'replaced'):
        assert _lab_buttons(_lab_view(name)) == {}


def _panels(markup):
    return re.findall(r'<section class="panel" data-key="([^"]*)"', markup)


def _main_button(markup):
    buttons = re.findall(r'<button class="button button--main"[^>]*aria-label="([^"]*)"', markup)
    assert len(buttons) <= 1 and markup.count('data-shortcut="Enter"') == len(buttons)
    return buttons[0] if buttons else None


def test_jobs_come_before_labs_and_running_ones_first():
    jobs = [_job(name) for name in ('failed', 'unconfirmed_restarted', 'done', 'running_create')]
    markup = _labs_page(jobs=jobs, labs=[_lab('up')])
    assert _panels(markup) == [f'job-{jobs[3]["id"]}', f'job-{jobs[1]["id"]}', f'job-{jobs[0]["id"]}',
                               f'lab-{_lab("up")["launch"]}']


def test_a_page_has_one_main_action():
    labs = [_lab(name) for name in ('up', 'long_name', 'hostile_name', 'ends_soon')]
    assert _main_button(_labs_page(labs=labs)) == 'Extend ' + HOSTILE_LAB.replace('&', '&amp;').replace(
        '<', '&lt;').replace('>', '&gt;').replace('"', '&quot;').replace("'", '&#39;')
    assert _main_button(_labs_page(labs=labs, jobs=[_job('failed')])) == 'Try again: Pivot Lab'
    assert _main_button(_labs_page(labs=[_lab('up')])) is None


# Catches a lab that is in neither of the two lists for a moment.
def test_a_lab_that_is_destroyed_is_its_job_until_nothing_is_running():
    lab, job = _lab('up'), {**_job('destroy_running'), 'launch': _lab('up')['launch']}
    assert _panels(_labs_page(jobs=[job], labs=[lab])) == [f'job-{job["id"]}']
    # The same at the end of a launch: the lab is recorded, and its job still runs.
    launch = {**_job('running_recorded'), 'launch': lab['launch']}
    assert _panels(_labs_page(jobs=[launch], labs=[lab])) == [f'job-{launch["id"]}']
    unconfirmed = {**job, 'state': 'unconfirmed'}
    assert len(_panels(_labs_page(jobs=[unconfirmed], labs=[lab]))) == 2
    done = _job('done')
    assert _panels(_labs_page(jobs=[done], labs=[])) == []
    assert _panels(_labs_page(jobs=[done], labs=[], ending=[done['id']])) == [f'job-{done["id"]}']
    # A lab that is on the page stays there: hiding it would drop the focus in it.
    there = {**lab, 'launch': done['launch']}
    assert _panels(_labs_page(jobs=[done], labs=[there], ending=[done['id']])) == [f'lab-{done["launch"]}']


# Catches "You have no labs" while the portal has not said so.
def test_no_labs_is_said_only_when_the_portal_has_answered():
    assert 'You have no labs.' in _text(_labs_page())
    for jobs, labs in ((None, None), ([], None), (None, [])):
        text = _text(_labs_page(jobs=jobs, labs=labs))
        assert text == 'Loading your labs.'
        problem = {'text': 'No answer.', 'kind': 'connection'}
        assert _text(_labs_page(jobs=jobs, labs=labs, problem=problem)) == 'connection No answer.'
    assert 'You have no labs.' not in _labs_page(jobs=[_job('failed')])


@pytest.mark.parametrize('name, is_listed, sentence', [
    ('done', True, 'Pivot Lab is in your list, and its time is running.'),
    # Another device has destroyed it since.
    ('done', False, 'The launch of Pivot Lab has finished, but the lab is not in your list any more.'),
    ('done_already_there', True, 'Windows Desktop was there already, so nothing was created.'),
    ('destroy_done', False, 'Active Recon is gone. Not done yet: remove the network: still in use or not '
                     'answering; the portal removes it later.')])
def test_what_is_said_when_a_job_is_done(name, is_listed, sentence):
    assert render_view('jobs', 'doneSentence', _job(name), is_listed) == sentence


# Catches steps that melt into one, because two machines have the same name.
def test_every_step_has_a_key_of_its_own():
    job = _job('staff_bulk_running')
    job['steps'] = [{**job['steps'][0], 'state': 'done'}, job['steps'][0], *job['steps'][1:]]

    def keys():
        markup = render_view('jobs', 'jobView', job)
        return re.findall(r'<li class="log__line[^>]*data-key="([^"]*)"', markup)

    before = keys()
    assert len(before) == len(set(before)) == 4
    # A step that appears in front leaves the keys of the others alone.
    job['steps'].insert(0, {'text': 'check', 'state': 'done', 'at': 0, 'reason': None})
    assert keys()[1:] == before


# Catches old data that looks like new data, and a missing answer in red.
def test_what_is_on_the_page_without_a_connection_says_when_it_was_seen():
    markup = _labs_page(jobs=[_job('running_create')], labs=[_lab('up')], jobsSeen='21:14', labsSeen='21:15',
                        problem={'text': 'The portal did not answer.', 'kind': 'connection'})
    assert 'starting 00:01:12 so far , last seen 21:14' in _text(markup)
    assert 'up 03:57:41 left , last seen 21:15' in _text(markup)
    assert '<span class="warn">connection</span>' in markup and 'class="bad"' not in markup
    assert '<span class="bad">error</span>' in _labs_page(problem={'text': 'Broken.', 'kind': 'bad'})
    assert 'last seen' not in _labs_page(jobs=[_job('running_create')], labs=[_lab('up')])

# ---- Remote Desktop: the file itself is in tests/integration/test_student_pages.py

def _desktop_row(**changes):
    lab = _lab('ends_soon')
    host = lab['hosts'][0]
    host['connect'].update({key: changes.pop(key) for key in ('port', 'username') if key in changes})
    host.update(changes)
    return _rows(render_view('labs', 'labView', lab))[0][2]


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
        markup = render_view('labs', 'labView', example['lab'])
        assert not re.search(r'undefined|null|NaN|\[object', markup), name
    for name, example in cases('jobs').items():
        markup = render_view('jobs', 'jobView', example['job'])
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
