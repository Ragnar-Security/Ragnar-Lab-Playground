"""The pages of King of the Hill in a browser: what a player sees change while
the page is open, and what staff can do with a game, also when the portal
refuses or does not answer.

The portal runs in the test process with a database of its own, so these tests
need neither the shared test stack nor a lab server."""

import json
import re
import threading

import pytest
import yaml
from flask import Response
from playwright.sync_api import Page, expect

from app import koth_scorer, proxmox_service
from app.models import (
    KothBox, KothFlag, KothGame, KothTeam, StudentGroup, StudentGroupMember, User, db)
from tests import koth_examples as examples
from tests.integration import live_portal
from tests.integration.live_portal import no_test_stack, serving  # noqa: F401  (a fixture)
from tests.preview.proxmox import PretendProxmox

CATALOG = {'deployment_groups': [{'display_name': 'Arena', 'koth_mode': True, 'templates': [
    {'name': 'web01'}, {'name': 'mail'}, {'name': 'vault'}]}]}


class Portal(live_portal.Portal):
    """The password of an account is its login. `claims` is what the hosts
    answer: a token by box id."""

    def __init__(self, app, url, claims):
        super().__init__(app, url)
        self.claims = claims

    def open(self, page, login, path):
        super().open(page, path, (login, login))

    def game(self):
        """A running game: team Red of the player holds web01, Blue holds mail."""
        with self.app.app_context():
            game = KothGame(name='Friday Game', deployment_group_name='Arena', entry_vlan_tag=150,
                            internal_vlan_tag=250, status='active', is_active=True, claim_mode='file')
            db.session.add(game)
            db.session.flush()
            teams = []
            for color, login in (('red', 'player'), ('blue', 'rival')):
                group = StudentGroup(name=color, display_name=color.title())
                db.session.add(group)
                db.session.flush()
                team = KothTeam(game_id=game.id, student_group_id=group.id, color=color,
                                submission_token=f'token-of-{color}', display_name=color.title())
                user = User.query.filter_by(login_id=login).one()
                db.session.add_all([team, StudentGroupMember(group_id=group.id, user_id=user.id)])
                teams.append(team)
            db.session.flush()
            for name, holder, path in (('web01', teams[0], '/koth/claim'), ('mail', teams[1], '/koth/claim'),
                                       ('vault', None, '/srv/vault/claim')):
                db.session.add(KothBox(game_id=game.id, name=name, ips=['10.150.0.11'], claim_file_path=path,
                                       services=[], owner_team_id=holder.id if holder else None))
            db.session.add(KothFlag(game_id=game.id, name='mail spool', value='flag{one}', points=5))
            db.session.commit()
            return game.id

    def tick(self, game_id, **holders):
        """One check of the hosts, after which `holders` have taken theirs."""
        with self.app.app_context():
            teams = {team.color: team.submission_token for team in KothTeam.query}
            self.claims.update({KothBox.query.filter_by(name=name).one().id: teams[color]
                                for name, color in holders.items()})
            koth_scorer.run_tick(game_id)


@pytest.fixture
def portal(app, monkeypatch, tmp_path):
    claims = {}
    catalog = tmp_path / 'templates.yaml'
    catalog.write_text(yaml.safe_dump(CATALOG), encoding='utf-8')
    monkeypatch.setattr('app.template_manager.TEMPLATES_FILE', str(catalog))
    monkeypatch.setattr(koth_scorer, '_read_claim_files', lambda boxes: dict(claims))
    # Before a game goes, the portal looks whether it has left a machine.
    cluster = PretendProxmox()
    monkeypatch.setattr(proxmox_service, 'ProxmoxAPI', lambda *args, **kwargs: cluster)
    with serving(app) as url:
        running = Portal(app, url, claims)
        for login in ('staff', 'player', 'rival'):
            running.account(login, login, is_admin=login == 'staff')
        yield running


def _dialog(page):
    return page.get_by_role('dialog').last


LAST_SEEN = re.compile(r'What you see was last seen at \d\d:\d\d\. This page is checking by itself\.')


def _expect_connection(place, *texts):
    """`place` says that only the answer is missing, and calls nothing a failure."""
    for text in texts:
        expect(place).to_contain_text(text)
    expect(place.locator('.warn')).to_have_text('connection')
    expect(place.locator('.bad')).to_have_count(0)
    expect(place).not_to_contain_text(re.compile('fail|error', re.I))


def _sent(page, method, part):
    found = []
    page.on('request', lambda request: found.append(request)
            if request.method == method and part in request.url else None)
    return found


# ---- Player page -------------------------------------------------------------------

def _host(page, name):
    return page.locator('.host').filter(has=page.get_by_role('heading', name=name, exact=True))


# Catches hosts that stay on an open page after staff have hidden them.
def test_an_open_page_follows_the_game_and_the_switches(page: Page, portal: Portal):
    game_id = portal.game()
    portal.open(page, 'player', '/koth')
    expect(page.locator('#koth-connection')).to_have_text('live')
    expect(_host(page, 'web01')).to_contain_text('Red')
    expect(_host(page, 'vault')).to_contain_text('nobody')

    portal.tick(game_id, mail='red')
    expect(_host(page, 'mail')).to_contain_text('Red')
    expect(page.locator('#koth-events li')).to_contain_text(['Redtook mail'])
    expect(page.locator('#koth-round')).to_have_text('round 1')

    with portal.app.app_context():
        db.session.query(KothGame).update({'show_network_map': False, 'show_scoreboard': False})
        db.session.commit()
        portal.app.extensions.pop('koth_stream_policy', None)
    portal.tick(game_id)
    expect(page.locator('.host h3')).to_have_text(['web01', 'mail'])
    expect(page.get_by_text('Staff have hidden the hosts.')).to_be_visible()
    expect(page.locator('#koth-score tbody tr')).to_have_count(1)
    assert 'vault' not in page.content()


def test_the_end_of_a_game_is_shown(page: Page, portal: Portal):
    game_id = portal.game()
    portal.open(page, 'player', '/koth')
    expect(page.locator('#koth-connection')).to_have_text('live')
    expect(page.locator('#koth-team')).to_be_visible()
    with portal.app.app_context():
        koth_scorer.mark_game_ended(db.session.get(KothGame, game_id), 'ended_by_admin')
    expect(page.locator('#koth-clock')).to_have_text('game over')
    expect(page.locator('#koth-team')).to_be_hidden()
    expect(page.locator('#koth-score tbody tr')).to_have_count(2)


def test_a_page_without_a_game_shows_the_next_one(page: Page, portal: Portal, monkeypatch):
    from app.routes import koth_player
    monkeypatch.setattr(koth_player, 'STREAM_REVALIDATE_SEC', 0.2)
    portal.open(page, 'player', '/koth')
    expect(page.get_by_text('No game is running.')).to_be_visible()
    expect(page.locator('#koth-connection')).to_have_text('live')
    game_id = portal.game()
    page.wait_for_timeout(500)
    portal.tick(game_id)
    expect(_host(page, 'web01')).to_be_visible()
    expect(page.locator('#koth-team-name')).to_have_text('Red')


def test_without_a_stream_the_page_asks_by_itself(page: Page, portal: Portal):
    portal.game()
    page.route('**/koth/api/stream', lambda route: route.fulfill(status=502, body='gateway'))
    asked = _sent(page, 'GET', '/koth/api/state')
    portal.open(page, 'player', '/koth')
    expect(page.locator('#koth-connection')).to_have_text(re.compile(r'^reconnecting, last seen \d\d:\d\d$'))
    expect(_host(page, 'web01')).to_be_visible()
    page.wait_for_timeout(300)
    assert len(asked) == 1
    # The portal answers, so nothing else is wrong.
    expect(page.locator('#koth-problem')).to_be_empty()


# Catches a page that goes blank, or looks current, when the device loses its
# network, and a flag that is called refused or is gone although it was not sent.
def test_an_offline_player_keeps_the_game_and_the_flag(page: Page, portal: Portal):
    portal.game()
    portal.open(page, 'player', '/koth')
    expect(page.locator('#koth-connection')).to_have_text('live')
    expect(page.locator('#koth-team')).to_be_visible()
    problem, result = page.locator('#koth-problem'), page.locator('#koth-flag-result')
    sent = _sent(page, 'POST', '/flags/submit')
    page.context.set_offline(True)
    # The browser may tell the page before it has cut the network; the page then
    # learns it with its next question.
    expect(problem).not_to_be_empty(timeout=25_000)
    _expect_connection(problem, 'This device is offline.', LAST_SEEN)
    expect(page.locator('#koth-connection')).to_have_text(re.compile(r'^reconnecting, last seen \d\d:\d\d$'))
    expect(page.locator('#koth-connection')).to_have_class('warn')
    expect(_host(page, 'web01')).to_be_visible()

    field = page.get_by_label('submit a flag')
    field.fill('flag{one}')
    page.keyboard.press('Enter')
    expect(result).to_have_text('This device is offline, so the flag was not submitted. It stays in the field.')
    expect(result).to_have_class('hint warn')
    expect(field).to_have_value('flag{one}')
    assert sent == []

    page.context.set_offline(False)
    expect(page.locator('#koth-connection')).to_have_text('live')
    expect(problem).to_be_empty()
    expect(result).to_have_text('This device is online again. The flag was not submitted, so submit it now.')
    expect(field).to_have_value('flag{one}')
    field.press('Enter')
    expect(result).to_have_text('Accepted: mail spool, +5.')
    assert len(sent) == 1


# Catches a page that gives up after the browser has given up its stream.
def test_a_page_finds_its_way_back_to_a_silent_portal(page: Page, portal: Portal):
    portal.game()
    page.clock.install()
    page.route('**/koth/api/stream', lambda route: route.fulfill(status=502, body='gateway'))
    portal.open(page, 'player', '/koth')
    expect(_host(page, 'web01')).to_be_visible()
    page.route('**/koth/api/state', lambda route: route.fulfill(status=502, body='gateway'))
    page.clock.run_for(20_000)
    _expect_connection(page.locator('#koth-problem'), 'The portal did not answer.', LAST_SEEN)
    expect(_host(page, 'web01')).to_be_visible()
    page.unroute('**/koth/api/stream')
    page.unroute('**/koth/api/state')
    page.clock.run_for(20_000)
    expect(page.locator('#koth-connection')).to_have_text('live')
    expect(page.locator('#koth-problem')).to_be_empty()


# Catches a page that says "live" because its stream is open, although nothing
# comes out of it any more.
def test_an_open_stream_that_is_silent_is_not_live(page: Page, portal: Portal):
    portal.game()
    is_over = threading.Event()
    first = ['retry: 5000\nevent: ping\ndata: {}\n\n']

    def silent_stream():
        def frames():
            yield first.pop() if first else ': nothing\n\n'
            is_over.wait()
        return Response(frames(), mimetype='text/event-stream')

    views = portal.app.view_functions
    real_stream, views['api.koth.stream'] = views['api.koth.stream'], silent_stream
    connection = page.locator('#koth-connection')
    opened = _sent(page, 'GET', '/koth/api/stream')
    page.clock.install()
    try:
        portal.open(page, 'player', '/koth')
        expect(connection).to_have_text('live')
        page.clock.run_for(40_000)
        expect(connection).to_have_text('live')
        page.clock.run_for(6_000)
        expect(connection).to_have_text(re.compile(r'^reconnecting, last seen \d\d:\d\d$'))
        expect(connection).to_have_class('warn')
        # The new stream is open and as silent, while the portal answers.
        asked = _sent(page, 'GET', '/koth/api/state')
        page.clock.run_for(25_000)
        page.wait_for_timeout(300)
        assert len(opened) == 2 and asked
        expect(connection).to_have_class('warn')
        expect(_host(page, 'web01')).to_be_visible()

        views['api.koth.stream'] = real_stream
        page.clock.run_for(25_000)
        expect(connection).to_have_text('live')
        assert len(opened) == 3
    finally:
        is_over.set()


# Catches a page that gives up a good stream of a game without news.
def test_pings_are_enough_to_be_live(page: Page, portal: Portal, monkeypatch):
    from app.routes import koth_player
    monkeypatch.setattr(koth_player, 'STREAM_KEEPALIVE_SEC', 0.05)
    portal.game()
    opened = _sent(page, 'GET', '/koth/api/stream')
    page.clock.install()
    portal.open(page, 'player', '/koth')
    connection = page.locator('#koth-connection')
    expect(connection).to_have_text('live')
    for _ in range(4):
        page.clock.run_for(30_000)
        page.wait_for_timeout(200)
        expect(connection).to_have_text('live')
    assert len(opened) == 1


# Catches a refusal that is called a lost connection, on both pages.
@pytest.mark.parametrize('login, path, asked, place', [
    ('player', '/koth', '**/koth/api/state', '#koth-problem'),
    ('staff', '/admin/koth', '**/games/current', '#game-loading')])
def test_a_refusal_and_a_missing_answer_look_different(page: Page, portal: Portal, login, path, asked, place):
    answers = {'now': {'status': 409, 'json': {'error': 'Not now.'}}}
    page.route(asked, lambda route: route.fulfill(**answers['now']))
    portal.open(page, login, path)
    place = page.locator(place)
    expect(place).to_contain_text('Not now.')
    expect(place.locator('.bad')).to_have_count(1)
    expect(place.locator('.warn')).to_have_count(0)
    answers['now'] = {'status': 502, 'body': 'gateway'}
    page.reload()
    expect(place).to_contain_text('The portal did not answer.')
    expect(place.locator('.warn')).to_have_count(1)
    expect(place.locator('.bad')).to_have_count(0)


# Catches a page that says "live" and shows a game that ended while its stream
# was down: the new stream has nothing to say about it.
def test_a_page_that_reconnects_asks_what_it_has_missed(page: Page, portal: Portal, monkeypatch):
    from app.routes import koth_player
    monkeypatch.setattr(koth_player, 'STREAM_REVALIDATE_SEC', 0.2)
    portal.game()
    portal.open(page, 'player', '/koth')
    expect(page.locator('#koth-team')).to_be_visible()
    with portal.app.app_context():
        db.session.query(KothGame).update({'status': 'ended', 'is_active': False})
        db.session.commit()
    # The portal closes the stream, and the browser opens a new one after 5 seconds.
    expect(page.locator('#koth-clock')).to_have_text('game over', timeout=10_000)
    expect(page.locator('#koth-connection')).to_have_text('live')
    expect(page.locator('#koth-team')).to_be_hidden()


# Catches an old answer that puts the page back behind what the stream has sent.
def test_a_late_answer_does_not_replace_a_newer_state(page: Page, portal: Portal):
    game_id = portal.game()
    portal.open(page, 'player', '/koth')
    expect(page.locator('#koth-connection')).to_have_text('live')
    expect(page.locator('#koth-team')).to_be_visible()
    held = []
    page.route('**/koth/api/state', lambda route: held.append(route))
    with page.expect_request('**/koth/api/state'):
        page.evaluate('document.dispatchEvent(new Event("visibilitychange"))')
    old = page.context.request.get(f'{portal.url}/koth/api/state').json()
    portal.tick(game_id, vault='red')
    expect(page.locator('#koth-round')).to_have_text('round 1')
    assert len(held) == 1
    held[0].fulfill(json=old)
    page.wait_for_timeout(300)
    expect(page.locator('#koth-round')).to_have_text('round 1')
    expect(_host(page, 'vault')).to_contain_text('Red')


def _staff_post(portal, path):
    client = portal.app.test_client()
    client.post('/auth/login', data={'login_id': 'staff', 'password': 'staff'})
    return client.post(path)


# Catches a page that goes on copying a token that no longer works, and one that
# keeps it after the team has no more use for it.
def test_the_token_on_the_page_is_the_one_that_works(page: Page, portal: Portal):
    game_id = portal.game()
    portal.open(page, 'player', '/koth')
    page.get_by_role('button', name='show your token').click()
    expect(page.locator('#koth-token')).to_contain_text('token-of-red')
    with portal.app.app_context():
        team_id = KothTeam.query.filter_by(color='red').one().id
    new = _staff_post(portal, f'/koth/api/games/{game_id}/teams/{team_id}/rotate-token').get_json()
    portal.tick(game_id)
    expect(page.locator('#koth-token')).not_to_contain_text('token-of-red')
    page.get_by_role('button', name='show your token').click()
    expect(page.locator('#koth-token')).to_contain_text(new['team']['submission_token'])

    with portal.app.app_context():
        koth_scorer.mark_game_ended(db.session.get(KothGame, game_id), 'ended_by_admin')
    expect(page.locator('#koth-clock')).to_have_text('game over')
    assert new['team']['submission_token'] not in page.content()


def test_a_player_who_leaves_the_team_only_watches(page: Page, portal: Portal):
    game_id = portal.game()
    portal.open(page, 'player', '/koth')
    page.get_by_role('button', name='show your token').click()
    with portal.app.app_context():
        user = User.query.filter_by(login_id='player').one()
        db.session.delete(StudentGroupMember.query.filter_by(user_id=user.id).one())
        db.session.commit()
    portal.tick(game_id)
    expect(page.get_by_text('so you can only watch')).to_be_visible()
    expect(page.locator('#koth-team')).to_be_hidden()
    assert 'token-of-red' not in page.content()


def test_a_flag_is_submitted_with_the_keyboard(page: Page, portal: Portal):
    portal.game()
    portal.open(page, 'player', '/koth')
    field, result = page.get_by_label('submit a flag'), page.locator('#koth-flag-result')
    field.focus()
    for value, sentence in (('nothing', 'This is not a flag of this game.'),
                            ('flag{one}', 'Accepted: mail spool, +5.'),
                            ('flag{one}', 'Your team has already submitted this flag.')):
        field.fill(value)
        page.keyboard.press('Enter')
        expect(result).to_have_text(sentence)
    page.route('**/flags/submit', lambda route: route.fulfill(status=502, body='gateway'))
    field.fill('flag{two}')
    page.keyboard.press('Enter')
    expect(result).to_have_text(
        'The portal did not answer. Your flag may have arrived. Submit it again: it counts only once.')
    expect(result).to_have_class('hint warn')
    expect(field).to_have_value('flag{two}')


def test_copied_commands_have_the_token_and_the_file_of_the_host(page: Page, portal: Portal):
    portal.game()
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
    portal.open(page, 'player', '/koth')
    page.get_by_text('file on vault', exact=True).click()
    page.get_by_role('button', name='copy the command: file on vault').click()
    assert page.evaluate('navigator.clipboard.readText()') == "echo 'token-of-red' > /srv/vault/claim"
    assert 'token-of-' not in page.content()
    page.get_by_role('button', name='show your token').click()
    expect(page.get_by_text('token-of-red')).to_be_visible()


def _box(place):
    return place.bounding_box()


# Catches a choice that moves the page, that needs a mouse, or that is gone after
# a new state or a reload.
def test_the_way_of_claiming_is_chosen_with_the_keyboard(page: Page, portal: Portal):
    game_id = portal.game()
    with portal.app.app_context():
        db.session.query(KothGame).update({'claim_mode': 'both'})
        db.session.commit()
    portal.open(page, 'player', '/koth')
    choice = page.get_by_role('radiogroup', name='claim a host')
    expect(choice.get_by_role('radio')).to_have_count(4)
    expect(choice.get_by_role('radio', name='listener on linux')).to_be_checked()
    command = page.locator('.claim-commands > .is-chosen')
    choice.get_by_role('radio', checked=True).focus()
    where = _box(command), _box(page.locator('#koth-events'))
    for name, text in (('listener on windows', 'powershell'), ('file on linux', '/koth/claim'),
                       ('file on vault', '/srv/vault/claim')):
        page.keyboard.press('ArrowRight')
        expect(choice.get_by_role('radio', name=name)).to_be_focused()
        expect(choice.get_by_role('radio', name=name)).to_be_checked()
        expect(command).to_contain_text(text)
        expect(page.get_by_role('button', name=re.compile('^copy the command'))).to_have_count(1)
        assert (_box(command), _box(page.locator('#koth-events'))) == where
    portal.tick(game_id)
    expect(page.locator('#koth-round')).to_have_text('round 1')
    expect(choice.get_by_role('radio', name='file on vault')).to_be_checked()
    page.reload()
    expect(choice.get_by_role('radio', name='file on vault')).to_be_checked()
    expect(command).to_contain_text('/srv/vault/claim')


# Catches a column with nothing beside it, and events that make the page longer.
def test_the_parts_of_the_page_fill_its_width(page: Page, portal: Portal):
    _serve(page, '**/koth/api/state', examples.state(claim_mode='both'))
    _serve(page, '**/koth/api/my-team', {'team': examples.own_team()})
    claim = {'game_id': 1, 'team_id': 2, 'team_color': 'green', 'box_id': 1, 'box_name': 'web01'}
    events = ''.join(f'event: claim\ndata: {json.dumps(claim)}\n\n' for _ in range(30))
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.route('**/koth/api/stream', lambda route: route.fulfill(
        body=f'event: ping\ndata: {{}}\n\n{events}', content_type='text/event-stream'))
    portal.open(page, 'player', '/koth')
    expect(page.locator('#koth-events li')).to_have_count(30)
    hosts, team, log, score = (_box(page.locator(name)) for name in (
        '#koth-hosts', '#koth-team', '.koth-news__events', '.koth-news__score'))
    assert hosts['width'] == team['width'] == score['x'] + score['width'] - log['x']
    assert hosts['y'] < team['y'] < log['y'] == score['y'] and log['height'] == score['height'] < 500
    assert log['width'] > 1.8 * score['width']
    # The heads of the last two can be seen without scrolling.
    assert log['y'] + 40 < _box(page.locator('.statusbar'))['y']
    page.locator('#koth-events').evaluate('log => log.focus({ preventScroll: true })')
    page.keyboard.press('End')
    page.wait_for_timeout(500)
    assert page.evaluate('[scrollY, document.getElementById("koth-events").scrollTop > 100]') == [0, True]

    page.set_viewport_size({'width': 390, 'height': 844})
    tops = [_box(page.locator(name)) for name in (
        '#koth-hosts', '#koth-flag-form', '#koth-token', '#koth-claim', '.koth-news__score', '.koth-news__events')]
    assert [top['y'] for top in tops] == sorted(top['y'] for top in tops) and tops[-1]['height'] < 450


def test_without_a_team_one_line_says_so(page: Page, portal: Portal):
    portal.game()
    portal.open(page, 'staff', '/koth')
    place = page.locator('#koth-watching')
    expect(place).to_have_text('You are not on a team of this game, so you can only watch.')
    assert _box(place)['height'] < 70 and _box(place)['width'] == _box(page.locator('#koth-hosts'))['width']
    expect(page.locator('#koth-team')).to_be_hidden()


# ---- Manage page -------------------------------------------------------------------

def _serve(page, pattern, answer, status=200):
    page.route(pattern, lambda route: route.fulfill(status=status, json=answer))


ANOTHER_GAME = {**examples.managed(), 'game': {**examples.managed()['game'], 'id': 2, 'name': 'Other Game'}}


# Catches an answer about one game that hits another: somebody else has ended
# the game in the question and started the next one.
@pytest.mark.parametrize('status, button, confirm', [
    ('active', 'End game', 'End game'), ('active', 'Redeploy', 'Redeploy'), ('draft', 'Deploy', 'Deploy'),
    ('draft', 'Delete draft', 'Delete'), ('deploying', 'Force reset', 'Reset'),
    ('active', 'Add flag', 'Add'), ('active', 'Upload YAML', 'Upload'),
    ('active', 'edit mail spool, flag 1', 'Save'), ('active', 'remove mail spool, flag 1', 'Remove'),
    ('active', 'new token for Team 1', 'New token')])
@pytest.mark.parametrize('replaced_by', [{'game': None}, ANOTHER_GAME], ids=['no game', 'another game'])
def test_a_question_goes_with_its_game(page: Page, portal: Portal, status, button, confirm, replaced_by):
    current = {'answer': examples.managed(status)}
    page.route('**/games/current', lambda route: route.fulfill(json=current['answer']))
    _serve(page, '**/templates', {'success': True, 'deployment_groups': []})
    changes = []
    page.on('request', lambda request: changes.append(request.url)
            if request.method != 'GET' and '/koth/api/' in request.url else None)
    page.clock.install()
    portal.open(page, 'staff', '/admin/koth')
    page.get_by_role('button', name=button, exact=True).click()
    expect(_dialog(page).get_by_role('button', name=confirm, exact=True)).to_be_visible()

    current['answer'] = replaced_by
    page.clock.fast_forward(31_000)
    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(page.locator('#notice')).to_contain_text('Friday Game is no longer the current game')
    # The button that had the focus is gone.
    expect(page.get_by_role('heading', level=1)).to_be_focused()
    assert changes == []


# The same in the moment before the page has noticed.
def test_a_change_names_the_game_it_was_asked_for(page: Page, portal: Portal):
    current = {'answer': examples.managed()}
    page.route('**/games/current', lambda route: route.fulfill(json=current['answer']))
    sent = []

    def refuse(route):
        sent.append(route.request.url)
        route.fulfill(status=404, json={'error': 'not found'})

    page.route(re.compile(r'/games/\d+/end$'), refuse)
    portal.open(page, 'staff', '/admin/koth')
    page.get_by_role('button', name='End game').click()
    current['answer'] = ANOTHER_GAME
    _dialog(page).get_by_role('button', name='End game').click()
    expect(page.locator('#notice')).to_contain_text('This is no longer there.')
    expect(page.locator('#game-panel h2')).to_have_text('Other Game')
    assert [url.rpartition('/games/')[2] for url in sent] == ['1/end']


# Catches a lost answer that is looked up in the next game.
def test_a_lost_answer_is_looked_up_in_the_same_game(page: Page, portal: Portal):
    current = {'answer': examples.managed(flags=False)}
    page.route('**/games/current', lambda route: route.fulfill(json=current['answer']))
    page.route('**/games/1/flags', lambda route: route.fulfill(status=502, body='gateway'))
    portal.open(page, 'staff', '/admin/koth')
    page.get_by_role('button', name='Add flag').click()
    for label, value in (('name', 'mail spool'), ('value', 'flag{example-1}'), ('points', '5')):
        _dialog(page).get_by_label(label, exact=True).fill(value)
    # The next game has a flag that looks the same.
    current['answer'] = {**ANOTHER_GAME, 'flags': [
        {**flag, 'box_id': None} for flag in examples.managed()['flags']]}
    _dialog(page).get_by_role('button', name='Add').click()
    expect(_dialog(page).get_by_role('alert')).to_contain_text('did not confirm')
    expect(_dialog(page).get_by_role('button', name='Add')).to_be_disabled()


# Catches flags and tokens that stay in the page when nobody sees them any more.
@pytest.mark.parametrize('end', ['gone', 'replaced', 'no access'])
def test_secrets_leave_the_page_with_their_game(page: Page, portal: Portal, end):
    answers = {'now': lambda route: route.fulfill(json=examples.managed())}
    page.route('**/games/current', lambda route: answers['now'](route))
    _serve(page, '**/templates', {'success': True, 'deployment_groups': []})
    page.clock.install()
    portal.open(page, 'staff', '/admin/koth')
    page.get_by_role('button', name='show the value of mail spool, flag 1').click()
    page.get_by_role('button', name='show the token of Team 1').click()
    assert 'flag{example-1}' in page.content() and 'example-token-of-team-1' in page.content()

    answers['now'] = {
        'gone': lambda route: route.fulfill(json={'game': None}),
        'replaced': lambda route: route.fulfill(json=ANOTHER_GAME),
        'no access': lambda route: route.fulfill(status=403, json={'error': 'Administrators only.'}),
    }[end]
    page.clock.fast_forward(31_000)
    shown = {'gone': '#new-game', 'replaced': '#game', 'no access': '#game-loading'}[end]
    expect(page.locator(shown)).to_be_visible()
    if end == 'replaced':
        expect(page.locator('#game-panel h2')).to_have_text('Other Game')
    assert 'flag{example-1}' not in page.content() and 'example-token-of-team-1' not in page.content()


def test_switches_change_the_game(page: Page, portal: Portal):
    portal.game()
    portal.open(page, 'staff', '/admin/koth')
    page.get_by_label('Show the hosts to players').uncheck()
    expect(page.locator('#notice')).to_contain_text('Saved.')
    expect(page.get_by_label('Show the hosts to players')).not_to_be_checked()
    expect(page.get_by_label('Show the hosts to players')).to_be_focused()
    with portal.app.app_context():
        game = KothGame.query.one()
        assert (game.show_network_map, game.show_scoreboard) == (False, True)


# Catches a game that looks current without a connection, a switch that looks
# changed although nothing was sent, and a form that is emptied.
def test_offline_staff_keep_the_game_and_change_nothing(page: Page, portal: Portal):
    portal.game()
    portal.open(page, 'staff', '/admin/koth')
    switch = page.get_by_label('Show the hosts to players')
    expect(switch).to_be_checked()
    page.get_by_label('port of the listener').fill('4444')
    sent = _sent(page, 'PATCH', '/koth/api/')
    page.context.set_offline(True)
    _expect_connection(page.locator('#game-problem'), 'This device is offline.', LAST_SEEN)
    expect(page.locator('#game-panel .panel__head')).to_contain_text(re.compile(r', last seen \d\d:\d\d'))
    switch.click()
    _expect_connection(page.locator('#notice'), 'This device is offline, so nothing was sent.')
    expect(switch).to_be_checked()
    assert sent == []

    page.context.set_offline(False)
    expect(page.locator('#game-problem')).to_be_empty()
    expect(page.locator('#game-panel')).not_to_contain_text('last seen')
    expect(page.locator('#notice')).to_contain_text('This device is online again. Nothing was sent, so try again.')
    expect(page.get_by_label('port of the listener')).to_have_value('4444')
    switch.click()
    expect(page.locator('#notice')).to_contain_text('Saved.')
    expect(switch).not_to_be_checked()


# Catches a change that is called refused although only its answer is missing.
def test_a_change_without_an_answer_is_not_called_refused(page: Page, portal: Portal):
    portal.game()
    page.route(re.compile(r'/koth/api/games/\d+$'), lambda route: route.fulfill(status=502, body='gateway'))
    portal.open(page, 'staff', '/admin/koth')
    page.get_by_label('Show the hosts to players').click()
    _expect_connection(page.locator('#notice'), 'It may have worked: look before you try again.')


# Catches a button that loses the focus because its word changes.
def test_a_secret_is_shown_and_hidden_with_the_keyboard(page: Page, portal: Portal):
    _serve(page, '**/games/current', examples.managed())
    portal.open(page, 'staff', '/admin/koth')
    for what in ('the value of mail spool, flag 1', 'the token of Team 1'):
        page.get_by_role('button', name=f'show {what}').focus()
        page.keyboard.press('Enter')
        expect(page.get_by_role('button', name=f'hide {what}')).to_be_focused()
        page.keyboard.press('Enter')
        expect(page.get_by_role('button', name=f'show {what}')).to_be_focused()


# Catches a switch that shows what was pressed and not what is true.
@pytest.mark.parametrize('text', ['Show the scoreboard to players', 'Show the hosts to players'])
def test_a_refused_switch_says_why_and_goes_back(page: Page, portal: Portal, text):
    portal.game()
    page.route(re.compile(r'/koth/api/games/\d+$'), lambda route: route.fulfill(
        status=409, json={'error': 'settings are unavailable'}))
    portal.open(page, 'staff', '/admin/koth')
    page.get_by_label(text).click()
    expect(page.locator('#notice')).to_contain_text('settings are unavailable')
    expect(page.locator('#notice .bad')).to_have_text('error')
    expect(page.get_by_label(text)).to_be_checked()


def test_scoring_and_time_are_changed(page: Page, portal: Portal):
    portal.game()
    portal.open(page, 'staff', '/admin/koth')
    page.get_by_label('check the hosts every (seconds)').fill('20')
    page.get_by_label('teams claim a host with').select_option('beacon')
    page.get_by_role('button', name='Save').click()
    expect(page.locator('#notice')).to_contain_text('The scoring was saved.')
    page.get_by_label('minutes to add').fill('30')
    page.get_by_role('button', name='add minutes').click()
    expect(page.locator('#notice')).to_contain_text('Minutes added: 30.')
    with portal.app.app_context():
        game = KothGame.query.one()
        assert (game.scan_interval_sec, game.claim_mode, game.duration_minutes) == (20, 'beacon', 30)


def test_flags_are_added_changed_uploaded_and_removed(page: Page, portal: Portal):
    portal.game()
    portal.open(page, 'staff', '/admin/koth')
    rows = page.locator('#flags tbody tr')
    expect(rows).to_have_count(1)
    assert 'flag{one}' not in page.content()
    page.get_by_role('button', name='show the value of mail spool').click()
    expect(rows.first).to_contain_text('flag{one}')

    page.get_by_role('button', name='Add flag').click()
    for label, value in (('name', 'vault key'), ('value', 'flag{two}'), ('points', '2.5')):
        _dialog(page).get_by_label(label, exact=True).fill(value)
    _dialog(page).get_by_label('host').select_option('vault')
    _dialog(page).get_by_role('button', name='Add').click()
    expect(rows.nth(1)).to_contain_text('vault key')

    page.get_by_role('button', name='edit vault key').click()
    _dialog(page).get_by_label('points').fill('7')
    _dialog(page).get_by_role('button', name='Save').click()
    expect(rows.nth(1)).to_contain_text('7')

    page.get_by_role('button', name='Upload YAML').click()
    upload = _dialog(page).get_by_label('file')
    upload.set_input_files({'name': 'flags.yaml', 'mimeType': 'text/yaml',
                            'buffer': b'- {name: a, value: b, box_name: nowhere}'})
    _dialog(page).get_by_role('button', name='Upload').click()
    expect(_dialog(page).get_by_role('alert')).to_contain_text("row 0: box_name 'nowhere'")
    upload.set_input_files({'name': 'flags.yaml', 'mimeType': 'text/yaml',
                            'buffer': b'- {name: third, value: b, points: 1}'})
    _dialog(page).get_by_role('button', name='Upload').click()
    expect(rows).to_have_count(3)
    expect(page.locator('#notice')).to_contain_text('Flags added: 1.')

    page.get_by_role('button', name='remove third').click()
    _dialog(page).get_by_role('button', name='Remove').click()
    expect(rows).to_have_count(2)


def test_a_scored_flag_is_removed_after_a_second_question(page: Page, portal: Portal):
    portal.game()
    page.context.request.post(f'{portal.url}/auth/login', form={'login_id': 'player', 'password': 'player'})
    page.context.request.post(f'{portal.url}/koth/api/flags/submit', data={'value': 'flag{one}'})
    deleted = _sent(page, 'DELETE', '/flags/')
    portal.open(page, 'staff', '/admin/koth')
    page.get_by_role('button', name='remove mail spool').click()
    _dialog(page).get_by_role('button', name='Remove').click()
    expect(_dialog(page)).to_contain_text('1 team has already submitted mail spool.')
    expect(page.locator('#flags tbody tr')).to_have_count(1)
    _dialog(page).get_by_role('button', name='Remove anyway').click()
    expect(page.get_by_text('This game has no flags yet.')).to_be_visible()
    assert [request.url.partition('?')[2] for request in deleted] == ['', 'force=1']


def test_a_new_token_replaces_the_old_one(page: Page, portal: Portal):
    portal.game()
    portal.open(page, 'staff', '/admin/koth')
    page.get_by_role('button', name='new token for Red').click()
    _dialog(page).get_by_role('button', name='New token').click()
    expect(page.locator('#notice')).to_contain_text('Red has a new token.')
    page.get_by_role('button', name='show the token of Blue').click()
    expect(page.locator('#teams')).to_contain_text('token-of-blue')
    with portal.app.app_context():
        assert KothTeam.query.filter_by(color='red').one().submission_token != 'token-of-red'


def test_a_draft_is_created_and_deleted(page: Page, portal: Portal):
    with portal.app.app_context():
        db.session.add_all([StudentGroup(name='one', display_name='One'),
                            StudentGroup(name='two', display_name='Two')])
        db.session.commit()
    _serve(page, '**/templates', {'success': True, 'deployment_groups': [
        {'display_name': 'Arena', 'koth_mode': True}, {'display_name': 'Other lab'}]})
    portal.open(page, 'staff', '/admin/koth')
    expect(page.locator('#game-lab option')).to_have_text(['choose a lab', 'Arena'])
    page.get_by_label('name').fill('Final')
    page.get_by_label('lab', exact=True).select_option('Arena')
    page.get_by_label('external VLAN').fill('150')
    page.get_by_label('internal VLAN').fill('150')
    page.get_by_label('Two').check()
    page.get_by_role('button', name='Create draft').click()
    expect(page.locator('#notice')).to_contain_text('must be different')
    expect(page.get_by_label('name')).to_have_value('Final')
    page.get_by_label('internal VLAN').fill('250')
    page.get_by_role('button', name='Create draft').click()
    expect(page.locator('#notice')).to_contain_text('Final is a draft now.')
    expect(page.locator('#new-game')).to_be_hidden()
    expect(page.locator('#teams tbody tr')).to_contain_text(['Two'])
    with portal.app.app_context():
        assert KothGame.query.one().duration_minutes is None

    page.get_by_role('button', name='Delete draft').click()
    _dialog(page).get_by_role('button', name='Delete').click()
    expect(page.locator('#new-game')).to_be_visible()
    expect(page.get_by_label('name')).to_have_value('')


# Catches a deploy that is called running, or failed, before the portal says so.
def test_a_deploy_is_watched_until_the_portal_says_how_it_ended(page: Page, portal: Portal):
    current = {'answer': examples.managed('draft')}
    page.route('**/games/current', lambda route: route.fulfill(json=current['answer']))
    held = []
    page.route('**/games/1/deploy', lambda route: held.append(route))
    portal.open(page, 'staff', '/admin/koth')
    page.get_by_role('button', name='Deploy').click()
    _dialog(page).get_by_role('button', name='Deploy').click()
    panel = page.locator('#game-panel')
    expect(panel.locator('.panel__head .warn')).to_have_text('deploying')
    expect(panel.get_by_role('button', name='Deploy')).to_be_disabled()

    # The answer gets lost; the portal goes on.
    current['answer'] = examples.managed('deploying')
    expect(panel.get_by_role('button', name='Force reset')).to_be_visible(timeout=8000)
    held[0].fulfill(status=504, body='gateway')
    expect(page.locator('#notice')).to_contain_text('did not confirm')
    expect(panel.locator('.panel__head .warn')).to_have_text('deploying')
    current['answer'] = examples.managed('active')
    expect(panel.locator('.panel__head .ok')).to_have_text('running', timeout=8000)
    assert len(held) == 1


def test_a_reset_of_a_living_deploy_is_refused(page: Page, portal: Portal):
    _serve(page, '**/games/current', examples.managed('deploying'))
    _serve(page, '**/games/1/force-reset', {'error': 'This game is still being deployed.'}, status=409)
    portal.open(page, 'staff', '/admin/koth')
    page.get_by_role('button', name='Force reset').click()
    _dialog(page).get_by_role('button', name='Reset').click()
    expect(page.locator('#notice')).to_contain_text('This game is still being deployed.')


# Catches the form for a new game while the hosts of the old one are destroyed.
def test_an_ending_game_stays_until_its_hosts_are_gone(page: Page, portal: Portal):
    current = {'answer': examples.managed()}
    page.route('**/games/current', lambda route: route.fulfill(json=current['answer']))
    held = []
    page.route('**/games/1/end', lambda route: held.append(route))
    portal.open(page, 'staff', '/admin/koth')
    page.get_by_role('button', name='End game').click()
    _dialog(page).get_by_role('button', name='End game').click()
    current['answer'] = {'game': None}
    with page.expect_response('**/games/current', timeout=8000):
        pass
    expect(page.locator('#game-panel .panel__head .warn')).to_have_text('ending')
    expect(page.locator('#new-game')).to_be_hidden()
    held[0].fulfill(body=json.dumps({'game': {}, 'destroyed_vms': 5}), content_type='application/json')
    expect(page.locator('#notice')).to_contain_text('Friday Game has ended. Machines destroyed: 5.')
    expect(page.locator('#new-game')).to_be_visible()


def test_other_actions_reach_the_portal(page: Page, portal: Portal):
    _serve(page, '**/games/current', examples.managed())
    _serve(page, '**/games/1/refresh-ips', {'updated': 2, 'boxes': []})
    _serve(page, '**/games/1/redeploy', {'error': 'redeploy blocked: VM 7 not confirmed gone'}, status=409)
    portal.open(page, 'staff', '/admin/koth')
    page.get_by_role('button', name='Refresh addresses').click()
    expect(page.locator('#notice')).to_contain_text('Hosts with a new address: 2.')
    page.get_by_role('button', name='Redeploy').click()
    _dialog(page).get_by_role('button', name='Redeploy').click()
    expect(page.locator('#notice')).to_contain_text('VM 7 not confirmed gone')
