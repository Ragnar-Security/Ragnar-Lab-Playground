"""What the pages of a game put on the screen: their views, run in Node with the
games of koth_examples.py."""

import json
import re
import shutil
import subprocess
from html import unescape

import pytest

from tests import koth_examples as examples
from tests.js_views import VIEWS, render_view

ACCESS = 'through the vpn'


def _value(module, function, *args):
    """Like render_view(), for a function that returns data."""
    node = shutil.which('node')
    if node is None:
        pytest.skip('node is required to execute static/js')
    script = f"""
      const view = await import({json.dumps((VIEWS / f'{module}.js').as_uri())});
      process.stdout.write(JSON.stringify(view.{function}(...{json.dumps(args)})));"""
    done = subprocess.run([node, '--input-type=module', '-e', script], capture_output=True,
                          text=True, encoding='utf-8', timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _words(markup):
    """The text of a piece of markup, as somebody reads it."""
    return ' '.join(unescape(re.sub(r'<[^>]+>', ' ', str(markup))).split())


# ---- Map ---------------------------------------------------------------------------

def _zones(state, access=ACCESS):
    """[(name of the zone, [(classes, words) of each host])] of the drawn map."""
    markup = render_view('koth_map', 'mapView', state, access)
    zones = []
    for part in re.split(r'<div class="zone[^"]*">', markup)[1:]:
        hosts = re.findall(r'<li class="(host[^"]*)"(.*?)</li>', part, re.DOTALL)
        zones.append((_words(re.search(r'<h2.*?</h2>', part, re.DOTALL).group()),
                      [(classes.split(), _words('<li ' + host)) for classes, host in hosts]))
    return zones


# Catches a drawing that only knows external and internal.
@pytest.mark.parametrize('count', [1, 2, 4])
def test_the_map_draws_the_networks_that_it_gets(count):
    zones = _zones(examples.state(count))
    names = ['external 10.90.0.0/24', 'internal 10.91.0.0/24', 'core 10.92.0.0/24', 'plant 10.93.0.0/24']
    assert [name for name, _hosts in zones] == ['internet', *names[:count]]
    assert [len(hosts) for _name, hosts in zones] == [1, *(len(examples.HOSTS[i]) for i in range(count))]
    assert zones[0][1] == [(['host', 'host--free', 'host--bridge'], 'all teams through the vpn')]
    web = zones[1][1][0]
    if count == 1:
        assert web == (['host'], 'web01 .11 Team 1')
    else:
        assert web == (['host', 'host--bridge'], 'web01 .11 Team 1 leads to internal')
    # The last network leads nowhere, and its last host is held by nobody.
    assert all('host--bridge' not in classes and 'leads to' not in words for classes, words in zones[-1][1])
    assert zones[-1][1][-1][0] == ['host', 'host--free'] and zones[-1][1][-1][1].endswith('nobody')


def test_the_color_of_a_host_is_the_one_of_its_team():
    markup = render_view('koth_map', 'mapView', examples.state(), ACCESS)
    assert re.search(r'data-team="blue">\s*<h3>web01</h3>', markup)
    assert 'style=' not in markup


def test_hosts_on_unknown_networks_stand_apart():
    state = examples.state()
    state['boxes'][1]['networks'] = None
    state['boxes'][2]['networks'] = []
    zones = _zones(state)
    assert [name for name, _hosts in zones] == [
        'internet', 'external 10.90.0.0/24', 'internal 10.91.0.0/24', 'network not known']
    assert [words for _classes, words in zones[-1][1]] == ['mail 10.90.0.12, 10.91.0.12 Team 2',
                                                           'shop 10.90.0.13 Team 3']
    assert all('host--bridge' not in classes for classes, _words_ in zones[-1][1])


# Catches a line that says players get somewhere where nobody knows that.
def test_a_line_is_only_drawn_to_the_next_network():
    state = examples.state(4)
    state['boxes'][0]['networks'] = ['entry', 'core']
    web = _zones(state)[1][1][0]
    assert web == (['host'], 'web01 .11 Team 1 leads to core')
    only_inside = {**state, 'networks': state['networks'][1:], 'boxes': state['boxes'][3:5]}
    assert 'host--bridge' not in _zones(only_inside)[0][1][0][0]


def test_an_address_that_is_not_there_is_named():
    state = examples.state()
    state['boxes'][0]['addresses'] = {}
    state['boxes'][1].update(masked=True, addresses={})
    hosts = [words for _classes, words in _zones(state)[1][1]]
    assert 'web01 address not known yet' in hosts[0] and 'mail address hidden' in hosts[1]


def test_many_networks_go_below_each_other():
    assert 'class="map map--tall"' in render_view('koth_map', 'mapView', examples.state(6), ACCESS)
    assert 'map--tall' not in render_view('koth_map', 'mapView', examples.state(4), ACCESS)


# ---- Hosts hidden ------------------------------------------------------------------

def _hosts(state, team):
    return render_view('koth', 'hostsView', state, {'team': team, 'access': ACCESS})


def test_hidden_hosts_say_who_hides_them():
    team = examples.own_team()
    own = _hosts(examples.state(hosts=False), team)
    assert 'You see the ones your team holds.' in own and 'web01' in own
    # Whole addresses, because the network has none to read the rest from
    assert '10.90.0.11, 10.91.0.11' in own and 'internet' not in own
    # Nothing says that web01 is a way inside.
    assert 'leads to' not in own and 'host--bridge' not in own
    none_held = examples.state(hosts=False, team_id=99)
    assert 'A host appears here when your team holds it.' in _hosts(none_held, {**team, 'id': 99})
    assert _words(_hosts(examples.state(hosts=False, team_id=None), None)) == 'Staff have hidden the hosts.'


def test_a_game_without_hosts_says_why():
    for hosts in (True, False):
        words = _words(_hosts(examples.state(status='deploying', hosts=hosts), None))
        assert words == 'The hosts are being set up again. The game goes on when they are ready.'
    assert 'being set up again' not in _hosts(examples.state(), None)
    assert _words(_hosts({**examples.state(), 'boxes': [], 'networks': []}, None)) == (
        'There are no hosts right now.')


# ---- Score -------------------------------------------------------------------------

def _score_rows(state, team):
    markup = render_view('koth', 'scoreView', state, team)
    return [_words(row) for row in re.findall(r'<tr role="row" class.*?</tr>', markup, re.DOTALL)], markup


def test_the_score_is_sorted_and_marks_the_own_team():
    state = examples.state()
    state['scores'] = {1: 31, 2: 148.25, 3: 92}
    rows, markup = _score_rows(state, examples.own_team())
    assert rows == ['1 Team 2 148.3', '2 Team 3 92.0', '3 Team 1 you 31.0']
    assert markup.count('is-mine') == 1


def test_a_hidden_score_has_no_place():
    rows, markup = _score_rows(examples.state(scores=False), examples.own_team())
    assert rows == ['Team 1 you 132.5']
    assert 'Staff have hidden the scoreboard. You see your own team.' in markup
    rows, markup = _score_rows(examples.state(scores=False, team_id=None), None)
    assert rows == [] and _words(markup) == 'Staff have hidden the scoreboard.'


# ---- Claiming ----------------------------------------------------------------------

def _commands(state):
    return {one['label']: f"{one['before']}TOKEN{one['after']}"
            for one in _value('koth', 'claimCommands', state)}


LISTENERS = ['listener on linux', 'listener on windows']


def test_the_commands_follow_the_way_of_claiming():
    assert list(_commands(examples.state(claim_mode='beacon'))) == LISTENERS
    assert list(_commands(examples.state(claim_mode='file'))) == ['file on linux']
    both = _commands(examples.state(claim_mode='both'))
    assert list(both) == [*LISTENERS, 'file on linux']
    assert both['listener on linux'] == "while :; do echo 'TOKEN' | nc -lN -p 31337; done &"
    assert both['listener on windows'] == (
        'powershell -c "$l=[Net.Sockets.TcpListener]31337;$l.Start();while($true){$c=$l.AcceptTcpClient();'
        "$w=New-Object IO.StreamWriter($c.GetStream());$w.WriteLine('TOKEN');$w.Flush();$c.Close()}\"")


# Catches a claim that is written into a file the portal never reads.
def test_a_host_with_its_own_file_has_its_own_command():
    state = examples.state(claim_mode='file')
    state['boxes'][1]['claim_path'] = 'C:\\hill\\claim'
    state['boxes'][2]['claim_path'] = '/srv/my vault/claim'
    state['boxes'][3]['claim_path'] = None
    assert _commands(state) == {
        'file on linux': "echo 'TOKEN' > /koth/claim",
        'file on mail': 'echo TOKEN > C:\\hill\\claim',
        'file on shop': "echo 'TOKEN' > '/srv/my vault/claim'"}
    for box in state['boxes'][1:]:
        box['claim_path'] = 'C:\\koth\\claim'
    assert list(_commands(state)) == ['file on linux', 'file on windows']


def test_without_the_hosts_the_usual_files_are_named():
    state = examples.state(hosts=False, claim_mode='file')
    usual = {'file on linux': "echo 'TOKEN' > /koth/claim",
             'file on windows': 'echo TOKEN > C:\\koth\\claim'}
    assert _commands(state) == usual
    state['boxes'][0]['claim_path'] = '/srv/vault/claim'
    assert _commands(state) == {**usual, 'file on web01': "echo 'TOKEN' > /srv/vault/claim"}


# Catches a token that stands on a page that somebody shows to the class.
def test_the_token_is_in_the_page_only_when_asked_for():
    team = examples.own_team()
    assert team['submission_token'] not in render_view('koth', 'tokenView', team)
    shown = render_view('koth', 'tokenView', team, {'isShown': True})
    assert shown.count(team['submission_token']) == 1


# Catches a page that forgets the choice, and one without any command because the
# choice is from another game.
def test_one_way_of_claiming_is_chosen():
    for way, chosen in ((None, 'listener on linux'), ('listener windows', 'listener on windows'),
                        ('file /koth/claim', 'file on linux'), ('file /of/another/game', 'listener on linux')):
        markup = render_view('koth', 'claimView', examples.state(), way)
        assert re.findall(r'checked>([^<]+)<', markup) == [chosen]
        [command] = re.findall(r'is-chosen".*?</button>', markup, re.DOTALL)
        assert f'copy the command: {chosen}"' in command and 'your-token' in command


# ---- Flags and events --------------------------------------------------------------

def test_every_answer_to_a_flag_has_a_sentence():
    assert _value('koth', 'flagResult', {'accepted': True, 'points': 5, 'flag_name': 'mail'}) == [
        'Accepted: mail, +5.', 'ok']
    assert _value('koth', 'flagResult', {'accepted': False, 'reason': 'duplicate'})[1] == 'warn'
    assert _value('koth', 'flagResult', {'accepted': False}) == ['This is not a flag of this game.', 'bad']


# Catches a line that names who held the host before: the state on the page may
# be newer than the event, and would then name the wrong team.
def test_events_name_the_team_and_nobody_else():
    state = examples.state()
    claim = {'team_id': 3, 'team_color': 'orange', 'box_id': 1, 'box_name': 'web01'}
    text = _value('koth', 'eventText', 'claim', claim, state)
    assert (text['team']['display_name'], text['text']) == ('Team 3', 'took web01')
    flag = {'team_id': 9, 'team_color': 'red', 'flag_name': 'mail', 'points': 5}
    text = _value('koth', 'eventText', 'flag', flag, None)
    assert (text['team']['display_name'], text['text']) == ('red', 'submitted mail, +5')


# ---- Names from other people -------------------------------------------------------

def test_names_are_text_everywhere():
    state = examples.state(long_names=True)
    state['boxes'][1]['claim_path'] = '/srv/claim'  # with a command of its own, which names the host
    team = {**examples.own_team(), 'display_name': examples.HOSTILE_NAME}
    event = {'team': team, 'text': examples.HOSTILE_NAME, 'time': '10:00:00'}
    for markup in (_hosts(state, team), render_view('koth', 'scoreView', state, team),
                   render_view('koth', 'claimView', state, None), render_view('koth', 'eventLine', event),
                   *(render_view('koth_manage', function, *args) for function, args in _manage_views(
                       examples.managed(long_names=True)))):
        assert '&lt;img' in markup and '<img' not in markup


def _manage_views(data):
    hostile = {'id': 1, 'display_name': examples.HOSTILE_NAME}
    return [('gameView', [{**data, 'game': {**data['game'], 'name': examples.HOSTILE_NAME}}]),
            ('flagsView', [data['flags'], [3]]), ('teamsView', [data['teams']]),
            ('newGameView', [[hostile], [hostile]])]


# ---- Manage page -------------------------------------------------------------------

def _game(status, **options):
    return render_view('koth_manage', 'gameView', examples.managed(status), options)


def _actions(markup):
    return re.findall(r'data-action="([^"]+)"', markup)


def test_each_state_of_a_game_offers_what_is_possible():
    assert _actions(_game('draft')) == ['deploy', 'delete']
    assert _actions(_game('deploying')) == ['force-reset']
    running = _game('active', secondsLeft=5047)
    assert _actions(running) == ['refresh-ips', 'redeploy', 'end']
    assert 'name="minutes" type="number" min="1" value="15"' in running
    assert re.findall(r'data-setting="([^"]+)" (checked)?', running) == [
        ('show_scoreboard', 'checked'), ('show_network_map', 'checked'), ('pause_other_deployments', '')]
    assert 'running 01:24:07 left, 3 teams, 5 hosts' in _words(running)
    assert 'data-setting' not in _game('draft') + _game('deploying')


# Catches a game that is called running while its hosts are still being made.
def test_a_deploy_is_not_called_running():
    for markup in (_game('deploying'), _game('draft', busy='deploying')):
        assert '<span class="warn">deploying</span>' in markup and 'running' not in _words(markup)


# Catches a deploy that the page waits for although nothing works on it.
def test_a_deploy_that_was_cut_off_says_so():
    words = _words(render_view('koth_manage', 'gameView', examples.managed('deploying', alive=False)))
    assert 'deploy cut off' in words and 'Nothing works on this deploy any more' in words
    assert 'deploy cut off' not in _words(_game('deploying'))


# Catches a game that looks current while the portal does not answer.
def test_a_game_that_is_not_current_says_when_it_was_seen():
    assert '5 hosts, last seen 21:14' in _words(_game('active', lastSeen='21:14')).replace(' ,', ',')
    assert 'last seen' not in _words(_game('active'))


def test_nothing_can_be_pressed_while_something_long_runs():
    markup = _game('active', busy='ending')
    assert '<span class="warn">ending</span>' in markup
    assert all('disabled' in tag for tag in re.findall(r'<button[^>]*>', markup))


def test_flag_values_and_tokens_are_hidden_until_asked_for():
    data = examples.managed()
    assert 'flag{example' not in render_view('koth_manage', 'flagsView', data['flags'])
    shown = render_view('koth_manage', 'flagsView', data['flags'], [2])
    assert 'flag{example-2}' in shown and 'flag{example-1}' not in shown
    assert 'example-token' not in render_view('koth_manage', 'teamsView', data['teams'])
    assert 'example-token-of-team-2' in render_view('koth_manage', 'teamsView', data['teams'], [2])


def test_forms_become_the_numbers_the_portal_wants():
    assert _value('koth_manage', 'flagChanges', {
        'name': ' mail ', 'value': ' x ', 'points': '2.5', 'box_id': '4'}) == {
            'name': 'mail', 'value': 'x', 'points': 2.5, 'box_id': 4}
    assert _value('koth_manage', 'flagChanges', {
        'name': 'mail', 'value': 'x', 'points': '5', 'box_id': ''})['box_id'] is None
    assert _value('koth_manage', 'scoringChanges', {
        'scan_interval_sec': '20', 'claim_mode': 'file', 'claim_port': '4000'}) == {
            'scan_interval_sec': 20, 'claim_mode': 'file', 'claim_port': 4000}
    values = {'name': 'g', 'deployment_group_name': 'Arena', 'entry_vlan_tag': '150',
              'internal_vlan_tag': '250', 'duration_minutes': ''}
    assert _value('koth_manage', 'newGame', values, [3, 4]) == {
        'name': 'g', 'deployment_group_name': 'Arena', 'entry_vlan_tag': 150, 'internal_vlan_tag': 250,
        'duration_minutes': None, 'team_group_ids': [3, 4]}


# Catches a browser that tidies the spaces in the name of a lab, which the
# catalog then does not know.
def test_a_lab_is_chosen_by_its_exact_name():
    markup = render_view('koth_manage', 'newGameView', [{'display_name': 'Arena  "Finals" '}], [])
    assert '<option value="Arena  &quot;Finals&quot; ">' in markup


def test_a_new_game_says_what_is_missing():
    assert 'No lab in the catalog has koth_mode: true' in render_view('koth_manage', 'newGameView', [], [])
    assert 'There are no groups yet' in render_view('koth_manage', 'newGameView', [], [])
