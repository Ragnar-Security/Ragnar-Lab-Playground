"""The game that runs in the preview, and /preview/game, where you are on its hosts.

Checks, points, events and pages are those of the portal. Pretended is only what
the portal looks at from outside: the claim file, the listener and the services
of each host, which the pretend Proxmox server keeps (proxmox.py). Two rivals
write their token there as a player would, and submit flags on the page for it.
On /preview/game you do the same for your own team.

start() sets both in motion; the page is always there.
"""

import logging
import random
import time
from datetime import datetime, timedelta

from flask import flash, redirect, request, session

from app import koth_scorer
from app.models import (
    KothBox, KothFlag, KothFlagSubmission, KothGame, KothTeam, StudentGroupMember, User, VMRecord,
    db)
from app.page_context import render_page
from app.routes.pages import page_login_required
from tests.preview.proxmox import NOBODY

logger = logging.getLogger('preview')

# A team with one of these accounts is played by whoever looks at the preview.
PLAYERS = ('student', 'player', 'newcomer')
# Seconds between two moves of the rivals, and how long they leave a host alone
# that somebody has just taken
PAUSE, LEFT_ALONE = (20, 40), timedelta(seconds=75)


def _running_game():
    return KothGame.query.filter_by(is_active=True, status='active').first()


def _hosts(game, server):
    """The (box, machine on the pretend server) pairs of the hosts that are up."""
    numbers = dict(db.session.query(VMRecord.id, VMRecord.vmid).filter_by(
        koth_game_id=game.id, destroyed=False).all())
    pairs = [(box, server.guests.get(numbers.get(box.vm_record_id)))
             for box in KothBox.query.filter_by(game_id=game.id).order_by(KothBox.id)]
    return [(box, guest) for box, guest in pairs if guest and guest['status'] == 'running']


# ---- What somebody on a host can do ----------------------------------------------

def write_claim_file(box, guest, token):
    guest.setdefault('files', {})[box.claim_file_path] = f'{token}\n'


def start_listener(game, guest, token):
    guest['listener'] = (game.claim_port, f'{token}\n')


def stop_listener(guest):
    guest.pop('listener', None)


def switch_service(guest, port):
    """Stops a service, or starts it again. Returns whether it runs now."""
    stopped = guest.setdefault('stopped_ports', set())
    stopped.symmetric_difference_update({port})
    return port not in stopped


# ---- The rivals ------------------------------------------------------------------

def _rivals(game):
    played = {group_id for (group_id,) in db.session.query(StudentGroupMember.group_id)
              .join(User, User.id == StudentGroupMember.user_id).filter(User.login_id.in_(PLAYERS))}
    return [team for team in KothTeam.query.filter_by(game_id=game.id).order_by(KothTeam.id)
            if team.student_group_id not in played]


def _take_a_host(game, team, hosts):
    free = [(box, guest) for box, guest in hosts if box.owner_team_id != team.id
            and (box.claimed_at is None or datetime.now() - box.claimed_at > LEFT_ALONE)]
    if not free:
        return
    box, guest = random.choice(free)
    # Whoever takes a host ends what the others have left running there.
    stop_listener(guest)
    with_listener = game.claim_mode == 'beacon' or (game.claim_mode == 'both' and random.random() < 0.25)
    if with_listener:
        start_listener(game, guest, team.submission_token)
    else:
        write_claim_file(box, guest, team.submission_token)


def _disturb_a_service(hosts):
    """Brings back a service that is down, or stops one."""
    services = [(guest, service['port']) for box, guest in hosts for service in box.services or []]
    down = [(guest, port) for guest, port in services if port in guest.get('stopped_ports', ())]
    if down or services:
        switch_service(*random.choice(down or services))


def _flag_to_submit(game, team):
    """(member of the team, a flag it has not submitted yet), or None."""
    done = {flag_id for (flag_id,) in db.session.query(KothFlagSubmission.flag_id).filter_by(
        game_id=game.id, team_id=team.id, accepted=True)}
    flags = [flag for flag in KothFlag.query.filter_by(game_id=game.id) if flag.id not in done]
    member = (User.query.join(StudentGroupMember, StudentGroupMember.user_id == User.id)
              .filter(StudentGroupMember.group_id == team.student_group_id).first())
    return (member, random.choice(flags)) if flags and member else None


def _submit(app, user_id, session_version, value):
    """As the player page does it."""
    client = app.test_client()
    with client.session_transaction() as signed_in:
        signed_in['user_id'], signed_in['session_version'] = user_id, session_version
    client.post('/koth/api/flags/submit', json={'value': value})


def rival_move(app, with_flag=None):
    """One of the rivals takes a host; now and then a service changes, or a rival
    submits a flag. Does nothing while no game runs."""
    submission = None
    with app.app_context():
        game = _running_game()
        rivals = _rivals(game) if game else []
        if not rivals:
            return
        hosts = _hosts(game, app.extensions['preview_proxmox'])
        _take_a_host(game, random.choice(rivals), hosts)
        if random.random() < 0.5:
            _disturb_a_service(hosts)
        if with_flag if with_flag is not None else random.random() < 0.15:
            found = _flag_to_submit(game, random.choice(rivals))
            if found:
                member, flag = found
                submission = member.id, member.session_version, flag.value
    if submission:
        _submit(app, *submission)


def _play(app):
    # The first check then finds somebody on two hosts already.
    for _ in range(2):
        rival_move(app, with_flag=False)
    while True:
        time.sleep(random.uniform(*PAUSE))
        try:
            rival_move(app)
        except Exception:
            # A game that ends in the middle of a move is no reason to stop.
            logger.exception('The rivals have missed a move')


def start(app, in_a_thread):
    """Starts the portal's own checks of the hosts, and the rivals."""
    koth_scorer.start_scheduler(app)
    in_a_thread(lambda: _play(app))


# ---- The page --------------------------------------------------------------------

def _act(game, server):
    """Does what was pressed. Returns the sentence about it, and its kind."""
    action, _, rest = request.form.get('do', '').partition(':')
    number, _, port = rest.partition(':')
    chosen = number or request.form.get('host', '')
    box, guest = next(((box, guest) for box, guest in _hosts(game, server) if str(box.id) == chosen),
                      (None, None))
    if box is None:
        return 'Choose a host first.', 'bad'
    session['pretend_host'] = box.id
    if action == 'stop-listener':
        stop_listener(guest)
        return f'The listener on {box.name} has stopped.', 'ok'
    if action == 'service':
        runs = switch_service(guest, int(port))
        return f"Port {port} on {box.name} is {'open' if runs else 'closed'} now.", 'ok'

    token = request.form.get('token', '').strip()
    session['pretend_token'] = token
    if not token:
        return 'Paste the token of your team first. The game page shows it.', 'bad'
    if action == 'listener':
        start_listener(game, guest, token)
        return f'A listener with your token runs on {box.name}.', 'ok'
    write_claim_file(box, guest, token)
    if 'listener' in guest:
        return (f'Your token is in the claim file of {box.name}. But a listener still runs there, '
                'and it counts before the file: stop it.'), 'warn'
    return f'Your token is in the claim file of {box.name}.', 'ok'


def _host_rows(game, server):
    """What the page shows of each host: whose token is where, and its services."""
    names = {team.submission_token: team.display_name
             for team in KothTeam.query.filter_by(game_id=game.id)}

    def whose(text):
        token = (text or NOBODY).strip()
        return 'nobody' if token == NOBODY.strip() else names.get(token, 'not a token of this game')

    return [{
        'id': box.id, 'name': box.name, 'path': box.claim_file_path,
        'file': whose(guest.get('files', {}).get(box.claim_file_path)),
        'listener': whose(guest['listener'][1]) if 'listener' in guest else None,
        'services': [{'name': service['name'], 'port': service['port'],
                      'runs': service['port'] not in guest.get('stopped_ports', ())}
                     for service in box.services or []],
    } for box, guest in _hosts(game, server)]


def register(app):
    server = app.extensions['preview_proxmox']

    @page_login_required
    def pretend_hosts(user):
        game = _running_game()
        if request.method == 'POST':
            if game is not None:
                flash(*_act(game, server))
            return redirect('/preview/game')
        return render_page(
            'pretend_hosts.html', user, 'koth', game=game,
            hosts=_host_rows(game, server) if game else [],
            flags=KothFlag.query.filter_by(game_id=game.id).order_by(KothFlag.id).all() if game else [],
            token=session.get('pretend_token', ''), chosen=session.get('pretend_host'))

    app.add_url_rule('/preview/game', 'pretend_hosts', pretend_hosts, methods=['GET', 'POST'])

    @app.after_request
    def link_to_the_hosts(response):
        """The game page of the portal knows nothing of the preview."""
        if request.path == '/koth' and response.status_code == 200:
            place = '<p class="clock" id="koth-clock"></p>'
            link = '\n  <a class="button" href="/preview/game">Pretend hosts</a>'
            response.set_data(response.get_data(as_text=True).replace(place, place + link, 1))
        return response
