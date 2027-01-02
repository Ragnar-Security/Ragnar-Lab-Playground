"""What a game tells each viewer: players and spectators read the raw answers,
so these tests look at the answers and not at the page."""

import json
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import event

from app import create_app, koth_scorer
from app.koth_events import EventBus
from app.models import (
    KothBox, KothGame, KothTeam, StudentGroup, StudentGroupMember, User, VMRecord, db)
from app.routes.koth_admin import _materialize_koth_boxes
from app.template_manager import TemplateConfigError

GAME_KEYS = {'id', 'name', 'status', 'ends_at', 'scoring_iteration', 'scan_interval_sec',
             'claim_mode', 'claim_port', 'show_scoreboard', 'show_network_map'}
BOX_KEYS = {'id', 'name', 'owner_team_id', 'networks', 'addresses', 'masked', 'claim_path'}

# VLANs 150 and 250 of the default layout
CATALOG = {'deployment_groups': [{
    'display_name': 'Arena', 'koth_mode': True, 'templates': [
        {'name': 'web01', 'entry_point': True},
        {'name': 'mail', 'entry_point': True, 'mask_ip': True},
        {'name': 'files', 'koth_claim_file': 'C:\\hill\\claim'},
        {'name': 'vault', 'proxmox': {'mask_ip': True}},
        {'name': 'old'},
    ]}]}
# name: holder, networks of the record, addresses, claim file
BOXES = {
    'web01': ('red', 'entry,internal', ['172.17.0.1', '10.150.0.11', '10.150.1.11'], '/koth/claim'),
    'mail': ('red', 'entry', ['10.150.0.13'], '/koth/claim'),
    'files': ('blue', 'internal', ['10.150.1.12'], 'C:\\hill\\claim'),
    'vault': ('blue', 'internal', ['10.150.1.14'], '/srv/vault/claim'),
    'old': (None, None, [], '/koth/claim'),
}
SWITCHES = [(scores, hosts) for scores in (True, False) for hosts in (True, False)]
VIEWERS = ('red', 'blue', 'spectator', 'staff')


class Arena:
    """A running game, and a client for each viewer."""

    def __init__(self, app):
        self.app = app
        users = {name: User(login_id=name, password_hash='x', is_admin=name == 'staff')
                 for name in VIEWERS}
        groups = {name: StudentGroup(name=name, display_name=f'{name} team') for name in ('red', 'blue')}
        game = KothGame(name='g', deployment_group_name='Arena', entry_vlan_tag=150,
                        internal_vlan_tag=250, status='active', is_active=True, claim_mode='both',
                        box_ownership_score=11.25, port_open_score=7.75)
        db.session.add_all([*users.values(), *groups.values(), game])
        db.session.flush()
        teams = {name: KothTeam(game_id=game.id, student_group_id=group.id, color=name,
                                submission_token=f'token-of-{name}', display_name=group.display_name)
                 for name, group in groups.items()}
        db.session.add_all([*teams.values(), *(
            StudentGroupMember(group_id=group.id, user_id=users[name].id)
            for name, group in groups.items())])
        db.session.flush()
        for number, (name, (holder, networks, ips, claim_file)) in enumerate(BOXES.items()):
            record = VMRecord(vmid=4401 + number, vm_name=name, vm_type='qemu', node='node1',
                              template_name=f'Arena/{name}', student_name='g', koth_game_id=game.id,
                              networks=networks, expires_at=datetime.now() + timedelta(hours=1))
            db.session.add(record)
            db.session.flush()
            db.session.add(KothBox(
                game_id=game.id, vm_record_id=record.id, name=name, ips=ips, claim_file_path=claim_file,
                services=[{'name': 'telnet', 'port': 2323, 'status': 'closed'}],
                position={'x': 377, 'y': 1}, owner_team_id=teams[holder].id if holder else None))
        db.session.commit()
        self.game_id = game.id
        self.team_ids = {name: team.id for name, team in teams.items()}
        self.clients = {name: self._client(user) for name, user in users.items()}

    def _client(self, user):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session['user_id'], session['session_version'] = user.id, user.session_version
        return client

    def set(self, **values):
        db.session.query(KothGame).filter_by(id=self.game_id).update(values)
        db.session.commit()

    def switch(self, scores, hosts):
        answer = self.clients['staff'].patch(f'/koth/api/games/{self.game_id}', json={
            'show_scoreboard': scores, 'show_network_map': hosts})
        assert answer.status_code == 200, answer.data

    def state(self, viewer):
        return self.clients[viewer].get('/koth/api/state').get_json()

    def streams(self):
        streams = {name: client.get('/koth/api/stream', buffered=False)
                   for name, client in self.clients.items()}
        for stream in streams.values():
            assert next(stream.response) == b'retry: 5000\n\n'
        return streams


def _next_scan(stream):
    kind, _, body = next(stream.response).decode().partition('\n')
    assert kind == 'event: scan'
    return json.loads(body.removeprefix('data: '))


@pytest.fixture
def arena(monkeypatch):
    monkeypatch.setattr(koth_scorer, 'event_bus', EventBus())
    monkeypatch.setattr(koth_scorer, 'load_template_config', lambda: CATALOG)
    monkeypatch.setattr(koth_scorer, '_poll_claims', lambda game, boxes: 0)
    monkeypatch.setattr(koth_scorer, '_probe_services', lambda boxes: None)
    monkeypatch.setattr(koth_scorer, '_maybe_refresh_ips', lambda game, boxes: boxes)
    koth_scorer._open_addresses.clear()
    app = create_app(testing=True)
    with app.app_context():
        db.create_all()
        yield Arena(app)
        db.session.remove()
        db.drop_all()
    koth_scorer._open_addresses.clear()


# ---- One view, however it is asked for ---------------------------------------

def _check_contract(state):
    assert set(state) == {'game', 'teams', 'scores', 'networks', 'boxes', 'hidden'}
    assert set(state['game']) == GAME_KEYS
    assert set(state['hidden']) == {'scoreboard', 'network_map'}
    assert all(set(team) == {'id', 'color', 'display_name'} for team in state['teams'])
    assert all(set(network) == {'key', 'name', 'subnet'} for network in state['networks'])
    assert all(set(box) == BOX_KEYS for box in state['boxes'])


# Catches a stream that says more than the state request, for any viewer, with
# any setting, and for a tab that was open before the setting changed.
def test_the_stream_says_exactly_what_the_state_says(arena):
    streams = arena.streams()
    try:
        for scores, hosts in SWITCHES + SWITCHES[:1]:
            arena.switch(scores, hosts)
            koth_scorer.run_tick(arena.game_id)
            for viewer, stream in streams.items():
                state = arena.state(viewer)
                assert _next_scan(stream) == state, (viewer, scores, hosts)
                _check_contract(state)
                sees_all = viewer == 'staff'
                assert state['hidden'] == {'scoreboard': not (scores or sees_all),
                                           'network_map': not (hosts or sees_all)}
                assert (state['game']['show_scoreboard'], state['game']['show_network_map']) == (scores, hosts)
    finally:
        for stream in streams.values():
            stream.close()


# Catches a frame that was made before staff hid the hosts and sent after it.
def test_hiding_also_covers_a_frame_that_is_already_waiting(arena):
    streams = arena.streams()
    try:
        koth_scorer.run_tick(arena.game_id)
        arena.switch(False, False)
        for viewer, stream in streams.items():
            assert _next_scan(stream) == arena.state(viewer)
    finally:
        for stream in streams.values():
            stream.close()


# Catches values coming back that the page does not need and a player could use.
@pytest.mark.parametrize('viewer', VIEWERS)
def test_nothing_else_about_the_game_is_sent(arena, viewer):
    text = json.dumps(arena.state(viewer))
    for value in ('telnet', '2323', '11.25', '7.75', '377', '4401', 'Arena', 'node1', 'token-of',
                  '172.17.0.1', 'vlan', 'student_group', 'vm_record', 'cooldown'):
        assert value not in text, value


# ---- Hosts shown ---------------------------------------------------------------

@pytest.mark.parametrize('viewer', ['red', 'blue', 'spectator'])
def test_shown_hosts_have_their_networks_and_addresses(arena, viewer):
    state = arena.state(viewer)
    assert state['networks'] == [
        {'key': 'entry', 'name': 'external', 'subnet': '10.150.0.0/24'},
        {'key': 'internal', 'name': 'internal', 'subnet': '10.150.1.0/24'}]
    boxes = {box['name']: box for box in state['boxes']}
    assert list(boxes) == list(BOXES)
    assert boxes['web01']['networks'] == ['entry', 'internal']
    assert boxes['web01']['addresses'] == {'entry': '10.150.0.11', 'internal': '10.150.1.11'}
    assert boxes['files']['networks'] == ['internal']
    # From before the portal recorded networks: not known, and not guessed.
    assert (boxes['old']['networks'], boxes['old']['addresses'], boxes['old']['masked']) == (None, {}, False)


def test_a_network_without_a_host_is_not_named(arena):
    VMRecord.query.filter(VMRecord.networks != 'entry').update({'networks': 'entry'})
    db.session.commit()
    assert [network['key'] for network in arena.state('red')['networks']] == ['entry']


def test_a_vlan_outside_of_the_layout_has_no_addresses(arena):
    arena.set(entry_vlan_tag=3999)
    state = arena.state('red')
    assert state['networks'][0] == {'key': 'entry', 'name': 'external', 'subnet': None}
    assert state['boxes'][0]['addresses'] == {'internal': '10.150.1.11'}


def test_networks_cost_one_query_for_all_hosts(arena):
    seen = []

    def count(connection, cursor, statement, *_):
        if 'vm_records.networks' in statement:
            seen.append(statement)

    event.listen(db.engine, 'before_cursor_execute', count)
    try:
        arena.state('red')
    finally:
        event.remove(db.engine, 'before_cursor_execute', count)
    assert len(seen) == 1


# ---- Hosts hidden --------------------------------------------------------------

@pytest.mark.parametrize('viewer, held', [
    ('red', {'web01', 'mail'}), ('blue', {'files', 'vault'}), ('spectator', set())])
def test_hidden_hosts_are_not_in_the_answer(arena, viewer, held):
    arena.switch(True, False)
    state = arena.state(viewer)
    assert {box['name'] for box in state['boxes']} == held
    text = json.dumps(state)
    for name, (_holder, _networks, ips, claim_file) in BOXES.items():
        if name not in held:
            assert name not in text
            assert not any(ip in text for ip in ips)
            own_files = {BOXES[own][3] for own in held}
            assert claim_file in own_files or json.dumps(claim_file)[1:-1] not in text
    assert '/24' not in text and all(network['subnet'] is None for network in state['networks'])


# Catches a hidden map that tells a team which networks there are, or where its
# own host leads, before one of its hosts has an address there.
def test_hidden_hosts_name_only_networks_with_an_address_of_the_team(arena):
    arena.switch(True, False)
    assert [network['key'] for network in arena.state('red')['networks']] == ['entry', 'internal']
    KothBox.query.filter_by(name='web01').update({'ips': ['10.150.0.11']})
    db.session.commit()
    state = arena.state('red')
    assert [network['key'] for network in state['networks']] == ['entry']
    assert [box['networks'] for box in state['boxes']] == [['entry'], []]
    KothBox.query.filter_by(name='web01').update({'ips': []})
    db.session.commit()
    state = arena.state('red')
    assert state['networks'] == []
    assert state['boxes'][0]['addresses'] == {} and state['boxes'][0]['networks'] == []


def test_a_hidden_scoreboard_has_only_the_own_team(arena):
    arena.switch(False, True)
    assert set(arena.state('red')['scores']) == {str(arena.team_ids['red'])}
    assert arena.state('spectator')['scores'] == {}
    assert len(arena.state('staff')['scores']) == 2


# ---- Masked addresses ------------------------------------------------------------

# Catches the address of a mask_ip machine in any answer a player can read, also
# for the team that holds it and when the flag stands in the proxmox block.
@pytest.mark.parametrize('hosts', [True, False])
def test_masked_addresses_go_to_staff_only(arena, hosts):
    arena.switch(True, hosts)
    for viewer in ('red', 'blue', 'spectator'):
        state = arena.state(viewer)
        assert '10.150.0.13' not in json.dumps(state) and '10.150.1.14' not in json.dumps(state)
        for box in state['boxes']:
            assert box['masked'] == (box['name'] in ('mail', 'vault'))
            assert not (box['masked'] and box['addresses'])
    staff = {box['name']: box for box in arena.state('staff')['boxes']}
    assert staff['mail']['addresses'] == {'entry': '10.150.0.13'}
    assert not any(box['masked'] for box in staff.values())


def test_addresses_stay_hidden_while_the_catalog_cannot_be_read(arena, monkeypatch):
    def broken():
        raise TemplateConfigError('broken')

    monkeypatch.setattr(koth_scorer, 'load_template_config', broken)
    assert all(box['masked'] and not box['addresses'] for box in arena.state('red')['boxes'])
    monkeypatch.setattr(koth_scorer, 'load_template_config', lambda: CATALOG)
    assert arena.state('red')['boxes'][0]['addresses']


def test_the_catalog_is_read_once_per_game(arena, monkeypatch):
    reads = []
    monkeypatch.setattr(koth_scorer, 'load_template_config', lambda: reads.append(1) or CATALOG)
    for _ in range(3):
        arena.state('red')
        koth_scorer.run_tick(arena.game_id)
    assert len(reads) == 1
    koth_scorer.forget_game(arena.game_id)
    arena.state('red')
    assert len(reads) == 2


# ---- Claiming and tokens ---------------------------------------------------------

@pytest.mark.parametrize('mode, sent', [('file', True), ('both', True), ('beacon', False)])
def test_claim_files_are_sent_when_they_count(arena, mode, sent):
    arena.set(claim_mode=mode)
    paths = [box['claim_path'] for box in arena.state('red')['boxes']]
    assert paths == ([box[3] for box in BOXES.values()] if sent else [None] * len(BOXES))


# Catches a claim command that names another file than the one the portal reads.
def test_a_host_has_the_file_of_the_catalog_or_the_usual_one(arena):
    game = db.session.get(KothGame, arena.game_id)
    records = VMRecord.query.filter_by(koth_game_id=arena.game_id).all()
    _materialize_koth_boxes(game, CATALOG['deployment_groups'][0], records, reuse_existing=True)
    db.session.commit()
    paths = {box['name']: box['claim_path'] for box in arena.state('red')['boxes']}
    assert paths['files'] == 'C:\\hill\\claim'
    assert paths['web01'] == paths['vault'] == '/koth/claim'


def test_a_token_goes_to_its_own_team_only(arena):
    for viewer, token in (('red', 'token-of-red'), ('blue', 'token-of-blue')):
        answer = arena.clients[viewer].get('/koth/api/my-team')
        assert answer.get_json()['team']['submission_token'] == token
        assert answer.get_data(as_text=True).count('token-of-') == 1
    for viewer in ('spectator', 'staff'):
        answer = arena.clients[viewer].get('/koth/api/my-team')
        assert (answer.status_code, answer.get_json()) == (200, {'team': None})


# ---- Who may open the pages ------------------------------------------------------

def test_the_pages_of_a_game(arena):
    for viewer in VIEWERS:
        page = arena.clients[viewer].get('/koth')
        assert page.status_code == 200
        assert ('/admin/koth' in page.get_data(as_text=True)) == (viewer == 'staff')
        assert arena.clients[viewer].get('/admin/koth').status_code == (200 if viewer == 'staff' else 403)
    nobody = arena.app.test_client()
    for path in ('/koth', '/admin/koth'):
        assert nobody.get(path).headers['Location'].endswith(f'/?next={path}')


@pytest.mark.parametrize('mode, words', [
    ('headscale', 'through the vpn'), ('external', 'through the vpn'), ('none', 'from your network')])
def test_the_page_knows_how_players_get_in(arena, mode, words):
    with patch.dict(arena.app.config, VPN_MODE=mode):
        assert f'data-access="{words}"' in arena.clients['red'].get('/koth').get_data(as_text=True)
