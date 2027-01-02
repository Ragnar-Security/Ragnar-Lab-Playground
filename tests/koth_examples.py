"""Games to look at and to test the pages with, for any number of networks and
teams: what /koth/api/state and /koth/api/games/current answer.

The state goes through the portal's own state_view(), so an example never has a
value that a viewer would not get."""

from datetime import datetime, timedelta

from app.config import KOTH_TEAM_COLORS
from app.koth_scorer import Audience, state_view

# From the outside to the inside. The portal has the first two; the map draws
# whatever the portal sends.
NETWORKS = (('entry', 'external'), ('internal', 'internal'), ('core', 'core'), ('plant', 'plant'),
            ('lab', 'lab'), ('vault', 'vault'))
HOSTS = (('web01', 'mail', 'shop'), ('files', 'build'), ('db01', 'dc01'), ('pump', 'valve'),
         ('scope', 'bench'), ('safe', 'keys'))
LONG_NAME = 'Team-With-A-Name-That-Has-No-Space-And-Goes-On-And-On-0123456789'
HOSTILE_NAME = '<img src=x onerror="document.title=\'broken\'"> & "Co"'


def _ends_at(minutes):
    return minutes and (datetime.now() + timedelta(minutes=minutes)).astimezone().isoformat()


def teams(count=3, *, long_names=False):
    """Team 1 is the viewer's."""
    names = [f'Team {number}' for number in range(1, count + 1)]
    if long_names:
        names[:2] = [LONG_NAME, HOSTILE_NAME]
    return [{'id': number, 'color': color, 'display_name': name}
            for number, (color, name) in enumerate(zip(KOTH_TEAM_COLORS[1:], names), 1)]


def payload(networks=2, team_count=3, *, long_names=False, minutes=84, claim_mode='both', **game):
    """A running game as build_state_payload() returns it. The first hosts of a
    network lead to the next one; the last host is held by nobody. There are no
    hosts while the game has another status than active."""
    boxes = []
    for index in range(networks):
        for number, name in enumerate(HOSTS[index]):
            on = [index] + ([index + 1] if number < 2 and index + 1 < networks else [])
            boxes.append({
                'id': len(boxes) + 1, 'machine': name, 'name': name,
                'owner_team_id': len(boxes) % team_count + 1,
                'networks': [NETWORKS[one][0] for one in on],
                'addresses': {NETWORKS[one][0]: f'10.{90 + one}.0.{11 + number}' for one in on},
                'claim_path': None if claim_mode == 'beacon' else '/koth/claim'})
    boxes[-1]['owner_team_id'] = None
    if long_names:
        boxes[0]['name'] = f'host-{LONG_NAME}'
        boxes[1]['name'] = HOSTILE_NAME
    if game.get('status', 'active') != 'active':
        boxes = []
    return {
        'arena': 0, 'lab': 'Arena',
        'game': {'id': 1, 'name': 'Friday Game', 'status': 'active', 'ends_at': _ends_at(minutes),
                 'scoring_iteration': 180, 'scan_interval_sec': 12, 'claim_mode': claim_mode,
                 'claim_port': 31337, **game},
        'teams': teams(team_count, long_names=long_names),
        'scores': {number: round(150 - 17.5 * number, 1) for number in range(1, team_count + 1)},
        'networks': [{'key': key, 'name': name, 'subnet': f'10.{90 + index}.0.0/24'}
                     for index, (key, name) in enumerate(NETWORKS[:networks])],
        'boxes': boxes,
    }


def state(networks=2, team_count=3, *, scores=True, hosts=True, team_id=1, is_staff=False, **options):
    """What a viewer of that game gets. `scores` and `hosts` are the switches."""
    whole = payload(networks, team_count, **options)
    return state_view(whole, Audience.of(is_staff, team_id, scores, hosts),
                      frozenset(box['machine'] for box in whole['boxes']))


def own_team(**options):
    return {**teams(**options)[0], 'submission_token': 'example-token-0123456789-abcdefghijklmnop'}


def managed(status='active', team_count=3, *, long_names=False, minutes=84, flags=True, alive=True):
    """What staff get of their current game. `alive` is for a game that is being
    deployed: whether something still works on it."""
    running = status == 'active'
    hosts = [name for names in HOSTS[:2] for name in names] if running else []
    if hosts and long_names:
        hosts[0] = f'host-{LONG_NAME}'
    boxes = [{'id': number, 'name': name} for number, name in enumerate(hosts, 1)]
    names = [(f'flag {LONG_NAME}', 'first steps', HOSTILE_NAME) if long_names
             else ('mail spool', 'first steps', 'build secret')][0]
    return {
        'game': {
            'id': 1, 'name': f'Game {LONG_NAME}' if long_names else 'Friday Game',
            'deployment_group_name': 'Arena', 'entry_vlan_tag': 1901, 'internal_vlan_tag': 2901,
            'status': status, 'is_active': running, 'pause_other_deployments': False,
            'show_scoreboard': True, 'show_network_map': True, 'scan_interval_sec': 12,
            'claim_mode': 'both', 'claim_port': 31337, 'scoring_iteration': 180 if running else 0,
            'duration_minutes': minutes and 120, 'ends_at': _ends_at(minutes) if running else None},
        'teams': [{**team, 'submission_token': f'example-token-of-team-{team["id"]}-abcdefghijklm'}
                  for team in teams(team_count, long_names=long_names)],
        'flags': [{'id': number, 'name': name, 'value': f'flag{{example-{number}}}',
                   'points': 5 * number, 'submission_count_limit': 1,
                   'box_id': 1 if boxes and number == 1 else None,
                   'box_name': hosts[0] if boxes and number == 1 else None}
                  for number, name in enumerate(names if flags else (), 1)],
        'boxes': boxes,
        'deploy_is_alive': status == 'deploying' and alive,
    }
