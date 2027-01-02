"""
VM Listing routes module.
Handles displaying and querying VM information.

Orphaned-record cleanup: when /list is called, each DB record is verified
against its own backend. A record whose VM the backend's inventory has not
listed for ORPHAN_CONFIRM_SECONDS (manually deleted, failed cleanup, etc.)
is retired through the reconcile pass's helper, under the VMID lifecycle
lock and with an admin alert, so the dashboard stays accurate.
"""

from contextlib import ExitStack
import importlib
from flask import Blueprint, request, jsonify, current_app
from datetime import datetime
import logging

from .. import backend_health, koth_addresses, tasks, vm_provisioning
from ..backends import backend_for
from ..backends.base import BACKEND_PROXMOX, VMRef, is_unreachable
from ..models import db, KothGame, VMRecord
from ..proxmox_service import ProxmoxConnectionError
from ..auth import login_required, get_authenticated_user
from ..template_manager import load_template_config, get_template_for_vm
from .utils import (
    _format_time_remaining, mask_ip_address, note_vm_state,
    user_can_modify_vm, user_can_view_vm, visible_vm_query,
    ORPHAN_CONFIRM_SECONDS, VM_CONFIG_ERROR, VM_MISSING, VM_PRESENT, VM_UNKNOWN,
)
from .admin import _send_config_issue_webhook

logger = logging.getLogger(__name__)

# Create blueprint
vm_listing_bp = Blueprint('vm_listing', __name__)


class _RenderBackends:
    """Each record's backend for one render, on one connection per backend.

    A Proxmox render must stay one login and one cluster read however many
    VMs it shows, not one per VM. A backend that cannot be resolved or
    reached — one later removed from ENABLED_BACKENDS included — answers
    None, and its VMs are listed unverified with their records kept.
    `unreachable` names the backends that gave no connection.
    """

    def __init__(self, sessions, outages=frozenset()):
        self._sessions = sessions
        # Asking a backend that is known to be down would only time out.
        self._backends = {name: None for name in outages}
        self.unreachable = set()

    def __call__(self, record):
        name = record.backend or BACKEND_PROXMOX
        if name not in self._backends:
            try:
                backend = backend_for(record)
                self._sessions.enter_context(
                    vm_provisioning.provider_session(backend))
            except Exception as error:
                current_app.logger.warning(
                    "backend %s unavailable for this render: %s", name, error)
                backend = None
                if isinstance(error, ProxmoxConnectionError):
                    self.unreachable.add(name)
            self._backends[name] = backend
        return self._backends[name]

    def observe(self, record):
        """_observe() on the record's backend. One that stops answering is
        not asked about the remaining records."""
        try:
            return _observe(self(record), record)
        except ProxmoxConnectionError as error:
            name = record.backend or BACKEND_PROXMOX
            current_app.logger.warning(
                "backend %s stopped answering during this render: %s", name, error)
            self._backends[name] = None
            self.unreachable.add(name)
            return _observe(None, record)


def _display_state(status):
    """Map a backend status onto the confirmation states /list acts on."""
    if status == VM_MISSING:
        return VM_MISSING
    if status == VM_CONFIG_ERROR:
        return VM_CONFIG_ERROR
    if status == 'unknown':
        return VM_UNKNOWN
    return VM_PRESENT


def _observe(backend, record):
    """(backend, state, status, ips, diagnostic) of one record for this render.

    A disabled or unreachable backend, or a failed read, is UNKNOWN: the
    VM is listed unverified and its record is never put up for retirement.
    Raises ProxmoxUnreachable when the whole backend does not answer.
    """
    if backend is None:
        return None, VM_UNKNOWN, 'unknown', [], None
    ref = VMRef.from_record(record)
    # Proxmox answers status, its error text (the config-error webhook
    # carries it) and addresses from one probe: an unknown guest's addresses
    # come from its cache, never from a second probe that would time out too.
    display_read = getattr(backend, 'display_read', None)
    if display_read is not None:
        try:
            status, diagnostic, ips = display_read(ref)
        except Exception as error:
            if is_unreachable(error):
                raise
            current_app.logger.warning("status of VM %s unavailable: %s",
                                       record.vmid, error)
            return backend, VM_UNKNOWN, 'unknown', [], str(error)
        return backend, _display_state(status), status, ips, diagnostic
    try:
        status, diagnostic = backend.status(ref), None
    except Exception as error:
        current_app.logger.warning("status of VM %s unavailable: %s",
                                   record.vmid, error)
        status, diagnostic = 'unknown', str(error)
    state = _display_state(status)
    ips = []
    if state in (VM_PRESENT, VM_UNKNOWN):
        try:
            ips = backend.ip_addresses(ref)
        except Exception as error:
            current_app.logger.warning("addresses of VM %s unavailable: %s",
                                       record.vmid, error)
    return backend, state, status, ips, diagnostic


def _power_state(backend, record):
    """(status, uptime) for the detail page, or (None, None) when unread.

    Only Proxmox needs the extra read: its display status is presence, not
    power, while a cloud backend's status() is already the power state.
    The page shows N/A for a None uptime.
    """
    read = getattr(backend, 'power_state', None)
    return read(VMRef.from_record(record)) if read is not None else (None, None)


def game_managed_vm_ids(records):
    """Find live arena VMs that follow the game rather than catalog expiry."""
    game_ids = {r.koth_game_id for r in records if r.koth_game_id is not None}
    if not game_ids:
        return set()
    games = {g.id: g for g in KothGame.query.filter(KothGame.id.in_(game_ids))}
    return {r.id for r in records
            if tasks.game_controls_vm_lifetime(r, games.get(r.koth_game_id))}


def serialize_vm_records(records):
    managed_ids = game_managed_vm_ids(records)
    return [dict(r.to_dict(), game_managed_expiry=True) if r.id in managed_ids
            else r.to_dict() for r in records]


def _displayed_size(record):
    """The size My Labs shows for a machine. The memory and cores on a cloud
    machine's record are Proxmox catalog values or defaults, and nothing
    records the machine type it was launched with. The catalog may have
    changed since, so a cloud machine has no size here."""
    if (record.backend or BACKEND_PROXMOX) == BACKEND_PROXMOX:
        return {'memory': record.memory, 'cores': record.cores}
    return {'memory': None, 'cores': None}


@vm_listing_bp.route('/list', methods=['GET'])
@login_required
def list_vms():
    """
    List VMs grouped by student and deployment group.

    Non-admin users: their own labs and their current groups' labs
    Admin users: See all VMs

    A card the user may see but not change (a staff-managed lab, for a
    member of its group) carries read_only: true; the key is absent
    otherwise, so a portal without such labs answers as before.
    Likewise `unreachable`: what to call the server that does not answer.

    Returns:
        JSON: { success: bool, students: [...] }
    """
    try:
        # The decorator validated the revocable session user.
        user = get_authenticated_user()

        vm_records = visible_vm_query(user, active=True).all()
        managed_ids = game_managed_vm_ids(vm_records)

        # Group VMs by student, then by deployment group
        students = {}
        orphaned_records = []  # Track VMs their backend no longer lists

        # Load template config once for per-VM mask_ip lookup. Admins always
        # see real IPs (so they can debug); non-admins get masked IPs for any
        # VM whose template sets mask_ip: true in templates.yaml.
        template_config = load_template_config()

        # Each record's own backend supplies status and addresses; Proxmox
        # serves both from one cached cluster read per render, and its 10/8
        # lab-address filter and cache fallback stay inside ProxmoxBackend.
        outages = backend_health.unreachable_backends()
        # A lab can be out of reach although its backend's API answers.
        down = backend_health.backends_down()
        with ExitStack() as sessions:
            backend_of = _RenderBackends(sessions, outages)
            observed = {record.id: backend_of.observe(record)
                        for record in vm_records}

        for record in vm_records:
            backend, vm_state, status, ips, error_msg = observed[record.id]

            confirmed_gone = note_vm_state(record.node, record.vmid, vm_state)

            if vm_state == VM_MISSING:
                if not confirmed_gone:
                    # First sighting. The cluster inventory derives from the
                    # same .conf file the config read needs, so one "gone"
                    # answer is one witness, not two. Wait for it to still
                    # be gone ORPHAN_CONFIRM_SECONDS later before deleting
                    # the only record that keeps the expiry daemon
                    # responsible for this VM.
                    current_app.logger.warning(
                        f"VM {record.vmid} ({record.vm_name}) is not in the "
                        f"{record.backend} inventory; holding the record "
                        f"until a second sighting confirms it")
                    continue
                current_app.logger.warning(
                    f"VM {record.vmid} ({record.vm_name}) has been absent from "
                    f"the {record.backend} inventory for over "
                    f"{ORPHAN_CONFIRM_SECONDS:.0f}s - marking for cleanup")
                orphaned_records.append((record, backend))
                continue  # Skip this VM from the list

            if vm_state == VM_UNKNOWN:
                # We could not reach the backend, or it could not classify
                # the guest. Keep showing the VM and NEVER delete its row: a
                # deleted row means the expiry daemon stops tracking the
                # VM and it runs forever.
                current_app.logger.warning(
                    f"VM {record.vmid} ({record.vm_name}): state unknown "
                    f"on {record.backend} ({error_msg}); listing it "
                    f"unverified and keeping the record")

            has_config_issues = vm_state == VM_CONFIG_ERROR
            if has_config_issues:
                # The cluster still lists this VM but its config file is
                # unreadable. It is real, it is consuming resources, and it
                # needs a manual purge.
                error_msg = error_msg or 'configuration file unreadable'
                current_app.logger.error(
                    f"VM {record.vmid} ({record.vm_name}) has configuration issues: {error_msg}")
                current_app.logger.error(
                    f"  Force-delete it with: qm destroy {record.vmid} --purge")
                _send_config_issue_webhook(record, error_msg)
                # Still show it in the list but mark it as having issues

            # Extract deployment group name from template_name (format: "groupname/vmname")
            if record.template_name and '/' in record.template_name:
                group_name = record.template_name.split('/')[0]
            else:
                group_name = 'ungrouped'

            student_key = f"{record.student_name}_{record.created_by_user_id}"

            # Create student entry if doesn't exist
            if student_key not in students:
                students[student_key] = {
                    'student_name': record.student_name,
                    'created_by_user_id': record.created_by_user_id,
                    'deployment_groups': {}
                }

            # One card per deployment. A student's own lab and their group's
            # lab can share a name, as can the labs of a group the student
            # left and the one they joined; the card's scope and group id are
            # what its Extend and Destroy buttons send, so one card must
            # never mix two deployments.
            deployment_scope = 'individual' if record.owner_group_id is None else 'group'
            replaced = record.replaced_at is not None
            card_key = (group_name, deployment_scope, record.owner_group_id,
                        record.koth_game_id, replaced)
            if card_key not in students[student_key]['deployment_groups']:
                remaining_secs = int((record.expires_at - datetime.now()).total_seconds()) if record.expires_at else 0
                students[student_key]['deployment_groups'][card_key] = {
                    'group_name': group_name,
                    'deployment_scope': deployment_scope,
                    'group_id': record.owner_group_id,
                    'vm_count': 0,
                    'created_at': record.created_at.isoformat() if record.created_at else None,
                    'expires_at': record.expires_at.isoformat() if record.expires_at else None,
                    'time_remaining_seconds': remaining_secs,
                    'vms': []
                }
            card = students[student_key]['deployment_groups'][card_key]
            # Like read_only, these keys are absent when they do not apply.
            if replaced:
                card['replaced'] = True
            if record.backend in down:
                card['unreachable'] = backend_health.NAMES[record.backend]
            elif record.backend in backend_of.unreachable:
                card['unreachable'] = 'The lab server'
            note = importlib.import_module('app.config').ACCESS_NOTES.get(record.backend)
            if note:
                card['access_note'] = note
            if record.id in managed_ids:
                card['game_managed_expiry'] = True
            # One record this user may not change makes the whole card
            # read-only: Extend and Destroy act on every record it shows.
            if record.staff_managed and not user_can_modify_vm(user, record):
                card['read_only'] = True

            # The backend already returned only usable addresses; empty
            # means none yet (or, unverified, none cached).
            if has_config_issues:
                ip_display = 'CONFIG ERROR'
                vm_status = 'error'
            elif vm_state == VM_UNKNOWN:
                ip_display = ', '.join(ips) if ips else 'UNKNOWN'
                vm_status = 'unknown'
            elif record.is_entry_point:
                ip_display = ', '.join(ips) if ips else 'N/A'
                vm_status = status
            else:
                ip_display = ', '.join(ips) if ips else '-'
                vm_status = status

            # Per-VM mask_ip flag: hide host octet from non-admins so the
            # subnet is still visible (10.101.4.xxx) but the specific host
            # isn't disclosed. Useful for recon-style lab exercises.
            tpl = get_template_for_vm(template_config, record.template_name)
            if not user.is_admin:
                if tpl and tpl.get('mask_ip', False):
                    ip_display = mask_ip_address(ip_display)

            students[student_key]['deployment_groups'][card_key]['vm_count'] += 1
            students[student_key]['deployment_groups'][card_key]['vms'].append({
                'type': record.vm_type,
                'vmid': record.vmid,
                'name': record.vm_name,
                'node': record.node,
                'status': vm_status,
                'template': record.template_name,
                'ip_address': ip_display,
                **_displayed_size(record),
                'has_config_issues': has_config_issues,
                'is_entry_point': record.is_entry_point,
                'connect': tpl.get('connect') if tpl else None
            })

        # Orphaned record cleanup: rows their backend's inventory has not
        # listed for ORPHAN_CONFIRM_SECONDS - deleted through the provider's
        # own UI, or a destroy that removed the VM but crashed before
        # updating the database. Only a CONFIRMED VM_MISSING reaches this
        # list. A VM we merely failed to reach, or saw missing once, must
        # never land here: the expiry daemon tracks VMs by database row, so
        # deleting the row of a live VM leaks it permanently. The reconcile
        # pass's helper makes the final decision under the VMID lifecycle
        # lock and raises the same admin alert.
        if orphaned_records:
            # Capture identities first: the helper's rollback expires the
            # loaded rows.
            targets = [(r.id, r.vmid, r.node, backend)
                       for r, backend in orphaned_records]
            for record_id, vmid, node, backend in targets:
                try:
                    tasks.reconcile_missing_vm_record(
                        backend, record_id, vmid, node)
                except Exception as cleanup_error:
                    db.session.rollback()
                    logger.error(f"Error cleaning up orphaned record {vmid}: {cleanup_error}")

        # Convert to list format
        students_list = []
        for student_data in students.values():
            students_list.append({
                'student_name': student_data['student_name'],
                'created_by_user_id': student_data['created_by_user_id'],
                'deployment_groups': list(student_data['deployment_groups'].values())
            })

        return jsonify({
            'success': True,
            'students': students_list
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@vm_listing_bp.route('/api/vms', methods=['GET'])
@login_required
def api_vms_list():
    """
    Get list of VMs from database filtered by user role.

    Non-admin users: their own labs and their current groups' labs
    Admin users: See all VMs

    Query params:
        - active: bool - Filter for active VMs (default: true)

    Returns:
        JSON: { vms: [...] }
    """
    try:
        user = get_authenticated_user()

        active = request.args.get('active', 'true').lower() == 'true'
        vms = (visible_vm_query(user, active=active)
               .order_by(VMRecord.created_at.desc()).all())

        return jsonify({
            'success': True,
            'count': len(vms),
            'vms': serialize_vm_records(vms)
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@vm_listing_bp.route('/api/vms/<int:vmid>', methods=['GET'])
@login_required
def api_vm_detail(vmid):
    """
    Get details of a specific VM from its database record and its backend.

    Non-admin users can view VMs assigned to them or one of their groups.
    Admin users can view any VM the portal tracks.

    Returns:
        JSON: { vm: {...} }
    """
    try:
        user = get_authenticated_user()

        # Authorize against the database record before making any provider
        # calls. Group ownership is membership-based, not creator-based:
        # another member may legitimately have created the shared VM.
        db_vm = VMRecord.query.filter_by(vmid=vmid).first()
        if not user.is_admin:
            if not db_vm:
                return jsonify({
                    'error': 'VM not found or you do not have permission to view it',
                }), 403
            if not user_can_view_vm(user, db_vm):
                return jsonify({
                    'error': 'You can only view VMs assigned to you or your group',
                }), 403
        if not db_vm:
            return jsonify({'success': False, 'error': f'VM {vmid} not found'}), 404

        # The record names the VM's backend and its identity, so only that
        # backend is asked, and only for what the record cannot know.
        uptime = None
        with ExitStack() as sessions:
            backend, state, status, ip_addresses, _diagnostic = (
                _RenderBackends(sessions, backend_health.unreachable_backends()).observe(db_vm))
            if state == VM_PRESENT:
                power, uptime = _power_state(backend, db_vm)
                # A failed read keeps the present-guest status.
                status = power or status
        if status == VM_MISSING:
            return jsonify({'success': False,
                            'error': f'VM {vmid} not found on {db_vm.backend}'}), 404

        vm_info = {
            'vmid': db_vm.vmid,
            'name': db_vm.vm_name,
            'type': db_vm.vm_type,
            'node': db_vm.node,
            'backend': db_vm.backend,
            'status': status,
            'memory': db_vm.memory,
            'cores': db_vm.cores,
            'uptime': uptime,
            'ip_addresses': ip_addresses,
            'database_info': db_vm.to_dict(),
            'expires_at': db_vm.expires_at.isoformat() if db_vm.expires_at else None,
            'created_at': db_vm.created_at.isoformat() if db_vm.created_at else None,
        }
        if db_vm.koth_game_id is not None and tasks.game_controls_vm_lifetime(
                db_vm, db.session.get(KothGame, db_vm.koth_game_id)):
            vm_info['game_managed_expiry'] = True
            vm_info['database_info']['game_managed_expiry'] = True
        if db_vm.expires_at:
            time_remaining = db_vm.expires_at - datetime.now()
            vm_info['time_remaining_seconds'] = int(time_remaining.total_seconds())
            vm_info['time_remaining'] = _format_time_remaining(time_remaining)

        # Per-VM mask_ip: hide host octet for non-admins when the VM's
        # template has mask_ip: true. Mask each IP in the list independently.
        # A machine of a game shows what its game shows: no address at all.
        if not user.is_admin and db_vm.koth_game_id is not None:
            if koth_addresses.is_hidden(db_vm):
                vm_info['ip_addresses'] = []
                vm_info['database_info']['ip_address'] = None
        elif not user.is_admin:
            template_config = load_template_config()
            tpl = get_template_for_vm(template_config, db_vm.template_name)
            if tpl and tpl.get('mask_ip', False):
                vm_info['ip_addresses'] = [
                    mask_ip_address(ip) for ip in vm_info['ip_addresses']
                ]

        return jsonify({
            'success': True,
            'vm': vm_info
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})
