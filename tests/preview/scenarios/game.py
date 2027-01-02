"""Games in every state, to look at the pages of King of the Hill.

/koth and /admin/koth show the game that seed.py puts into the database and
live_game.py plays. With
?game=<name> they show an example instead: /koth?game=hidden, or
/admin/koth?game=draft. Nothing can be changed there.
"""

import importlib
import json
import time
from urllib.parse import parse_qs, urlsplit

from flask import Response, jsonify, request

from app.auth import get_authenticated_user
from app.routes.koth_player import PING
from tests import koth_examples as examples

# Name in the address: options of koth_examples.state(). None: no game runs.
STATES = {
    'none': None,
    'one-network': {'networks': 1},
    'two-networks': {},
    'four-networks': {'networks': 4},
    'six-networks': {'networks': 6},
    'two-teams': {'team_count': 2, 'long_names': True},
    'three-teams': {'long_names': True},
    'twelve-teams': {'team_count': 12, 'long_names': True},
    'hidden': {'hosts': False, 'scores': False, 'team_id': 3},
    'hidden-own-host': {'hosts': False, 'scores': False},
    'watching': {'hosts': False, 'scores': False, 'team_id': None},
    'redeploying': {'status': 'deploying'},
    'no-limit': {'minutes': None, 'claim_mode': 'file'},
    'ends-soon': {'minutes': 4, 'claim_mode': 'beacon'},
    'unknown-networks': {},
}
# The same for koth_examples.managed()
GAMES = {
    'none': None,
    'draft': {'status': 'draft'},
    'deploying': {'status': 'deploying'},
    'cut-off': {'status': 'deploying', 'alive': False},
    'running': {},
    'no-flags': {'flags': False, 'minutes': None},
    'two-teams': {'team_count': 2, 'long_names': True},
    'twelve-teams': {'team_count': 12, 'long_names': True},
}


def register(app):
    # The layout in which the VLANs of seed.py have the addresses of seed.py.
    # Imported by name, because app.config is also a class of the package.
    importlib.import_module('app.config').VLAN_BANDS = (
        'entry:1101-1199:1100:0 internal:2101-2199:2100:1 '
        'group-entry:1501-1599:1500:2 group-internal:2501-2599:2500:3 '
        'game-entry:1901-1901:1711:0 game-internal:2901-2901:2710:0')

    @app.before_request
    def answer_with_example():
        page = urlsplit(request.headers.get('Referer', ''))
        name = parse_qs(page.query).get('game', [None])[0]
        if name is None or not request.path.startswith('/koth/api/'):
            return None
        if get_authenticated_user() is None:
            return jsonify({'error': 'Authentication required'}), 401
        if request.method != 'GET':
            return jsonify({'error': 'This is an example. Nothing was changed.'}), 409
        if request.path == '/koth/api/games/current':
            options = GAMES[name]
            return jsonify({'game': None} if options is None else examples.managed(**options))
        return _player_answer(request.path, name)


def _player_answer(path, name):
    options = STATES[name]
    if path == '/koth/api/stream':
        return Response(_events(name, options), mimetype='text/event-stream')
    if path == '/koth/api/my-team':
        has_team = options is not None and name != 'watching'
        team = examples.own_team(long_names=options.get('long_names', False)) if has_team else None
        return jsonify({'team': team})
    if options is None:
        return '', 204
    return jsonify(_state(name, options))


def _state(name, options):
    state = examples.state(**options)
    if name == 'unknown-networks':
        for box in state['boxes'][1:3]:
            box['networks'] = None
        state['boxes'][1]['addresses'] = {}
        state['boxes'][3]['masked'], state['boxes'][3]['addresses'] = True, {}
        state['boxes'][3]['claim_path'] = '/srv/vault/claim'
    return state


def _events(name, options):
    yield f'retry: 5000\n{PING}'
    if options is not None and options.get('hosts', True) and 'status' not in options:
        state = _state(name, options)
        box = state['boxes'][0]
        for kind, event in (
                ('claim', {'team_id': 2, 'team_color': 'green', 'box_id': 99, 'box_name': 'dc01'}),
                ('flag', {'team_id': 2, 'team_color': 'green', 'flag_name': 'first steps', 'points': 5}),
                ('claim', {'team_id': 2, 'team_color': 'green', 'box_id': box['id'],
                           'box_name': box['name']})):
            yield f'event: {kind}\ndata: {json.dumps(event)}\n\n'
    while True:
        time.sleep(15)
        yield PING
