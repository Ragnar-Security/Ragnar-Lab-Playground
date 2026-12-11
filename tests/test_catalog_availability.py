"""`available:` windows and `enabled` on a direct launch.

The clock is frozen: unit tests pass `now` in, and route tests patch
`app.catalog.availability._now`. Refusals must come before any reservation,
provider call or database write.
"""

import importlib
from datetime import date, datetime, timezone

import pytest
import yaml

from app.catalog.availability import availability, parse_window, validate_available
from app.catalog.source import StrictLoader


W = {'available': {'from': '2027-02-01T08:00:00-05:00', 'until': '2027-02-15T23:59:00-05:00'}}
OPENS = '2027-02-01T13:00:00+00:00'
NOT_AVAILABLE = 'This lab is not available.'
TEMPLATE_VMID = 9001


def _utc(text):
    return datetime.fromisoformat(text)


# Catches a bound near the end of the calendar crashing the listing instead
# of being reported as that lab's catalog error.
@pytest.mark.parametrize('window', [{'from': '0001-01-01T00:00:00+01:00'},
                                    {'until': '9999-12-31T23:59:59-01:00'}])
def test_out_of_range_window_is_a_catalog_error(window):
    with pytest.raises(ValueError, match=r'available\.(from|until).*range'):
        parse_window(window)
    [error] = validate_available({'display_name': 'Lab', 'available': window})
    assert 'range' in error


@pytest.mark.parametrize('now,state', [
    ('2027-02-01T12:59:59+00:00', 'not_yet'), ('2027-02-01T13:00:00+00:00', 'open'),
    ('2027-02-16T04:58:59+00:00', 'open'), ('2027-02-16T04:59:00+00:00', 'closed')])
def test_window_boundaries_in_utc(now, state):
    result = availability(W, _utc(now))
    assert result.state == state
    assert result.opens_at == _utc(OPENS)
    assert result.closes_at == _utc('2027-02-16T04:59:00+00:00')
    assert result.opens_at.tzinfo == timezone.utc


def test_yaml_timestamp_objects_accepted_when_aware_refused_when_naive():
    for loader in (yaml.SafeLoader, StrictLoader):
        aware = yaml.load('from: 2027-02-01T08:00:00-05:00\nuntil: 2027-02-02 08:00:00Z\n', Loader=loader)
        assert isinstance(aware['from'], datetime)
        assert parse_window(aware) == (_utc(OPENS), _utc('2027-02-02T08:00:00+00:00'))
        naive = yaml.load('from: 2027-02-01 08:00:00\n', Loader=loader)
        with pytest.raises(ValueError, match='offset'):
            parse_window(naive)
        day = yaml.load('until: 2027-02-01\n', Loader=loader)
        assert isinstance(day['until'], date)
        with pytest.raises(ValueError, match='offset'):
            parse_window(day)
    assert validate_available({'display_name': 'Lab'}) == []
    assert validate_available({'display_name': 'Lab', 'available': {'until': OPENS}}) == []


# --- routes ----------------------------------------------------------------------

def _lab(name='Lab', **extra):
    group = {'display_name': name, 'enabled': True, 'uptime_minutes': 30,
             'extend_time_minutes': 30,
             'templates': [{'name': 'box', 'type': 'qemu', 'memory': 1024, 'cores': 1,
                            'entry_point': True,
                            'template_locations': {'node1': TEMPLATE_VMID}}]}
    group.update(extra)
    return group


class Portal:
    def __init__(self, app, fake, catalog_path, monkeypatch, ids):
        self.app = app
        self.fake = fake
        self.catalog_path = catalog_path
        self.monkeypatch = monkeypatch
        self.ids = ids

    def set_catalog(self, *groups):
        self.catalog_path.write_text(yaml.safe_dump({'deployment_groups': list(groups)}),
                                     encoding='utf-8')

    def at(self, instant):
        self.monkeypatch.setattr('app.catalog.availability._now', lambda: _utc(instant))

    def post(self, login, url, **form):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session['user_id'] = self.ids[login]
            session['session_version'] = 1
        response = client.post(url, data=form)
        return response.status_code, (response.get_json(silent=True) or {})

    def post_json(self, login, url, payload):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session['user_id'] = self.ids[login]
            session['session_version'] = 1
        response = client.post(url, json=payload)
        return response.status_code, (response.get_json(silent=True) or {})

    def create(self, login, group='Lab'):
        return self.post(login, '/create', deployment_group=group)

    def refused_create(self, login, group='Lab'):
        """POST /create with every later step made to fail loudly: the deploy
        lock, the locked re-checks, the Proxmox connection, the pre-flight, the
        deploy itself and any database write. A refusal must come first."""
        from sqlalchemy import event
        from app.models import db
        from app.routes import vm_creation

        def forbidden(name):
            def fail(*args, **kwargs):
                raise AssertionError(f'{name} reached by a refused request')
            return fail

        def no_writes(connection, cursor, statement, *args):
            if statement.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')):
                raise AssertionError(f'database write by a refused request: {statement}')

        with pytest.MonkeyPatch.context() as patcher:
            for name in ('_acquire_deploy_lock', '_locked_deploy_refusal', 'get_proxmox_connection',
                         '_preflight_deployment_group', 'deploy_bundle'):
                patcher.setattr(vm_creation, name, forbidden(name))
            with self.app.app_context():
                engine = db.engine
            event.listen(engine, 'before_cursor_execute', no_writes)
            try:
                return self.create(login, group)
            finally:
                event.remove(engine, 'before_cursor_execute', no_writes)

    def untouched(self):
        """Nothing was reserved, written or sent to Proxmox."""
        from app.models import NodeMemoryReservation, VMIDReservation, VMRecord
        with self.app.app_context():
            assert VMRecord.query.count() == 0
            assert NodeMemoryReservation.query.count() == 0
            assert VMIDReservation.query.count() == 0
        assert self.fake.calls == []


@pytest.fixture
def portal(app, tmp_path, monkeypatch):
    from app.backends import register_backend_factory
    from app.backends.proxmox import ProxmoxBackend
    from app.models import User, db
    from app.proxmox_service import _clear_node_reservations, _clear_vmid_reservations
    from tests.test_live_contract_guards import FakeProxmox

    _clear_node_reservations()
    _clear_vmid_reservations()
    monkeypatch.setattr(importlib.import_module('app.config'), 'ENABLED_BACKENDS', ('proxmox',))
    catalog_path = tmp_path / 'templates.yaml'
    monkeypatch.setattr('app.template_manager.TEMPLATES_FILE', str(catalog_path))
    fake = FakeProxmox([{'vmid': TEMPLATE_VMID, 'name': 'lab-template', 'node': 'node1',
                         'template': 1}])
    register_backend_factory('proxmox', lambda: ProxmoxBackend(client=fake))
    monkeypatch.setattr('app.proxmox_service.ProxmoxAPI', lambda *args, **kwargs: fake)
    with app.app_context():
        users = {
            'admin': User(login_id='admin', is_admin=True, entry_vlan_tag=103,
                          internal_vlan_tag=203),
            'student': User(login_id='student', entry_vlan_tag=101, internal_vlan_tag=201),
        }
        for user in users.values():
            user.set_password('Correct-Horse-9')
            user.session_version = 1
        db.session.add_all(users.values())
        db.session.commit()
        ids = {name: user.id for name, user in users.items()}
    portal = Portal(app, fake, catalog_path, monkeypatch, ids)
    portal.set_catalog(_lab(**W))
    yield portal
    _clear_node_reservations()
    _clear_vmid_reservations()


@pytest.mark.parametrize('window,fragment', [({'from': '2027-02-01T08:00:00'}, 'offset'),
    ({'from': '2027-02-02T00:00:00Z', 'until': '2027-02-01T00:00:00Z'}, 'before'), ({'start': 'x'}, 'unknown key')])
def test_bad_window_refused_for_every_actor_including_admin(portal, window, fragment):
    group = _lab(available=window)
    errors = validate_available(group)
    assert len(errors) == 1 and fragment in errors[0]

    from app.template_manager import validate_template_config
    assert any(fragment in error for error in validate_template_config({'deployment_groups': [group]})[0])

    portal.set_catalog(group)
    portal.at('2027-02-05T00:00:00+00:00')
    for login in ('student', 'admin'):
        status, body = portal.refused_create(login)
        assert body['success'] is False and fragment in body['error'], body
    portal.untouched()


def test_student_refused_before_at_and_after_bounds_admin_allowed(portal):
    portal.at('2027-02-01T12:59:59+00:00')
    assert portal.refused_create('student') == (403, {'success': False, 'error': f'This lab opens {OPENS}'})
    portal.at('2027-02-16T04:59:00+00:00')
    assert portal.refused_create('student') == (403, {'success': False, 'error': 'This lab closed'})
    portal.at('2027-03-01T00:00:00+00:00')
    assert portal.refused_create('student') == (403, {'success': False, 'error': 'This lab closed'})
    portal.untouched()

    portal.at('2027-02-01T13:00:00+00:00')
    status, body = portal.create('student')
    assert status == 200 and body['success'] is True, body
    # The window is checked before the one-deployment rule, so a closed lab
    # says so even to a student who already holds a deployment.
    portal.at('2027-02-16T04:59:00+00:00')
    assert portal.refused_create('student') == (403, {'success': False, 'error': 'This lab closed'})

    for instant in ('2027-01-01T00:00:00+00:00', '2027-03-01T00:00:00+00:00'):
        portal.at(instant)
        status, body = portal.create('admin')
        assert status == 200 and body['success'] is True, body


@pytest.mark.parametrize('enabled', [False, None])
def test_disabled_group_direct_launch_refused_for_student_allowed_for_admin(portal, enabled):
    group = _lab(name='Hidden Lab')
    if enabled is None:
        del group['enabled']
    else:
        group['enabled'] = enabled
    portal.set_catalog(group)
    assert portal.refused_create('student', 'Hidden Lab') == (403, {'success': False, 'error': NOT_AVAILABLE})
    portal.untouched()
    status, body = portal.create('admin', 'Hidden Lab')
    assert status == 200 and body['success'] is True, body


# Catches the launch page and /create disagreeing about whether a lab is
# offered: a v1 catalog keeps its YAML meaning, and both use one rule.
@pytest.mark.parametrize('enabled', [True, False, 'yes', '', 1, 0, 'missing'])
def test_listing_and_launch_agree_on_enabled(portal, enabled):
    group = _lab(name='Flag Lab')
    if enabled == 'missing':
        del group['enabled']
    else:
        group['enabled'] = enabled
    portal.set_catalog(group)
    client = portal.app.test_client()
    with client.session_transaction() as session:
        session['user_id'] = portal.ids['student']
        session['session_version'] = 1
    listed = 'Flag Lab' in {g['display_name'] for g in client.get('/templates').get_json()['deployment_groups']}
    status, body = portal.create('student', 'Flag Lab')
    refused = body.get('error') == NOT_AVAILABLE
    assert listed is not refused, (listed, status, body)
    assert listed is bool(enabled if enabled != 'missing' else False)


def _koth_group(**extra):
    group = _lab(name='Arena', koth_mode=True)
    group.update(extra)
    return group


def _game(portal, status):
    from app.models import KothGame, db
    with portal.app.app_context():
        game = KothGame(name='Game', deployment_group_name='Arena', entry_vlan_tag=310,
                        internal_vlan_tag=410, status=status, is_active=status == 'active',
                        created_by=portal.ids['admin'])
        db.session.add(game)
        db.session.commit()
        return game.id


def _game_statuses(portal):
    from app.models import KothGame
    with portal.app.app_context():
        return sorted((game.name, game.status) for game in KothGame.query.all())


# Catches a game created, deployed or redeployed from a lab whose catalog
# entry is malformed: refused before any row or VM changes, admins included.
def test_koth_refuses_malformed_window_before_any_change(portal):
    portal.set_catalog(_koth_group(available={'from': '2027-02-01T08:00:00'}))
    _game(portal, 'ended')
    status, body = portal.post_json('admin', '/koth/api/games', {
        'name': 'New', 'deployment_group_name': 'Arena',
        'entry_vlan_tag': 320, 'internal_vlan_tag': 420})
    assert status == 400 and 'offset' in body['error'], body
    assert _game_statuses(portal) == [('Game', 'ended')]

    for game_status, action in (('draft', 'deploy'), ('active', 'redeploy')):
        game_id = _game(portal, game_status)
        status, body = portal.post('admin', f'/koth/api/games/{game_id}/{action}')
        assert status == 400 and 'offset' in body['error'], body
        from app.models import KothGame, db
        with portal.app.app_context():
            assert db.session.get(KothGame, game_id).status == game_status
    assert portal.fake.calls == []


# Catches the window bounds stopping an admin's game: only a malformed
# window refuses one.
def test_koth_admin_bypasses_a_valid_closed_window(portal):
    portal.set_catalog(_koth_group(available={'until': '2027-01-01T00:00:00Z'}))
    portal.at('2027-03-01T00:00:00+00:00')
    status, body = portal.post_json('admin', '/koth/api/games', {
        'name': 'New', 'deployment_group_name': 'Arena',
        'entry_vlan_tag': 320, 'internal_vlan_tag': 420})
    assert status == 201, body


def test_existing_deployment_extend_destroy_unaffected_after_until(portal):
    portal.at('2027-02-05T00:00:00+00:00')
    status, body = portal.create('student')
    assert status == 200 and body['success'] is True, body

    portal.at('2027-03-01T00:00:00+00:00')
    form = {'deployment_group': 'Lab', 'deployment_scope': 'individual'}
    status, body = portal.post('student', '/extend', **form)
    assert status == 200 and body['success'] is True, body
    status, body = portal.post('student', '/destroy', **form)
    assert status == 200 and body['success'] is True, body
