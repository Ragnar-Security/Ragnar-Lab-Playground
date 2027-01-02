"""
VM Lifecycle routes module
Handles VM extension and destruction operations
"""

from flask import Blueprint, request, jsonify
from datetime import datetime, timedelta
import logging

from .. import backend_health, lab_destroy, lab_job_view, lab_jobs
from ..backends import backend_for
from ..backends.base import BackendUnreachable, DestroyPolicy, VMRef
from ..lab_view import records_of_launch, tell_extension
from ..models import MachineIdentity, db, User, _iso_local
from ..proxmox_service import vm_lifecycle_lock
from ..auth import login_required, get_authenticated_user
from .utils import may_modify_if_visible, record_group_name, user_can_modify_vm
from .vm_creation import UNEXPECTED, _acquire_deploy_lock

logger = logging.getLogger(__name__)

# Create blueprint
vm_lifecycle_bp = Blueprint('vm_lifecycle', __name__)

STAFF_MANAGED_REFUSAL = 'This lab is managed by staff.'
LAUNCH_MISSING = 'Reload the page and try again.'
LAUNCH_GONE = 'This lab is already gone.'
ALREADY_REMOVED = 'This lab is already being removed.'


def _refused(error, status):
    return jsonify({'success': False, 'error': error}), status


def _select_launch(user, launch):
    """(live records, refusal or None) of the one launch a request names.

    The key is that of the launch, not of the lab: a page from before the lab
    was launched again names one that is gone. An unknown key and that of
    somebody else get the same answer. A lab that has been replaced is on its
    way out already, and nobody may change it.
    """
    if not launch:
        return [], _refused(LAUNCH_MISSING, 400)
    records = records_of_launch(user, launch)
    if not records:
        return [], _refused(LAUNCH_GONE, 404)
    if not all(may_modify_if_visible(user, record) for record in records):
        return [], _refused(STAFF_MANAGED_REFUSAL, 403)
    return records, None


@vm_lifecycle_bp.route('/extend', methods=['POST'])
@login_required
@lab_jobs.lab_change
def extend_vm():
    """
    Give one launch more time.

    Expected form data:
        - launch: str - the key of the launch, as GET /api/labs has it

    Returns:
        JSON: { success: bool, new_expiration: str, extended_count: int }
    """
    user = get_authenticated_user()
    is_admin = bool(user.is_admin)
    launch = request.form.get('launch', '').strip()

    try:
        _records, refusal = _select_launch(user, launch)
        if refusal is not None:
            return refusal
        # One extension of a launch at a time, from the eligibility check to its
        # last write; otherwise two requests could both use the same window.
        # Never waited for, and taken before any VMID lock.
        lock = _acquire_deploy_lock(f"extend/{launch}")
        if lock is None:
            return _refused('This deployment is already being extended.', 409)
        try:
            # The selection above only named the lock. End its transaction,
            # so eligibility is decided on rows read under the lock.
            db.session.rollback()
            return _extend_launch(user, launch)
        finally:
            lock.release()
    except Exception as e:
        db.session.rollback()
        logger.exception('The launch %s could not be extended', launch)
        return jsonify({'success': False, 'error': str(e) if is_admin else UNEXPECTED})


def _extend_launch(user, launch):
    """/extend, once the request holds the extension lock of `launch`."""
    user_id = user.id

    vm_records, refusal = _select_launch(user, launch)
    if refusal is not None:
        return refusal
    deployment_group_name = record_group_name(vm_records[0])

    # Check if any VM has less than 60 minutes remaining
    can_extend = False
    for vm_record in vm_records:
        time_remaining = vm_record.expires_at - datetime.now()
        minutes_remaining = int(time_remaining.total_seconds() / 60)
        if minutes_remaining < 60:
            can_extend = True
            break

    if not can_extend:
        return jsonify({
            'success': False,
            'error': 'Deployment group cannot be extended yet. At least one VM must have less than 60 minutes remaining.'
        })

    # The extension length comes from the catalog group the selected
    # records were deployed from.
    extend_minutes = 1440  # Default fallback

    from ..template_manager import load_template_config, get_deployment_group_by_name
    config = load_template_config()
    deployment_group = get_deployment_group_by_name(
        config, record_group_name(vm_records[0]))

    if deployment_group:
        extend_minutes = deployment_group.get('extend_time_minutes', 1440)

    # Extend each VM under its lifecycle lock, re-reading the row first.
    # The expiry worker decides and destroys under the same lock, so an
    # extension either commits before its expiry re-check (and the VM
    # survives) or waits until the destroy finished (and finds no row),
    # never in between.
    extended_count = 0
    new_expiration, is_told = None, False

    # Capture identities first: each rollback below expires the loaded
    # objects, and touching one whose row was retired would raise.
    targets = [MachineIdentity.of(vm) for vm in vm_records]
    for machine in targets:
        vmid = machine.vmid
        with vm_lifecycle_lock(vmid):
            # End MySQL's REPEATABLE READ snapshot under the lock.
            db.session.rollback()
            vm_record = machine.live_record()
            if vm_record is None:
                continue
            # An account disabled, an administrator demoted or a member moved
            # to another group while this waited for the lock must not act.
            actor = db.session.get(User, user_id)
            if actor is None or actor.disabled:
                db.session.rollback()
                return _refused('Authentication required', 401)
            if not user_can_modify_vm(actor, vm_record):
                db.session.rollback()
                return _refused(LAUNCH_GONE, 404)

            new_expiration = vm_record.expires_at + timedelta(minutes=extend_minutes)
            vm_record.expires_at = new_expiration
            if machine == targets[-1]:
                # Only now the whole lab runs longer.
                tell_extension(vm_record, user_id, extend_minutes)
                is_told = True
            ref = VMRef.from_record(vm_record)
            # The database's naive-local expires_at is canonical: the
            # expiry daemon decides from it, so it commits first and the
            # provider's copy (the reaper's evidence) follows.
            db.session.commit()

            try:
                if backend_health.known_unreachable(ref.backend):
                    raise BackendUnreachable(f'{ref.backend} cannot be reached')
                backend_for(ref).set_expiry(ref, new_expiration)
                extended_count += 1
            except Exception as e:
                # set_expiry raises BackendError by contract, so a failed
                # write never looks successful; anything else here is a
                # provider that could not even be reached. Either way the
                # extension stands and only provider updates that landed
                # are counted.
                logger.warning(f"Warning: Could not update the expiry of VM {vmid} on {ref.backend}: {e}")

    left = [] if new_expiration is None or is_told else records_of_launch(
        db.session.get(User, user_id), launch)
    if left:
        # The last machine has gone meanwhile.
        tell_extension(left[0], user_id, extend_minutes)
        db.session.commit()

    if new_expiration is None:
        return jsonify({
            'success': False,
            'error': f'No live VMs left to extend in deployment group "{deployment_group_name}"',
        })

    return jsonify({
        'success': True,
        'output': f"Deployment group \"{deployment_group_name}\" extended by {extend_minutes} minutes. New expiration: {_iso_local(new_expiration)}",
        'extended_count': extended_count,
        'new_expiration': _iso_local(new_expiration)
    })


@vm_lifecycle_bp.route('/destroy', methods=['POST'])
@login_required
@lab_jobs.lab_change
def destroy_vm():
    """
    Destroy one launch. The work is a job (app/lab_destroy.py): the answer is
    202 with the job, also for a second request while it runs.

    Expected form data:
        - launch: str - the key of the launch, as GET /api/labs has it
    """
    user = get_authenticated_user()
    user_id = user.id
    launch = request.form.get('launch', '').strip()

    records, refusal = _select_launch(user, launch)
    if refusal is not None:
        return refusal
    try:
        # Forces the delete of a guest whose config is corrupt: a student has no
        # other way to free it.
        job_id = lab_destroy.start(records, user_id, DestroyPolicy.FORCE_CORRUPT, is_bulk=False)
    except lab_jobs.AlreadyRunning as running:
        # Known to everybody who may destroy the lab, except for one of staff.
        return (lab_job_view.answer_for(get_authenticated_user(), running.job_id)
                or _refused(ALREADY_REMOVED, 409))
    except lab_jobs.TooManyJobs:
        return _refused(lab_jobs.TOO_MANY, 503)
    except lab_jobs.NotStored:
        return _refused(lab_jobs.NOT_STORED, 503)
    return lab_job_view.answer_to_start(job_id)
