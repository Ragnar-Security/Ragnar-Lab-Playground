"""
Admin-only routes for Lab Playground.

Provides student management, lab assignment restrictions, bulk VM operations,
and alert testing. All endpoints require admin role unless noted otherwise.
"""

from flask import Blueprint, request, jsonify, current_app
from datetime import datetime, timedelta
import time
import os
import logging

logger = logging.getLogger(__name__)

from ..auth import login_required, admin_required, get_authenticated_user
from ..models import db, VMRecord, User, StudentLabAssignment, _iso_local
from .. import deploy_order_view, password_reset_links
from .. import coordination, proxmox_service, tasks, vm_provisioning
from ..template_manager import TemplateConfigError, load_template_config
from ..backends import backend_for
from ..backends.base import GUEST_ABSENT, GUEST_MATCH, DestroyPolicy, VMRef
from .utils import _config_issue_alerts_sent

# Create admin blueprint
admin_bp = Blueprint('admin', __name__)


@admin_bp.route('/admin/test-alerts', methods=['POST'])
@login_required
@admin_required
def test_alerts():
    """
    Admin-only endpoint to test alert notifications (email and webhook).
    Sends test alerts using mock VM data to verify configuration.

    Expected form data:
        - test_email: bool - Whether to test email alerts (optional, default: true)
        - test_webhook: bool - Whether to test webhook alerts (optional, default: true)

    Returns:
        JSON: {
            success: bool,   # no channel failed, wholly or in part
            results: {
                email: { status: str, sent: bool, error: str },
                webhook: { status: str, sent: bool, error: str },
                database: { status: str, created: bool, error: str },
                file: { status: str, logged: bool, error: str }
            }
        }
        status is 'sent', 'partial' (some email recipients were refused),
        'skipped' (not requested or not configured) or 'failed'; error, the
        reason, is absent when the alert was sent.
    """
    message = "TEST ALERT - Manual test from admin interface"
    # Not persisted: it only fills in the alert's VM details.
    mock_vm_record = VMRecord(
        vmid=999999,
        vm_name=f"test-alert-vm-{int(time.time())}",
        vm_type='lxc',
        node='test-node',
        template_name='test-template',
        student_name='test-admin',
        memory=2048,
        cores=2,
        storage=20,
        created_at=datetime.now(),
        expires_at=datetime.now(),
        deletion_retry_count=5
    )

    def requested(option):
        return request.form.get(option, 'true').lower() == 'true'

    not_requested = tasks.AlertOutcome('skipped', 'Not requested')
    outcomes = {
        ('file', 'logged'): tasks._log_alert_to_file(mock_vm_record, message),
        ('database', 'created'): tasks._create_database_alert(mock_vm_record, message),
        ('email', 'sent'): (tasks._send_email_alert(mock_vm_record, message)
                            if requested('test_email') else not_requested),
        ('webhook', 'sent'): (tasks._send_webhook_alert(mock_vm_record, message)
                              if requested('test_webhook') else not_requested),
    }
    results = {}
    for (channel, done), outcome in outcomes.items():
        results[channel] = {'status': outcome.status, done: outcome == tasks.ALERT_SENT}
        if outcome.reason:
            results[channel]['error'] = outcome.reason

    return jsonify({
        'success': all(outcome.status in ('sent', 'skipped') for outcome in outcomes.values()),
        'results': results,
        'message': 'Test alerts completed. Check results for details.'
    })


@admin_bp.route('/admin/students', methods=['GET'])
@login_required
@admin_required
def list_students():
    """List all registered students (for assignment UI dropdowns)"""
    users = User.query.order_by(User.login_id).all()
    return jsonify({
        'success': True,
        'students': [
            {
                'id': u.id,
                'login_id': u.login_id,
                'full_name': u.full_name,
                'is_admin': u.is_admin
            }
            for u in users
        ]
    })


@admin_bp.route('/admin/students/full', methods=['GET'])
@login_required
@admin_required
def list_students_full():
    """List all students with full profile details, VLAN tags, and a count of their active (non-destroyed) VMs."""
    users = User.query.order_by(User.login_id).all()
    vm_counts = {}
    active_vms = VMRecord.query.filter_by(destroyed=False).all()
    for vm in active_vms:
        uid = vm.created_by_user_id
        if uid:
            vm_counts[uid] = vm_counts.get(uid, 0) + 1
    return jsonify({
        'success': True,
        'students': [
            {
                'id': u.id, 'login_id': u.login_id, 'full_name': u.full_name,
                'email': u.email, 'is_admin': u.is_admin, 'disabled': u.disabled,
                'entry_vlan_tag': u.entry_vlan_tag, 'internal_vlan_tag': u.internal_vlan_tag,
                'last_login': u.last_login.isoformat() if u.last_login else None,
                'created_at': u.created_at.isoformat(),
                'active_vm_count': vm_counts.get(u.id, 0)
            }
            for u in users
        ]
    })


@admin_bp.route('/admin/students/<int:user_id>', methods=['PUT'])
@login_required
@admin_required
def update_student(user_id):
    """Update a student's account properties. Accepts JSON with 'is_admin' and/or 'disabled' boolean fields."""
    user = db.session.get(User, user_id)
    if not user:
        return jsonify({'success': False, 'error': 'User not found'}), 404
    data = request.get_json() if request.is_json else {}
    if 'is_admin' in data:
        user.is_admin = bool(data['is_admin'])
    if 'disabled' in data:
        disabled = bool(data['disabled'])
        if disabled and not user.disabled:
            user.session_version = User.session_version + 1
        user.disabled = disabled
    db.session.commit()
    return jsonify({'success': True, 'user': user.to_dict()})


@admin_bp.route('/admin/students/<int:user_id>/reset-link', methods=['POST'])
@login_required
@admin_required
def create_reset_link(user_id):
    """Issue a single-use password reset link for a user and return it once.

    The admin hands the link to the student out of band. Issuing a link
    retires any earlier one for the same user.

    CSRF: beyond the app-wide check (app/csrf.py), this refuses anything but
    a JSON body. A cross-site HTML form cannot send one, and a cross-site
    fetch() that tries needs a CORS preflight this app never grants. A forged
    request could only mint a link it cannot read anyway.
    """
    if not request.is_json:
        return jsonify({'success': False, 'error': 'Expected a JSON request body'}), 415
    user = db.session.get(User, user_id)
    if not user:
        return jsonify({'success': False, 'error': 'User not found'}), 404

    admin = get_authenticated_user()
    raw_token, expires_at = password_reset_links.issue(user, created_by=admin)
    # Never log the link itself: it works until it is used or expires.
    logger.info("Admin %s issued a password reset link for %s (expires %s)",
                admin.login_id, user.login_id, expires_at)

    # A fragment, never a query string: browsers do not send fragments, so
    # the token stays out of gunicorn's and Caddy's access logs, and out of
    # any Referer header.
    response = jsonify({
        'success': True,
        'login_id': user.login_id,
        'reset_url': f'/reset-password#token={raw_token}',
        'expires_at': _iso_local(expires_at),
    })
    response.headers['Cache-Control'] = 'no-store'
    return response


@admin_bp.route('/admin/assignments', methods=['GET'])
@login_required
@admin_required
def list_assignments():
    """List all lab assignments. Supports ?user_id= and ?group= query params for filtering."""
    user_id = request.args.get('user_id', type=int)
    group = request.args.get('group', type=str)

    query = StudentLabAssignment.query
    if user_id:
        query = query.filter_by(user_id=user_id)
    if group:
        query = query.filter_by(deployment_group_name=group)

    assignments = query.order_by(StudentLabAssignment.assigned_at.desc()).all()
    return jsonify({
        'success': True,
        'assignments': [a.to_dict() for a in assignments]
    })


@admin_bp.route('/admin/assignments', methods=['POST'])
@login_required
@admin_required
def create_assignment():
    """
    Assign a single student to a deployment group. Once any student is assigned
    to a group, that group becomes restricted -- only assigned students can see it
    in the /templates endpoint. Returns 409 if the assignment already exists.
    """
    if request.is_json:
        user_id = request.json.get('user_id')
        deployment_group_name = request.json.get('deployment_group_name', '').strip()
    else:
        user_id = request.form.get('user_id', type=int)
        deployment_group_name = request.form.get('deployment_group_name', '').strip()

    if not user_id or not deployment_group_name:
        return jsonify({'success': False, 'error': 'user_id and deployment_group_name are required'}), 400

    user = db.session.get(User, user_id)
    if not user:
        return jsonify({'success': False, 'error': 'User not found'}), 404

    existing = StudentLabAssignment.query.filter_by(
        user_id=user_id, deployment_group_name=deployment_group_name
    ).first()
    if existing:
        return jsonify({'success': False, 'error': 'Assignment already exists'}), 409

    assignment = StudentLabAssignment(
        user_id=user_id,
        deployment_group_name=deployment_group_name,
        assigned_by=get_authenticated_user().id
    )
    db.session.add(assignment)
    db.session.commit()

    return jsonify({'success': True, 'assignment': assignment.to_dict()}), 201


@admin_bp.route('/admin/assignments/<int:assignment_id>', methods=['DELETE'])
@login_required
@admin_required
def delete_assignment(assignment_id):
    """Remove a specific lab assignment by its primary key. If this was the last assignment
    for the group, the group becomes unrestricted (visible to all students) again."""
    assignment = db.session.get(StudentLabAssignment, assignment_id)
    if not assignment:
        return jsonify({'success': False, 'error': 'Assignment not found'}), 404

    db.session.delete(assignment)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Assignment removed'})


@admin_bp.route('/admin/assignments/bulk', methods=['POST'])
@login_required
@admin_required
def bulk_assign():
    """Bulk assign multiple students to multiple deployment groups.
    Accepts JSON with 'user_ids' and 'deployment_group_names' arrays.
    Creates the cartesian product of assignments, skipping any that already exist."""
    data = request.get_json() if request.is_json else {}
    user_ids = data.get('user_ids', [])
    deployment_group_names = data.get('deployment_group_names', [])

    if not user_ids or not deployment_group_names:
        return jsonify({'success': False, 'error': 'user_ids and deployment_group_names are required'}), 400

    # Validate all user_ids exist
    existing_users = {u.id for u in User.query.filter(User.id.in_(user_ids)).all()}
    invalid_ids = [uid for uid in user_ids if uid not in existing_users]
    if invalid_ids:
        return jsonify({'success': False, 'error': f'Invalid user IDs: {invalid_ids}'}), 400

    created = 0
    skipped = 0
    for uid in user_ids:
        for group_name in deployment_group_names:
            existing = StudentLabAssignment.query.filter_by(
                user_id=uid, deployment_group_name=group_name
            ).first()
            if existing:
                skipped += 1
                continue
            assignment = StudentLabAssignment(
                user_id=uid,
                deployment_group_name=group_name,
                assigned_by=get_authenticated_user().id
            )
            db.session.add(assignment)
            created += 1

    db.session.commit()
    return jsonify({
        'success': True,
        'created': created,
        'skipped': skipped,
        'message': f'Created {created} assignments, skipped {skipped} duplicates'
    })


@admin_bp.route('/admin/assignments/clear', methods=['POST'])
@login_required
@admin_required
def clear_assignments():
    """Remove all assignments for a deployment group, making it unrestricted (visible to all students)."""
    deployment_group_name = (request.json.get('deployment_group_name') if request.is_json else request.form.get('deployment_group_name', '').strip())

    if not deployment_group_name:
        return jsonify({'success': False, 'error': 'deployment_group_name is required'}), 400

    count = StudentLabAssignment.query.filter_by(
        deployment_group_name=deployment_group_name
    ).delete()
    db.session.commit()

    return jsonify({
        'success': True,
        'deleted': count,
        'message': f'Removed {count} assignments for {deployment_group_name}'
    })


def _refused(error, status=400, **more):
    return jsonify({'success': False, 'error': error, **more}), status


def _is_list_of_text(value):
    return isinstance(value, list) and all(isinstance(one, str) for one in value)


@admin_bp.route('/admin/assignments/lab', methods=['PUT'])
@login_required
@admin_required
def replace_lab_assignments():
    """Replace who is assigned to one lab, in one step.

    Takes JSON:

    - lab                the display name, exactly as the catalog has it
    - expected           the logins that the caller saw assigned
    - assigned           the logins that shall be assigned
    - open_to_everyone   true, and only with an empty `assigned`: a lab nobody
                         is assigned to is open to every student

    Nothing changes if the list is not `expected` any more (409, with the list
    as it is), if a login is unknown or disabled (400, naming them), or if
    anything fails. Who stays assigned keeps the date.
    """
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    lab, expected, assigned = data.get('lab'), data.get('expected'), data.get('assigned')
    if not (isinstance(lab, str) and lab
            and _is_list_of_text(expected) and _is_list_of_text(assigned)):
        return _refused('lab, expected and assigned are required')
    is_opening = data.get('open_to_everyone') is True
    if not assigned and not is_opening:
        return _refused('An empty list opens the lab to everyone. '
                        'Send open_to_everyone to mean that.')
    if assigned and is_opening:
        return _refused('open_to_everyone goes with an empty list')

    actor_id = get_authenticated_user().id
    # One change at a time in all workers, also for a lab without a row to lock.
    with coordination.session_locked(coordination.LAB_ASSIGNMENTS):
        # MySQL ignores case when it compares names: the query only narrows
        # the rows down, and Python decides which are this lab's.
        rows = (StudentLabAssignment.query.filter_by(deployment_group_name=lab)
                .with_for_update().all())
        present = {row.user.login_id: row for row in rows if row.deployment_group_name == lab}
        if set(present) != set(expected):
            return _refused('Somebody has changed this list meanwhile.', 409,
                            assigned=sorted(present))

        wanted = set(assigned)
        users = {user.login_id: user for user in User.query.filter(User.login_id.in_(wanted))}
        unusable = sorted(login for login in wanted
                          if login not in users or users[login].disabled)
        if unusable:
            return _refused(f'Unknown or disabled accounts: {", ".join(unusable)}')
        # MySQL's unique key ignores case too, so nobody can have both names.
        others = {row.user_id for row in rows if row.deployment_group_name != lab}
        added = wanted - present.keys()
        taken = sorted(login for login in added if users[login].id in others)
        if taken:
            return _refused('Assigned to a lab whose name differs only in case, '
                            f'remove that first: {", ".join(taken)}')

        for login, row in present.items():
            if login not in wanted:
                db.session.delete(row)
        for login in added:
            db.session.add(StudentLabAssignment(
                user_id=users[login].id, deployment_group_name=lab, assigned_by=actor_id))
        db.session.commit()

    return jsonify({'success': True, 'assigned': sorted(wanted)})


@admin_bp.route('/admin/vms', methods=['GET'])
@login_required
@admin_required
def list_all_vms():
    """List all VMs with optional query-param filters: ?student=, ?group=, ?node=, ?status=(active|destroyed)."""
    student = request.args.get('student')
    group = request.args.get('group')
    node = request.args.get('node')
    status = request.args.get('status')

    query = VMRecord.query
    if student:
        query = query.filter(VMRecord.student_name == student)
    if group:
        query = query.filter(VMRecord.template_name.like(f"{group}/%"))
    if node:
        query = query.filter(VMRecord.node == node)
    if status == 'active':
        query = query.filter(VMRecord.destroyed == False)
    elif status == 'destroyed':
        query = query.filter(VMRecord.destroyed == True)

    from .vm_listing import serialize_vm_records
    vms = query.order_by(VMRecord.created_at.desc()).all()
    return jsonify({'success': True, 'vms': serialize_vm_records(vms)})


@admin_bp.route('/admin/deploy-order', methods=['GET'])
@login_required
@admin_required
def deploy_order_status():
    """Live use against each deploy_order threshold, the state of each backend
    and the labs that went past the first tier in the last ?days= (1-90,
    default 7)."""
    days = min(90, max(1, request.args.get('days', 7, type=int)))
    try:
        return jsonify({'success': True,
                        **deploy_order_view.snapshot(load_template_config(), days)})
    except TemplateConfigError as error:
        return jsonify({'success': False, 'error': str(error)}), 503


@admin_bp.route('/admin/bulk-destroy', methods=['POST'])
@login_required
@admin_required
def bulk_destroy():
    """Destroy multiple VMs on their backends, then retire their DB records."""
    data = request.get_json() if request.is_json else {}
    vm_ids = data.get('vm_ids', [])
    if not vm_ids:
        return jsonify({'success': False, 'error': 'vm_ids required'}), 400

    destroyed = 0
    errors = []

    for vm_id in vm_ids:
        candidate = db.session.get(VMRecord, vm_id)
        if not candidate:
            continue
        vmid = candidate.vmid
        with proxmox_service.vm_lifecycle_lock(vmid):
            # End the request's existing REPEATABLE READ snapshot before the
            # authoritative reread protected by this VMID lock.
            db.session.rollback()
            vm = db.session.get(VMRecord, vm_id)
            if not vm or vm.destroyed:
                continue

            ref = VMRef.from_record(vm)
            try:
                backend = backend_for(ref)
                with vm_provisioning.provider_session(backend):
                    identity = backend.inspect(ref)
                    if identity == GUEST_MATCH:
                        # Deletes even when the stop fails: an admin clearing
                        # VMs wants them gone, not retried next pass.
                        vm_provisioning.destroy_vm(
                            ref, DestroyPolicy.BEST_EFFORT)
                    elif identity != GUEST_ABSENT:
                        errors.append(
                            f"VM {vm.vmid}: guest identity could not be verified")
                        continue
            except Exception as error:
                errors.append(f"VM {vm.vmid}: {str(error)}")
                continue

            tasks._retire_vm_record(vm)
            destroyed += 1
            db.session.commit()
            tasks._forget_vm_caches(ref.location, ref.vmid)
        # After the commit and outside the VMID lock; every path that did
        # not retire the record has already continued.
        vm_provisioning.after_record_retired(ref)

    db.session.commit()
    return jsonify({
        'success': True, 'destroyed': destroyed, 'errors': errors,
        'message': f'Destroyed {destroyed} VMs' + (f', {len(errors)} errors' if errors else '')
    })


@admin_bp.route('/admin/bulk-extend', methods=['POST'])
@login_required
@admin_required
def bulk_extend():
    """Extend expiration for multiple VMs by a given number of minutes (default 1440 / 24 hours).
    Unlike the student extend endpoint, this has no minimum-remaining-time restriction."""
    data = request.get_json() if request.is_json else {}
    vm_ids = data.get('vm_ids', [])
    minutes = data.get('minutes', 1440)
    if not vm_ids:
        return jsonify({'success': False, 'error': 'vm_ids required'}), 400

    extended = 0
    for vm_id in vm_ids:
        vm = db.session.get(VMRecord, vm_id)
        if not vm or vm.destroyed or vm.replaced_at is not None:
            continue
        vm.expires_at = vm.expires_at + timedelta(minutes=minutes)
        extended += 1

    db.session.commit()
    return jsonify({
        'success': True, 'extended': extended,
        'message': f'Extended {extended} VMs by {minutes} minutes'
    })


def _send_config_issue_webhook(vm_record, error_msg):
    """
    Send webhook alert when VM config file corruption is detected
    Only sends once per VM per hour to prevent spam

    Args:
        vm_record: VMRecord object with VM details
        error_msg: The error message from Proxmox
    """
    try:
        # Check if we already sent an alert for this VM recently (within 1 hour)
        vmid = vm_record.vmid
        current_time = datetime.now()

        if vmid in _config_issue_alerts_sent:
            last_alert_time = _config_issue_alerts_sent[vmid]
            time_since_alert = current_time - last_alert_time
            if time_since_alert.total_seconds() < 3600:  # 1 hour
                current_app.logger.info(f"Config issue alert for VM {vmid} already sent {int(time_since_alert.total_seconds()/60)} minutes ago - skipping")
                return

        if not os.environ.get('ALERT_WEBHOOK_URL'):
            current_app.logger.info("Webhook notifications not configured - skipping config issue alert")
            return

        alert_message = (f"VM {vm_record.vmid} ({vm_record.vm_name}) on node {vm_record.node} "
                        f"has configuration file corruption. Manual intervention required.")

        # Format message for webhook type
        if tasks.alert_webhook_type() == 'discord':
            payload = {
                "embeds": [{
                    "title": "⚠️ VM Config File Corruption Detected",
                    "description": alert_message,
                    "color": 16744272,  # Orange
                    "fields": [
                        {"name": "VMID", "value": str(vm_record.vmid), "inline": True},
                        {"name": "Name", "value": vm_record.vm_name, "inline": True},
                        {"name": "Node", "value": vm_record.node, "inline": True},
                        {"name": "Student", "value": vm_record.student_name, "inline": True},
                        {"name": "Error", "value": error_msg[:1000] if error_msg else "Unknown", "inline": False},
                        {"name": "Fix", "value": f"`ssh root@{vm_record.node} 'qm destroy {vm_record.vmid} --purge --skiplock'`", "inline": False}
                    ],
                    "timestamp": datetime.now().isoformat()
                }]
            }
        else:  # Slack format
            payload = {
                "text": f"⚠️ *VM Config File Corruption Detected*\n{alert_message}",
                "attachments": [{
                    "color": "warning",
                    "fields": [
                        {"title": "VMID", "value": str(vm_record.vmid), "short": True},
                        {"title": "Name", "value": vm_record.vm_name, "short": True},
                        {"title": "Node", "value": vm_record.node, "short": True},
                        {"title": "Student", "value": vm_record.student_name, "short": True},
                        {"title": "Error", "value": error_msg[:500] if error_msg else "Unknown", "short": False},
                        {"title": "Fix", "value": f"`ssh root@{vm_record.node} 'qm destroy {vm_record.vmid} --purge --skiplock'`", "short": False}
                    ]
                }]
            }

        if tasks.post_alert_webhook(payload).failed:
            current_app.logger.error("The config issue alert for VM %s was not sent", vmid)
            return
        current_app.logger.info("Config issue alert sent for VM %s", vmid)

        # Record that we sent the alert
        _config_issue_alerts_sent[vmid] = current_time

        # Clean up old entries (> 2 hours old)
        expired_vmids = [vid for vid, timestamp in _config_issue_alerts_sent.items()
                        if (current_time - timestamp).total_seconds() > 7200]
        for vid in expired_vmids:
            del _config_issue_alerts_sent[vid]

    except Exception as e:
        current_app.logger.error("Error preparing the config issue alert: %s", e)
