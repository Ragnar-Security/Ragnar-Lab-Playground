"""Whether each backend of a deploy_order answers: a circuit breaker.

A backend that is down costs one short probe, not a long client timeout for
every student: the first caller probes, the result is a row every worker
reads, and further callers use it until it is old enough to ask again. A
backend that came back is therefore used again within DOWN_RETRY_SECONDS.

    up       it answers and may be used
    down     it gives no usable answer; deployments may go to the next tier
    refused  it answers and refuses the portal (credentials, permissions, an
             untrusted certificate); an operator has to act, and going to the
             next tier would hide that

A change of state raises one alert, in the transaction that records it.
"""

import logging
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import coordination, network_protection
from .alert_outbox import enqueue_alert
from .backends import get_backend
from .backends.base import BACKEND_PROXMOX, is_unreachable
from .models import BackendHealth, db

logger = logging.getLogger(__name__)

UP = 'up'
DOWN = 'down'
REFUSED = 'refused'
# A row whose first probe has not finished.
_UNKNOWN = 'unknown'

# How long an answer is used before the next caller probes again.
UP_SECONDS = 10
DOWN_RETRY_SECONDS = 30
# A single lost packet must not send labs to a paid tier.
PROBE_ATTEMPTS = 2
# Longer than any probe; a worker that died probing blocks no one after it.
_PROBE_LEASE_SECONDS = 60
# The expiry loop asks every minute, so an older answer means nobody asks any
# more (the catalog dropped its order) and says nothing about now.
STALE_SECONDS = 5 * 60

NAMES = {'proxmox': 'Proxmox', 'aws': 'AWS', 'gcp': 'Google Cloud'}

_probe_locks = defaultdict(threading.Lock)


@dataclass(frozen=True)
class Health:
    backend: str
    state: str
    # For staff only: it may name hosts.
    reason: str
    # False when the API itself gives no answer, so nothing there can be
    # read, changed or destroyed either.
    reachable: bool
    since: datetime


def _health(row) -> Health:
    return Health(row.backend, row.state, row.reason, row.reachable, row.since)


def _session() -> Session:
    # Not the request's session: a probe result and its alert commit on their
    # own, whatever the caller has open.
    return Session(db.engine, expire_on_commit=False)


def _read(name: str) -> Optional[BackendHealth]:
    with _session() as session:
        return session.get(BackendHealth, name)


def last_known(name: str) -> Optional[Health]:
    """The last recorded answer, without probing; None when there is none or
    it is too old to mean anything."""
    row = _read(name)
    if (row is None or row.state == _UNKNOWN
            or coordination.lease_clock() - row.checked_at > STALE_SECONDS):
        return None
    return _health(row)


def unreachable_backends() -> frozenset:
    """The backends whose calls would only time out. Never probes."""
    with _session() as session:
        return frozenset(session.scalars(select(BackendHealth.backend).where(
            BackendHealth.state == DOWN, BackendHealth.reachable.is_(False),
            BackendHealth.checked_at >= coordination.lease_clock() - STALE_SECONDS)))


def backends_down() -> frozenset:
    """The backends whose labs nobody can reach, whether or not their API
    answers. Never probes."""
    with _session() as session:
        return frozenset(session.scalars(select(BackendHealth.backend).where(
            BackendHealth.state == DOWN,
            BackendHealth.checked_at >= coordination.lease_clock() - STALE_SECONDS)))


def known_unreachable(name: str) -> bool:
    return name in unreachable_backends()


def in_trouble() -> list:
    """The backends whose last answer was not up. Someone has to ask them
    again even when no catalog names them any more, or the alert about them
    would never be followed by the one that they are back."""
    with _session() as session:
        return [name for (name,) in session.query(BackendHealth.backend).filter(
            BackendHealth.state.in_((DOWN, REFUSED)))]


def check(name: str, *, max_age: Optional[float] = None) -> Health:
    """The state of `name` now, from a probe or a recent one. `max_age` asks
    for an answer no older than that many seconds, even of a backend that is
    down."""
    lock = _probe_locks[name]
    if not lock.acquire(blocking=False):
        # This worker is probing. Nobody waits for a backend that was already
        # down; one that was up gets the few seconds the probe takes.
        known = last_known(name) if max_age is None else None
        if known is not None and known.state == DOWN:
            return known
        lock.acquire()
    try:
        while True:
            row = _read(name)
            now = coordination.lease_clock()
            if row is not None and row.state != _UNKNOWN:
                keep = UP_SECONDS if row.state == UP else DOWN_RETRY_SECONDS
                if max_age is not None:
                    keep = min(keep, max_age)
                if 0 <= now - row.checked_at < keep:
                    return _health(row)
                if max_age is None and row.state == DOWN and row.probing_until > now:
                    return _health(row)  # Another worker is asking again.
            if _claim_probe(name, row is None, now):
                return _record(name, *_probe(name))
            time.sleep(0.25)
    finally:
        lock.release()


def _claim_probe(name: str, missing: bool, now: float) -> bool:
    """Take the shared right to probe; False while another worker holds it."""
    if missing:
        try:
            with _session() as session:
                session.add(BackendHealth(
                    backend=name, state=_UNKNOWN, reachable=True, reason='',
                    since=datetime.now(), checked_at=0, probing_until=0))
                session.commit()
        except IntegrityError:
            pass  # Another worker's first probe.
    with _session() as session:
        claimed = session.execute(
            update(BackendHealth)
            .where(BackendHealth.backend == name,
                   or_(BackendHealth.probing_until <= now,
                       # A clock set back must not lock everyone out.
                       BackendHealth.probing_until > now + _PROBE_LEASE_SECONDS))
            .values(probing_until=now + _PROBE_LEASE_SECONDS)).rowcount
        session.commit()
    return claimed == 1


def _probe(name: str):
    """(state, reachable, reason)"""
    for attempt in range(1, PROBE_ATTEMPTS + 1):
        try:
            get_backend(name).probe()
            break
        except Exception as error:
            reason = str(error)
            if not is_unreachable(error):
                logger.error("%s refuses the portal: %s", name, reason)
                return REFUSED, True, reason
            logger.warning("%s probe %d of %d failed: %s", name, attempt,
                           PROBE_ATTEMPTS, reason)
    else:
        return DOWN, False, reason
    if name == BACKEND_PROXMOX:
        with _session() as session:
            if network_protection.jumpbox_unreachable(session):
                return DOWN, True, ('the watchdog cannot reach the jumpbox, so no student '
                                    'can reach a lab')
    return UP, True, 'answers'


def report_unreachable(name: str, reason: str) -> Health:
    """Record an outage a caller ran into between two probes."""
    if _read(name) is None:
        _claim_probe(name, True, coordination.lease_clock())
    return _record(name, DOWN, False, reason)


def _record(name: str, state: str, reachable: bool, reason: str) -> Health:
    with _session() as session:
        row = session.get(BackendHealth, name, with_for_update=True)
        previous = row.state
        if state != previous:
            row.since = datetime.now()
            _alert(session, name, previous, state, reachable, reason)
        row.state = state
        row.reachable = reachable
        row.reason = reason[:500]
        row.checked_at = coordination.lease_clock()
        row.probing_until = 0
        session.commit()
        return _health(row)


def _alert(session, name: str, previous: str, state: str, reachable: bool,
           reason: str) -> None:
    title = NAMES[name]
    if state == DOWN:
        enqueue_alert(
            session=session, alert_type='backend_down', severity='critical',
            title=f'{title} is down',
            message=(f'{title} cannot be used: {reason}. Labs with a deploy_order go to '
                     'their next backend unless on_unavailable is stop.'
                     + ('' if reachable else ' Its running labs cannot be managed.')
                     + ' One more alert follows when it is back.'),
            details={'backend': name, 'reason': reason})
    elif state == REFUSED:
        enqueue_alert(
            session=session, alert_type='backend_refused', severity='critical',
            title=f'{title} refuses the portal',
            message=(f'{title} answers but refuses the portal: {reason}. Labs whose turn '
                     'reaches it are not deployed anywhere else until this is fixed.'),
            details={'backend': name, 'reason': reason})
    elif previous != _UNKNOWN:
        enqueue_alert(
            session=session, alert_type='backend_recovered', severity='warning',
            title=f'{title} is back',
            message=f'{title} answers again. New labs use it in its place in the order.',
            details={'backend': name})
