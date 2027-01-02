"""What a game tells each viewer: players and spectators read the raw answers,
so these tests look at the answers and not at the page."""

import io
import json
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
import yaml
from sqlalchemy import event

from app import access_changes, create_app, koth_scorer
from app.koth_events import EventBus
from app.models import (
    KothBox, KothGame, KothTeam, StudentGroup, StudentGroupMember, User, VMRecord, db)
from app.routes import koth_admin, koth_player
from app.routes.koth_admin import _materialize_koth_boxes
from app.routes.utils import VM_UNKNOWN
from app.routes.vm_creation import DeployFailed

GAME_KEYS = {'id', 'name', 'status', 'ends_at', 'scoring_iteration', 'scan_interval_sec',
             'claim_mode', 'claim_port', 'show_scoreboard', 'show_network_map'}
BOX_KEYS = {'id', 'name', 'owner_team_id', 'networks', 'addresses', 'masked', 'claim_path'}

# VLANs 150 and 250 of the default layout
CATALOG = {'deployment_groups': [{
    'display_name': 'Arena', 'koth_mode': True, 'templates': [
        {'name': 'web01', 'entry_point': True},
        {'name': 'mail', 'entry_point': True, 'mask_ip': True},
        {'name': 'files', 'koth_claim_file': 'C:\\hill\\claim'},
        {'name': 'vault', 'proxmox': {'name': 'vault-clone', 'mask_ip': True}},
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
            # A record has the name of the clone.
            clone = 'vault-clone' if name == 'vault' else name
            record = VMRecord(vmid=4401 + number, vm_name=name, vm_type='qemu', node='node1',
                              template_name=f'Arena/{clone}', student_name='g', koth_game_id=game.id,
                              ip_address=ips[-1] if ips else None, networks=networks,
                              expires_at=datetime.now() + timedelta(hours=1))
            db.session.add(record)
            db.session.flush()
            db.session.add(KothBox(
                game_id=game.id, vm_record_id=record.id, name=name, ips=ips, claim_file_path=claim_file,
                services=[{'name': 'telnet', 'port': 2323, 'status': 'closed'}],
                position={'x': 377, 'y': 1}, owner_team_id=teams[holder].id if holder else None))
        db.session.commit()
        self.game_id = game.id
        self.team_ids = {name: team.id for name, team in teams.items()}
        self.user_ids = {name: user.id for name, user in users.items()}
        self.group_ids = {name: group.id for name, group in groups.items()}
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
            assert next(stream.response).startswith(b'retry: 5000\nevent: ping\n')
        return streams


def _next(stream):
    """(kind, data) of the next frame, which is a ping when there is no news."""
    kind, _, body = next(stream.response).decode().partition('\n')
    return kind.removeprefix('event: '), json.loads(body.strip().removeprefix('data: ') or 'null')


def _next_scan(stream):
    kind, data = _next(stream)
    assert kind == 'scan'
    return data


@pytest.fixture
def catalog(monkeypatch, tmp_path):
    """The file with the lab catalog."""
    path = tmp_path / 'templates.yaml'
    path.write_text(yaml.safe_dump(CATALOG), encoding='utf-8')
    monkeypatch.setattr('app.template_manager.TEMPLATES_FILE', str(path))
    return path


@pytest.fixture
def arena(monkeypatch, catalog):
    monkeypatch.setattr(koth_scorer, 'event_bus', EventBus())
    # An open stream without news answers soon, instead of after 15 seconds.
    monkeypatch.setattr(koth_player, 'STREAM_KEEPALIVE_SEC', 0.05)
    monkeypatch.setattr(koth_scorer, '_poll_claims', lambda game, boxes: 0)
    monkeypatch.setattr(koth_scorer, '_probe_services', lambda boxes: None)
    monkeypatch.setattr(koth_scorer, '_maybe_refresh_ips', lambda game, boxes: boxes)
    app = create_app(testing=True)
    with app.app_context():
        db.create_all()
        yield Arena(app)
        db.session.remove()
        db.drop_all()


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


# Catches a hidden map that shows the way inside: that a host of the team is on
# two networks, or a network on which none of its hosts has an address.
@pytest.mark.parametrize('ips, network', [
    (['10.150.0.11', '10.150.1.11'], ['entry']), (['10.150.0.11'], ['entry']),
    (['10.150.1.11'], ['internal']), ([], [])])
def test_hidden_hosts_lead_nowhere(arena, ips, network):
    arena.switch(True, False)
    KothBox.query.filter_by(name='web01').update({'ips': ips})
    db.session.commit()
    state = arena.state('red')
    assert [one['key'] for one in state['networks']] == network
    assert [box['networks'] for box in state['boxes']] == [network, []]
    # The team holds the host, so it still learns every address of it.
    assert list(state['boxes'][0]['addresses'].values()) == ips


# Catches an address that puts a host on a network its machine has no card on.
@pytest.mark.parametrize('hosts', [True, False])
def test_an_address_alone_never_names_a_network(arena, hosts):
    arena.switch(True, hosts)
    VMRecord.query.filter_by(vm_name='web01').update({'networks': 'internal'})
    VMRecord.query.filter_by(vm_name='mail').update({'networks': 'internal'})
    VMRecord.query.filter_by(vm_name='old').update({'networks': None})
    KothBox.query.filter_by(name='web01').update({'ips': ['10.150.0.11']})
    KothBox.query.filter_by(name='old').update(
        {'ips': ['10.150.0.15'], 'owner_team_id': arena.team_ids['red']})
    db.session.commit()
    for viewer in ('red', 'staff'):
        state = arena.state(viewer)
        boxes = {box['name']: box for box in state['boxes']}
        assert 'entry' not in json.dumps([state['networks'], state['boxes']])
        assert boxes['web01']['addresses'] == {}
        assert (boxes['old']['networks'], boxes['old']['addresses']) == (None, {'unknown': '10.150.0.15'})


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


def _details(arena, viewer, vmid, address):
    """What /api/vms/<vmid> answers about a machine that has `address`."""
    with patch('app.routes.vm_listing._RenderBackends.observe',
               return_value=(None, VM_UNKNOWN, 'running', [address], None)):
        answer = arena.clients[viewer].get(f'/api/vms/{vmid}')
    assert answer.status_code == 200, answer.data
    return answer


# Catches a second way to the address: the details of a machine, also when the
# flag stands in the proxmox block and the clone has another name.
@pytest.mark.parametrize('name, is_masked', [('web01', False), ('mail', True), ('vault', True)])
def test_the_details_of_a_machine_hide_what_the_game_hides(arena, name, is_masked):
    vmid, address = 4401 + list(BOXES).index(name), BOXES[name][2][-1]
    for viewer in ('red', 'blue'):
        text = _details(arena, viewer, vmid, address).get_data(as_text=True)
        assert (address in text) != is_masked
        assert not is_masked or address.rpartition('.')[0] not in text
    assert address in _details(arena, 'staff', vmid, address).get_data(as_text=True)


def _write_entries(path, *entries):
    group = CATALOG['deployment_groups'][0]
    path.write_text(yaml.safe_dump({'deployment_groups': [{**group, 'templates': entries}]}),
                    encoding='utf-8')


def _is_hidden_everywhere(arena, name):
    vmid, address = 4401 + list(BOXES).index(name), BOXES[name][2][-1]
    koth_scorer.run_tick(arena.game_id)
    streams = arena.streams()
    try:
        koth_scorer.run_tick(arena.game_id)
        for state in (arena.state('red'), _next_scan(streams['red'])):
            box = next(box for box in state['boxes'] if box['name'] == name)
            assert box['masked'] and box['addresses'] == {}
    finally:
        for stream in streams.values():
            stream.close()
    assert address not in _details(arena, 'red', vmid, address).get_data(as_text=True)


# Catches a machine that is taken for another one, because the catalog has given
# the name of its clone to an open entry since.
def test_a_machine_stays_hidden_when_its_clone_name_is_given_away(arena, catalog):
    _write_entries(catalog, {'name': 'vault', 'proxmox': {'name': 'vault-new', 'mask_ip': True}},
                   {'name': 'spare', 'proxmox': {'name': 'vault-clone'}})
    _is_hidden_everywhere(arena, 'vault')


# Catches an entry whose broken proxmox block is passed over, with its mask_ip.
@pytest.mark.parametrize('block', ['vault-clone', ['vault-clone'], 7, False])
def test_a_machine_with_a_broken_entry_is_hidden(arena, catalog, block):
    _write_entries(catalog, {'name': 'vault', 'proxmox': block})
    _is_hidden_everywhere(arena, 'vault')


# Catches an address of a machine that the portal cannot tell the entry of.
def test_a_machine_without_a_host_is_hidden(arena):
    KothBox.query.filter_by(name='web01').delete()
    db.session.commit()
    assert '10.150.0.11' not in _details(arena, 'red', 4401, '10.150.0.11').get_data(as_text=True)


def _mask_web01(path):
    templates = [{**CATALOG['deployment_groups'][0]['templates'][0], 'mask_ip': True}]
    path.write_text(yaml.safe_dump({'deployment_groups': [
        {**CATALOG['deployment_groups'][0], 'templates': templates}]}), encoding='utf-8')


# Catches an address that stays open because it was open when the game began: in
# a new answer, in a tick, and in a frame that was made before the change.
@pytest.mark.parametrize('change', [
    _mask_web01,
    lambda path: path.write_text('deployment_groups: []', encoding='utf-8'),
    lambda path: path.write_text('deployment_groups: [', encoding='utf-8'),
    lambda path: path.unlink(),
], ids=['masked', 'machine gone', 'broken', 'file gone'])
def test_a_changed_catalog_hides_addresses_at_once(arena, catalog, change):
    assert '10.150.0.11' in json.dumps(arena.state('red'))
    before = catalog.read_text(encoding='utf-8')
    streams = arena.streams()
    try:
        koth_scorer.run_tick(arena.game_id)
        change(catalog)
        state = arena.state('red')
        assert state['boxes'][0]['masked'] and '10.150.0.11' not in json.dumps(state)
        assert _next_scan(streams['red']) == state
        koth_scorer.run_tick(arena.game_id)
        assert _next_scan(streams['red'])['boxes'][0]['addresses'] == {}
        assert '10.150.0.11' not in _details(arena, 'red', 4401, '10.150.0.11').get_data(as_text=True)
        catalog.write_text(before + '\n', encoding='utf-8')
        assert arena.state('red')['boxes'][0]['addresses']
    finally:
        for stream in streams.values():
            stream.close()


def test_the_catalog_is_read_again_only_when_it_has_changed(arena, catalog):
    from app import template_manager
    with patch.object(template_manager, 'load_template_config',
                      wraps=template_manager.load_template_config) as load:
        for _ in range(3):
            arena.state('red')
            koth_scorer.run_tick(arena.game_id)
        assert load.call_count <= 1
        catalog.write_text(yaml.safe_dump(CATALOG) + '\n', encoding='utf-8')
        load.reset_mock()
        arena.state('red')
        arena.state('blue')
        assert load.call_count == 1


# ---- A viewer whose access changes ----------------------------------------------

def _yaml_import(client, groups):
    def form(**fields):
        return {'file': (io.BytesIO(yaml.safe_dump({'groups': groups}).encode()), 'groups.yaml'), **fields}

    plan = client.post('/admin/groups/yaml/preview', data=form()).get_json()
    assert not plan['errors'], plan
    return client.post('/admin/groups/yaml/apply', data=form(plan_token=plan['plan_token']))


def _leave(arena):
    return arena.clients['staff'].delete(
        f"/admin/groups/{arena.group_ids['red']}/members/{arena.user_ids['red']}?confirm_revoke=1")


# Catches an open stream that goes on under the old team, for as long as the
# next look at the clock takes: with the scan that is already waiting too.
def test_an_open_stream_leaves_the_old_team_at_once(arena):
    arena.switch(False, False)
    streams = arena.streams()
    try:
        koth_scorer.run_tick(arena.game_id)
        assert _leave(arena).status_code == 200
        assert _next(streams['red']) == ('team', {})
        scan = _next_scan(streams['red'])
        assert scan == arena.state('red')
        assert scan['boxes'] == [] and scan['scores'] == {}
        # The others do not hear of it.
        assert _next_scan(streams['blue']) == arena.state('blue')
    finally:
        for stream in streams.values():
            stream.close()


# Catches a slow reader that gets the rest of a batch under the old team.
def test_each_frame_of_a_batch_is_checked(arena):
    arena.switch(False, False)
    streams = arena.streams()
    claim = {'game_id': arena.game_id, 'team_id': arena.team_ids['red'], 'team_color': 'red',
             'box_id': 1, 'box_name': 'web01'}
    try:
        koth_scorer.event_bus.publish('claim', claim)
        koth_scorer.event_bus.publish('claim', claim)
        assert _next(streams['red'])[0] == 'claim'
        assert _leave(arena).status_code == 200
        assert [_next(streams['red'])[0] for _ in range(3)] == ['team', 'ping', 'ping']
    finally:
        for stream in streams.values():
            stream.close()


def test_an_open_stream_loses_the_role_and_the_account_at_once(arena):
    arena.switch(False, False)
    streams = arena.streams()
    put = arena.clients['staff'].put
    try:
        koth_scorer.run_tick(arena.game_id)
        assert put(f"/admin/students/{arena.user_ids['red']}", json={'disabled': True}).status_code == 200
        assert list(streams['red'].response) == []
        # The last act of somebody who is staff
        assert put(f"/admin/students/{arena.user_ids['staff']}", json={'is_admin': False}).status_code == 200
        assert _next_scan(streams['staff']) == arena.state('staff')
        assert arena.state('staff')['boxes'] == []
    finally:
        for stream in streams.values():
            stream.close()


# Catches a frame that was chosen for the old role while the stream waited for
# the settings of the game.
def test_a_change_while_a_frame_is_chosen_counts(arena):
    arena.switch(False, False)
    streams = arena.streams()
    read_policy = koth_player._stream_policy
    demoted = []

    def read_slowly(app, game_id):
        policy = read_policy(app, game_id)
        if not demoted:
            demoted.append(arena.clients['staff'].put(
                f"/admin/students/{arena.user_ids['staff']}", json={'is_admin': False}))
        return policy

    try:
        koth_scorer.run_tick(arena.game_id)
        with patch.object(koth_player, '_stream_policy', read_slowly):
            scan = _next_scan(streams['staff'])
        assert demoted[0].status_code == 200
        assert scan == arena.state('staff') and scan['boxes'] == []
    finally:
        for stream in streams.values():
            stream.close()


def test_a_new_token_is_announced_to_its_team_and_not_sent(arena):
    streams = arena.streams()
    try:
        answer = arena.clients['staff'].post(
            f"/koth/api/games/{arena.game_id}/teams/{arena.team_ids['red']}/rotate-token")
        token = answer.get_json()['team']['submission_token']
        frame = next(streams['red'].response)
        assert frame == b'event: team\ndata: {}\n\n' and token.encode() not in frame
        assert _next(streams['blue'])[0] == 'ping'
        assert arena.clients['red'].get('/koth/api/my-team').get_json()['team']['submission_token'] == token
    finally:
        for stream in streams.values():
            stream.close()


def _reset_password(arena):
    link = arena.clients['staff'].post(
        f"/admin/students/{arena.user_ids['red']}/reset-link", json={}).get_json()
    return arena.app.test_client().post('/auth/reset-password/link', json={
        'token': link['reset_url'].partition('#token=')[2], 'password': 'Correct-Horse-9'})


# Catches a way to change somebody's access that open streams do not notice.
@pytest.mark.parametrize('change', [
    _leave,
    lambda arena: arena.clients['staff'].post(
        f"/admin/groups/{arena.group_ids['red']}/members", json={'login_id': 'spectator'}),
    lambda arena: _yaml_import(arena.clients['staff'], [
        {'name': 'blue', 'display_name': 'blue team', 'members': ['red']}]),
    lambda arena: arena.clients['staff'].delete(f"/admin/groups/{arena.group_ids['spare']}"),
    lambda arena: arena.clients['staff'].put(
        f"/admin/students/{arena.user_ids['red']}", json={'is_admin': True}),
    lambda arena: arena.clients['staff'].put(
        f"/admin/students/{arena.user_ids['red']}", json={'disabled': True}),
    lambda arena: arena.clients['red'].post('/auth/logout'),
    _reset_password,
    lambda arena: arena.clients['staff'].post(
        f"/koth/api/games/{arena.game_id}/teams/{arena.team_ids['red']}/rotate-token"),
], ids=['leave', 'join', 'yaml', 'group deleted', 'role', 'disabled', 'signed out', 'new password',
        'new token'])
def test_every_change_of_access_is_counted(arena, change):
    spare = StudentGroup(name='spare', display_name='Spare')
    db.session.add(spare)
    db.session.commit()
    arena.group_ids['spare'] = spare.id
    db.session.add(StudentGroupMember(group_id=spare.id, user_id=arena.user_ids['staff']))
    db.session.commit()
    before = access_changes.count()
    with patch('app.routes.student_groups.named_instances', return_value=[]), \
            patch('app.routes.student_groups.get_backend'):
        answer = change(arena)
    assert answer.status_code in (200, 201), answer.data
    assert access_changes.count() > before


# Catches a look at every viewer with every tick, or whenever somebody signs in.
def test_ordinary_work_is_not_a_change_of_access(arena):
    user = db.session.get(User, arena.user_ids['spectator'])
    user.set_password('Correct-Horse-9')
    db.session.commit()
    before = access_changes.count()
    koth_scorer.run_tick(arena.game_id)
    assert arena.app.test_client().post('/auth/login', data={
        'login_id': 'spectator', 'password': 'Correct-Horse-9'}).get_json()['success']
    db.session.add(User(login_id='new', password_hash='x'))
    db.session.commit()
    db.session.add(StudentGroupMember(group_id=arena.group_ids['red'], user_id=arena.user_ids['staff']))
    db.session.flush()
    assert access_changes.count() == before  # Nobody can read it before the commit.
    db.session.commit()
    assert access_changes.count() == before + 1


# ---- Redeploy --------------------------------------------------------------------

def _redeploy(arena, deploy_bundle, teardown=lambda game_id, blockers: 0):
    with patch.object(koth_admin, '_resolve_koth_group',
                      return_value=(CATALOG['deployment_groups'][0], None)), \
            patch.object(koth_admin, '_destroy_game_vms', side_effect=teardown), \
            patch.object(koth_admin, 'deploy_bundle', side_effect=deploy_bundle):
        return arena.clients['staff'].post(f'/koth/api/games/{arena.game_id}/redeploy')


# Catches a page that shows the old hosts and their holders while they are gone.
@pytest.mark.parametrize('hosts', [True, False])
def test_old_hosts_are_gone_as_soon_as_a_redeploy_starts(arena, hosts):
    arena.switch(True, hosts)
    streams = arena.streams()
    seen = {}

    def look(where):
        seen[where] = {viewer: (_next_scan(streams[viewer]), arena.state(viewer)) for viewer in VIEWERS}
        # web01 belongs to red.
        assert arena.clients['red'].get('/api/vms/4401').status_code == 404

    def teardown(game_id, blockers):
        look('teardown')
        return 0

    def deploy_bundle(**_kwargs):
        # Staff change what players see while nothing else is sent.
        arena.clients['staff'].patch(f'/koth/api/games/{arena.game_id}', json={'show_scoreboard': False})
        look('deploy')
        return VMRecord.query.filter_by(koth_game_id=arena.game_id).all()

    try:
        koth_scorer.run_tick(arena.game_id)  # An old state is waiting in every stream.
        assert _redeploy(arena, deploy_bundle, teardown).status_code == 200
        for where in ('teardown', 'deploy'):
            for viewer, (scan, state) in seen[where].items():
                assert scan == state, (where, viewer)
                assert (state['game']['status'], state['boxes'], state['networks']) == ('deploying', [], [])
        assert seen['deploy']['red'][0]['hidden']['scoreboard']
        for viewer, stream in streams.items():
            scan = _next_scan(stream)
            assert scan == arena.state(viewer) and scan['game']['status'] == 'active'
            assert all(box['owner_team_id'] is None for box in scan['boxes'])
        assert len(arena.state('staff')['boxes']) == len(BOXES)
    finally:
        for stream in streams.values():
            stream.close()


# Catches old hosts that come back after the redeploy has begun: from a tick
# that was still probing them, or from a frame a slow reader has not taken.
def test_a_state_from_before_a_redeploy_is_not_sent(arena, monkeypatch):
    monkeypatch.setattr(koth_scorer, '_probe_services', lambda boxes: koth_scorer.retire_arena())
    published = koth_scorer.event_bus.published
    koth_scorer.run_tick(arena.game_id)
    assert koth_scorer.event_bus.published == published

    monkeypatch.setattr(koth_scorer, '_probe_services', lambda boxes: None)
    streams = arena.streams()
    try:
        koth_scorer.event_bus.publish('claim', {'game_id': arena.game_id, 'team_id': 1})
        koth_scorer.run_tick(arena.game_id)
        assert _next(streams['red'])[0] == 'claim'  # The scan is next in this batch.
        koth_scorer.retire_arena()
        assert _next(streams['red'])[0] == 'ping'
    finally:
        for stream in streams.values():
            stream.close()


def test_a_failed_redeploy_does_not_bring_the_old_hosts_back(arena):
    def teardown(game_id, blockers):
        VMRecord.query.filter_by(koth_game_id=game_id).update({'destroyed': True})
        db.session.commit()
        return len(BOXES)

    def deploy_bundle(**_kwargs):
        raise DeployFailed('no room')

    assert _redeploy(arena, deploy_bundle, teardown).status_code == 500
    state = arena.state('red')
    assert (state['game']['status'], state['boxes'], state['networks']) == ('active', [], [])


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
