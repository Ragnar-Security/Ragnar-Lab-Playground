"""
Background tasks module
Handles periodic tasks like checking for expired VMs
"""

import importlib
import time
import logging
import os
import json
import smtplib
import threading
import requests
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Dict, List, NamedTuple, Optional
from .proxmox_service import reset_cluster_vm_index, vm_lifecycle_lock
from .backends import backend_for, enabled_backends, get_backend
from .backends.base import (
    BACKEND_PROXMOX, FAILED_DEPLOY_MARKER, GUEST_ABSENT, GUEST_MATCH, GUEST_MISMATCH,
    GUEST_UNKNOWN, BackendNotEnabled, DestroyPolicy, VMRef, is_unreachable,
)
from .backends.cloud_common import router_lock_key
from .orphan_reaper import maybe_reap_orphaned_vms
from .alert_outbox import dispatch_pending_alerts, enqueue_alert
from .untracked_survivors import recover_untracked_survivors
from .models import db, KothGame, NodeMemoryReservation, VMRecord, AdminAlert
from .template_manager import load_template_config
from . import (
    backend_health, coordination, deploy_order, lab_jobs, launch_claims, vm_provisioning,
)

logger = logging.getLogger(__name__)


def _forget_vm_caches(node, vmid):
    """Drop every cache entry keyed to a vmid whose row has just gone.

    Imported lazily to avoid an import cycle through app.routes.
    """
    try:
        from .routes.utils import forget_vm_state, invalidate_vm_ip_cache
        invalidate_vm_ip_cache(node, vmid)
        forget_vm_state(node, vmid)
        reset_cluster_vm_index()
    except Exception:
        # Cache bookkeeping must never break the expiry loop.
        logger.debug("cache invalidation failed for vm %s on %s", vmid, node,
                     exc_info=True)


def _retire_vm_record(vm_record):
    """Remove a normal VM row, but retain KOTH history as destroyed.

    KothBox.vm_record_id deliberately has no cascading delete: the box and
    score history outlive the VM.  Hard-deleting its VMRecord either violates
    the production FK or leaves a dangling reference on permissive databases.
    """
    if vm_record.koth_game_id is not None:
        vm_record.destroyed = True
        vm_record.destroyed_at = datetime.now()
    else:
        db.session.delete(vm_record)


# Retry limit for VM deletion attempts
VM_DELETION_MAX_RETRIES = 5
VM_DELETION_MAX_BACKOFF_MINUTES = 60


def _deletion_retry_due(vm_record, now):
    """Whether exponential retry backoff permits another Proxmox attempt."""
    if not vm_record.deletion_last_attempt_at or vm_record.deletion_retry_count <= 0:
        return True
    delay_minutes = min(
        2 ** (vm_record.deletion_retry_count - 1),
        VM_DELETION_MAX_BACKOFF_MINUTES,
    )
    return now >= (
        vm_record.deletion_last_attempt_at + timedelta(minutes=delay_minutes)
    )


def reconcile_missing_vm_records(skip_backends=frozenset()):
    """Retire live records whose guest was deleted outside the portal.

    A guest deleted by hand in its provider otherwise keeps its record, and
    with it the admission commitment, until expiry. A record is retired only
    when fresh inventory has not listed its VMID on two sightings at least
    ORPHAN_CONFIRM_SECONDS apart with no sighting of it in between, the last
    confirmed under the VMID lifecycle lock. A failed inventory read is never
    evidence: it restarts the count. Returns retired VMIDs.

    One list_managed() snapshot per backend per pass, the cost
    of the single cluster read this pass always made; never a per-record
    inspect(), which for Proxmox is a fresh inventory read each.
    """
    # Lazy import: app.routes imports this module.
    from .routes.utils import note_vm_state, VM_PRESENT

    now = datetime.now()
    live = {}
    for vm in VMRecord.query.filter(VMRecord.destroyed == False,  # noqa: E712
                                    VMRecord.expires_at > now).all():
        live.setdefault(vm.backend or BACKEND_PROXMOX, []).append(
            (vm.id, vm.vmid, vm.node))

    retired = []
    for backend_name, records in sorted(live.items()):
        if backend_name in skip_backends:
            continue
        try:
            backend = get_backend(backend_name)
        except BackendNotEnabled as error:
            logger.warning("Record reconciliation skipped %d record(s) of "
                           "%s: %s", len(records), backend_name, error)
            continue
        # One connection for the snapshot and every confirmation after it.
        with ExitStack() as connection:
            try:
                connection.enter_context(
                    vm_provisioning.provider_session(backend))
                snapshot = backend.list_managed()
            except Exception as error:
                logger.warning("Record reconciliation of %s skipped; "
                               "inventory unavailable: %s", backend_name, error)
                continue
            present = {resource.vmid for resource in snapshot
                       if resource.kind == 'instance'
                       and resource.vmid is not None}
            for record_id, vmid, node in records:
                if int(vmid) in present:
                    note_vm_state(node, vmid, VM_PRESENT)
                    continue
                if reconcile_missing_vm_record(backend, record_id, vmid, node):
                    retired.append(vmid)
    return retired


def reconcile_missing_vm_record(backend, record_id, vmid, node):
    """Retire one record its backend's inventory no longer lists.

    Decides under the VMID lifecycle lock on the row as it stands there,
    re-confirms the absence through `backend.confirm_absent`, and counts that
    as a sighting; only a sighting that completes the ORPHAN_CONFIRM_SECONDS
    window retires the record, with a `vm_record_reconciled` AdminAlert in
    the same commit. Shared by the reconcile pass and the list of labs. Returns
    whether the record was retired.
    """
    # Lazy import: app.routes imports this module.
    from .routes.utils import note_vm_state, VM_MISSING, VM_UNKNOWN

    with vm_lifecycle_lock(vmid):
        # Fresh transaction under the lock: a concurrent destroy or
        # replacement must be visible before deciding.
        db.session.rollback()
        vm_record = db.session.get(VMRecord, record_id)
        if (vm_record is None or vm_record.destroyed
                or vm_record.vmid != vmid or vm_record.node != node
                or (vm_record.backend or BACKEND_PROXMOX) != backend.name):
            return False
        ref = VMRef.from_record(vm_record)
        try:
            absent = backend.confirm_absent(ref)
        except Exception as error:
            # A confirmation that raised is no sighting either way; it
            # restarts the count like any other unknown answer.
            logger.warning("Could not confirm absence of VM %s on %s: %s",
                           vmid, ref.backend, error)
            absent = False
        if not note_vm_state(node, vmid,
                             VM_MISSING if absent else VM_UNKNOWN):
            if absent:
                logger.warning(
                    "VM %s (%s) is not in the %s inventory; keeping its "
                    "record until a later sighting confirms it",
                    vmid, vm_record.vm_name, ref.backend)
            return False

        inventory = ('Proxmox cluster' if ref.backend == BACKEND_PROXMOX
                     else ref.backend)
        message = (f"VM {vmid} ({vm_record.vm_name}) on node {node} was "
                   f"deleted outside the portal: the {inventory} "
                   "inventory no longer lists it. Its record has been "
                   "retired before its expiry.")
        db.session.add(AdminAlert(
            alert_type='vm_record_reconciled',
            severity='warning',
            message=message,
            vmid=vmid,
            vm_name=vm_record.vm_name,
            details=json.dumps({
                'reason': 'absent_from_cluster_inventory',
                'backend': ref.backend,
                'vm_type': vm_record.vm_type,
                'node': node,
                'student_name': vm_record.student_name,
                'template_name': vm_record.template_name,
                'expires_at': vm_record.expires_at.isoformat(),
            }),
        ))
        _retire_vm_record(vm_record)
        db.session.commit()
        _forget_vm_caches(node, vmid)
        logger.warning("Retired record for VM %s: %s", vmid, message)
    vm_provisioning.after_record_retired(ref)
    return True

# Alert file path
ALERT_LOG_FILE = "/app/data/failed_vms.log"


def _run_durable_step(step):
    """Run a durable-queue step (survivor import, alert delivery). Its
    failure is logged and never ends the expiry pass."""
    try:
        step()
    except Exception:
        db.session.rollback()
        logger.exception("%s failed; retrying next pass", step.__name__)


def _settle_launches(skipped):
    try:
        launch_claims.reconcile(skipped)
    except Exception:
        db.session.rollback()
        logger.exception("Unsettled launches were not checked; retrying next pass")


def initialize_vm_monitoring(app):
    """
    Initialize VM monitoring on app startup
    
    Checks the database for VMs that haven't been destroyed and ensures
    they are being monitored for expiration, even if the app was restarted.
    
    Args:
        app: Flask application instance
    """
    try:
        with app.app_context():
            # Before listing: a survivor recorded while the database was
            # down becomes a tracked, already-expired VM here.
            recover_untracked_survivors()
            logger.info("Initializing VM monitoring from database...")
            active_vms = VMRecord.query.filter_by(destroyed=False).all()
            if active_vms:
                logger.info(f"Found {len(active_vms)} active VMs in database:")
                for vm in active_vms:
                    status = "EXPIRED" if datetime.now() > vm.expires_at else "ACTIVE"
                    retry_info = f" (retry {vm.deletion_retry_count}/{VM_DELETION_MAX_RETRIES})" if vm.deletion_retry_count > 0 else ""
                    logger.info(f"  - {vm.vm_name} (ID: {vm.vmid}): {status}, expires at {vm.expires_at}{retry_info}")
            else:
                logger.info("No active VMs found in database")
    except Exception as e:
        logger.error(f"Error initializing VM monitoring: {str(e)}")


_KOTH_EXPIRY_GRACE = timedelta(minutes=15)


def koth_deadline_protects(game, now=None):
    """Whether the end time of an active game still keeps the expiry pass off
    its machines at `now`."""
    return game.ends_at is None or (now or datetime.now()) < game.ends_at + _KOTH_EXPIRY_GRACE


def game_controls_vm_lifetime(record, game):
    """Keep live arenas exempt while deployment or timed teardown can run."""
    if record.destroyed or game is None or game.status not in ('active', 'deploying'):
        return False
    if (record.template_name or '').startswith(f'{FAILED_DEPLOY_MARKER}/'):
        return False
    if game.status == 'deploying':
        from .routes.koth_admin import game_lock_held
        return game_lock_held(game.id)
    return koth_deadline_protects(game)


def _resume_koth_scorer():
    from flask import current_app
    from .koth_scorer import start_scheduler
    start_scheduler(current_app._get_current_object())


def resume_koth(app):
    """Go on with the scoring of the active game after a start. Only for the
    process that runs the background tasks: a game whose time is up destroys
    its machines, which the process before this one may still be using."""
    with app.app_context():
        try:
            # A game still 'deploying' lost its deploy with the last process. It
            # stays that way: its machines have to be cleaned up first, which is
            # what Force reset on its page does.
            for game in KothGame.query.filter_by(status='deploying'):
                logger.warning("KOTH game %d (%r) was being deployed when the portal stopped; "
                               "reset it on /admin/koth", game.id, game.name)
            _resume_koth_scorer()
        except Exception:
            # Every expiry pass tries again.
            logger.exception("Could not resume the KOTH scorer")


def check_and_destroy_expired_vms(app):
    """
    Background task that checks and destroys expired VMs created by this app
    
    Runs every 60 seconds. Only checks database records for VMs created by
    this app, stops and deletes expired VMs, and updates the database accordingly.
    Does NOT clean up VMs that were not created through this Flask app.
    
    Implements 4-phase batch processing:
    1. Stop all expired VMs whose retry backoff has elapsed
    2. Delete all stopped VMs and await each delete task
    3. Retire only VMs confirmed deleted
    4. Keep failed VMs tracked, retry with backoff, and alert once
    
    Args:
        app: Flask application instance
    """
    worker_id = os.environ.get('GUNICORN_WORKER_ID', 'dev')
    logger.info(f"VM expiration checker thread started (Worker: {worker_id}, PID: {os.getpid()})")
    
    while True:
        alerts_dispatched = False
        try:
            time.sleep(60)  # Check every 60 seconds
            
            # The pass's one Proxmox connection, as the loop always opened;
            # every Proxmox operation below reuses it.
            with app.app_context(), ExitStack() as pass_sessions:
                logger.info(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Worker {worker_id}] Checking for expired VMs...")
                # A survivor recorded while the database was down becomes a
                # tracked, already-expired VM that this pass destroys.
                _run_durable_step(recover_untracked_survivors)
                outages = _backends_not_answering()
                # Backends that do not answer. One that stops answering later
                # in the pass joins them.
                skipped = set(outages | _open_pass_sessions(pass_sessions, outages))

                # Check all active VMs in database for expiration
                current_time = datetime.now()
                active_vms = VMRecord.query.filter_by(destroyed=False).all()
                
                logger.info(f"[Worker {worker_id}] Found {len(active_vms)} active VMs in database")
                
                # Collect all expired VMs first
                expired_vms = []
                for vm_record in active_vms:
                    try:
                        time_remaining = (vm_record.expires_at - current_time).total_seconds()
                        
                        if _due(vm_record, current_time):
                            if (vm_record.backend or BACKEND_PROXMOX) in skipped:
                                # An outage, not a failed delete: no retry
                                # is counted and no alert raised for it.
                                logger.info(f"[Worker {worker_id}] VM {vm_record.vmid} waits for {vm_record.backend} to answer")
                                continue
                            retry_info = f" (retry {vm_record.deletion_retry_count}/{VM_DELETION_MAX_RETRIES})" if vm_record.deletion_retry_count > 0 else ""
                            if _deletion_retry_due(vm_record, current_time):
                                logger.info(f"[Worker {worker_id}] VM {vm_record.vmid} ({vm_record.vm_name}) has EXPIRED{retry_info}")
                                expired_vms.append((vm_record.id, vm_record.vmid))
                            else:
                                logger.info(f"[Worker {worker_id}] VM {vm_record.vmid} deletion retry is in backoff{retry_info}")
                        else:
                            logger.info(f"[Worker {worker_id}] VM {vm_record.vmid} ({vm_record.vm_name}) still active. Expires in {int(time_remaining/60)} minutes")
                    except Exception as e:
                        logger.info(f"[Worker {worker_id}] Error checking VM {vm_record.vmid}: {str(e)}")
                
                # Later rows can disappear while an earlier VM is destroyed.
                for record_id, vmid in expired_vms:
                    with vm_lifecycle_lock(vmid):
                        # End MySQL's REPEATABLE READ snapshot while holding
                        # the VMID lock, then load the current row.
                        db.session.rollback()
                        vm_record = db.session.get(VMRecord, record_id)
                        if vm_record is None or vm_record.destroyed or vm_record.vmid != vmid:
                            continue
                        if (vm_record.backend or BACKEND_PROXMOX) in skipped:
                            continue
                        # The batch was selected before this lock was held,
                        # so an extension may have committed since. The
                        # extend route writes expires_at under this same
                        # lock, so this fresh read is the deciding one.
                        if not _due(vm_record, datetime.now()):
                            logger.info(
                                f"[Worker {worker_id}] VM {vmid} was extended "
                                f"to {vm_record.expires_at}; not destroying")
                            continue
                        if vm_record.koth_game_id is not None:
                            game = db.session.get(KothGame, vm_record.koth_game_id)
                            if game_controls_vm_lifetime(vm_record, game):
                                continue

                        # A replaced lab goes only if this is provably the
                        # guest its owner gave up. During an outage somebody may
                        # have restored another one in its place.
                        replaced = vm_record.replaced_at is not None
                        ref = VMRef.from_record(vm_record)
                        ref = replace(ref, exact=replaced or ref.exact)
                        try:
                            identity = _destroy_expired(ref)
                        except Exception as error:
                            if not is_unreachable(error):
                                raise
                            # An outage, not a failed delete, and every other
                            # machine there would wait for the same timeout.
                            logger.error("%s stopped answering; its VMs wait "
                                         "for the next pass", ref.backend)
                            skipped.add(ref.backend)
                            continue
                        deleted = identity == GUEST_ABSENT

                        if replaced and identity == GUEST_MISMATCH:
                            if not vm_record.deletion_alert_sent:
                                vm_record.deletion_alert_sent = True
                                _enqueue_unproven_replacement_alert(vm_record)
                            db.session.commit()
                            continue

                        if ref.exact and identity == GUEST_MISMATCH:
                            # Another guest has the VMID, so what the failed
                            # launch left is gone. That guest stays.
                            _enqueue_superseded_cleanup_alert(vm_record)
                            deleted = True

                        if deleted:
                            node = vm_record.node
                            _retire_vm_record(vm_record)
                            db.session.commit()
                            _forget_vm_caches(node, vmid)
                            logger.info(
                                f"[Worker {worker_id}] Removed VM {vmid} "
                                "from database")
                        else:
                            vm_record.deletion_retry_count += 1
                            vm_record.deletion_last_attempt_at = current_time
                            retry_count = vm_record.deletion_retry_count
                            should_alert = (
                                retry_count >= VM_DELETION_MAX_RETRIES
                                and not vm_record.deletion_alert_sent
                            )
                            if should_alert:
                                vm_record.deletion_alert_sent = True
                                # Same commit as the flag: a crash after it
                                # can no longer swallow the only alert.
                                _enqueue_deletion_failure_alert(vm_record)
                            db.session.commit()
                            logger.info(
                                f"[Worker {worker_id}] VM {vmid} deletion "
                                f"failed (attempt {retry_count}); record "
                                "retained for retry")
                    if deleted:
                        # After the commit, outside the VMID lock: the last
                        # record's deployment and slot networks go with it.
                        vm_provisioning.after_record_retired(ref)
                    time.sleep(1)

                reconcile_missing_vm_records(skip_backends=skipped)

                # After expiry, which must not wait for it. A launch nobody
                # recorded becomes an expired VM here, and the next pass
                # destroys it.
                _settle_launches(skipped)

                # Alert delivery runs after expiry and reconcile and is
                # time-boxed (ALERT_DISPATCH_MAX_PASS_*): hung SMTP or webhook
                # sends must never stand between an expired VM and its
                # destroy. Before the reaper, so an alert raised by this
                # pass's expiry goes out in this pass.
                alerts_dispatched = True
                _run_durable_step(dispatch_pending_alerts)

                # Orphan cleanup runs after expiry and is time-boxed
                # (ORPHAN_REAPER_MAX_PASS_*): a backlog of hung orphans must
                # never stand between an expired VM and its destroy. It runs
                # every pass, so a cloud-only portal still sweeps its cloud
                # leftovers. The Proxmox sweep uses the pass's
                # connection and is left out when Proxmox is not enabled or
                # was unreachable at the start of this pass.
                proxmox = (get_backend(BACKEND_PROXMOX).connect()
                           if BACKEND_PROXMOX in enabled_backends()
                           and BACKEND_PROXMOX not in skipped else None)
                maybe_reap_orphaned_vms(proxmox)

                # Last: a shared cloud router is a cost, not a safety concern,
                # so stopping one never delays any phase above.
                _stop_idle_cloud_routers()
                _run_durable_step(_resume_koth_scorer)
                _run_durable_step(lab_jobs.forget_old)
        
        except Exception as e:
            logger.error(f"Error in expiration checker: {str(e)}")
            import traceback
            traceback.print_exc()
            if not alerts_dispatched:
                # An outage that ends the pass before delivery must not keep
                # the alerts that matter most during one from going out.
                with app.app_context():
                    _run_durable_step(dispatch_pending_alerts)


def _due(vm_record, now):
    """Whether the pass destroys this machine: it expired, or its owner
    replaced it while its backend was down."""
    return vm_record.replaced_at is not None or now >= vm_record.expires_at


def _backends_not_answering():
    """Probe every backend a deploy_order uses; return those whose API gives
    no answer, so the pass does not wait for each of their machines.

    Once a minute, whether or not anyone deploys: this is what notices an
    outage and its end, and raises the one alert for each. A catalog without
    a deploy_order probes nothing.
    """
    try:
        names = set(backend_health.in_trouble())
        names.update(deploy_order.backends_in_use(
            load_template_config(), enabled_backends()))
        names.intersection_update(enabled_backends())
    except Exception:
        db.session.rollback()
        logger.exception("Backend health check skipped")
        return frozenset()
    down = set()
    for name in sorted(names):
        try:
            health = backend_health.check(name)
        except Exception:
            logger.exception("Could not check the health of %s", name)
            continue
        if health.state == backend_health.DOWN and not health.reachable:
            down.add(name)
    return frozenset(down)


def _open_pass_sessions(stack, outages=frozenset()):
    """Open the expiry pass's Proxmox connection; return backends to skip.

    A Proxmox that cannot be reached at the start of a pass is an outage,
    not a failed delete: its records wait for the next pass without a retry
    counted or an alert raised, as when the loop opened its connection
    first. Cloud records and alert delivery go ahead.
    """
    if BACKEND_PROXMOX not in enabled_backends() or BACKEND_PROXMOX in outages:
        return frozenset()
    try:
        stack.enter_context(vm_provisioning.provider_session(
            get_backend(BACKEND_PROXMOX)))
    except Exception as error:
        logger.error("Proxmox unreachable (%s); its VMs wait for the next "
                     "pass", error)
        return frozenset({BACKEND_PROXMOX})
    return frozenset()


# Process-local, deliberately: there is no durable last-activity column (VM
# rows are hard-deleted, admission reservations released), so a restarted
# worker starts a fresh idle interval — a little extra router cost, never a
# premature stop.
_router_idle_since: Dict[str, float] = {}
_router_idle_guard = threading.Lock()


def _reset_router_idle_state_for_tests() -> None:
    with _router_idle_guard:
        _router_idle_since.clear()


def _stop_idle_cloud_routers(*, now_epoch: Optional[float] = None) -> List[str]:
    """Stop each enabled cloud's router once its backend has sat idle for
    <BACKEND>_ROUTER_IDLE_MINUTES; return the backends stopped.

    Idle means no live VMRecord and no unexpired admission reservation on
    that backend. The deciding read happens under the router lifecycle
    lock, which a launch holds around ensure_router_running() after
    inserting its reservation, so a launch can never find its
    router stopped under it. Reservation expiry is compared with now_epoch,
    which is also the idle clock, so a leaked lease expires instead of
    keeping the router billing; it defaults to
    coordination.lease_clock(). A backend's failure is logged and keeps its
    idle timestamp, so the next pass retries; the other backends go ahead.
    A backend without a router (has_router() False) is skipped outright: no
    lock, no read, no provider call.
    """
    if now_epoch is None:
        now_epoch = coordination.lease_clock()
    config = importlib.import_module('app.config')
    stopped = []
    for name in enabled_backends():
        if name == BACKEND_PROXMOX or backend_health.known_unreachable(name):
            continue
        try:
            if not get_backend(name).has_router():
                continue
            idle_seconds = getattr(
                config, f'{name.upper()}_ROUTER_IDLE_MINUTES') * 60
            with vm_lifecycle_lock(router_lock_key(name)):
                # End the REPEATABLE READ snapshot taken before the lock.
                db.session.rollback()
                live = VMRecord.query.filter_by(
                    backend=name, destroyed=False).first()
                admitting = NodeMemoryReservation.query.filter(
                    NodeMemoryReservation.node == name,
                    NodeMemoryReservation.expires_at > now_epoch,
                ).first()
                # No transaction stays open across the provider's waiter.
                db.session.rollback()
                with _router_idle_guard:
                    if live is not None or admitting is not None:
                        _router_idle_since.pop(name, None)
                        continue
                    since = _router_idle_since.setdefault(name, now_epoch)
                if now_epoch - since < idle_seconds:
                    continue
                was_running = get_backend(name).stop_router()
            with _router_idle_guard:
                # Forgotten once stopped, so a stopped router is not asked
                # to stop again every pass.
                _router_idle_since.pop(name, None)
            if not was_running:
                logger.debug("The %s router was already stopped", name)
                continue
            stopped.append(name)
            logger.info("Stopped the %s router after %d idle minutes",
                        name, idle_seconds // 60)
        except Exception:
            db.session.rollback()
            logger.exception("Could not stop the idle %s router; retrying "
                             "next pass", name)
    return stopped


def _destroy_expired(ref):
    """Destroy one expired guest through the backend its record names.

    Returns GUEST_ABSENT once the guest is confirmed gone, GUEST_MISMATCH when
    another guest has its place, and otherwise GUEST_UNKNOWN. Every failure — a provider
    error, a refused STRICT delete, an identity mismatch, or a backend later
    removed from ENABLED_BACKENDS — keeps the record, which the
    caller counts as a failed attempt so the retry backoff and the deletion
    alert see it. The record is the only thing that keeps this guest from
    running unaccounted.

    Raises the provider's error when is_unreachable() says that the provider
    itself does not answer: an outage is not an attempt.
    """
    try:
        backend = backend_for(ref)
    except BackendNotEnabled as error:
        logger.error("VM %s is on %s, which is not enabled (%s); keeping its "
                     "record for retry", ref.vmid, ref.backend, error)
        return GUEST_UNKNOWN
    try:
        with vm_provisioning.provider_session(backend):
            identity = backend.inspect(ref)
            if identity == GUEST_ABSENT:
                return identity
            if identity != GUEST_MATCH:
                logger.error("VM %s identity is %s; not destroying it",
                             ref.vmid, identity)
                return identity
            vm_provisioning.destroy_vm(ref, DestroyPolicy.STRICT)
        return GUEST_ABSENT
    except Exception as error:
        if is_unreachable(error):
            raise
        logger.error("Error destroying expired VM %s on %s: %s",
                     ref.vmid, ref.backend, error)
        return GUEST_UNKNOWN


def _enqueue_superseded_cleanup_alert(vm_record):
    """In the caller's transaction, which also retires the record."""
    enqueue_alert(
        alert_type='cleanup_superseded', severity='warning',
        title=f'VM {vm_record.vmid} is another machine now',
        message=(f'A failed launch of {vm_record.student_name} left VM {vm_record.vmid} '
                 f'({vm_record.vm_name}) on {vm_record.node}. What has that VMID now is another '
                 'machine, so the portal left it alone and ended its cleanup. Look at the machine '
                 'in Proxmox, and remove it there if nobody needs it.'),
        details={'vmid': vm_record.vmid, 'backend': vm_record.backend,
                 'student': vm_record.student_name, 'lab': vm_record.template_name})


def _enqueue_unproven_replacement_alert(vm_record):
    """In the caller's transaction. Asked again every pass, alerted once."""
    enqueue_alert(
        alert_type='replaced_lab_unproven', severity='error',
        title=f'Check VM {vm_record.vmid} by hand',
        message=(f'{vm_record.student_name} replaced lab {vm_record.template_name} while '
                 f'{vm_record.backend} was down. VM {vm_record.vmid} ({vm_record.vm_name}) on '
                 f'{vm_record.node} could not be proven to be that lab, so it was not deleted. '
                 'If it is, destroy it under All VMs. Until its record is gone, the owner '
                 'cannot replace another lab.'),
        details={'vmid': vm_record.vmid, 'backend': vm_record.backend,
                 'student': vm_record.student_name, 'lab': vm_record.template_name})


def _deletion_alert_details(vm_record):
    return {
        'vm_type': vm_record.vm_type,
        'node': vm_record.node,
        'student_name': vm_record.student_name,
        'template_name': vm_record.template_name,
        'retry_attempts': vm_record.deletion_retry_count,
        'created_at': vm_record.created_at.isoformat(),
        'expires_at': vm_record.expires_at.isoformat()
    }


def _enqueue_deletion_failure_alert(vm_record):
    """Queue the stuck-VM alert for every channel (file, database, email,
    webhook) in the caller's transaction; app/alert_outbox.py delivers it.

    Args:
        vm_record (VMRecord): The VM that failed to delete
    """
    message = (f"VM {vm_record.vmid} ({vm_record.vm_name}) on node {vm_record.node} "
               f"failed to delete after {VM_DELETION_MAX_RETRIES} attempts. "
               f"Manual intervention required.")
    logger.info(f"ALERT queued: {message}")
    details = _deletion_alert_details(vm_record)
    enqueue_alert(
        alert_type='vm_deletion_failed',
        severity='critical',
        message=message,
        vmid=vm_record.vmid,
        vm_name=vm_record.vm_name,
        details=details,
        vm={
            'vmid': vm_record.vmid,
            'vm_name': vm_record.vm_name,
            'vm_type': vm_record.vm_type,
            'node': vm_record.node,
            'student_name': vm_record.student_name,
            'template_name': vm_record.template_name,
            'deletion_retry_count': vm_record.deletion_retry_count,
            'created_at': details['created_at'],
            'expires_at': details['expires_at'],
        },
    )


class AlertOutcome(NamedTuple):
    """What became of one alert on one channel: 'sent', 'partial' (some email
    recipients were refused), 'skipped' or 'failed'. `reason` is shown to
    administrators, so it never quotes an exception's own text."""

    status: str
    reason: Optional[str] = None

    @property
    def failed(self):
        return self.status == 'failed'


ALERT_SENT = AlertOutcome('sent')


def _alert_failure(error):
    """`error` as its class and, when a server answered, the status code.

    The text of a requests exception quotes the webhook URL, whose path is a
    credential, and the server's reply."""
    reason = type(error).__name__
    http_status = getattr(getattr(error, 'response', None), 'status_code', None)
    smtp_code = getattr(error, 'smtp_code', None)
    if http_status is not None:
        reason += f', HTTP {http_status}'
    elif smtp_code is not None:
        reason += f', SMTP {smtp_code}'
    return AlertOutcome('failed', reason)


def alert_webhook_type():
    """'discord' or 'slack', the message format of ALERT_WEBHOOK_URL."""
    return 'discord' if os.environ.get('ALERT_WEBHOOK_TYPE') == 'discord' else 'slack'


def post_alert_webhook(payload):
    """Send `payload` to the configured webhook and return the AlertOutcome."""
    label = alert_webhook_type()
    try:
        response = requests.post(os.environ['ALERT_WEBHOOK_URL'], json=payload, timeout=10)
        response.raise_for_status()
    except Exception as error:
        outcome = _alert_failure(error)
        logger.error("The %s webhook alert failed: %s", label, outcome.reason)
        return outcome
    logger.info("Webhook alert sent successfully (%s)", label)
    return ALERT_SENT


def _log_alert_to_file(vm_record, message):
    """Log alert to file and return the AlertOutcome."""
    try:
        with open(ALERT_LOG_FILE, 'a') as f:
            timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            title = getattr(vm_record, 'alert_title', None)
            if title is not None:
                f.write(f"[{timestamp}] {vm_record.alert_severity.upper()}: {title}: {message}\n")
            else:
                f.write(f"[{timestamp}] CRITICAL: {message}\n")
                f.write(f"  Details: VMID={vm_record.vmid}, Type={vm_record.vm_type}, Node={vm_record.node}, Student={vm_record.student_name}\n")
        logger.info(f"Alert logged to {ALERT_LOG_FILE}")
        return ALERT_SENT
    except Exception as e:
        logger.error(f"Error logging alert to file: {str(e)}")
        return _alert_failure(e)


def _create_database_alert(vm_record, message):
    """Create alert in database and return the AlertOutcome."""
    try:
        alert = AdminAlert(
            alert_type='vm_deletion_failed',
            severity='critical',
            message=message,
            vmid=vm_record.vmid,
            vm_name=vm_record.vm_name,
            details=json.dumps(_deletion_alert_details(vm_record))
        )
        db.session.add(alert)
        db.session.commit()
        logger.info(f"Alert created in database (ID: {alert.id})")
        return ALERT_SENT
    except Exception as e:
        logger.error(f"Error creating database alert: {str(e)}")
        db.session.rollback()
        return _alert_failure(e)


def _send_email_alert(vm_record, message):
    """Send email alert if SMTP is configured and return the AlertOutcome,
    'failed' only when a configured send reached nobody, so the alert outbox
    retries it. A retry after a partial send would repeat the alert to the
    recipients who have it."""
    try:
        # Get email settings from environment
        smtp_server = os.environ.get('SMTP_SERVER')
        smtp_port = os.environ.get('SMTP_PORT', '').strip()
        smtp_username = os.environ.get('SMTP_USERNAME')
        smtp_password = os.environ.get('SMTP_PASSWORD')
        smtp_from = os.environ.get('SMTP_FROM_EMAIL')
        admin_emails = os.environ.get('ADMIN_ALERT_EMAILS', '').split(',')
        
        # Compose passes SMTP_PORT=${SMTP_PORT}, so an unset port is ''.
        if (not all([smtp_server, smtp_port, smtp_username, smtp_password, smtp_from])
                or not admin_emails[0]):
            logger.info("Email notifications not configured - skipping email alert")
            return AlertOutcome('skipped', 'Email is not configured')
        if not (smtp_port.isascii() and smtp_port.isdigit()):
            # A retry cannot fix configuration; the file and database
            # channels still carry the alert.
            logger.error("SMTP_PORT is not a port number - skipping email alert")
            return AlertOutcome('skipped', 'SMTP_PORT is not a port number')
        
        # Create email
        msg = MIMEMultipart()
        msg['From'] = smtp_from
        msg['To'] = ', '.join(admin_emails)
        title = getattr(vm_record, 'alert_title', None)
        msg['Subject'] = (f"[{vm_record.alert_severity.upper()}] {title}" if title is not None
                          else f"[CRITICAL] VM Deletion Failed: {vm_record.vm_name}")
        
        body = f"{message}\n" if title is not None else f"""
VM Deletion Failure Alert

{message}

VM Details:
- VMID: {vm_record.vmid}
- Name: {vm_record.vm_name}
- Type: {vm_record.vm_type}
- Node: {vm_record.node}
- Student: {vm_record.student_name}
- Template: {vm_record.template_name}
- Created: {vm_record.created_at}
- Expired: {vm_record.expires_at}
- Retry Attempts: {vm_record.deletion_retry_count}

Action Required:
Please manually delete this VM from the Proxmox web interface or investigate why automated deletion failed.
"""
        
        msg.attach(MIMEText(body, 'plain'))
        
        # Send email. The timeout bounds every SMTP step: a blackholed port
        # would otherwise wait for the kernel's connect timeout (~2 min).
        with smtplib.SMTP(smtp_server, int(smtp_port), timeout=10) as server:
            server.starttls()
            server.login(smtp_username, smtp_password)
            refused = sorted(server.send_message(msg))
        if refused:
            reason = f"The mail server refused {', '.join(refused)}"
            logger.error("Email alert sent only in part: %s", reason)
            return AlertOutcome('partial', reason)
        
        logger.info(f"Email alert sent to {len(admin_emails)} recipient(s)")
        return ALERT_SENT
    except Exception as e:
        logger.error(f"Error sending email alert: {str(e)}")
        return _alert_failure(e)


def _send_webhook_alert(vm_record, message):
    """Send webhook alert (Slack, Discord, etc.) if configured and return the
    AlertOutcome, 'failed' only when a configured send failed, so the alert
    outbox retries it."""
    if not os.environ.get('ALERT_WEBHOOK_URL'):
        logger.info("Webhook notifications not configured - skipping webhook alert")
        return AlertOutcome('skipped', 'ALERT_WEBHOOK_URL is not set')

    title = getattr(vm_record, 'alert_title', None)
    if title is not None:
        payload = ({"embeds": [{"title": title, "description": message}]}
                   if alert_webhook_type() == 'discord'
                   else {"text": f"*{title}*\n{message}"})
    elif alert_webhook_type() == 'discord':
        payload = {
            "embeds": [{
                "title": "🚨 VM Deletion Failed",
                "description": message,
                "color": 15158332,  # Red
                "fields": [
                    {"name": "VMID", "value": str(vm_record.vmid), "inline": True},
                    {"name": "Name", "value": vm_record.vm_name, "inline": True},
                    {"name": "Node", "value": vm_record.node, "inline": True},
                    {"name": "Student", "value": vm_record.student_name, "inline": True},
                    {"name": "Retries", "value": str(vm_record.deletion_retry_count), "inline": True}
                ]
            }]
        }
    else:  # Slack format (default)
        payload = {
            "text": f"🚨 *VM Deletion Failed*\n{message}",
            "attachments": [{
                "color": "danger",
                "fields": [
                    {"title": "VMID", "value": str(vm_record.vmid), "short": True},
                    {"title": "Name", "value": vm_record.vm_name, "short": True},
                    {"title": "Node", "value": vm_record.node, "short": True},
                    {"title": "Student", "value": vm_record.student_name, "short": True},
                    {"title": "Retries", "value": str(vm_record.deletion_retry_count), "short": True}
                ]
            }]
        }
    return post_alert_webhook(payload)
