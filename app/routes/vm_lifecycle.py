"""
VM Lifecycle routes module
Handles VM extension and destruction operations
"""

from flask import Blueprint, request, jsonify
from datetime import datetime, timedelta
import logging

from .. import tasks, vm_provisioning
from ..backends import backend_for
from ..backends.base import GUEST_ABSENT, GUEST_MATCH, DestroyPolicy, VMRef
from ..models import db, User, VMRecord, StudentGroupMember
from ..proxmox_service import vm_lifecycle_lock
from ..auth import login_required, get_authenticated_user
from .utils import record_group_name, user_can_modify_vm, user_can_view_vm
from .vm_creation import _acquire_deploy_lock
from sqlalchemy import or_

logger = logging.getLogger(__name__)

# Create blueprint
vm_lifecycle_bp = Blueprint('vm_lifecycle', __name__)

DEPLOYMENT_SCOPES = ('', 'individual', 'group')

STAFF_MANAGED_REFUSAL = 'This lab is managed by staff.'
LAB_REPLACED = ('This lab was launched again in the meantime and has other machines now. '
                'Nothing was changed. Press Refresh, then decide again.')


def _select_deployment(user, action):
    """Find the live records of the one deployment a My Labs card names.

    Returns (vm_records, deployment_group_name, error_response); when
    error_response is set, nothing was selected and the route returns it.

    One name can cover several deployments: a student's own lab and their
    group's lab may share it, a student who changed groups still matches
    the old group's lab through created_by_user_id, and for an admin a group
    slug may equal a student's name. deployment_scope and group_id pick one
    of them. A request that still names more than one is refused rather
    than applied to all of them. `vmids`, the machines the card showed, ties
    the request to one launch: a lab that holds any other machine now is
    another one under the same name, and is refused.

    Records are matched on the exact group name their template_name
    carries, never as a pattern. A student never selects a KoTH machine:
    those are run from the KoTH admin pages.
    """
    deployment_group_name = request.form.get('deployment_group', '').strip()
    student_name = request.form.get('student_name', '').strip()
    deployment_scope = request.form.get('deployment_scope', '').strip().lower()
    raw_group_id = request.form.get('group_id', '').strip()
    # Absent from pages loaded before the field existed.
    raw_vmids = request.form.get('vmids')

    def refuse(message, status=200):
        return [], deployment_group_name, (
            jsonify({'success': False, 'error': message}), status)

    if not deployment_group_name:
        return refuse('Deployment group name required')
    if deployment_scope not in DEPLOYMENT_SCOPES:
        return refuse('deployment_scope must be "individual" or "group"')
    group_id = None
    if raw_group_id:
        try:
            group_id = int(raw_group_id)
        except ValueError:
            return refuse('group_id must be a number')
        if deployment_scope == 'individual':
            return refuse('group_id names a group deployment, not an '
                          'individual one')
    asked_vmids = None
    if raw_vmids is not None:
        try:
            asked_vmids = {int(vmid) for vmid in raw_vmids.split(',')}
        except ValueError:
            return refuse('vmids must be numbers separated by commas')
    if user.is_admin and not student_name:
        return refuse(f'Admin must specify student_name to {action} '
                      'deployment group')

    query = VMRecord.query.filter(VMRecord.destroyed == False)  # noqa: E712
    if user.is_admin:
        # Without the student filter, an admin acting on one dashboard row
        # acted on every student's copy of the same lab.
        query = query.filter(VMRecord.student_name == student_name)
    else:
        member_group_ids = [row.group_id for row in
                            StudentGroupMember.query.filter_by(user_id=user.id).all()]
        if member_group_ids:
            query = query.filter(or_(
                VMRecord.created_by_user_id == user.id,
                VMRecord.owner_group_id.in_(member_group_ids),
            ))
        else:
            query = query.filter(VMRecord.created_by_user_id == user.id)
        # An administrator's own copy of a staff-only lab is answered like a
        # lab that does not exist once the account is no administrator's.
        query = query.filter(VMRecord.koth_game_id.is_(None),
                             or_(VMRecord.owner_group_id.isnot(None),
                                 VMRecord.staff_managed == False))  # noqa: E712
    if deployment_scope == 'individual':
        query = query.filter(VMRecord.owner_group_id.is_(None))
    elif deployment_scope == 'group':
        query = query.filter(VMRecord.owner_group_id.isnot(None))
    if group_id is not None:
        query = query.filter(VMRecord.owner_group_id == group_id)
    # The comparison runs in Python because MySQL's collations ignore case.
    vm_records = [vm for vm in query.all()
                  if record_group_name(vm) == deployment_group_name]

    # Pages loaded before a field existed omit it; such a request is
    # refused when the name is ambiguous.
    if len({vm.owner_group_id for vm in vm_records}) > 1:
        return refuse(f'"{deployment_group_name}" names more than one of '
                      'your deployments. Reload the page and use the '
                      f'{action.capitalize()} button on the one you want.')

    if not vm_records:
        if user.is_admin:
            return refuse(f'No VMs found for student "{student_name}" in '
                          f'deployment group "{deployment_group_name}"')
        return refuse('No VMs found in deployment group '
                      f'"{deployment_group_name}"')

    if not user.is_admin:
        for vm_record in vm_records:
            if not user_can_view_vm(user, vm_record):
                return refuse(f'You can only {action} your own deployment '
                              'groups', 403)
            if not user_can_modify_vm(user, vm_record):
                return refuse(STAFF_MANAGED_REFUSAL, 403)

    # Fewer machines than asked about are still that lab.
    if asked_vmids is not None and any(vm.vmid not in asked_vmids for vm in vm_records):
        return refuse(LAB_REPLACED, 409)

    return vm_records, deployment_group_name, None


def _locked_refusal(user_id, vm_record, action):
    """Authorize `action` on `vm_record` again, under its lifecycle lock.

    The selection ran before the lock; an account disabled, an admin
    demoted or a member moved to another group while the request waited
    must not still act. Returns an error response, or None to go on.
    """
    actor = db.session.get(User, user_id)
    if actor is None or actor.disabled:
        return jsonify({'success': False, 'error': 'Authentication required'}), 401
    if user_can_modify_vm(actor, vm_record):
        return None
    if user_can_view_vm(actor, vm_record):
        return jsonify({'success': False, 'error': STAFF_MANAGED_REFUSAL}), 403
    return jsonify({'success': False,
                    'error': f'You can only {action} your own deployment groups'}), 403



@vm_lifecycle_bp.route('/extend', methods=['POST'])
@login_required
def extend_vm():
    """
    Extend VM lifetime for one student's active deployment.

    Non-admin users can only extend VMs they may access. Admin users must
    identify the student whose deployment is being extended.

    Expected form data:
        - deployment_group: str - Deployment group name to extend
        - student_name: str - Student name (required for admins)
        - deployment_scope: 'individual' | 'group' - which of the same-named
          deployments to extend
        - group_id: int - the owning group, for a group deployment
        - vmids: str - the machines the card showed, separated by commas
        See _select_deployment for how these pick one deployment.

    Returns:
        JSON: { success: bool, new_expiration: str, extended_count: int }
    """
    user = get_authenticated_user()

    try:
        vm_records, deployment_group_name, error = _select_deployment(
            user, 'extend')
        if error:
            return error
        # One extension of a deployment at a time, from the eligibility check
        # to its last write; otherwise two requests could both use the same
        # window. Never waited for, and taken before any VMID lock.
        deployment = _deployment_key(vm_records)
        lock = _acquire_deploy_lock(f"extend/{deployment}")
        if lock is None:
            return jsonify({
                'success': False,
                'error': 'This deployment is already being extended.',
            }), 409
        try:
            # The selection above only named the lock. End its transaction,
            # so eligibility is decided on rows read under the lock.
            db.session.rollback()
            return _extend_deployment(user, deployment)
        finally:
            lock.release()
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)})


def _deployment_key(vm_records):
    """Which deployment _select_deployment chose."""
    record = vm_records[0]
    return record.owner_group_id, record.student_name, record_group_name(record)


def _extend_deployment(user, deployment):
    """/extend, once the request holds `deployment`'s extension lock."""
    user_id = user.id

    vm_records, deployment_group_name, error = _select_deployment(
        user, 'extend')
    if error:
        return error
    if _deployment_key(vm_records) != deployment:
        # A member moved to another group meanwhile: the same request now
        # names that group's lab, whose lock this one does not hold.
        return jsonify({
            'success': False,
            'error': 'Your deployments changed; reload the page and try again.',
        }), 409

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
    new_expiration = None

    # Capture identities first: each rollback below expires the loaded
    # objects, and touching one whose row was retired would raise.
    targets = [(vm.id, vm.vmid) for vm in vm_records]
    for record_id, vmid in targets:
        with vm_lifecycle_lock(vmid):
            # End MySQL's REPEATABLE READ snapshot under the lock.
            db.session.rollback()
            vm_record = db.session.get(VMRecord, record_id)
            if (vm_record is None or vm_record.destroyed
                    or vm_record.vmid != vmid):
                continue
            refusal = _locked_refusal(user_id, vm_record, 'extend')
            if refusal is not None:
                db.session.rollback()
                return refusal

            new_expiration = vm_record.expires_at + timedelta(minutes=extend_minutes)
            vm_record.expires_at = new_expiration
            ref = VMRef.from_record(vm_record)
            # The database's naive-local expires_at is canonical: the
            # expiry daemon decides from it, so it commits first and the
            # provider's copy (the reaper's evidence) follows.
            db.session.commit()

            try:
                backend_for(ref).set_expiry(ref, new_expiration)
                extended_count += 1
            except Exception as e:
                # set_expiry raises BackendError by contract, so a failed
                # write never looks successful; anything else here is a
                # provider that could not even be reached. Either way the
                # extension stands and only provider updates that landed
                # are counted.
                logger.warning(f"Warning: Could not update the expiry of VM {vmid} on {ref.backend}: {e}")

    if new_expiration is None:
        return jsonify({
            'success': False,
            'error': f'No live VMs left to extend in deployment group "{deployment_group_name}"',
        })

    return jsonify({
        'success': True,
        'output': f"Deployment group \"{deployment_group_name}\" extended by {extend_minutes} minutes. New expiration: {new_expiration.isoformat()}",
        'extended_count': extended_count,
        'new_expiration': new_expiration.isoformat()
    })


@vm_lifecycle_bp.route('/destroy', methods=['POST'])
@login_required
def destroy_vm():
    """
    Destroy one deployment.

    Non-admin users can only destroy VMs they may access. Admin users must
    identify the student whose deployment is being destroyed.

    Expected form data:
        - deployment_group: str - Deployment group name to destroy (required)
        - student_name: str - Student name (required for admins)
        - deployment_scope: 'individual' | 'group' - which of the same-named
          deployments to destroy
        - group_id: int - the owning group, for a group deployment
        - vmids: str - the machines the card showed, separated by commas
        See _select_deployment for how these pick one deployment.

    Returns:
        JSON: { success: bool, output: str, destroyed_count: int }
    """
    user = get_authenticated_user()
    user_id = user.id

    try:
        vm_records, deployment_group_name, error = _select_deployment(
            user, 'destroy')
        if error:
            return error

        destroyed_vms = []
        failed_vms = []

        # Capture identities first: each rollback and commit below expires
        # the loaded objects, and touching one whose row was retired
        # meanwhile would raise and abandon the rest of the group.
        targets = [(vm.id, vm.vmid, (vm.vm_name, vm.node, vm.vm_type))
                   for vm in vm_records]
        for record_id, vmid, expected_identity in targets:
            with vm_lifecycle_lock(vmid):
                # End MySQL's REPEATABLE READ snapshot under the lock so this
                # lookup sees any concurrent retirement or replacement.
                db.session.rollback()
                vm_record = db.session.get(VMRecord, record_id)
                if vm_record is None or vm_record.destroyed:
                    continue
                if (
                    vm_record.vmid != vmid
                    or (vm_record.vm_name, vm_record.node, vm_record.vm_type)
                    != expected_identity
                ):
                    logger.warning(
                        "Skipping stale destroy request for VMID %s", vmid)
                    continue
                refusal = _locked_refusal(user_id, vm_record, 'destroy')
                if refusal is not None:
                    db.session.rollback()
                    return refusal

                # The record's own backend, never the current template: an
                # operator editing templates.yaml must not redirect a
                # running VM's destroy to another provider.
                ref = VMRef.from_record(vm_record)
                try:
                    backend = backend_for(ref)
                    with vm_provisioning.provider_session(backend):
                        identity = backend.inspect(ref)
                        if identity == GUEST_MATCH:
                            # Forces the delete of a guest whose config is
                            # corrupt: a student has no other way to free it.
                            vm_provisioning.destroy_vm(
                                ref, DestroyPolicy.FORCE_CORRUPT)
                        elif identity != GUEST_ABSENT:
                            failed_vms.append({
                                'vm_name': vm_record.vm_name,
                                'vmid': vm_record.vmid,
                                'error': 'guest identity could not be verified',
                            })
                            continue
                except Exception as vm_error:
                    failed_vms.append({
                        'vm_name': vm_record.vm_name,
                        'vmid': vm_record.vmid,
                        'error': str(vm_error),
                    })
                    logger.error(
                        f"Error destroying VM {vm_record.vmid}: {vm_error}")
                    continue

                tasks._retire_vm_record(vm_record)
                destroyed_vms.append(vm_record.vm_name)
                db.session.commit()
                tasks._forget_vm_caches(ref.location, ref.vmid)
            # After the commit and outside the VMID lock: the last record's
            # deployment and slot networks go with it. Every path that did
            # not retire the record has already continued.
            vm_provisioning.after_record_retired(ref)

        # Build response message
        if failed_vms:
            error_details = ", ".join([f"{vm['vm_name']} ({vm['error']})" for vm in failed_vms])
            return jsonify({
                'success': False,
                'error': f'Destroyed {len(destroyed_vms)} VM(s), but {len(failed_vms)} failed: {error_details}',
                'destroyed_count': len(destroyed_vms),
                'failed_count': len(failed_vms)
            })

        return jsonify({
            'success': True,
            'output': f'Deployment group "{deployment_group_name}" destroyed successfully ({len(destroyed_vms)} VM(s))',
            'destroyed_count': len(destroyed_vms)
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)})
