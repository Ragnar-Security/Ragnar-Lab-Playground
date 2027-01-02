"""Every launch whose outcome is not settled, one row per machine.

A launch can succeed at the provider although the portal never hears of it: the
worker dies, the answer is lost, or the inventory does not list the machine
yet. The claim is written before the request is sent and holds what the
request carried, so such a machine keeps counting against the cap, and its
owner starts no other lab, until one of these is known:

- its VMRecord committed, in the same transaction that removes the claim;
- the provider answered that it launched nothing (LaunchRefused), or that the
  VMID is someone else's;
- the machine was seen and then destroyed;
- the reconciler found it, and a cleanup record took over;
- the provider's own task has ended and the machine is not there; or
- complete inventory reads SETTLE_SECONDS apart did not list it.

A single read that does not list the machine proves nothing, and a machine
that is listed is ours only when its tags or notes name the deployment. What
cannot be decided stays, and staff are told once it has stayed for
OVERDUE_SECONDS.
"""

import json
import logging
from collections import Counter
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Mapping, Optional, Set

from flask import has_app_context
from sqlalchemy import delete, insert, select, update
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

# Longer than any provider takes to list an accepted launch, and than any
# request of ours can still be on its way.
SETTLE_SECONDS = 15 * 60
# A dead deployment's lease, two looks SETTLE_SECONDS apart and the expiry
# pass take about half an hour. A claim older than this needs a person.
OVERDUE_SECONDS = 60 * 60

# What the last look at each open claim found, for staff. In memory: the next
# expiry pass after a restart looks again.
_last_look: Dict[int, str] = {}
# Claims staff were told about, once per process.
_overdue_told: Set[int] = set()


def record(entry: Mapping, request_id: str) -> None:
    """Commit the claim of a launch about to be sent, or raise, and then
    nothing may be sent. `entry` is what a cleanup record needs (see
    track_survivor). A repeated launch of the same machine replaces its claim:
    its request id makes it the same launch."""
    row = dict(
        vmid=entry['vmid'], backend=entry['backend'], deployment_id=entry['deployment_id'],
        request_id=request_id, student_name=entry['student_name'],
        owner_group_id=entry.get('owner_group_id'), template_name=entry['template_name'],
        entry=json.dumps(dict(entry)), sent_at=coordination.lease_clock(), unseen_since=None)
    try:
        # The insert alone first. On MySQL a DELETE or UPDATE that finds no row
        # locks the gap it looked in, and two machines claimed at the same
        # moment would then deadlock on their inserts.
        try:
            with db.engine.begin() as conn:
                conn.execute(insert(_CLAIMS).values(**row))
        except IntegrityError:
            with db.engine.begin() as conn:
                conn.execute(update(_CLAIMS).where(_CLAIMS.c.vmid == row['vmid']).values(**row))
    except Exception:
        # The owner sees why a create failed, and a database error quotes the row.
        logger.exception("Could not claim the launch of VM %s", row['vmid'])
        raise BackendError('the launch could not be noted in the database, '
                           'so nothing was sent') from None


def accepted(vmid: int, operation: str) -> None:
    """Note the provider's own id of the running launch, which later says
    whether it has ended. Never raises: without it the claim is settled by
    inventory reads alone."""
    try:
        with db.engine.begin() as conn:
            conn.execute(update(_CLAIMS).where(_CLAIMS.c.vmid == vmid)
                         .values(request_id=operation))
    except Exception:
        logger.exception("Could not note the provider task of the launch of VM %s", vmid)


def release(vmid: int) -> None:
    """The machine is known not to exist. Never raises: a claim that stays is
    settled by the reconciler."""
    if not has_app_context():
        return
    try:
        with db.engine.begin() as conn:
            conn.execute(delete(_CLAIMS).where(_CLAIMS.c.vmid == vmid))
    except Exception:
        logger.exception("Could not release the launch claim of VM %s; the expiry pass "
                         "settles it", vmid)


def drop_recorded(deployment_id: str, vmids: Iterable[int]) -> int:
    """In the caller's transaction, which commits the records of `vmids`. An
    attempt under another VMID that Proxmox gave up on keeps its claim.
    Returns how many claims there were: once the deployment's lease lapsed, a
    missing one means that the reconciler has taken the machine away."""
    return db.session.execute(delete(_CLAIMS).where(
        _CLAIMS.c.deployment_id == deployment_id, _CLAIMS.c.vmid.in_(list(vmids)))).rowcount


def clear(deployment_id: str) -> int:
    """In the caller's transaction: staff checked that nothing is there. The
    caller makes sure that the deployment is not in progress."""
    return db.session.execute(
        delete(_CLAIMS).where(_CLAIMS.c.deployment_id == deployment_id)).rowcount


# Both on a transaction of their own: on MySQL the caller's may hold a snapshot
# from before a helper thread committed the claim.

def of_deployment(deployment_id: str) -> bool:
    with db.engine.connect() as conn:
        return conn.execute(select(_CLAIMS.c.vmid).where(
            _CLAIMS.c.deployment_id == deployment_id)).first() is not None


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
        return [json.loads(entry) for entry in conn.execute(select(_CLAIMS.c.entry)).scalars()]


def of_network_owner(**owner: int) -> Optional[str]:
    """Why the networks of a group (`owner_group_id`) or a game
    (`koth_game_id`) cannot be given away yet, for staff; None when no launch
    of it is open. Read before the records: a claim goes in the commit that
    writes the record."""
    [(field, owner_id)] = owner.items()
    machines = [f"{entry['vm_name']} (VMID {entry['vmid']} on {entry['node']})"
                for entry in entries() if entry.get(field) == owner_id]
    if not machines:
        return None
    return (f"It is not known yet whether a launch left a machine on these networks: "
            f"{', '.join(machines)}. That usually settles itself within half an hour. If it "
            'does not, see "A launch nobody confirmed" in docs/CLOUD_BACKENDS.md.')


def unsettled() -> List[dict]:
    """Every open claim, for staff, the oldest first."""
    return [{
        'vmid': claim.vmid, 'backend': claim.backend,
        'node': json.loads(claim.entry)['node'], 'owner': claim.student_name,
        'lab': claim.template_name, 'deployment_id': claim.deployment_id,
        'since': datetime.fromtimestamp(claim.sent_at),
        'last_look': _last_look.get(claim.vmid),
    } for claim in LaunchClaim.query.order_by(LaunchClaim.sent_at, LaunchClaim.vmid)]


def uncounted(conn, backend: str, reservations) -> int:
    """Claimed machines of `backend` that neither a live record nor one of the
    open `reservations` counts already, inside an admission transaction."""
    if not coordination.is_application_database(conn.engine):
        return 0
    claims = conn.execute(select(_CLAIMS.c.vmid, _CLAIMS.c.deployment_id)
                          .where(_CLAIMS.c.backend == backend)).all()
    if not claims:
        return 0
    records = VMRecord.__table__
    recorded = set(conn.execute(select(records.c.vmid).where(
        records.c.destroyed == False,  # noqa: E712
        records.c.vmid.in_([claim.vmid for claim in claims]))).scalars())
    claimed = Counter(claim.deployment_id for claim in claims if claim.vmid not in recorded)
    reserved = Counter(row.reservation_id.partition(':')[0] for row in reservations
                       if reservation_backend(row.node) == backend)
    return sum(max(0, count - reserved[deployment]) for deployment, count in claimed.items())


def reconcile(skip_backends=frozenset()) -> None:
    """Settle every claim that no deployment in progress holds. A backend that
    stops answering is asked no further: each claim would wait for a timeout."""
    silent = set(skip_backends)
    db.session.rollback()
    claims = db.session.query(LaunchClaim.vmid, LaunchClaim.backend).order_by(
        LaunchClaim.vmid).all()
    still_open = {vmid for vmid, _backend in claims}
    for vmid in set(_last_look) - still_open:
        del _last_look[vmid]
    _overdue_told.intersection_update(still_open)
    for vmid, backend_name in claims:
        if backend_name in silent:
            continue
        if not _look(vmid, backend_name):
            silent.add(backend_name)
        _tell_when_overdue(vmid)


def settle_now(deployment_id: str) -> None:
    """Look once at every claim of a failed deployment whose cleanup is done,
    so that one whose machine is proven gone does not keep its owner waiting.
    The caller still holds the deployment's leases. Never raises: what stays
    open is the reconciler's."""
    # Lazy: app.vm_provisioning imports this module.
    from .vm_provisioning import provider_session
    try:
        with db.engine.connect() as conn:
            claims = conn.execute(select(_CLAIMS.c.vmid, _CLAIMS.c.backend).where(
                _CLAIMS.c.deployment_id == deployment_id).order_by(_CLAIMS.c.vmid)).all()
        if claims:
            with provider_session(get_backend(claims[0].backend)):
                for vmid, backend_name in claims:
                    if not _look(vmid, backend_name, cleaned_up=True):
                        break
    except Exception as error:
        logger.warning("The launches of deployment %s are settled by the expiry pass: %s",
                       deployment_id, error)


def _look(vmid: int, backend_name: str, *, cleaned_up: bool = False) -> bool:
    """Settle one claim if that can be done now, and remember what was seen.
    False when the backend itself does not answer."""
    if backend_name not in enabled_backends():
        logger.error("The launch of VM %s on %s cannot be settled: the backend is not "
                     "enabled. It keeps counting against the cap.", vmid, backend_name)
        _last_look[vmid] = f'{backend_name} is not enabled'
        return True
    answered = True
    try:
        seen = _settle(vmid, get_backend(backend_name), cleaned_up=cleaned_up)
    except Exception as error:
        db.session.rollback()
        logger.warning("The launch of VM %s on %s is still unsettled: %s",
                       vmid, backend_name, error)
        seen, answered = str(error), not is_unreachable(error)
    if seen is None:
        _last_look.pop(vmid, None)
    else:
        _last_look[vmid] = seen
    return answered


def _settle(vmid: int, backend, *, cleaned_up: bool) -> Optional[str]:
    """None once the claim is gone, otherwise why it stays. `cleaned_up`: the
    caller is the deployment itself, so its own lease does not protect it."""
    # The lock every create, destroy and sweep of this VMID decides under.
    with vm_lifecycle_lock(vmid):
        db.session.rollback()
        claim = db.session.get(LaunchClaim, vmid)
        if claim is None:
            return None
        now = coordination.lease_clock()
        # The lease before the record: a deployment holds its lease until its
        # records committed, so one of the two reads sees it.
        if not cleaned_up and VMIDReservation.query.filter(
                VMIDReservation.reservation_id == claim.deployment_id,
                VMIDReservation.expires_at > now).first() is not None:
            return 'the deployment still holds its reservation'
        known = VMRecord.query.filter_by(vmid=vmid).first()
        if known is not None and known.deployment_id == claim.deployment_id and known.provider_id:
            # The record names the instance, so it answers for it from here on.
            # A Proxmox record never does: its guest may still be on its way,
            # and the expiry pass retires a record whose guest is not listed.
            db.session.delete(claim)
            db.session.commit()
            return None
        entry = json.loads(claim.entry)
        ref = VMRef(vmid=vmid, vm_name=entry['vm_name'], vm_type=entry['vm_type'],
                    location=entry['node'], backend=claim.backend,
                    deployment_id=claim.deployment_id, network_slot=entry.get('network_slot'))
        try:
            outcome, instance = backend.trace_launch(ref, claim.request_id)
        except LaunchUnproven:
            # Something is there or still coming, so the count of reads that
            # found nothing starts again.
            claim.unseen_since = None
            db.session.commit()
            raise
        if outcome == LAUNCH_FOUND:
            _hand_over(claim, entry, instance, known)
            return None
        if outcome != LAUNCH_GONE:
            if claim.unseen_since is None:
                claim.unseen_since = now
                db.session.commit()
            if now - claim.unseen_since < SETTLE_SECONDS:
                return 'not listed, but it may still appear'
        logger.warning("The launch of VM %s on %s left no machine; its place is free",
                       vmid, claim.backend)
        db.session.delete(claim)
        db.session.commit()
    # Lazy: app.vm_provisioning imports this module.
    from .vm_provisioning import after_record_retired
    after_record_retired(ref)
    return None


def _hand_over(claim: LaunchClaim, entry: dict, instance, known: Optional[VMRecord]) -> None:
    """Let a cleanup record answer for the machine that was found, in the
    commit that removes the claim. `known` is the VMID's row, if any."""
    vmid = claim.vmid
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
        enqueue_alert(
            alert_type='launch_recovered', severity='warning',
            title=f'A lost {claim.backend} machine was found',
            message=(f"VM {vmid} ({name}) of lab {entry['template_name']} was "
                     'launched, but its deployment never recorded it. It is being removed.'),
            details={'backend': claim.backend, 'vmid': vmid,
                     'provider_id': instance.provider_id})
    db.session.delete(claim)
    db.session.commit()


def _tell_when_overdue(vmid: int) -> None:
    """Alert staff once about a claim that does not settle by itself."""
    if vmid in _overdue_told:
        return
    try:
        claim = db.session.get(LaunchClaim, vmid)
        if claim is None or coordination.lease_clock() - claim.sent_at < OVERDUE_SECONDS:
            return
        node = json.loads(claim.entry)['node']
        enqueue_alert(
            alert_type='launch_unsettled', severity='warning',
            title=f'A launch on {claim.backend} cannot be settled',
            message=(f"VM {vmid} on {node} of {claim.student_name} ({claim.template_name}): "
                     f"{_last_look.get(vmid) or 'nothing was seen yet'}. Until this is settled "
                     'the owner cannot start another lab. See "A launch nobody confirmed" in '
                     'docs/CLOUD_BACKENDS.md.'),
            details={'backend': claim.backend, 'vmid': vmid, 'node': node})
        db.session.commit()
        _overdue_told.add(vmid)
    except Exception:
        db.session.rollback()
        logger.exception("Could not alert staff about the unsettled launch of VM %s", vmid)
