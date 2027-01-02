"""KOTH scoring loop.

`run_tick(game_id)` runs one claim-reconcile + service-probe + score pass
and publishes the result. `start_scheduler(app)` drives it from an
APScheduler BackgroundScheduler bound to the active game's tick interval.

Shape of a tick, and why:

    auto-end check  ->  claim capture  ->  score  ->  one publish

Everything that touches the network is batched through
`app.concurrency.map_concurrent`, because the previous serial version
scaled as `boxes x (1 Proxmox API call + services x 2 s probe timeout)`.
At 22 boxes with a 12 s interval that routinely outran its own tick and
APScheduler dropped runs with "maximum number of running instances
reached". Network work now happens in two bounded fan-outs with no DB
session involvement, and every DB write happens on this greenlet.

Realtime fan-out lives in `app.koth_events`; the SSE endpoint subscribes
to `event_bus` there.
"""

import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, FrozenSet, List, NamedTuple, Optional, Tuple

from . import lab_topology
from .config import KOTH_SNAPSHOT_INTERVAL_SEC
from .koth_events import event_bus
from .koth_scanner import (
    DEFAULT_CONCURRENCY, probe_beacon, probe_beacons, probe_many, probe_port,
)
from .koth_scoring import compute_team_deltas
from .lab_network import lab_address
from .models import (
    db, KothGame, KothBox, KothTeam, KothScoreSnapshot, KothClaimEvent, VMRecord, _iso_local,
)

logger = logging.getLogger(__name__)

# Guest-agent reads fail for boxes that are powered off, have no agent
# installed, or whose agent has wedged. Retrying those every tick costs a
# full Proxmox round trip (and its timeout) for a result we already know.
# box_id -> (consecutive_failures, monotonic deadline before next attempt).
_claim_read_backoff: Dict[int, Tuple[int, float]] = {}
_BACKOFF_BASE_SEC = 15.0
_BACKOFF_MAX_SEC = 300.0

# Populating box IPs needs one guest-agent call per box. A box that never
# reports an IP would otherwise trigger that sweep on every single tick.
_last_ip_refresh: Dict[int, float] = {}
_IP_REFRESH_MIN_INTERVAL_SEC = 60.0

# Goes up when the boxes of the game are taken down for a redeploy. A state from
# before shows boxes that are gone, so it is not sent any more.
_arena = 0


# --- helpers --------------------------------------------------------------
def _primary_ip(box: KothBox) -> Optional[str]:
    for ip in (box.ips or []):
        if ip:
            return ip
    return None


def _parse_claim_token(raw: Optional[str]) -> Optional[str]:
    """First non-empty trimmed line of a claim payload, or None.

    Shared by the file reader and the beacon reader. Unknown tokens are
    handled by `_apply_claim`, not here.
    """
    if not raw:
        return None
    for line in raw.splitlines():
        candidate = line.strip()
        if candidate:
            return candidate
    return None


def _should_attempt_claim_read(box_id: int, now: float) -> bool:
    state = _claim_read_backoff.get(box_id)
    return state is None or now >= state[1]


def _note_claim_read(box_id: int, ok: bool, now: float) -> None:
    if ok:
        _claim_read_backoff.pop(box_id, None)
        return
    failures = _claim_read_backoff.get(box_id, (0, 0.0))[0] + 1
    delay = min(_BACKOFF_BASE_SEC * (2 ** (failures - 1)), _BACKOFF_MAX_SEC)
    _claim_read_backoff[box_id] = (failures, now + delay)


# --- claim capture --------------------------------------------------------
def _read_claim_files(boxes: List[KothBox]) -> Dict[int, Optional[str]]:
    """Read every eligible box's claim file through the Proxmox guest agent.

    Returns {box_id: raw file content or None}. Boxes in backoff, with no
    configured path, or with no live VMRecord are omitted entirely.

    The Proxmox calls run on a worker pool, so the (node, vmid, path)
    triples are resolved from the DB here, on the caller's greenlet —
    worker greenlets must never touch the session.
    """
    from .proxmox_service import get_proxmox_connection
    from .routes.utils import _read_guest_file

    now = time.monotonic()
    targets = []
    for box in boxes:
        if not box.claim_file_path or box.vm_record_id is None:
            continue
        if not _should_attempt_claim_read(box.id, now):
            continue
        vm = db.session.get(VMRecord, box.vm_record_id)
        if vm is None or vm.destroyed:
            continue
        targets.append((box.id, vm.node, vm.vmid, box.claim_file_path))
    if not targets:
        return {}

    try:
        proxmox = get_proxmox_connection()
    except Exception:
        logger.exception("tick: cannot get Proxmox connection for claim poll")
        return {}

    raws = map_concurrent_guest_reads(proxmox, targets, _read_guest_file)
    out: Dict[int, Optional[str]] = {}
    for (box_id, _node, _vmid, _path), raw in zip(targets, raws):
        _note_claim_read(box_id, raw is not None, now)
        out[box_id] = raw
    return out


def map_concurrent_guest_reads(proxmox, targets, reader):
    """Fan `reader(proxmox, node, vmid, path)` out over `targets`.

    Split out so tests can patch the reader without reaching into the
    concurrency helper.
    """
    from .concurrency import map_concurrent
    return map_concurrent(
        lambda t: reader(proxmox, t[1], t[2], t[3]),
        targets, concurrency=DEFAULT_CONCURRENCY, label='guest claim read')


def _read_claim_beacons(boxes: List[KothBox], port: int
                        ) -> Tuple[Dict[int, Optional[str]], Dict[int, str]]:
    """Connect to every box's claim beacon once.

    Returns ({box_id: token or None}, {box_id: 'open'|'closed'}). The
    status half is kept so the admin diagnostics can tell "no listener"
    apart from "listener up but silent".
    """
    targets = [(_primary_ip(box), port) for box in boxes]
    results = probe_beacons(targets, prober=probe_beacon)
    tokens: Dict[int, Optional[str]] = {}
    statuses: Dict[int, str] = {}
    for box, (status, raw) in zip(boxes, results):
        statuses[box.id] = status
        tokens[box.id] = _parse_claim_token(raw)
    return tokens, statuses


def _apply_claim(box: KothBox, token: Optional[str], source: str,
                 game: KothGame,
                 teams_by_token: Optional[Dict[str, KothTeam]] = None,
                 last_claim_at: Optional[Dict[int, datetime]] = None
                 ) -> Optional[dict]:
    """Reconcile one box's ownership against a captured token.

    Returns a `claim` event payload if ownership changed (the caller
    publishes it only AFTER commit, so SSE clients can never see a flip
    that later rolls back), else None. No-ops: empty token, token that
    matches no team in this game, token that matches the current owner,
    or an in-force per-game claim cooldown.

    `teams_by_token` and `last_claim_at` are the tick's batched lookups.
    Omit them and this loads its own — correct, but one query each, which
    is exactly what the per-box version used to cost.

    Side effects on a flip: sets `owner_team_id` / `claimed_at` and adds a
    KothClaimEvent to the session. Commit is the caller's job.
    """
    if token is None:
        return None
    if teams_by_token is None:
        teams_by_token = {t.submission_token: t
                          for t in KothTeam.query.filter_by(game_id=game.id).all()}
    if last_claim_at is None:
        last_claim_at = _last_claim_times(game.id)
    team = teams_by_token.get(token)
    if team is None:
        logger.debug("claim payload on box %d (%r) has unknown token %r",
                     box.id, box.name,
                     token[:8] + '...' if len(token) > 8 else token)
        return None
    if box.owner_team_id == team.id:
        return None
    # Stops a script that rewrites the claim source every tick from
    # flapping a box back and forth. claim_cooldown_sec=0 disables.
    if game.claim_cooldown_sec > 0:
        last = last_claim_at.get(box.id)
        if last is not None:
            since = datetime.now() - last
            if since < timedelta(seconds=game.claim_cooldown_sec):
                logger.debug("claim cooldown active on box %d: %.1fs since last",
                             box.id, since.total_seconds())
                return None
    prev_owner = box.owner_team_id
    box.owner_team_id = team.id
    box.claimed_at = datetime.now()
    last_claim_at[box.id] = box.claimed_at
    db.session.add(KothClaimEvent(
        game_id=game.id, box_id=box.id, team_id=team.id,
        event_type='claim',
        meta={'source': source, 'previous_owner_team_id': prev_owner},
    ))
    logger.info("KOTH claim: box %d (%r) -> team %d (%r) via %s",
                box.id, box.name, team.id, team.color, source)
    return {
        'game_id': game.id, 'box_id': box.id, 'team_id': team.id,
        'team_color': team.color, 'box_name': box.name,
    }


def _last_claim_times(game_id: int) -> Dict[int, datetime]:
    """Most recent claim timestamp per box, in ONE query.

    The old cooldown check ran a separate ordered query per box per tick.
    """
    rows = (db.session.query(KothClaimEvent.box_id,
                             db.func.max(KothClaimEvent.created_at))
            .filter(KothClaimEvent.game_id == game_id,
                    KothClaimEvent.event_type == 'claim')
            .group_by(KothClaimEvent.box_id).all())
    return {box_id: ts for box_id, ts in rows if box_id is not None and ts}


def _poll_claims(game: KothGame, boxes: List[KothBox]) -> int:
    """Capture ownership for every box and commit the flips.

    Which transport is used is `game.claim_mode`:
      'file'   — Proxmox guest-agent read of `KothBox.claim_file_path`.
      'beacon' — TCP read of the token the team's listener serves on
                 `game.claim_port`. Costs no Proxmox API calls.
      'both'   — beacon first, claim file as fallback. The beacon wins a
                 conflict: a live listener is stronger evidence the team
                 still holds the box than a file somebody wrote once.

    Returns the number of ownership changes applied. Per-box failures are
    absorbed; one unreachable box must not cost the tick.
    """
    mode = (game.claim_mode or 'file').lower()
    beacon_tokens: Dict[int, Optional[str]] = {}
    file_tokens: Dict[int, Optional[str]] = {}
    if mode in ('beacon', 'both'):
        beacon_tokens, _ = _read_claim_beacons(boxes, game.claim_port)
    if mode in ('file', 'both'):
        file_tokens = {
            box_id: _parse_claim_token(raw)
            for box_id, raw in _read_claim_files(boxes).items()
        }

    teams_by_token = {t.submission_token: t
                      for t in KothTeam.query.filter_by(game_id=game.id).all()}
    last_claim_at = _last_claim_times(game.id)

    pending = []
    for box in boxes:
        token = beacon_tokens.get(box.id)
        source = 'beacon'
        if token is None:
            token = file_tokens.get(box.id)
            source = 'file_poll'
        if token is None:
            continue
        payload = _apply_claim(box, token, source, game,
                               teams_by_token, last_claim_at)
        if payload is not None:
            pending.append(payload)

    if not pending:
        return 0
    try:
        db.session.commit()
    except Exception:
        logger.exception("tick: claim commit failed; suppressing %d events",
                         len(pending))
        db.session.rollback()
        return 0
    for payload in pending:
        event_bus.publish('claim', payload)
    return len(pending)


# --- service probing ------------------------------------------------------
def _probe_services(boxes: List[KothBox]) -> None:
    """Refresh every box's service statuses in one bounded fan-out.

    The prober is passed explicitly so every target — one or a hundred —
    goes through this module's `probe_port` binding. Letting the fan-out
    bind the scanner module's copy directly would make a one-service game
    and a twenty-service game take different code paths.
    """
    targets: List[Tuple[Optional[str], int]] = []
    index: List[Tuple[int, int]] = []  # (box position, service position)
    for bi, box in enumerate(boxes):
        ip = _primary_ip(box)
        for si, svc in enumerate(box.services or []):
            targets.append((ip, svc['port']))
            index.append((bi, si))
    if not targets:
        return
    statuses = probe_many(targets, prober=probe_port)

    updated = [list(box.services or []) for box in boxes]
    for (bi, si), status in zip(index, statuses):
        updated[bi][si] = {**updated[bi][si], 'status': status}
    for box, services in zip(boxes, updated):
        # Reassign so SQLAlchemy sees the JSON column as dirty.
        box.services = services


# --- IP population --------------------------------------------------------
def _maybe_refresh_ips(game: KothGame, boxes: List[KothBox]) -> List[KothBox]:
    """Top up `KothBox.ips` for boxes that still have none.

    Boxes are materialized with `ips=[]` because `VMRecord.ip_address` is
    None at clone time. Without IPs there is nothing to probe or beacon
    against. Rate-limited because the sweep is one guest-agent call per
    box and a box that is simply powered off never stops qualifying.
    """
    if all(b.ips for b in boxes):
        return boxes
    now = time.monotonic()
    last = _last_ip_refresh.get(game.id, 0.0)
    if now - last < _IP_REFRESH_MIN_INTERVAL_SEC:
        return boxes
    _last_ip_refresh[game.id] = now
    try:
        from .routes.koth_admin import _refresh_box_ips
        _refresh_box_ips(game.id)
    except Exception:
        logger.exception("tick: opportunistic IP refresh failed")
        return boxes
    return KothBox.query.filter_by(game_id=game.id).all()


# --- the tick -------------------------------------------------------------
def _snapshot_every_n_ticks(game: KothGame) -> int:
    """How many ticks between history rows, >= 1.

    Snapshots are a timeline record nothing on a request path reads, so
    they are written on wall-clock cadence rather than per tick.
    """
    interval = max(1, int(game.scan_interval_sec or 1))
    return max(1, round(KOTH_SNAPSHOT_INTERVAL_SEC / interval))


def run_tick(game_id: int) -> None:
    game = db.session.get(KothGame, game_id)
    if game is None or game.status != 'active':
        return
    # Auto-end before scoring so the final iteration's deltas aren't
    # credited past the end time.
    if game.ends_at is not None and datetime.now() >= game.ends_at:
        logger.info("KOTH game %d (%r) auto-ending: ends_at=%s reached",
                    game.id, game.name, game.ends_at)
        _auto_end(game_id)
        return

    started = time.monotonic()
    arena = _arena
    boxes = KothBox.query.filter_by(game_id=game.id).all()
    boxes = _maybe_refresh_ips(game, boxes)

    try:
        if _poll_claims(game, boxes) > 0:
            # Ownership changed, so the scoring inputs did too.
            boxes = KothBox.query.filter_by(game_id=game.id).all()
    except Exception:
        logger.exception("tick: claim poll failed")

    _probe_services(boxes)

    game.scoring_iteration += 1
    deltas = compute_team_deltas(
        [{'owner_team_id': b.owner_team_id, 'services': b.services} for b in boxes],
        iteration=game.scoring_iteration,
        box_ownership_score=game.box_ownership_score,
        port_open_score=game.port_open_score,
        exp_scoring=game.exp_scoring_enabled,
        exp_val=game.exp_val,
    )

    teams = KothTeam.query.filter_by(game_id=game.id).all()
    write_snapshot = game.scoring_iteration % _snapshot_every_n_ticks(game) == 0 \
        or game.scoring_iteration == 1
    for team in teams:
        team.score = round((team.score or 0.0) + float(deltas.get(team.id, 0.0)), 2)
        if write_snapshot:
            db.session.add(KothScoreSnapshot(
                game_id=game.id, team_id=team.id,
                score=team.score, iteration=game.scoring_iteration,
            ))
    db.session.commit()

    elapsed = time.monotonic() - started
    _record_tick_duration(elapsed, game)
    # The probes take seconds, and a redeploy does not wait for them.
    if arena == _arena:
        _publish_scan(game, teams, boxes)


def _publish_scan(game: KothGame, teams, boxes) -> None:
    event_bus.publish('scan', build_state_payload(game, teams, boxes), coalesce_key='scan')


def publish_state(game_id: int) -> None:
    """Send open pages the state of the running game as it is now, without
    waiting for a tick: there is none while the boxes are being deployed.
    Never raises, because what has changed is already stored."""
    try:
        game = db.session.get(KothGame, game_id)
        if game is not None and game.is_active:
            _publish_scan(game, KothTeam.query.filter_by(game_id=game_id).all(),
                          KothBox.query.filter_by(game_id=game_id).all())
    except Exception:
        logger.exception("KOTH game %d: its state could not be published", game_id)
        db.session.rollback()


def retire_arena() -> None:
    """The boxes of the game are going: no state from before is sent any more."""
    global _arena
    _arena += 1


def is_retired(payload: dict) -> bool:
    """Whether a payload of build_state_payload() shows boxes that are gone."""
    return payload['arena'] != _arena


# --- tick timing (admin diagnostics) --------------------------------------
_tick_stats = {'last_sec': 0.0, 'max_sec': 0.0, 'count': 0, 'overruns': 0}


def _record_tick_duration(elapsed: float, game: KothGame) -> None:
    _tick_stats['last_sec'] = round(elapsed, 3)
    _tick_stats['max_sec'] = round(max(_tick_stats['max_sec'], elapsed), 3)
    _tick_stats['count'] += 1
    if elapsed > (game.scan_interval_sec or 1):
        _tick_stats['overruns'] += 1
        logger.warning(
            "KOTH tick for game %d took %.1fs, longer than its %ds interval; "
            "APScheduler will skip runs", game.id, elapsed, game.scan_interval_sec)


def tick_stats() -> dict:
    return dict(_tick_stats)


# --- shared state payload -------------------------------------------------
class Audience(NamedTuple):
    """Everything that decides what a viewer may read. Viewers who get the same
    view have equal audiences, so a view is made once for all of them."""
    is_staff: bool
    team_id: Optional[int]
    show_scoreboard: bool
    show_network_map: bool

    @classmethod
    def of(cls, is_staff, team_id, show_scoreboard, show_network_map):
        sees_everything = is_staff or (show_scoreboard and show_network_map)
        return cls(bool(is_staff), None if sees_everything else team_id,
                   bool(show_scoreboard), bool(show_network_map))

    @property
    def sees_all_scores(self):
        return self.is_staff or self.show_scoreboard

    @property
    def sees_all_boxes(self):
        return self.is_staff or self.show_network_map


def build_state_payload(game: KothGame, teams, boxes) -> dict:
    """The state of a game, before anything is taken out of it. It names every
    box and every address, so it never leaves the portal: state_view() makes
    what a viewer gets, for the state request and for the stream alike.

    Boxes are left out while they are being deployed, and when their machine is
    gone: who held them and where they were is over."""
    prefixes = _network_prefixes(game)
    records = _box_records(boxes)
    has_claim_files = game.claim_mode in ('file', 'both')
    shown = [] if game.status != 'active' else [
        box for box in sorted(boxes, key=lambda box: box.id)
        if box.vm_record_id not in records or not records[box.vm_record_id].destroyed]
    networks = {box.id: _networks_of(records.get(box.vm_record_id)) for box in shown}
    return {
        'arena': _arena,
        'lab': game.deployment_group_name,
        'game': {
            'id': game.id, 'name': game.name, 'status': game.status,
            'ends_at': _iso_local(game.ends_at),
            'scoring_iteration': game.scoring_iteration,
            'scan_interval_sec': game.scan_interval_sec,
            'claim_mode': game.claim_mode, 'claim_port': game.claim_port,
        },
        'teams': [{'id': t.id, 'color': t.color, 'display_name': t.display_name}
                  for t in sorted(teams, key=lambda team: team.id)],
        'scores': latest_scores(game.id, teams=teams),
        'networks': [{'key': key, 'name': lab_topology.LABELS[key],
                      'subnet': f'{prefix}.0/24' if prefix else None}
                     for key, prefix in prefixes.items()],
        'boxes': [{
            'id': b.id, 'machine': b.name, 'name': b.display_name or b.name,
            'owner_team_id': b.owner_team_id,
            'networks': networks[b.id],
            'addresses': _addresses(b.ips or [], networks[b.id], prefixes),
            'claim_path': b.claim_file_path if has_claim_files else None,
        } for b in shown],
    }


def state_view(payload: dict, audience: Audience, open_machines: FrozenSet[str]) -> dict:
    """What this audience gets of a payload of build_state_payload().
    `open_machines` is what koth_addresses.open_machines() says now, not when
    the payload was made: a frame can wait for a slow reader."""
    boxes = [_box_view(box, audience, open_machines) for box in payload['boxes']
             if audience.sees_all_boxes or (audience.team_id is not None
                                            and box['owner_team_id'] == audience.team_id)]
    # A network is only named when a box in this view is on it.
    used = {key for box in boxes for key in box['networks'] or ()}
    return {
        'game': {**payload['game'],
                 'show_scoreboard': audience.show_scoreboard,
                 'show_network_map': audience.show_network_map},
        'teams': payload['teams'],
        # The keys are numbers here and text in a frame of the stream.
        'scores': {key: score for key, score in payload['scores'].items()
                   if audience.sees_all_scores or str(key) == str(audience.team_id)},
        'networks': [network if audience.sees_all_boxes else {**network, 'subnet': None}
                     for network in payload['networks'] if network['key'] in used],
        'boxes': boxes,
        'hidden': {'scoreboard': not audience.sees_all_scores,
                   'network_map': not audience.sees_all_boxes},
    }


def _box_view(box, audience, open_machines):
    masked = not audience.is_staff and box['machine'] not in open_machines
    addresses = {} if masked else box['addresses']
    networks = box['networks']
    if networks is not None and not audience.sees_all_boxes:
        # While the boxes are hidden, nothing says which of them lead inside. A
        # team's own box stands in its outermost network, and only once it has
        # an address there.
        networks = [key for key in networks if key in addresses][:1]
    return {
        'id': box['id'], 'name': box['name'], 'owner_team_id': box['owner_team_id'],
        'networks': networks, 'addresses': addresses, 'masked': masked,
        'claim_path': box['claim_path'],
    }


def _network_prefixes(game: KothGame) -> Dict[str, Optional[str]]:
    """The networks of a game from the outside to the inside, each with the first
    three numbers of its addresses, or None for a VLAN that the portal's VLAN
    layout gives no addresses. A game with more networks names them here."""
    prefixes = {}
    for key, tag in (('entry', game.entry_vlan_tag), ('internal', game.internal_vlan_tag)):
        try:
            prefixes[key] = lab_address(tag, 0).rpartition('.')[0]
        except ValueError:
            prefixes[key] = None
    return prefixes


def _addresses(ips, networks, prefixes) -> Dict[str, str]:
    """A box's first address on each network it is on. Others, for example of a
    container bridge inside the box, are of no use to anybody else and are left
    out. An address never says that a box is on a network: if its networks are
    not known, its first address in the game stands under 'unknown'."""
    found = {key: next((ip for ip in ips if ip and ip.rpartition('.')[0] == prefix), None)
             for key, prefix in prefixes.items()}
    if networks is None:
        found = {'unknown': next(filter(None, found.values()), None)}
    else:
        found = {key: found[key] for key in networks}
    return {key: address for key, address in found.items() if address}


def _box_records(boxes) -> dict:
    """{id: the VM record of a box}, with one query for all of them."""
    record_ids = [b.vm_record_id for b in boxes if b.vm_record_id is not None]
    rows = (db.session.query(VMRecord.id, VMRecord.networks, VMRecord.destroyed)
            .filter(VMRecord.id.in_(record_ids)).all())
    return {row.id: row for row in rows}


def _networks_of(record) -> Optional[List[str]]:
    """The networks a machine is on, None if they are not known."""
    networks = lab_topology.record_networks(record) if record is not None else None
    return list(networks) if networks else None


def latest_scores(game_id: int, *, teams=None) -> dict:
    """{team_id: total score} = live tick score + accepted-flag bonuses.

    Two queries regardless of team count. The previous version ran one
    ordered KothScoreSnapshot lookup per team, so a 22-team game cost 23
    queries per scoreboard read — multiplied by every open tab, every
    tick.

    Flag bonuses stay separate from `KothTeam.score` on purpose: the tick
    and a concurrent flag submission would otherwise race on the same
    value, and the tick's read-modify-write would silently eat the bonus.
    """
    from .models import KothFlag, KothFlagSubmission
    bonus_rows = (db.session.query(
                    KothFlagSubmission.team_id,
                    db.func.coalesce(db.func.sum(KothFlag.points), 0.0))
                  .join(KothFlag, KothFlag.id == KothFlagSubmission.flag_id)
                  .filter(KothFlagSubmission.game_id == game_id,
                          KothFlagSubmission.accepted.is_(True))
                  .group_by(KothFlagSubmission.team_id)
                  .all())
    bonus_by_team = {tid: float(pts or 0.0) for tid, pts in bonus_rows}
    if teams is None:
        teams = KothTeam.query.filter_by(game_id=game_id).all()
    return {t.id: (t.score or 0.0) + bonus_by_team.get(t.id, 0.0) for t in teams}


# --- game end -------------------------------------------------------------
def _auto_end(game_id: int) -> None:
    from .routes.koth_admin import _acquire_game_lock, _destroy_game_vms

    lock = _acquire_game_lock(game_id)
    if lock is None:
        return
    try:
        db.session.rollback()
        game = db.session.get(KothGame, game_id)
        if (game is None or game.status != 'active' or not game.is_active
                or game.ends_at is None or datetime.now() < game.ends_at):
            return
        mark_game_ended(game, 'duration_elapsed')
        _destroy_game_vms(game_id)
    except Exception:
        logger.exception("auto-end failed for game %d", game_id)
    finally:
        lock.release()


def mark_game_ended(game: KothGame, reason: str) -> None:
    """Under the game lock, close its scoreboard before slow VM teardown."""
    game_id = game.id
    was_active = game.is_active
    game.status = 'ended'
    game.is_active = False
    if game.ended_at is None:
        game.ended_at = datetime.now()
    db.session.commit()
    if was_active:
        stop_scheduler(game_id=game_id)
        event_bus.publish('game_ended', {'game_id': game_id, 'reason': reason})
    forget_game(game_id)


def forget_game(game_id: int) -> None:
    """Drop the per-game and per-box bookkeeping this module caches.

    Called when a game ends so the backoff and IP-refresh dicts can't
    accumulate entries across a term's worth of games.
    """
    _last_ip_refresh.pop(game_id, None)
    box_ids = [b.id for b in KothBox.query.filter_by(game_id=game_id).all()]
    for box_id in box_ids:
        _claim_read_backoff.pop(box_id, None)


# --- scheduler ------------------------------------------------------------
_scheduler = None
_scheduler_game_id = None
_scheduler_lock = threading.Lock()


def start_scheduler(app, interval_sec=None, *, game_id=None):
    """Start the bound scorer, or recover the current active game at boot or expiry."""
    from apscheduler.schedulers.background import BackgroundScheduler

    global _scheduler, _scheduler_game_id
    with _scheduler_lock:
        if game_id is None:
            with app.app_context():
                active = (db.session.query(KothGame.id, KothGame.scan_interval_sec)
                          .filter_by(is_active=True, status='active').first())
            if active is None:
                return
            game_id, saved_interval = active
            if interval_sec is None:
                interval_sec = saved_interval
        if (_scheduler is not None and _scheduler_game_id == game_id
                and _scheduler.running and _scheduler.get_job('koth_tick') is not None):
            return

        def tick():
            with app.app_context():
                try:
                    run_tick(game_id)
                except Exception:
                    logger.exception("KOTH tick failed")

        scheduler = BackgroundScheduler(daemon=True)
        scheduler.add_job(tick, 'interval', seconds=interval_sec, id='koth_tick')
        scheduler.start()
        if _scheduler is not None and _scheduler.running:
            _scheduler.shutdown(wait=False)
        _scheduler = scheduler
        _scheduler_game_id = game_id
        logger.info("KOTH scheduler started (tick interval %ds)", interval_sec)


def stop_scheduler(*, game_id=None):
    global _scheduler, _scheduler_game_id
    with _scheduler_lock:
        if _scheduler is not None and (game_id is None or game_id == _scheduler_game_id):
            if _scheduler.running:
                _scheduler.shutdown(wait=False)
            _scheduler = None
            _scheduler_game_id = None


def reschedule(interval_sec: int, *, game_id: int):
    """Update only the scheduler bound to the edited game."""
    with _scheduler_lock:
        if _scheduler is None or _scheduler_game_id != game_id:
            return
        job = _scheduler.get_job('koth_tick')
        if job:
            job.reschedule('interval', seconds=interval_sec)
