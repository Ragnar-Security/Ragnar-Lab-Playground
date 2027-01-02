"""Every cloud launch whose outcome is not settled, one row per machine.

A launch can succeed at the provider although the portal never hears of it: the
worker dies, the answer is lost, or the inventory does not list the instance
yet. The claim is written before the request is sent and holds what the
request carried, so such a machine keeps counting against the cap until one of
these is known:

- its VMRecord committed, in the same transaction that removes the claim;
- the provider answered that it launched nothing (LaunchRefused);
- the machine was seen and then destroyed;
- the reconciler found it, and a cleanup record took over; or
- complete inventory reads SETTLE_SECONDS apart did not list it.

A single read that does not list the instance proves nothing.
"""

import json
import logging
from collections import Counter
from datetime import datetime, timedelta
from typing import Mapping, Optional

from flask import has_app_context
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError

from . import coordination
from .alert_outbox import enqueue_alert
from .backends import enabled_backends, get_backend
from .backends.base import LAUNCH_FOUND, LAUNCH_GONE, VMRef
from .models import LaunchClaim, VMIDReservation, VMRecord, db
from .proxmox_service import vm_lifecycle_lock
from .untracked_survivors import _drop_missing_references, track_survivor

logger = logging.getLogger(__name__)

_CLAIMS = LaunchClaim.__table__

# Longer than any provider takes to list an accepted launch, and than any
# request of ours can still be on its way.
SETTLE_SECONDS = 15 * 60


def record(entry: Mapping, request_id: str) -> None:
    """Commit the claim of a launch about to be sent. `entry` is what a
    cleanup record needs (see track_survivor). A repeated launch of the same
    machine replaces its claim: its request id makes it the same launch."""
    row = dict(
        vmid=entry['vmid'], backend=entry['backend'], deployment_id=entry['deployment_id'],
        request_id=request_id, student_name=entry['student_name'],
        owner_group_id=entry.get('owner_group_id'), template_name=entry['template_name'],
        entry=json.dumps(dict(entry)), sent_at=coordination.lease_clock(), unseen_since=None)
    # The insert alone first. On MySQL a DELETE or UPDATE that finds no row
    # locks the gap it looked in, and two machines claimed at the same moment
    # would then deadlock on their inserts.
    try:
        with db.engine.begin() as conn:
            conn.execute(insert(_CLAIMS).values(**row))
    except IntegrityError:
        with db.engine.begin() as conn:
            conn.execute(update(_CLAIMS).where(_CLAIMS.c.vmid == row['vmid']).values(**row))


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


def drop_recorded(deployment_id: str) -> None:
    """In the caller's transaction, which commits the deployment's records."""
    db.session.execute(delete(_CLAIMS).where(_CLAIMS.c.deployment_id == deployment_id))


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
                       if row.node == backend)
    return sum(max(0, count - reserved[deployment]) for deployment, count in claimed.items())


def reconcile(skip_backends=frozenset()) -> None:
    """Settle every claim that no deployment in progress holds."""
    db.session.rollback()
    for vmid, backend_name in db.session.query(LaunchClaim.vmid, LaunchClaim.backend).order_by(
            LaunchClaim.vmid).all():
        if backend_name in skip_backends:
            continue
        if backend_name not in enabled_backends():
            logger.error("The launch of VM %s on %s cannot be settled: the backend is not "
                         "enabled. It keeps counting against the cap.", vmid, backend_name)
            continue
        try:
            _settle(vmid, get_backend(backend_name))
        except Exception as error:
            db.session.rollback()
            logger.warning("The launch of VM %s on %s is still unsettled: %s",
                           vmid, backend_name, error)


def _settle(vmid: int, backend) -> None:
    # The lock every create, destroy and sweep of this VMID decides under.
    with vm_lifecycle_lock(vmid):
        db.session.rollback()
        claim = db.session.get(LaunchClaim, vmid)
        if claim is None:
            return
        now = coordination.lease_clock()
        # The lease before the record: a deployment holds its lease until its
        # records committed, so one of the two reads sees it.
        if VMIDReservation.query.filter(
                VMIDReservation.reservation_id == claim.deployment_id,
                VMIDReservation.expires_at > now).first() is not None:
            return
        known = VMRecord.query.filter_by(vmid=vmid).first()
        if known is not None and known.deployment_id == claim.deployment_id and known.provider_id:
            # The record names the instance, so it answers for it from here on.
            db.session.delete(claim)
            db.session.commit()
            return
        entry = json.loads(claim.entry)
        ref = VMRef(vmid=vmid, vm_name=entry['vm_name'], vm_type=entry['vm_type'],
                    location=entry['node'], backend=claim.backend,
                    deployment_id=claim.deployment_id, network_slot=entry.get('network_slot'))
        outcome, instance = backend.trace_launch(ref, claim.request_id)
        if outcome == LAUNCH_FOUND:
            entry.update(provider_id=instance.provider_id, node=instance.location or entry['node'])
            _drop_missing_references(entry)
            track_survivor(entry, datetime.now() - timedelta(seconds=1), record=known)
            db.session.delete(claim)
            enqueue_alert(
                alert_type='launch_recovered', severity='warning',
                title=f'A lost {claim.backend} machine was found',
                message=(f"VM {vmid} ({instance.provider_id}) of lab {entry['template_name']} was "
                         'launched, but its deployment never recorded it. It is being removed.'),
                details={'backend': claim.backend, 'vmid': vmid,
                         'provider_id': instance.provider_id})
            db.session.commit()
            return
        if outcome != LAUNCH_GONE:
            if claim.unseen_since is None:
                claim.unseen_since = now
                db.session.commit()
                return
            if now - claim.unseen_since < SETTLE_SECONDS:
                return
        logger.warning("The launch of VM %s on %s left no machine; its place is free",
                       vmid, claim.backend)
        db.session.delete(claim)
        db.session.commit()
    # Lazy: app.vm_provisioning imports this module.
    from .vm_provisioning import after_record_retired
    after_record_retired(ref)
