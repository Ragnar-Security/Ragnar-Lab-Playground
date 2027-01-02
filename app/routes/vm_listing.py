"""
The machines that the portal keeps records of, for the documented API.

GET /api/vms reads records only. GET /api/vms/<vmid> also asks the provider of
that one machine. The pages use GET /api/labs (app/lab_view.py), which asks the
providers with the classes below.
"""

from contextlib import ExitStack
from flask import Blueprint, request, jsonify, current_app
from datetime import datetime
import logging

from .. import backend_health, koth_addresses, tasks, vm_provisioning
from ..backends import backend_for
from ..backends.base import BACKEND_PROXMOX, VMRef, is_unreachable
from ..models import db, KothGame, VMRecord
from ..proxmox_service import ProxmoxConnectionError
from ..auth import login_required, get_authenticated_user
from ..lab_view import address_is_hidden, facts_for, hides_place, powers_of
from ..template_manager import load_template_config
from .utils import (
    _format_time_remaining, mask_ip_address, user_can_view_vm, visible_vm_query,
    VM_CONFIG_ERROR, VM_MISSING, VM_PRESENT, VM_UNKNOWN,
)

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
    """Map a backend status onto the confirmation states."""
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


def serialize_vm_records(records, user):
    """The records as `user` reads them in the API: a student of a lab that may
    run in several places is not told which one it is."""
    managed_ids = game_managed_vm_ids(records)
    catalog = load_template_config() if any(hides_place(user, r) for r in records) else {}
    return [dict(facts, game_managed_expiry=True) if record.id in managed_ids else facts
            for record, facts in zip(records, facts_for(user, records, catalog))]


def _unexpected(error):
    """The error itself is for administrators: it can name a server."""
    logger.exception('The machines could not be listed')
    user = get_authenticated_user()
    is_admin = user is not None and user.is_admin
    return jsonify({'success': False,
                    'error': str(error) if is_admin else 'An unexpected error occurred'})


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
            'vms': serialize_vm_records(vms, user)
        })
    except Exception as error:
        return _unexpected(error)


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
        if not user_can_view_vm(user, db_vm):
            # The same for an unknown number and for somebody else's machine.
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
            return jsonify({'success': False, 'error': (
                f'VM {vmid} does not exist any more' if hides_place(user, db_vm)
                else f'VM {vmid} not found on {db_vm.backend}')}), 404

        records = [db_vm]
        if hides_place(user, db_vm):
            # Each place has words of its own for these.
            [word] = powers_of([(backend, db_vm, status)]) if state == VM_PRESENT else [None]
            status = {'up': 'running', 'off': 'stopped'}.get(word, 'unknown')
            uptime = None
            if db_vm.deployment_id is not None:
                records = VMRecord.query.filter_by(deployment_id=db_vm.deployment_id).all()
        facts = facts_for(user, records, load_template_config())[records.index(db_vm)]
        vm_info = {
            'vmid': db_vm.vmid,
            'name': facts['vm_name'],
            'type': facts['vm_type'],
            'node': facts['node'],
            'backend': facts['backend'],
            'status': status,
            'memory': facts['memory'],
            'cores': facts['cores'],
            'uptime': uptime,
            'ip_addresses': ip_addresses,
            'database_info': facts,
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

        # Hide the host octet of each hidden address from non-admins.
        # A machine of a game shows what its game shows: no address at all.
        if not user.is_admin and db_vm.koth_game_id is not None:
            if koth_addresses.is_hidden(db_vm):
                vm_info['ip_addresses'] = []
                vm_info['database_info']['ip_address'] = None
        elif not user.is_admin:
            if address_is_hidden(db_vm, load_template_config()):
                vm_info['ip_addresses'] = [
                    mask_ip_address(ip) for ip in vm_info['ip_addresses']
                ]

        return jsonify({
            'success': True,
            'vm': vm_info
        })
    except Exception as error:
        return _unexpected(error)
