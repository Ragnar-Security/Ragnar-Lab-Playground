"""Player + spectator KOTH routes (read-only state, my-team, SSE stream)."""

import hmac
import json
import logging
import random
import threading
import time
from functools import lru_cache
from flask import current_app, jsonify, request, Response
from sqlalchemy.exc import IntegrityError

from ..auth import login_required, get_authenticated_user
from ..config import KOTH_STREAM_REVALIDATE_SEC
from ..models import (
    db, User, KothGame, KothTeam, KothBox, KothFlag, KothFlagSubmission,
    KothClaimEvent, StudentGroupMember,
)
from ..page_context import render_page
from .koth import koth_bp
from .pages import page_login_required
from .. import access_changes, koth_addresses, koth_scorer

logger = logging.getLogger(__name__)

# Module-level so a test can shorten them.
STREAM_REVALIDATE_SEC = KOTH_STREAM_REVALIDATE_SEC
# Longest silence on an open stream. The ping keeps proxies from closing it, and
# proves to the page that the stream still works: static/js/pages/koth.js gives
# it up after three times this long without any event.
STREAM_KEEPALIVE_SEC = 15
PING = 'event: ping\ndata: {}\n\n'

# The supported single worker shares one visibility lookup across all
# streams. A settings request drops it before it answers, so every frame
# selected after the answer, buffered ones included, follows the new settings.
_stream_policy_lock = threading.Lock()
_STREAM_POLICY = 'koth_stream_policy'

# When somebody's access changes, every stream looks its viewer up, and all of
# them at the next tick. This many at a time, so that requests still find a
# free database connection.
_viewer_checks = threading.BoundedSemaphore(20)


def commit_visibility_settings():
    # Commit before taking the lock: a commit can wait for a row that another
    # request holds while it waits for this lock. A stream that read the old
    # settings stores them under the lock, so the drop comes after it.
    db.session.commit()
    with _stream_policy_lock:
        current_app.extensions.pop(_STREAM_POLICY, None)


def _stream_policy(app, game_id):
    with _stream_policy_lock:
        cached = app.extensions.get(_STREAM_POLICY)
        if cached is not None and cached[0] == game_id:
            return cached[1]
        with app.app_context():
            row = (db.session.query(KothGame.show_scoreboard, KothGame.show_network_map)
                   .filter_by(id=game_id).first())
            app.extensions[_STREAM_POLICY] = (game_id, tuple(row) if row else (False, False))
        return app.extensions[_STREAM_POLICY][1]


@lru_cache(maxsize=32)
def _decode_event(frame):
    event_line, _, body = frame.partition('\n')
    return event_line.removeprefix('event: '), json.loads(body.removeprefix('data: '))


@lru_cache(maxsize=64)
def _scan_for(frame, audience, open_machines):
    """The frame an audience gets instead of a published scan."""
    _, payload = _decode_event(frame)
    view = koth_scorer.state_view(payload, audience, open_machines)
    return f'event: scan\ndata: {json.dumps(view)}\n\n'


def _frame_for(app, frame, game_id, admin, team_id):
    """What a viewer gets for a published frame of the game they follow; None
    for nothing."""
    if frame is None:
        return PING
    if game_id is None:
        return None
    event, payload = _decode_event(frame)
    if game_id != (payload['game']['id'] if event == 'scan' else payload.get('game_id')):
        return None
    if event == 'game_ended':
        return frame
    # May wait for the database, so nothing is decided before it.
    show_scores, show_map = _stream_policy(app, game_id)
    if event == 'scan':
        if koth_scorer.is_retired(payload):
            return None
        return _scan_for(
            frame, koth_scorer.Audience.of(admin, team_id, show_scores, show_map),
            koth_addresses.open_machines(payload['lab']))
    may_see = (admin or payload['team_id'] == team_id
               or show_map and (event == 'claim' or event == 'flag' and show_scores))
    return frame if may_see else None


def _active_game():
    return KothGame.query.filter_by(is_active=True).first()


def _is_admin(user):
    return bool(user and user.is_admin)


def _user_team(game_id, user_id):
    return (KothTeam.query
            .join(StudentGroupMember, StudentGroupMember.group_id == KothTeam.student_group_id)
            .filter(KothTeam.game_id == game_id, StudentGroupMember.user_id == user_id)
            .first())


@koth_bp.route('/koth', methods=['GET'])
@page_login_required
def player_page(user):
    return render_page('pages/koth.html', user, 'koth')


@koth_bp.route('/koth/api/state', methods=['GET'])
@login_required
def state():
    user = get_authenticated_user()
    game = _active_game()
    if game is None:
        return ('', 204)
    teams = KothTeam.query.filter_by(game_id=game.id).all()
    boxes = KothBox.query.filter_by(game_id=game.id).all()
    team = _user_team(game.id, user.id)
    audience = koth_scorer.Audience.of(_is_admin(user), team.id if team else None,
                                       game.show_scoreboard, game.show_network_map)
    return jsonify(koth_scorer.state_view(
        koth_scorer.build_state_payload(game, teams, boxes), audience,
        koth_addresses.open_machines(game.deployment_group_name)))


@koth_bp.route('/koth/api/my-team', methods=['GET'])
@login_required
def my_team():
    """The viewer's own team with its token. No team is an ordinary answer, not
    an error: staff and spectators open the page too."""
    user = get_authenticated_user()
    game = _active_game()
    team = _user_team(game.id, user.id) if game else None
    return jsonify({'team': team.to_dict(include_token=True) if team else None})


@koth_bp.route('/koth/api/flags/submit', methods=['POST'])
@login_required
def submit_flag():
    """Player submits a flag UUID via the website (session-authed).

    Team identity comes from session -> StudentGroupMember -> KothTeam.
    Returns:
      200 {accepted: true,  points: N, flag_name: ...}  on first match
      200 {accepted: false, reason: 'duplicate'}        already accepted by this team
      200 {accepted: false}                             value did not match any flag
      403  user is not on a participating team
      404  no active game
    """
    user = get_authenticated_user()
    game = _active_game()
    if game is None:
        return jsonify({'error': 'no active game'}), 404
    team = _user_team(game.id, user.id)
    if team is None:
        return jsonify({'error': 'you are not on a participating team'}), 403

    data = request.get_json(silent=True)
    value = data.get('value') if isinstance(data, dict) else None
    value = value.strip() if isinstance(value, str) else ''
    if not value:
        return jsonify({'error': 'value must be a non-empty string'}), 400
    try:
        value_bytes = value.encode('utf-8')
    except UnicodeEncodeError:
        return jsonify({'error': 'value must be valid Unicode'}), 400

    # Compare bytes so non-ASCII flag values get the same comparison as ASCII.
    candidates = KothFlag.query.filter_by(game_id=game.id).all()
    matched = None
    for f in candidates:
        if hmac.compare_digest(f.value.encode('utf-8'), value_bytes):
            matched = f
            break

    if matched is None:
        if candidates:
            db.session.add(KothFlagSubmission(
                game_id=game.id, flag_id=candidates[0].id,
                team_id=team.id, accepted=False,
                submitted_by_user_id=user.id))
            db.session.commit()
        return jsonify({'accepted': False}), 200

    # One-time-per-team: each flag awards bonus points to a team exactly
    # once. Wrong-value attempts above are recorded as accepted=False for
    # audit and DON'T burn the team's chance — they can keep guessing.
    # Backed by uq_koth_flag_sub_accepted on (flag_id, team_id,
    # accepted_singleton), NULL for rejected rows, which would also reject
    # the duplicate at the DB level.
    existing = KothFlagSubmission.query.filter_by(
        flag_id=matched.id, team_id=team.id, accepted=True).first()
    if existing:
        return jsonify({'accepted': False, 'reason': 'duplicate'}), 200

    db.session.add(KothFlagSubmission(
        game_id=game.id, flag_id=matched.id, team_id=team.id,
        accepted=True, submitted_by_user_id=user.id))
    db.session.add(KothClaimEvent(
        game_id=game.id, box_id=matched.box_id, team_id=team.id,
        event_type='flag', points_delta=matched.points,
        meta={'flag_id': matched.id, 'flag_name': matched.name,
              'submitted_by_user_id': user.id}))
    try:
        db.session.commit()
    except IntegrityError:
        # The check-then-insert above has a race window: two concurrent
        # POSTs from the same team can both pass the check and try to
        # insert. uq_koth_flag_sub_accepted then rejects the second one.
        # Convert it to the same friendly response
        # the synchronous duplicate-check returns instead of bubbling a 500.
        db.session.rollback()
        return jsonify({'accepted': False, 'reason': 'duplicate'}), 200

    # No KothScoreSnapshot bump here. koth_scorer.latest_scores combines
    # the team's live tick score with the sum of accepted flag bonuses at
    # read time, so the bonus shows up on the next state fetch without
    # competing with the tick over the same value. See the docstring on
    # latest_scores for the race that prompted this split.
    logger.info("KOTH flag submitted: game %d team %d (%r) flag %r (+%s)",
                game.id, team.id, team.color, matched.name, matched.points)
    koth_scorer.event_bus.publish('flag', {
        'game_id': game.id, 'team_id': team.id, 'team_color': team.color,
        'flag_name': matched.name, 'points': matched.points,
    })
    return jsonify({
        'accepted': True,
        'points': matched.points,
        'flag_name': matched.name,
    }), 200


@koth_bp.route('/koth/api/stream', methods=['GET'])
@login_required
def stream():
    # SSE streams stay open for the entire client session (minutes to
    # hours), so capture the authenticated identity, and the game the stream
    # follows, for periodic checks after the request context is gone. Each
    # check uses a short-lived application context and returns its
    # connection immediately.
    #
    # Count first, then read the viewer again: the sign-in check has read them
    # before, and a change in between would go unnoticed.
    seen_changes = access_changes.count()
    db.session.rollback()
    user = get_authenticated_user()
    if user is None:
        return jsonify({'error': 'Authentication required'}), 401
    user_id = user.id
    session_version = user.session_version
    game = _active_game()
    followed_game_id = game.id if game else None
    is_admin = _is_admin(user)
    team = _user_team(followed_game_id, user_id) if game else None
    followed_team = (team.id, team.submission_token) if team else (None, None)
    app = current_app._get_current_object()
    db.session.remove()

    def revalidate(game_id):
        """Refresh audience and followed game, or close a revoked stream."""
        with _viewer_checks, app.app_context():
            account = db.session.get(User, user_id)
            if account is None or account.disabled or account.session_version != session_version:
                return None
            active = db.session.query(KothGame.id).filter_by(is_active=True).scalar()
            if game_id is not None and active != game_id:
                return None
            team = _user_team(active, user_id) if active else None
            return (active, _is_admin(account),
                    (team.id, team.submission_token) if team else (None, None))

    def gen():
        # Subscribe INSIDE the generator. A WSGI server that closes a
        # response iterable it never iterated calls generator.close()
        # without running the body, so a subscription taken in the view
        # would never hit the `finally` and would sit in the bus buffering
        # frames for the life of the process — and with max_requests=0
        # this worker never recycles to clear it.
        sub = koth_scorer.event_bus.subscribe()
        # The view of each audience is made and serialized once, not once
        # per tab.
        # Every stream wakes on the same publish, so a check on each wake
        # ran once per open tab per tick, all at once: one pooled DB
        # connection each (measured: pool peak = open tabs). Check every
        # STREAM_REVALIDATE_SEC instead, from a random phase so tabs opened
        # together do not check on the same tick. The wait is cut short at
        # the check deadline, so a revoked session or an ended game loses
        # its stream within STREAM_REVALIDATE_SEC even when nothing is
        # published.
        # A change the portal itself makes to somebody's access does not wait
        # for that: the number in access_changes is compared before every
        # frame, also between two frames that were buffered together, because
        # a slow reader may take the second one much later. It is compared
        # again when the frame is ready, because choosing it may have waited
        # for the database; nothing waits between that and the sending.
        game_id, admin, own_team, seen = (
            followed_game_id, is_admin, followed_team, seen_changes)
        next_check = time.monotonic() + random.uniform(0, STREAM_REVALIDATE_SEC)
        try:
            # Tell the browser not to hammer us if the stream drops. The ping
            # comes with it, so that the page need not wait for its first news.
            yield f'retry: 5000\n{PING}'
            while True:
                wait = min(STREAM_KEEPALIVE_SEC, next_check - time.monotonic())
                for frame in sub.drain(timeout=max(0.0, wait)) or [None]:
                    is_ready = False
                    while not is_ready:
                        while seen != access_changes.count() or time.monotonic() >= next_check:
                            seen = access_changes.count()
                            audience = revalidate(game_id)
                            if audience is None:
                                return
                            team_before, followed_before = own_team, game_id
                            game_id, admin, own_team = audience
                            next_check = time.monotonic() + STREAM_REVALIDATE_SEC
                            if followed_before is not None and own_team != team_before:
                                # Another team or a new token. The page asks for
                                # it; a token is never sent over the stream.
                                yield "event: team\ndata: {}\n\n"
                        outgoing = _frame_for(app, frame, game_id, admin, own_team[0])
                        is_ready = seen == access_changes.count()
                    if outgoing is None:
                        continue
                    yield outgoing
                    if outgoing.startswith('event: game_ended\n'):
                        return
        finally:
            koth_scorer.event_bus.unsubscribe(sub)

    # No stream_with_context: this generator never touches `request`, and
    # wrapping it pins a full Flask request context (and its environ) for
    # the lifetime of every open stream.
    return Response(gen(), mimetype='text/event-stream', headers={
        'Cache-Control': 'no-cache',
        # Defeat proxy buffering, which otherwise holds frames until a
        # buffer fills and makes the scoreboard look frozen.
        'X-Accel-Buffering': 'no',
    })
