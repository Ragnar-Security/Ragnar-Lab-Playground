"""Every launch whose outcome is not settled, one row per machine.

A launch can succeed at the provider although the portal never hears of it: the
worker dies, the answer is lost, or the inventory does not list the machine
yet. The claim is written before the request is sent and holds what the
request carried. Until it is settled, the machine keeps everything it may use:
its VMID, its memory, its place under the caps and its networks. Its owner
starts no other lab. A claim ends in one of these ways only:

- the machine's VMRecord commits, in the same transaction that takes the claim;
- the provider refused the request before it started anything;
- the machine was proven to be this launch's, and was destroyed or is now a
  cleanup record's;
- the provider shows that the launch has ended and left no machine; or
- staff clear it.

What cannot be told stays, and staff hear of it once it has stayed for
OVERDUE_SECONDS. A machine is never removed because of its name or number.
"""

import json
import logging
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
from time import monotonic
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from flask import has_app_context
from sqlalchemy import delete, insert, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from . import coordination
from .alert_outbox import enqueue_alert
from .backends import enabled_backends, get_backend
from .backends.base import (
    BACKEND_PROXMOX, LAUNCH_FOUND, LAUNCH_GONE, BackendError, LaunchUnproven, VMRef,
    is_unreachable,
)
from .models import LaunchClaim, VMIDReservation, VMRecord, db
from .proxmox_service import reservation_backend, vm_lifecycle_lock
from .untracked_survivors import _drop_missing_references, track_survivor

logger = logging.getLogger(__name__)

_CLAIMS = LaunchClaim.__table__

# How far apart two looks that found neither a machine nor a running create
# must be: longer than a provider takes to list an accepted launch, and than a
# request of ours can still be on its way.
SETTLE_SECONDS = 15 * 60
# A dead deployment's lease, two looks SETTLE_SECONDS apart and the expiry
# pass take about half an hour. A claim older than this needs a person.
OVERDUE_SECONDS = 60 * 60
# The claims of one backend that one expiry pass looks at, and how long a pass
# spends on all of them. It finishes at least one of each backend, and the next
# pass goes on with the others.
SETTLE_BATCH = 20
SETTLE_PASS_SECONDS = 30

# What the last look at each open claim found, for staff. In memory: the next
# expiry pass after a restart looks again.
_last_look: Dict[int, str] = {}
# The (VMID, deployment) staff were told about, once per process.
_overdue_told: Set[Tuple[int, str]] = set()
# The VMID each backend's last pass ended with.
_resume_after: Dict[str, int] = {}
# The deployments in progress in this process, and the VMIDs each one claimed.
_attempts: Dict[str, Set[int]] = {}


class ClaimLost(RuntimeError):
    """A deployment no longer holds the claim of one of its machines."""


class StillWorkedOn(RuntimeError):
    """The deployment may still create machines."""


@contextmanager
def attempt(deployment_id: str):
    """While a deployment runs in this process. Recovery leaves it alone then,
    whether or not its leases lapsed."""
    _attempts[deployment_id] = set()
    try:
        yield
    finally:
        del _attempts[deployment_id]


def record(entry: Mapping, request_id: str) -> None:
    """Commit the claim of a launch about to be sent, or raise, and then
    nothing may be sent. `entry` is what a cleanup record needs (see
    track_survivor). A repeated launch of the same machine replaces its claim:
    its request id makes it the same launch. Another deployment's claim of the
    VMID refuses it."""
    vmid, deployment_id = entry['vmid'], entry['deployment_id']
    try:
        # The insert alone first. On MySQL a DELETE or UPDATE that finds no row
        # locks the gap it looked in, and two machines claimed at the same
        # moment would then deadlock on their inserts.
        try:
            with db.engine.begin() as conn:
                conn.execute(insert(_CLAIMS).values(
                    vmid=vmid, backend=entry['backend'], deployment_id=deployment_id,
                    request_id=request_id, student_name=entry['student_name'],
                    owner_group_id=entry.get('owner_group_id'),
                    template_name=entry['template_name'], entry=json.dumps(dict(entry)),
                    sent_at=coordination.database_clock(conn), unseen_since=None))
        except IntegrityError:
            with db.engine.begin() as conn:
                replaced = conn.execute(update(_CLAIMS).where(*_claim(vmid, deployment_id)).values(
                    request_id=request_id, entry=json.dumps(dict(entry)),
                    sent_at=coordination.database_clock(conn), unseen_since=None)).rowcount
            if not replaced:
                raise RuntimeError(f'VMID {vmid} is claimed by another deployment') from None
    except Exception:
        # The owner sees why a create failed, and a database error quotes the row.
        logger.exception("Could not claim the launch of VM %s", vmid)
        raise BackendError('the launch could not be noted in the database, '
                           'so nothing was sent') from None
    if deployment_id in _attempts:
        _attempts[deployment_id].add(vmid)


def _claim(vmid: int, deployment_id: str) -> tuple:
    return _CLAIMS.c.vmid == vmid, _CLAIMS.c.deployment_id == deployment_id


def accepted(vmid: int, deployment_id: str, operation: str) -> None:
    """Note the provider's own id of the running launch, which later says
    whether it has ended. Never raises: without it the provider's list of
    running tasks has to tell."""
    try:
        with db.engine.begin() as conn:
            conn.execute(update(_CLAIMS).where(*_claim(vmid, deployment_id))
                         .values(request_id=operation))
    except Exception:
        logger.exception("Could not note the provider task of the launch of VM %s", vmid)


def release(vmid: int, deployment_id: Optional[str]) -> None:
    """This launch is known to have left no machine. Never raises: a claim that
    stays is settled by the expiry pass."""
    if not has_app_context():
        return
    _attempts.get(deployment_id, set()).discard(vmid)
    try:
        with db.engine.begin() as conn:
            conn.execute(delete(_CLAIMS).where(*_claim(vmid, deployment_id)))
    except Exception:
        logger.exception("Could not release the launch claim of VM %s; the expiry pass "
                         "settles it", vmid)


def drop_recorded(deployment_id: str, vmids: Iterable[int]) -> int:
    """In the caller's transaction, which commits the records of `vmids`: take
    their claims. Raises ClaimLost when one that this process wrote is gone,
    because recovery has then taken the machine away. Returns how many there
    were."""
    vmids = set(vmids)
    taken = db.session.execute(delete(_CLAIMS).where(
        _CLAIMS.c.deployment_id == deployment_id, _CLAIMS.c.vmid.in_(vmids))).rowcount
    if taken < len(vmids & _attempts.get(deployment_id, set())):
        raise ClaimLost('the deployment took too long and its machines are being removed')
    return taken


def clear(deployment_id: str, also: Callable[[Connection, List[dict]], None] = (
        lambda _conn, _cleared: None)) -> List[dict]:
    """Staff have looked and say that a launch left no machine: drop its
    claims, and do `also` in the same commit. Returns what the claims held, []
    when there were none any more, and then `also` is not called. Raises
    StillWorkedOn while the deployment may still create machines."""
    vmids = sorted(vmids_of(deployment_id))
    db.session.rollback()
    try:
        # One after the other by VMID, as _settle() locks its one.
        claims = [claim for claim in (
            db.session.get(LaunchClaim, vmid, with_for_update=True) for vmid in vmids)
            if claim is not None and claim.deployment_id == deployment_id]
        # After the claims, on a transaction of its own: a deployment has its
        # lease before its first claim, so whoever sees the claim sees the lease.
        with db.engine.connect() as conn:
            leased = conn.execute(select(VMIDReservation.vmid).where(
                VMIDReservation.reservation_id == deployment_id,
                VMIDReservation.expires_at > coordination.lease_clock())).first()
        if leased is not None or deployment_id in _attempts:
            raise StillWorkedOn(f'deployment {deployment_id} is still in progress')
        cleared = [json.loads(claim.entry) for claim in claims]
        for claim in claims:
            db.session.delete(claim)
        if cleared:
            also(db.session.connection(), cleared)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return cleared


# These read on a transaction of their own: on MySQL the caller's may hold a
# snapshot from before a helper thread committed the claim. A claim becomes a
# record in one commit, so whoever needs both reads the claims first and the
# records after, on a snapshot that is newer.

def vmids_of(deployment_id: str) -> Set[int]:
    with db.engine.connect() as conn:
        return set(conn.execute(select(_CLAIMS.c.vmid).where(
            _CLAIMS.c.deployment_id == deployment_id)).scalars())


def of_deployment(deployment_id: str) -> bool:
    return bool(vmids_of(deployment_id))


def of_owner(student_name: str, owner_group_id: Optional[int]) -> list:
    """The template names of the owner's unsettled launches."""
    with db.engine.connect() as conn:
        return list(conn.execute(select(_CLAIMS.c.template_name).where(
            _CLAIMS.c.student_name == student_name,
            _CLAIMS.c.owner_group_id.is_(None) if owner_group_id is None
            else _CLAIMS.c.owner_group_id == owner_group_id)).scalars())


def entries() -> List[dict]:
    """The cleanup record each open claim would become, as pending_survivors()
    gives them: machines that may exist although no record says so."""
    with db.engine.connect() as conn:
        return [json.loads(entry) for entry in
                conn.execute(select(_CLAIMS.c.entry).order_by(_CLAIMS.c.vmid)).scalars()]


def of_network_owner(**owner: int) -> Optional[str]:
    """Why the networks of a group (`owner_group_id`) or a game
    (`koth_game_id`) cannot be given away yet, for staff; None when no launch
    of it is open."""
    [(field, owner_id)] = owner.items()
    machines = [f"{entry['vm_name']} (VMID {entry['vmid']} on {entry['node']})"
                for entry in entries() if entry.get(field) == owner_id]
    if not machines:
        return None
    return (f"It is not known yet whether a launch left a machine on these networks: "
            f"{', '.join(machines)}. That usually settles itself within half an hour. If it "
            'does not, see "A launch nobody confirmed" in docs/CLOUD_BACKENDS.md.')


def network_slots() -> Set[Tuple[str, int]]:
    """(backend, slot) of every network an unsettled machine may be on."""
    return {(entry['backend'], entry['network_slot']) for entry in entries()
            if entry.get('network_slot') is not None}


def next_looks(deployment_ids: Iterable[str]) -> Dict[str, Optional[datetime]]:
    """{deployment: when its open claims can be settled at the earliest}. None:
    the next expiry pass may do it. A machine that was not listed is given up
    only by a second look SETTLE_SECONDS after the first."""
    now = coordination.database_clock(db.session.connection())
    looks = {}
    for deployment_id, unseen_since in db.session.execute(
            select(_CLAIMS.c.deployment_id, _CLAIMS.c.unseen_since)
            .where(_CLAIMS.c.deployment_id.in_(list(deployment_ids)))):
        looks.setdefault(deployment_id, []).append(
            0 if unseen_since is None else unseen_since + SETTLE_SECONDS)
    return {deployment_id: datetime.fromtimestamp(max(times)) if max(times) > now else None
            for deployment_id, times in looks.items()}


def unsettled() -> List[dict]:
    """Every open claim, for staff, the oldest first."""
    return [{
        'vmid': claim.vmid, 'backend': claim.backend,
        'node': entry['node'],
        'owner': (claim.student_name if entry.get('koth_game_id') is None
                  else f"koth-{entry['koth_game_id']}"),
        'lab': claim.template_name, 'deployment_id': claim.deployment_id,
        'since': datetime.fromtimestamp(claim.sent_at),
        'last_look': _last_look.get(claim.vmid),
    } for claim, entry in (
        (claim, json.loads(claim.entry))
        for claim in LaunchClaim.query.order_by(LaunchClaim.sent_at, LaunchClaim.vmid))]


def uncounted(conn, backend: str, reservations) -> List[dict]:
    """The claimed machines of `backend` that neither a live record nor one of
    the open `reservations` counts already, inside an admission transaction."""
    if not coordination.is_application_database(conn.engine):
        return []
    claims = conn.execute(select(_CLAIMS.c.vmid, _CLAIMS.c.deployment_id, _CLAIMS.c.entry)
                          .where(_CLAIMS.c.backend == backend).order_by(_CLAIMS.c.vmid)).all()
    if not claims:
        return []
    records = VMRecord.__table__
    recorded = set(conn.execute(select(records.c.vmid).where(
        records.c.destroyed == False,  # noqa: E712
        records.c.vmid.in_([claim.vmid for claim in claims]))).scalars())
    reserved = Counter(row.reservation_id.partition(':')[0] for row in reservations
                       if reservation_backend(row.node) == backend)
    left = []
    for claim in claims:
        if claim.vmid in recorded:
            continue
        if reserved[claim.deployment_id] > 0:
            reserved[claim.deployment_id] -= 1
            continue
        left.append(json.loads(claim.entry))
    return left


# --- settling ---------------------------------------------------------------

def reconcile(skip_backends=frozenset()) -> None:
    """Look at the next open claims of every backend that answers, and tell
    staff of every claim that has been open for too long."""
    began = monotonic()

    def out_of_time(share):
        return monotonic() - began >= SETTLE_PASS_SECONDS * share
    db.session.rollback()
    claims = db.session.query(
        LaunchClaim.vmid, LaunchClaim.deployment_id, LaunchClaim.backend).order_by(
        LaunchClaim.vmid).all()
    for vmid in set(_last_look) - {claim.vmid for claim in claims}:
        del _last_look[vmid]
    _overdue_told.intersection_update({(claim.vmid, claim.deployment_id) for claim in claims})
    for backend_name in sorted({claim.backend for claim in claims} - set(skip_backends)):
        vmids = [claim.vmid for claim in claims if claim.backend == backend_name]
        last = _resume_after.get(backend_name, 0)
        batch = sorted(vmids, key=lambda vmid: (vmid <= last, vmid))[:SETTLE_BATCH]
        _resume_after[backend_name] = batch[-1]
        _resume_after[backend_name] = _look(backend_name, batch, out_of_time)
    _tell_of_overdue()


def settle_now(**owner) -> None:
    """Look once at every claim of a `deployment_id` or a `koth_game_id` whose
    creates are over, as the caller knows, so its leases do not matter. Never
    raises: what stays open is the expiry pass's."""
    [(field, owner_id)] = owner.items()
    try:
        by_backend: Dict[str, List[int]] = {}
        for entry in entries():
            if entry.get(field) == owner_id and (
                    field == 'deployment_id' or entry['deployment_id'] not in _attempts):
                by_backend.setdefault(entry['backend'], []).append(entry['vmid'])
        for backend_name, vmids in by_backend.items():
            _look(backend_name, vmids, lambda _share: False, creates_are_over=True)
    except Exception as error:
        db.session.rollback()
        logger.warning("The launches of %s %s are settled by the expiry pass: %s",
                       field, owner_id, error)


def _look(backend_name: str, vmids: Sequence[int], out_of_time: Callable[[float], bool], *,
          creates_are_over: bool = False) -> int:
    """Ask the backend once about all these claims, settle each one that can be
    settled, and remember what was seen of the others. Returns the last of
    `vmids` it got to: once out_of_time(share of the pass) the rest waits."""
    # Lazy: app.vm_provisioning imports this module.
    from .vm_provisioning import provider_session
    if backend_name not in enabled_backends():
        logger.error("The launches of VMs %s on %s cannot be settled: the backend is not "
                     "enabled. They keep counting against the cap.", vmids, backend_name)
        _last_look.update(dict.fromkeys(vmids, f'{backend_name} is not enabled'))
        return vmids[-1]
    db.session.rollback()
    # The leases before the claims: a deployment holds its lease until its
    # records committed, and its claims go in that commit.
    leased = {row for (row,) in db.session.query(VMIDReservation.reservation_id).filter(
        VMIDReservation.expires_at > coordination.lease_clock())}
    db.session.rollback()
    asked = []
    for claim in sorted(LaunchClaim.query.filter(LaunchClaim.vmid.in_(vmids)),
                        key=lambda claim: vmids.index(claim.vmid)):
        if not creates_are_over and (claim.deployment_id in leased
                                     or claim.deployment_id in _attempts):
            _last_look[claim.vmid] = 'its deployment is still in progress'
            continue
        entry = json.loads(claim.entry)
        asked.append((VMRef(
            vmid=claim.vmid, vm_name=entry['vm_name'], vm_type=entry['vm_type'],
            location=entry['node'], backend=claim.backend, deployment_id=claim.deployment_id,
            network_slot=entry.get('network_slot'), exact=True),
            claim.request_id))
    db.session.rollback()
    if not asked:
        return vmids[-1]
    try:
        backend = get_backend(backend_name)
        with provider_session(backend):
            answers = _trace(backend, asked, out_of_time)
    except Exception as error:
        logger.warning("The launches on %s are still unsettled: %s", backend_name, error)
        _last_look.update({ref.vmid: str(error) for ref, _request_id in asked})
        return vmids[-1]
    settled = 0
    for (ref, request_id), answer in zip(asked, answers):
        if settled and out_of_time(1):
            break
        settled += 1
        try:
            seen = _settle(ref, request_id, answer)
        except Exception as error:
            db.session.rollback()
            seen = str(error)
        if seen is None:
            _last_look.pop(ref.vmid, None)
        else:
            _last_look[ref.vmid] = seen
            logger.warning("The launch of VM %s on %s is still unsettled: %s",
                           ref.vmid, backend_name, seen)
    return vmids[-1] if settled == len(asked) else asked[settled - 1][0].vmid


def _trace(backend, launches, out_of_time: Callable[[float], bool]) -> list:
    """What trace_launch() says about each launch, or the error it raises: at
    least one answer, and no further ones late in the pass, which also has to use
    them. Proxmox answers for all of them from one inventory. A backend that
    stops answering is asked no further."""
    together = getattr(backend, 'trace_launches', None)
    if together is not None:
        return together(launches, out_of_time)
    answers = []
    for ref, request_id in launches:
        if answers and out_of_time(0.6):
            break
        try:
            answers.append(backend.trace_launch(ref, request_id))
        except Exception as error:
            answers.append(error)
            if is_unreachable(error):
                answers += [error] * (len(launches) - len(answers))
                break
    return answers


def _settle(ref: VMRef, request_id: str, answer) -> Optional[str]:
    """None once the claim is gone, otherwise why it stays."""
    # The lock every destroy and sweep of this VMID decides under.
    with vm_lifecycle_lock(ref.vmid):
        db.session.rollback()
        # Locked, so that clear() cannot drop it in between.
        claim = db.session.get(LaunchClaim, ref.vmid, with_for_update=True)
        if claim is None or (claim.deployment_id, claim.request_id) != (
                ref.deployment_id, request_id):
            return None
        known = VMRecord.query.filter_by(vmid=ref.vmid).first()
        if known is not None and known.deployment_id == claim.deployment_id and known.provider_id:
            # The record names the instance, so it answers for it from here on.
            # A Proxmox record never does: its guest may still be on its way,
            # and the expiry pass retires a record whose guest is not listed.
            db.session.delete(claim)
            db.session.commit()
            return None
        if isinstance(answer, Exception):
            if isinstance(answer, LaunchUnproven):
                # Something is there or still coming, so the count of looks
                # that found nothing starts again.
                claim.unseen_since = None
                db.session.commit()
            return str(answer)
        outcome, instance = answer
        if outcome == LAUNCH_FOUND:
            _hand_over(claim, instance, known)
            return None
        if outcome != LAUNCH_GONE:
            now = coordination.database_clock(db.session.connection())
            if claim.unseen_since is None:
                claim.unseen_since = now
                db.session.commit()
            if now - claim.unseen_since < SETTLE_SECONDS:
                return 'not listed, but it may still appear'
        logger.warning("The launch of VM %s on %s left no machine; its place is free",
                       ref.vmid, claim.backend)
        db.session.delete(claim)
        db.session.commit()
    # Lazy: app.vm_provisioning imports this module.
    from .vm_provisioning import after_record_retired
    after_record_retired(ref)
    return None


def _hand_over(claim: LaunchClaim, instance, known: Optional[VMRecord]) -> None:
    """Let a cleanup record answer for the machine that was found, in the
    commit that removes the claim. `known` is the VMID's row, if any."""
    vmid, entry = claim.vmid, json.loads(claim.entry)
    proxmox = claim.backend == BACKEND_PROXMOX
    # A live Proxmox row of this deployment already names all there is to know.
    if not (proxmox and known is not None and not known.destroyed
            and known.deployment_id == claim.deployment_id):
        name = f"{entry['vm_name']} on {instance.location}" if proxmox else instance.provider_id
        entry['node'] = instance.location or entry['node']
        if not proxmox:
            entry['provider_id'] = instance.provider_id
        _drop_missing_references(entry)
        track_survivor(entry, datetime.now() - timedelta(seconds=1), record=known)
        if claim.deployment_id not in _attempts:
            enqueue_alert(
                alert_type='launch_recovered', severity='warning',
                title=f'A lost {claim.backend} machine was found',
                message=(f"VM {vmid} ({name}) of lab {entry['template_name']} was "
                         'launched, but its deployment never recorded it. It is being removed.'),
                details={'backend': claim.backend, 'vmid': vmid,
                         'provider_id': instance.provider_id})
    db.session.delete(claim)
    db.session.commit()


def _tell_of_overdue() -> None:
    """Alert staff once about each claim that does not settle by itself. Asks
    no backend, so an outage hides nothing."""
    try:
        db.session.rollback()
        oldest = coordination.database_clock(db.session.connection()) - OVERDUE_SECONDS
        told = set()
        for claim in LaunchClaim.query.filter(LaunchClaim.sent_at <= oldest):
            if (claim.vmid, claim.deployment_id) in _overdue_told:
                continue
            node = json.loads(claim.entry)['node']
            enqueue_alert(
                alert_type='launch_unsettled', severity='warning',
                title=f'A launch on {claim.backend} cannot be settled',
                message=(f"VM {claim.vmid} on {node} of {claim.student_name} "
                         f"({claim.template_name}): "
                         f"{_last_look.get(claim.vmid) or 'nobody could look yet'}. Until this is "
                         'settled the owner cannot start another lab. See "A launch nobody '
                         'confirmed" in docs/CLOUD_BACKENDS.md.'),
                details={'backend': claim.backend, 'vmid': claim.vmid, 'node': node})
            told.add((claim.vmid, claim.deployment_id))
        db.session.commit()
        _overdue_told.update(told)
    except Exception:
        db.session.rollback()
        logger.exception("Could not alert staff about unsettled launches")
