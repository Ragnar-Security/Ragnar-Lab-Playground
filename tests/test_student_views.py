"""What the pages for launching and watching labs show, run in Node on the
examples in tests/fixtures/lab_api: the network path and the jobs."""

import re
from html import unescape

import pytest

from tests.js_views import render_view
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
    assert 'You can launch again when this is settled, usually within 20 minutes.' in _text(
        _job_view('unconfirmed_restarted'))
    assert 'launch again' not in _text(_job_view('destroy_unconfirmed'))


def test_details_for_staff_are_shown_only_where_the_portal_sends_them():
    detail = _job('staff_failed')['staff']['detail']
    assert detail in unescape(_job_view('staff_failed'))
    assert detail not in render_view('jobs', 'jobReport', _job('staff_failed'))
    assert 'started by' not in _job_view('failed')
    assert 'owner' not in _job_view('staff_bulk_running')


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
