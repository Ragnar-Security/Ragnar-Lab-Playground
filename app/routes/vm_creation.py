"""
VM Creation routes module - REFACTORED FOR CLARITY
Handles VM creation from deployment groups with parallel processing
"""

from contextlib import ExitStack, nullcontext, suppress
import hashlib
import importlib
import json
from flask import Blueprint, request, jsonify, current_app, has_app_context
from dataclasses import dataclass
from datetime import datetime, timedelta
import time
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
from types import SimpleNamespace
from typing import Dict, Optional
from uuid import uuid4

logger = logging.getLogger(__name__)

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ..models import db, VMRecord
from ..proxmox_service import (
    get_next_available_vmid,
    guest_description,
    gave_no_answer,
    staff_reason,
    is_vmid_reserved,
    wait_for_proxmox_task,
    vm_lifecycle_lock,
)
from .. import (
    backend_health, deploy_order, deploy_order_log, launch_claims, network_protection,
    vm_provisioning,
)
from ..alert_outbox import enqueue_alert
from ..auth import login_required, get_authenticated_user
from .. import lab_job_view, lab_jobs, lab_network, lab_order
from ..lab_jobs import DONE, FAILED, LAUNCH, NO_PROGRESS, Ended
from ..lab_network import lab_catalog_errors
from ..lab_readiness import ReadyCheck, StartOrderFailed, parse_ready, wait_ready
from ..backends import enabled_backends, get_backend
from ..backends.base import (
    BACKEND_PROXMOX, FAILED_DEPLOY_MARKER, GUEST_ABSENT, GUEST_MATCH, NO_LIMITS,
    AdmissionRefused, CapacityExhausted, DestroyPolicy, InventoryUnavailable, LabNic, MachineNeed,
    PlacementUndecided, VMRef, VMSpec,
)
from ..backends.template_spec import (
    backend_block, machine_name, resolve_group_backend, validate_group_backends,
)
from ..utils import sanitize_name
from ..lab_access import LabAccess
from ..lab_topology import networks_of
from ..template_manager import (
    TemplateConfigError, admin_only_errors, ambiguous_display_names, get_group_mode,
    launch_policy, load_template_config, needs_student_group, requires_group_errors,
)
from ..models import (
    MachineIdentity, StudentGroup, StudentGroupMember, StudentWhitelist, User, launch_key,
)
from ..untracked_survivors import (
    pending_survivors, record_untracked_survivors, track_survivor, unparsed_lab_addresses,
)

# Create blueprint
vm_creation_bp = Blueprint('vm_creation', __name__)

# Constants
MAX_CONCURRENT_WORKERS = 5
LAB_NOT_AVAILABLE = 'This lab is not available to you.'
GROUP_CHANGED = 'Your group changed; reload and try again'
ACCOUNT_CHANGED = 'Your account changed; reload and try again'
LAB_CHANGED = "This lab's settings changed; reload the page and try again"
CHOOSE_WHO_FOR = 'Choose who this lab is for: a student group, or just you.'
CHOOSE_GROUP = 'Choose the student group this lab is for.'
CHOOSE_ONE = 'Choose either a student group or just you, not both.'
NEEDS_GROUP = 'This lab needs a student group, so you cannot launch it just for yourself.'
CHOICE_IS_STAFF_ONLY = ('Only an administrator can choose who a lab is for. '
                        'If your role changed, reload the page.')
NO_OWN_NETWORKS = ('Your account has no lab networks, so it cannot run a lab of its own. '
                   'Choose a student group, or use an administrator account from the roster.')
STAFF_LAB_RUNNING = ('A lab from when this account was an administrator\'s still runs on its '
                     'networks. Ask an administrator to destroy it, or wait until it expires.')
NETWORKS_OF_ANOTHER = ('The roster gives your lab networks to another person too, who could reach this '
                       'lab. Nothing was started. An administrator has to correct this first.')
RESERVATION_HEARTBEAT_SECONDS = 60
MAX_CONCURRENT_CLONES = 2  # ZFS limitation

# ZFS clone concurrency is a property of the NODE's storage pool, not of
# whoever happens to be asking. These used to be rebuilt inside every
# request, which meant the limit only ever applied within one deploy: 25
# groups deploying at once produced up to 25 x nodes x 2 concurrent full
# clones instead of 2 per node, and a clone that outran the 300s task
# timeout failed its whole deploy and triggered cleanup_vms. One registry,
# shared by every request in this worker.
#
# `threading.Semaphore` is the right primitive here even though production
# runs gevent: monkey.patch_all() makes it greenlet-aware, and the single
# worker means process-wide == cluster-wide for this app.
_node_clone_semaphores: Dict[str, threading.Semaphore] = {}
_node_clone_semaphores_lock = threading.Lock()


def get_node_clone_semaphores(node_names) -> Dict[str, threading.Semaphore]:
    """Return the shared per-node clone semaphores, creating any missing.

    Always returns the SAME object for a given node name, so concurrent
    deploys contend with each other rather than each getting a fresh
    allowance.

    `node_names` is materialised first: callers pass a generator over
    `proxmox.nodes.get()`, and iterating it twice would leave the returned
    mapping empty — which makes `create_single_vm_task` take its "no
    semaphore for this node" fallback and clone with no limit at all.
    """
    names = list(node_names)
    with _node_clone_semaphores_lock:
        for name in names:
            if name not in _node_clone_semaphores:
                _node_clone_semaphores[name] = threading.Semaphore(
                    MAX_CONCURRENT_CLONES)
        return {name: _node_clone_semaphores[name] for name in names}


# ============================================================================
# Helper Functions (Extracted for clarity and testability)
# ============================================================================

def validate_user_vlans(user):
    """Validate user has required VLAN tags assigned"""
    if not user:
        return False, 'User not found'
    if user.entry_vlan_tag is None or user.internal_vlan_tag is None:
        return False, 'VLANs not assigned. Please contact an administrator.'
    return True, None


def check_vm_exists(proxmox, vm_name):
    """Check if VM with given name already exists on any node"""
    for node in proxmox.nodes.get():
        node_name = node['node']
        # Check LXC
        for container in proxmox.nodes(node_name).lxc.get():
            if container['name'] == vm_name:
                return True, node_name
        # Check QEMU
        for vm in proxmox.nodes(node_name).qemu.get():
            if vm['name'] == vm_name:
                return True, node_name
    return False, None


def build_vm_name(student_name, template_name):
    """Build standardized VM name"""
    return f"student-{sanitize_name(student_name)}-{sanitize_name(template_name)}"


def build_group_vm_name(group_name, template_name):
    """Name format: group-{slug}-{template}. Parallel to build_vm_name()."""
    return f"group-{sanitize_name(group_name)}-{sanitize_name(template_name)}"


def build_koth_vm_name(game_id, template_name):
    """Name format: koth-{game_id}-{template}. Parallel to build_vm_name()."""
    return f"koth-{game_id}-{sanitize_name(template_name)}"


def extract_template_config(template_config):
    """Extract and provide defaults for template configuration"""
    return {
        'name': template_config.get('name', 'vm'),
        'type': template_config.get('type', 'lxc'),
        'memory': template_config.get('memory', 2048),
        'cores': template_config.get('cores', 2),
        'storage': template_config.get('storage', 20),
        'storage_device': template_config.get('storage_device', 'local-lvm'),
        'storage_locations': template_config.get('storage_locations', {}),
        'ostemplate': template_config.get('ostemplate'),
        'is_entry_point': template_config.get('entry_point', False),
        'template_locations': template_config.get('template_locations', {}),
        'source_vmid': template_config.get('source_vmid'),
        'static_mac': template_config.get('static_mac'),
        # Linked clones for large Windows templates: a full clone of a 100 GB
        # image exceeds the 300 s task timeout and the pool. Defaults True so
        # every existing template keeps its current behaviour.
        'full_clone': template_config.get('full_clone', True),
        # A single-VM lab needs one NIC. A second one costs a second DHCP
        # lease, an ambiguous second 10.x address in the UI, and a second
        # Windows firewall profile classified as Public.
        'internal_nic': template_config.get('internal_nic', True),
        # How a student reaches this VM. None keeps the SSH-only presentation
        # every existing template uses.
        'connect': template_config.get('connect'),
    }


# ============================================================================
# VM Creation Functions
# ============================================================================

def create_lxc_container(proxmox, node, vmid, vm_name, config, expiration_time,
                        internal_vlan_tag=None, entry_vlan_tag=None, deployment_id=None,
                        on_task=None):
    """Create LXC container with VLAN configuration. `on_task` hears the UPID
    of the create as soon as Proxmox has accepted it."""
    params = {
        'vmid': vmid,
        'hostname': vm_name,
        'memory': config['memory'],
        'cores': config['cores'],
        'storage': config['storage_device'],
        'ostype': 'debian',
        'ostemplate': config['ostemplate'],
        # Set by the create itself, so a container that outlives a create
        # nobody waited for still carries the date the orphan reaper needs.
        'description': guest_description(expiration_time, deployment_id),
    }

    # Configure networks with VLAN tags
    bridge = importlib.import_module('app.config').LAB_BRIDGE
    params['net0'] = f'name=eth0,bridge={bridge},tag={entry_vlan_tag},ip=dhcp' if entry_vlan_tag \
                     else f'name=eth0,bridge={bridge},tag={internal_vlan_tag},ip=dhcp'
    if entry_vlan_tag:
        params['net1'] = f'name=eth1,bridge={bridge},tag={internal_vlan_tag},ip=dhcp'

    # Proxmox lists the container, locked and without a hostname, before this
    # returns, so cleanup after a timeout finds it and refuses to call it gone.
    task_upid = proxmox.nodes(node).lxc.create(**params)
    if on_task is not None:
        on_task(task_upid)
    task_result = wait_for_proxmox_task(proxmox, node, task_upid, timeout=300)
    if not task_result['success']:
        raise Exception(f"Container create failed: {task_result.get('error', 'Unknown')}")


def _lab_nic_macs(config, lab_nic, entry_vlan_tag):
    """Which of the clone's NICs gets a lab MAC, before anything is created.

    The NICs are the ones the strings below already write: with an entry VLAN,
    net0 is the entry NIC and net1 (only with internal_nic) the internal one;
    without one, net0 is the internal NIC. Returns a function of the final
    VMID giving {'net0'|'net1': MAC}. Raises when the plan needs an internal
    NIC this clone does not get, or would overwrite a static_mac on net0.
    """
    if lab_nic is None:
        return None
    plan = lab_nic.plan
    if entry_vlan_tag:
        internal_key = 'net1' if config.get('internal_nic', True) else None
    else:
        internal_key = 'net0'
    if internal_key is None:
        raise ValueError('a lab with address or dns needs the internal network NIC, '
                         'and this entry point has none (internal_nic: false)')
    entry_mac_used = bool(entry_vlan_tag) and lab_network.uses_entry_mac(plan)
    if config.get('static_mac') and (internal_key == 'net0' or entry_mac_used):
        raise ValueError('static_mac cannot be combined with the lab MAC this machine gets on net0')

    def macs(vmid):
        result = {internal_key: lab_network.internal_mac(plan, vmid)}
        if entry_mac_used:
            result['net0'] = lab_network.entry_nic_mac(plan, vmid)
        return result
    return macs


def create_qemu_vm(proxmox, target_node, source_node, vmid, vm_name, source_vmid,
                   config, expiration_time, internal_vlan_tag=None, entry_vlan_tag=None,
                   lab_nic=None, deployment_id=None, on_task=None):
    """Create QEMU VM by cloning from template. `lab_nic` (a LabNic) appends
    lab MACs to the NIC strings; it never adds, removes or reorders a NIC.
    `on_task` hears the UPID of the clone as soon as Proxmox has accepted it."""
    lab_macs = _lab_nic_macs(config, lab_nic, entry_vlan_tag)

    # Use source node for local storage
    if source_node != target_node:
        target_node = source_node
        logger.info(f"Using source node {source_node} for local storage")

    # Clone VM
    full_clone = 1 if config.get('full_clone', True) else 0
    logger.info(f"Cloning VM {vmid} from template {source_vmid} "
                f"({'full' if full_clone else 'linked'})...")
    # Proxmox writes the name and the notes together while it copies the disks,
    # so a clone that nobody waited for still says whose it is and when it ends.
    clone_args = {'newid': vmid, 'name': vm_name, 'full': full_clone,
                  'description': guest_description(expiration_time, deployment_id)}
    # Proxmox takes a target storage only for full clones. Without a
    # storage_locations entry for this node, omit it so the clone lands on the
    # template's own storage; the legacy 'local-lvm' default exists on neither node.
    node_storage = config.get('storage_locations', {}).get(source_node)
    if full_clone and node_storage:
        clone_args['storage'] = node_storage
    task_upid = proxmox.nodes(source_node).qemu(source_vmid).clone.post(**clone_args)
    if on_task is not None:
        on_task(task_upid)

    # Wait for clone to complete
    task_result = wait_for_proxmox_task(proxmox, source_node, task_upid, timeout=300)
    if not task_result['success']:
        raise Exception(f"Clone failed: {task_result.get('error', 'Unknown')}")

    logger.info(f"Clone completed for VM {vmid}")

    # Configure VM
    generation = (proxmox.nodes(target_node).qemu(vmid).config.get().get('vmgenid')
                  if deployment_id else None)
    proxmox.nodes(target_node).qemu(vmid).config.put(
        memory=config['memory'],
        cores=config['cores'],
        description=guest_description(expiration_time, deployment_id, generation)
    )

    # Configure networks
    bridge = importlib.import_module('app.config').LAB_BRIDGE
    static_mac = config.get('static_mac')
    mac_suffix = f',macaddr={static_mac}' if static_mac else ''
    lab_suffix = {key: f',macaddr={mac}' for key, mac in (lab_macs(vmid) if lab_macs else {}).items()}
    mac_suffix = lab_suffix.get('net0', mac_suffix)
    if entry_vlan_tag:
        net0 = f'virtio,bridge={bridge},tag={entry_vlan_tag}{mac_suffix}'
        proxmox.nodes(target_node).qemu(vmid).config.put(net0=net0)
        if config.get('internal_nic', True):
            net1 = f'virtio,bridge={bridge},tag={internal_vlan_tag}{lab_suffix.get("net1", "")}'
            proxmox.nodes(target_node).qemu(vmid).config.put(net1=net1)
            logger.info(f"Configured entry VLAN {entry_vlan_tag} + internal "
                        f"VLAN {internal_vlan_tag} for VM {vmid}")
        else:
            proxmox.nodes(target_node).qemu(vmid).config.put(delete="net1")
            logger.info(f"Configured entry VLAN {entry_vlan_tag} only (single NIC) "
                        f"for VM {vmid}")
    else:
        proxmox.nodes(target_node).qemu(vmid).config.put(delete="net1")

        net0 = f'virtio,bridge={bridge},tag={internal_vlan_tag}{mac_suffix}' if internal_vlan_tag \
            else f'virtio,bridge={bridge}{mac_suffix}'

        proxmox.nodes(target_node).qemu(vmid).config.put(net0=net0)

    return target_node


def start_vm(proxmox, node, vmid, vm_type):
    """Start a VM (LXC or QEMU); returns the start task's UPID."""
    if vm_type == 'lxc':
        return proxmox.nodes(node).lxc(vmid).status.start.post()
    return proxmox.nodes(node).qemu(vmid).status.start.post()


def _entry_backend(vm_info):
    # Entries written before backends existed (and every Proxmox result
    # without the key) are Proxmox guests.
    return vm_info.get('backend') or vm_info.get('_backend') or BACKEND_PROXMOX


def cleanup_vms(vm_list, *, owns=None, conflicts=None):
    """Destroy guests through their backends, returning only VMIDs confirmed absent.

    Each entry carries vmid, node, vm_type and vm_name (or name), plus the
    backend identity (backend or _backend, provider_id, deployment_id,
    network_slot); an entry without a backend is a Proxmox guest. Every
    destroy is BEST_EFFORT, the failed-deploy and cascade policy.

    `owns(record)` names the deployment the caller cleans up for. With it,
    each guest is checked again under its lifecycle lock, right before the
    destroy: a live record that `owns` rejects, or whose provider identity
    differs from the entry's, and a pending survivor entry it rejects, make
    the guest another deployment's. Such a guest is left alone and its entry
    appended to `conflicts`. Without `owns`, the refreshed record decides
    only the identity used for the destroy, as for the callers that build
    their entries from records.

    A Proxmox guest without a record is destroyed only when it is provably the
    one that the entry's `deployment_id` created: the entry says what was asked
    for, not what is there.
    """
    destroyed: set = set()
    if not vm_list:
        return destroyed

    logger.info(f"Cleaning up {len(vm_list)} VMs...")

    for vm_info in vm_list:
        vmid = vm_info.get('vmid')
        node = vm_info.get('node')
        vm_type = vm_info.get('vm_type', 'qemu')
        vm_name = vm_info.get('vm_name') or vm_info.get('name')
        identity_fields = {
            'backend': _entry_backend(vm_info),
            'provider_id': vm_info.get('provider_id'),
            'deployment_id': vm_info.get('deployment_id'),
            'network_slot': vm_info.get('network_slot'),
        }

        if vmid is None or node is None:
            logger.error(f"cleanup_vms: skipping malformed entry {vm_info!r}")
            continue

        with vm_lifecycle_lock(vmid):
            # A cleanup may target an uncommitted clone, so no row is normal.
            # If a row does exist, refresh it under the lifecycle lock and use
            # its identity rather than stale caller data.
            if has_app_context():
                try:
                    # End MySQL's REPEATABLE READ snapshot under the lifecycle
                    # lock before checking whether this VMID still has a row.
                    db.session.rollback()
                    record = VMRecord.query.filter_by(vmid=vmid).one_or_none()
                except Exception:
                    # Cleanup after a failed VMRecord commit must still be able
                    # to remove the uncommitted guest during a DB outage. It is
                    # proven like any guest without a record.
                    logger.warning(
                        "cleanup_vms: VMRecord refresh failed for VM %s",
                        vmid, exc_info=True)
                    record = None
            else:
                record = None
            if owns is not None and not _may_clean(vm_info, record, owns):
                logger.error(
                    "cleanup_vms: VM %s belongs to another deployment; "
                    "leaving it untouched", vmid)
                if conflicts is not None:
                    conflicts.append(vm_info)
                continue
            if record is not None:
                if record.destroyed:
                    continue
                ref = VMRef.from_record(record)
            else:
                ref = VMRef(vmid=vmid, vm_name=vm_name, vm_type=vm_type, location=node,
                            exact=identity_fields['backend'] == BACKEND_PROXMOX,
                            **identity_fields)

            if ref.vm_name is None:
                logger.error(
                    "cleanup_vms: refusing to mutate VM %s without an "
                    "expected guest name", vmid)
                continue
            if has_app_context():
                # No transaction stays open while the provider works. Without
                # the database, the cleanup goes on all the same.
                with suppress(SQLAlchemyError):
                    db.session.rollback()
            try:
                if _cleanup_one(get_backend(ref.backend), ref):
                    destroyed.add(vmid)
            except Exception as error:
                # The provider could not answer for this guest. It stays
                # unconfirmed (a survivor record tracks it) and the next
                # entry is still cleaned.
                logger.error("cleanup_vms: could not clean up VM %s on %s: %s",
                             vmid, ref.backend, error)

    return destroyed


def _survivor_view(entry):
    """A pending survivor entry with the attributes an `owns` check reads."""
    return SimpleNamespace(
        student_name=entry.get('student_name'),
        owner_group_id=entry.get('owner_group_id'),
        koth_game_id=entry.get('koth_game_id'),
        backend=entry.get('backend'),
        staff_managed=entry.get('staff_managed') is True,
        template_name=entry.get('template_name'),
        deployment_id=entry.get('deployment_id'),
        provider_id=entry.get('provider_id'),
    )


def _unrecorded_guests():
    """The cleanup entry of every guest that may exist without a record: a
    failed deploy's pending survivors, and launches nobody confirmed. Raises
    OSError when the survivor files cannot be read."""
    return pending_survivors() + launch_claims.entries()


def _may_clean(vm_info, record, owns):
    """True when the guest of `vm_info` is the caller's to destroy now.

    `record` is the vmid's row read under the lifecycle lock (None when it
    has none or the database did not answer). A live row must pass `owns`
    and carry the provider identity the caller saw; a guest without one must
    not be claimed by a pending survivor entry `owns` rejects. Unreadable
    survivor files make the guest nobody's to touch.
    """
    if record is not None and not record.destroyed:
        if not owns(record):
            return False
        expected = vm_info.get('provider_id')
        return not (expected and record.provider_id
                    and expected != record.provider_id)
    try:
        claims = [entry for entry in pending_survivors()
                  if entry.get('vmid') == vm_info.get('vmid')]
    except OSError:
        logger.exception("cleanup_vms: survivor files unreadable for VM %s",
                         vm_info.get('vmid'))
        return False
    return all(owns(_survivor_view(entry)) for entry in claims)


def _attempt_owner(deployment_id):
    """`owns` for one deploy attempt: only rows it wrote itself."""
    def owns(record):
        return deployment_id is not None and record.deployment_id == deployment_id
    return owns


def _cleanup_one(backend, ref):
    """Destroy one verified guest; return whether it is confirmed absent."""
    with vm_provisioning.provider_session(backend):
        identity = backend.inspect(ref)
        if identity == GUEST_ABSENT:
            logger.info(f"VM {ref.vmid} is absent from fresh inventory")
            return True
        if identity != GUEST_MATCH:
            logger.error(
                "cleanup_vms: refusing to mutate unverified VM %s", ref.vmid)
            return False
        try:
            vm_provisioning.destroy_vm(ref, DestroyPolicy.BEST_EFFORT)
        except Exception as error:
            # A destroy that raised may still have removed the guest (a
            # timed-out terminate); only fresh inventory says so.
            if backend.confirm_absent(ref, error):
                logger.info(f"VM {ref.vmid} confirmed absent after a "
                            f"failed destroy: {error}")
                return True
            logger.error(f"Destroy of VM {ref.vmid} failed: {error}")
            return False
    logger.info(f"Cleaned up VM {ref.vmid}")
    return True


def _vm_name_prefix(*, owning_identifier, owner_group_id=None, koth_game_id=None):
    """Return the unique VM-name prefix this deploy uses.

    Inverse of build_vm_name / build_group_vm_name / build_koth_vm_name —
    used to sweep Proxmox for VMs that belong to a deploy but slipped past
    our in-process tracking (parallel workers that finished after the
    failure-snapshot of `created_vms` was taken).
    """
    if koth_game_id is not None:
        return f"koth-{koth_game_id}-"
    if owner_group_id is not None:
        return f"group-{sanitize_name(owning_identifier)}-"
    return f"student-{sanitize_name(owning_identifier)}-"

def _expected_vm_names(templates, *, owning_identifier,
                       owner_group_id=None, koth_game_id=None,
                       backend_name=BACKEND_PROXMOX):
    """Return only the exact VM names one deployment can create."""
    names = [machine_name(template, backend_name) for template in templates]
    if koth_game_id is not None:
        return {build_koth_vm_name(koth_game_id, name) for name in names}
    if owner_group_id is not None:
        return {build_group_vm_name(owning_identifier, name) for name in names}
    return {build_vm_name(owning_identifier, name) for name in names}


def named_instances(backend, prefix):
    """The backend's guests named `prefix`*: vmid, node, vm_type, name and the
    provider identity (provider_id, network_slot, deployment_id).

    One list_managed() read; templates are never cleanup targets. Raises
    when the inventory cannot be read, so callers fall back to what they
    already know instead of reading an outage as "nothing there". A cleanup
    of these guests passes the provider identity on, so it destroys the
    instance the inventory listed and not one found again by name.
    """
    return [
        {'vmid': resource.vmid, 'node': resource.location,
         'vm_type': resource.vm_type or backend.name, 'name': resource.name,
         'provider_id': resource.provider_id,
         'network_slot': resource.network_slot,
         'deployment_id': resource.deployment_id}
        for resource in backend.list_managed()
        if resource.kind == 'instance' and not resource.is_template
        and resource.vmid is not None
        and (resource.name or '').startswith(prefix)
    ]


# Guests staff were told about, once per process.
_unknown_guests_told: "set[tuple]" = set()


def report_unknown_guest(vm):
    """Tell staff of a Proxmox guest that has the name of a machine of this
    portal, although no record says whose it is. Nothing removes it: a name
    proves nothing, and another portal on the same cluster uses the same names.
    Not told while a create, an open launch claim or a pending cleanup entry
    accounts for it, because those settle by themselves."""
    try:
        accounted = is_vmid_reserved(vm['vmid']) or any(
            entry.get('vmid') == vm['vmid'] for entry in _unrecorded_guests())
    except OSError:
        logger.exception("The failed-deploy survivor files cannot be read")
        return
    logger.error("VM %s (%s) on node %s has the name of a machine of this portal, but no record. "
                 "It was left alone", vm['vmid'], vm['name'], vm['node'])
    if not accounted:
        _tell_of_unknown_guest(vm)


def _tell_of_unknown_guest(vm):
    vmid, name, node = vm['vmid'], vm['name'], vm['node']
    if (node, vmid, name) in _unknown_guests_told:
        return
    try:
        # Not the caller's transaction, which may still be rolled back.
        with Session(db.engine) as session:
            enqueue_alert(
                session=session, alert_type='unknown_guest', severity='warning',
                title=f'Nobody knows the Proxmox machine {name}',
                message=(f"VM {vmid} ({name}) on node {node} has the name of a machine of this "
                         'portal, but the portal has no record of it. It was left alone. A '
                         'launch that needs the name is refused until you have removed or '
                         'renamed the machine. First check that nobody uses it: it may belong '
                         'to another portal on the same cluster.'),
                vmid=vmid, vm_name=name, details={'vmid': vmid, 'node': node, 'name': name})
            session.commit()
        _unknown_guests_told.add((node, vmid, name))
    except Exception:
        logger.exception("Could not alert staff about VM %s", vmid)


def _sweep_cloud_by_deployment(payload, created_vms, backend_name):
    """Give each cloud result the instance its create left behind.

    A create can raise after the provider launched the instance (a waiter
    timeout), leaving a result without a provider id that no other path
    would find while it bills. The match is by (deployment_id, vmid), never
    by name: GCP names an instance
    lp-<site>-<vmid>, not the portal's vm_name. Results are updated in
    place, so the survivor record of an instance that will not die names
    where it actually runs.
    """
    wanted = {(vm.get('deployment_id'), vm.get('vmid')): vm
              for vm in created_vms
              if vm.get('deployment_id') and vm.get('vmid') is not None}
    if not wanted:
        return
    listed = {id(vm) for vm in payload}
    for resource in get_backend(backend_name).list_managed():
        result = wanted.get((resource.deployment_id, resource.vmid))
        if resource.kind != 'instance' or result is None:
            continue
        result['provider_id'] = result.get('provider_id') or resource.provider_id
        result['node'] = resource.location or result.get('node')
        if id(result) not in listed:
            payload.append(result)
            listed.add(id(result))


def _cleanup_with_sweep(created_vms, *, attempted_vms=None, backend_name=BACKEND_PROXMOX,
                        deployment_id=None):
    """Clean every guest this deployment may own; return only confirmed deletions.

    A cloud bundle also matches the backend's instances by deployment and VMID;
    on Proxmox launch_claims.settle_now() has looked for each machine already.
    ``attempted_vms`` receives the complete cleanup payload when supplied so
    callers can durably track any guest whose deletion remains uncertain.

    Only guests this attempt (``deployment_id``) can own are destroyed: a
    guest whose live record or pending survivor entry belongs to another
    deployment is neither swept nor cleaned, even when its name matches.
    """
    payload = [
        vm for vm in created_vms
        if vm.get('vmid') is not None
        and vm.get('node')
        and vm.get('vm_type')
    ]
    if backend_name != BACKEND_PROXMOX:
        try:
            _sweep_cloud_by_deployment(payload, created_vms, backend_name)
        except Exception:
            logger.exception(
                "_cleanup_with_sweep: %s inventory sweep failed for deployment %s "
                "(falling back to known VM results only)", backend_name, deployment_id)
    if attempted_vms is not None:
        attempted_vms.extend(payload)
    destroyed = cleanup_vms(payload, owns=_attempt_owner(deployment_id))
    failed = [item['vmid'] for item in payload if item['vmid'] not in destroyed]
    if failed:
        logger.error(
            "_cleanup_with_sweep: %d/%d VM(s) of deployment %s could not be destroyed: "
            "%s — durable cleanup tracking required",
            len(failed), len(payload), deployment_id, failed)
    return destroyed


def _mark_cleaned_records_destroyed(destroyed_vmids) -> None:
    """Close live DB records for VMs cleanup actually removed."""
    if not destroyed_vmids:
        return
    try:
        records = VMRecord.query.filter(
            VMRecord.vmid.in_(destroyed_vmids),
            VMRecord.destroyed == False,  # noqa: E712
        ).all()
        if not records:
            return
        destroyed_at = datetime.now()
        for record in records:
            if VMRef.from_record(record).exact and record.koth_game_id is None:
                # A failed launch's: no lab ever had this machine.
                db.session.delete(record)
                continue
            record.destroyed = True
            record.destroyed_at = destroyed_at
        db.session.commit()
    except Exception:
        db.session.rollback()
        # Keeping the row live is conservative for admission, but operators
        # need to know why reclaimed capacity still appears committed.
        logger.exception(
            "Cleanup destroyed VMs %s but their VMRecords stayed live",
            sorted(destroyed_vmids))


# Per-target deploy locks. Keyed on the VM-name prefix (group-<slug>-,
# student-<login>-, koth-<game_id>-). Prevents two concurrent deploys for
# the same target from racing the pre-flight idempotency check — without
# this, both could see "fresh" and both kick off clones with the same names.
_deploy_locks_mutex = threading.Lock()
_deploy_locks: "dict[str, threading.Lock]" = {}


def _acquire_deploy_lock(prefix):
    """Non-blocking acquire of the per-target deploy lock. Returns the
    lock object (caller must release in a finally) or None if another
    deploy for this same target is currently in flight."""
    with _deploy_locks_mutex:
        lock = _deploy_locks.setdefault(prefix, threading.Lock())
    return lock if lock.acquire(blocking=False) else None


# VM names a /create is deploying now. The deploy lock covers one owner, but
# owner and machine names both may hold hyphens, so two owners can build the
# same VM name. Claimed all or none and never waited for, under the deploy
# lock. KOTH names start with the game's id and cannot collide.
_vm_names_in_flight: "set[str]" = set()


def _claim_vm_names(names):
    """Claim every name, or return False and claim none."""
    with _deploy_locks_mutex:
        if _vm_names_in_flight & names:
            return False
        _vm_names_in_flight.update(names)
    return True


def _release_vm_names(names):
    with _deploy_locks_mutex:
        _vm_names_in_flight.difference_update(names)


def _record_of_lab(template_name, deployment_group_name):
    """True when a record's template_name names a machine of this lab.

    A failed deploy's leftover of the lab counts: it is one of the lab's
    own guests waiting to be destroyed.
    """
    name = template_name or ''
    marker = f"{FAILED_DEPLOY_MARKER}/"
    if name.startswith(marker):
        name = name[len(marker):]
    return name.startswith(f"{deployment_group_name}/")


def _deployment_owner(*, deployment_group_name, owning_identifier,
                      owner_group_id=None, koth_game_id=None,
                      backend_name=BACKEND_PROXMOX, staff_managed=False):
    """`owns` for one target's deployment of one lab.

    A record (or pending survivor entry) is that deployment's when it has the
    same owner, the same lab, the same backend and the same staff bit.
    """
    def owns(record):
        if owner_group_id is None and koth_game_id is None:
            if record.student_name != owning_identifier:
                return False
        return (record.owner_group_id == owner_group_id
                and record.koth_game_id == koth_game_id
                and (record.backend or BACKEND_PROXMOX) == backend_name
                and bool(record.staff_managed) == bool(staff_managed)
                and _record_of_lab(record.template_name, deployment_group_name))
    return owns


def _preflight_deployment_group(templates, *, owning_identifier,
                                deployment_group_name, owner_group_id=None,
                                koth_game_id=None, backend_name=BACKEND_PROXMOX,
                                staff_managed=False, ordered=False):
    """Inspect `backend_name` for VMs the new deploy would shadow. In a
    deploy_order (`ordered`) whatever cannot be read raises _BackendVanished or
    _BackendRefused, with the reason. Otherwise returns one of:

    - ('unavailable', []) — the inventory or the failed-deploy survivor files
      could not be read, so nothing can be told apart. The caller refuses
      and changes nothing.
    - ('conflict', list[vm]) — a guest with one of this deploy's names
      belongs to another deployment: a live record or a pending survivor
      entry of another owner, another lab, another backend, or a
      staff-managed lab where this one is not (or the reverse), a record
      whose provider identity differs, or a create that still reserves the
      VMID. So is every Proxmox guest without a record or survivor entry:
      launch_claims alone finds out whose those are. The caller refuses and
      changes nothing.
    - ('already_deployed', list[vm]) — every expected VM name is present and
      each is tracked by a live record of this lab. Caller should no-op and
      report success; double-clicking deploy is a free retry.
    - ('partial', list[vm]) — some expected names exist, or some existing
      ones have no live record. Every listed guest is this lab's. Caller
      should destroy the returned list, then proceed with a fresh deploy of
      all templates.
    - ('fresh', []) — no matching VMs. Caller proceeds normally.

    Compares by exact name match, so unrelated VMs sharing the prefix are
    ignored. Only the names this deploy would create are considered, and a
    guest is treated as this deployment's only when its record or survivor
    entry proves it: a name alone never makes another lab's machine a
    cleanup target.
    """
    expected_names = _expected_vm_names(
        templates,
        owning_identifier=owning_identifier,
        owner_group_id=owner_group_id,
        koth_game_id=koth_game_id,
        backend_name=backend_name,
    )

    prefix = _vm_name_prefix(owning_identifier=owning_identifier,
                             owner_group_id=owner_group_id,
                             koth_game_id=koth_game_id)
    try:
        inventory = named_instances(get_backend(backend_name), prefix)
    except Exception as error:
        # Without the inventory a guest of another lab cannot be told from
        # a free name, so the deploy stops here instead of meeting it later.
        logger.exception("Pre-flight inventory read failed for %r", prefix)
        if ordered:
            raise (_BackendVanished if gave_no_answer(error) else _BackendRefused)(
                f'the inventory could not be read: {staff_reason(error)}') from None
        return ('unavailable', [])
    existing = [vm for vm in inventory if vm.get('name') in expected_names]
    # A machine its owner replaced during an outage keeps its name until the
    # expiry pass has removed it. Only that pass may, because it first proves
    # that the guest is still the replaced one.
    replaced = {vmid for (vmid,) in db.session.query(VMRecord.vmid).filter(
        VMRecord.vmid.in_([vm['vmid'] for vm in existing]),
        VMRecord.destroyed == False,  # noqa: E712
        VMRecord.replaced_at.isnot(None))} if existing else set()
    existing = [vm for vm in existing if vm['vmid'] not in replaced]
    if not existing:
        return ('fresh', [])

    owns = _deployment_owner(
        deployment_group_name=deployment_group_name,
        owning_identifier=owning_identifier, owner_group_id=owner_group_id,
        koth_game_id=koth_game_id, backend_name=backend_name,
        staff_managed=staff_managed)
    # Before the records: a create releases its reservation only after its
    # record committed, and its claim goes in that commit. The allocator never
    # hands out a VMID a guest already uses, so cleanup under the lifecycle
    # lock need only re-read the record.
    reserved = {vm['vmid'] for vm in existing if is_vmid_reserved(vm['vmid'])}
    claims = launch_claims.entries()
    db.session.rollback()
    live = {
        record.vmid: record
        for record in VMRecord.query.filter(
            VMRecord.vmid.in_([vm['vmid'] for vm in existing]),
            VMRecord.destroyed == False,  # noqa: E712
        ).all()
    }
    try:
        survivors = pending_survivors()
    except OSError:
        logger.exception("Pre-flight could not read the failed-deploy "
                         "survivor files for %r", prefix)
        if ordered:
            raise _BackendRefused('the failed-deploy survivor files cannot be read') from None
        return ('unavailable', [])

    conflicts = []
    untracked = []
    leftovers = []
    for vm in existing:
        record = live.get(vm['vmid'])
        if record is not None:
            provider_differs = (vm.get('provider_id') and record.provider_id
                                and vm['provider_id'] != record.provider_id)
            if provider_differs or not owns(record):
                conflicts.append(vm)
            elif (record.template_name or '').startswith(f"{FAILED_DEPLOY_MARKER}/"):
                # A failed deploy's leftover is never part of a complete lab.
                leftovers.append(vm['vmid'])
            continue
        named = [entry for entry in survivors + claims
                 if entry.get('vmid') == vm['vmid']
                 or entry.get('vm_name') == vm.get('name')]
        if not all(owns(_survivor_view(entry)) for entry in named):
            conflicts.append(vm)
            continue
        survivor = next((entry for entry in survivors if entry.get('vmid') == vm['vmid']), None)
        if survivor is not None:
            # A failed deploy's survivor waiting in the fallback file is owned
            # by that deploy, though no record says so yet.
            leftovers.append(vm['vmid'])
            vm['deployment_id'] = vm.get('deployment_id') or survivor.get('deployment_id')
        elif vm['vmid'] in reserved:
            conflicts.append(vm)
        elif backend_name == BACKEND_PROXMOX:
            conflicts.append(vm)
            report_unknown_guest(vm)
        else:
            untracked.append(vm['vmid'])
    if conflicts:
        return ('conflict', conflicts)

    if {vm.get('name') for vm in existing} == expected_names:
        if not untracked and not leftovers:
            return ('already_deployed', existing)
        # The backend has VMs the app does not track (a crash between clone
        # and VMRecord insert, a manual creation, a survivor not imported
        # yet) or only a failed deploy's cleanup row tracks: redeploy them
        # with proper records instead of declaring an unmanageable lab
        # deployed.
        logger.warning(
            "Pre-flight: %s for %r has %d %s VM(s) but VMIDs %s have no live "
            "VMRecord of the lab; treating it as partial so it is redeployed "
            "with records",
            deployment_group_name, owning_identifier, len(existing),
            backend_name, sorted(untracked + leftovers))
    return ('partial', existing)


def _any_in_use(guests):
    """True when a live record of a launched lab tracks one of `guests`, as
    opposed to a failed deploy's cleanup row, or nothing."""
    records = VMRecord.query.filter(
        VMRecord.vmid.in_([vm['vmid'] for vm in guests]),
        VMRecord.destroyed == False,  # noqa: E712
    ).all()
    return bool(records) and not _only_failed_deploy_leftovers(records)


def _machine_config(template_config, backend_name):
    """(recorded config, create spec) of a catalog machine on one backend."""
    block = backend_block(template_config, backend_name)
    if backend_name == BACKEND_PROXMOX:
        config = extract_template_config(block)
        return config, config
    # Name, entry point and the recorded sizes are catalog-level; the
    # provider's machine spec is the backend's own block.
    return (dict(extract_template_config(template_config), storage=block['disk_gb']),
            block)


def _machine_needs(templates, backend_name):
    """What each machine asks of admission, in template order."""
    configs = [_machine_config(template, backend_name)[0] for template in templates]
    return [MachineNeed(memory_mb=config['memory'], cores=config['cores'],
                        locations=tuple(config['template_locations'] or ())
                        if backend_name == BACKEND_PROXMOX else ())
            for config in configs]


def create_single_vm_task(vm_index, template_config, assigned_vmid, student_name,
                          location, user_entry_vlan, user_internal_vlan,
                          expiration_time, node_semaphores, owner_group_id=None,
                          koth_game_id=None, flask_app=None,
                          vmid_reservation_id=None, backend_name=BACKEND_PROXMOX,
                          lab_plan=None, defer_start=False, reservation_id=None,
                          owner_facts=None, progress=NO_PROGRESS):
    """Create one admitted VM on `backend_name` at `location`.

    `reservation_id` is this machine's admission lease; the caller owns it
    (vm_provisioning.BundleAdmission) and the create fails once it lapsed.
    `node_semaphores` are Proxmox's per-node clone limits (None for a cloud
    bundle). `owner_facts` (the owner arguments of _survivor_entry) let the
    launch be claimed before it is sent. Every result names its backend and
    deployment so finalization can clean up through them.
    """
    config = {}
    spec = None
    vm_name = None
    # The machines of an ordered lab share one step until they are started.
    step = (('create_all',) if defer_start
            else ('create', str(machine_name(template_config, backend_name))))
    progress.begin(*step)
    # (vmid, node) of a Proxmox guest this task may have created.
    claimed = None
    identity = {
        '_backend': backend_name,
        'deployment_id': vmid_reservation_id,
    }
    if lab_plan is not None and lab_plan.host is not None:
        # On failure results too: a guest cleanup cannot delete keeps it.
        identity['lab_address'] = lab_network.lab_address(lab_plan.internal_tag, lab_plan.host)
    try:
        config, template = _machine_config(template_config, backend_name)
        if koth_game_id is not None:
            vm_name = build_koth_vm_name(koth_game_id, config['name'])
        elif owner_group_id is not None:
            vm_name = build_group_vm_name(student_name, config['name'])
        else:
            vm_name = build_vm_name(student_name, config['name'])

        if flask_app is None:
            raise RuntimeError(
                'VM creation requires an app context for admission control')
        backend = get_backend(backend_name)
        spec = VMSpec(
            vmid=assigned_vmid, vm_name=vm_name, display_name=config['name'],
            backend=backend_name, template=template,
            memory_mb=config['memory'], cores=config['cores'],
            storage_gb=config['storage'],
            is_entry_point=config['is_entry_point'],
            entry_slot=user_entry_vlan if config['is_entry_point'] else None,
            internal_slot=user_internal_vlan,
            expires_at=expiration_time,
            deployment_id=vmid_reservation_id,
            owner=student_name,
            lab_nic=LabNic(lab_plan) if lab_plan is not None else None,
            defer_start=defer_start,
        )

        def heartbeat():
            if not backend.renew_admission(reservation_id):
                raise RuntimeError('Admission reservation expired')

        create_options = None
        connection = nullcontext()
        if backend_name == BACKEND_PROXMOX:
            def on_claim(vmid, node):
                nonlocal claimed
                claimed = None if vmid is None else (vmid, node)

            create_options = {'clone_semaphores': node_semaphores,
                              'on_claim': on_claim}
            # One connection for this task, as it always opened.
            connection = backend.session()
        claim = None
        if owner_facts is not None:
            on_proxmox = backend_name == BACKEND_PROXMOX
            claim = _survivor_entry({
                **identity, 'vmid': assigned_vmid, 'vm_name': vm_name,
                'vm_type': config['type'] if on_proxmox else backend_name,
                'node': location if on_proxmox else backend_name,
                'vm_display_name': config['name'],
                'memory': config['memory'], 'cores': config['cores'],
                'storage': config['storage'], 'is_entry_point': config['is_entry_point'],
                'network_slot': spec.network_slot}, **owner_facts)

        # ThreadPoolExecutor workers do not inherit Flask's app context. The
        # collision retry's allocation and distributed router and slot locks
        # need it.
        with flask_app.app_context(), connection:
            launched = vm_provisioning.create_vm(
                spec, location=location, heartbeat=heartbeat,
                create_options=create_options, claim=claim, progress=progress)

        result = {
            'success': True,
            'vm_index': vm_index,
            'vmid': launched.vmid,
            'vm_name': vm_name,
            'vm_display_name': config['name'],
            'vm_type': launched.vm_type,
            'node': launched.location,
            'memory': config['memory'],
            'cores': config['cores'],
            'storage': config['storage'],
            'is_entry_point': config['is_entry_point'],
            'provider_id': launched.provider_id,
            'network_slot': launched.network_slot,
            **identity,
        }
        if lab_plan is not None:
            # The internal NIC's MAC, from the VMID the clone ended up with.
            result['lab_mac'] = lab_network.internal_mac(lab_plan, launched.vmid)
        progress.done(*step, started=launched.started)
        return result
    except Exception as e:
        logger.error(f"Error creating VM {config.get('name', vm_index)}: {e}")
        progress.fail(*step, error=e)
        result = {
            'success': False,
            'error': str(e),
            'reason': lab_jobs.classify(e),
            'template_name': config.get('name', f'vm{vm_index}'),
            'vm_index': vm_index,
            'provider_id': None,
            'network_slot': spec.network_slot if spec is not None else None,
            **identity,
        }
        if claimed is not None and config and vm_name:
            claimed_vmid, claimed_node = claimed
            result.update({
                'vmid': claimed_vmid,
                'vm_name': vm_name,
                'vm_display_name': config['name'],
                'vm_type': config['type'],
                'node': claimed_node,
                'memory': config['memory'],
                'cores': config['cores'],
                'storage': config['storage'],
                'is_entry_point': config['is_entry_point'],
            })
        elif backend_name != BACKEND_PROXMOX and spec is not None:
            # The bundle's VMID reservation makes this VMID ours alone, so
            # a cloud instance carrying it and this deployment can only be
            # this create's, even when create() raised after the launch, so
            # it is never left billing where no path can find it.
            # Cleanup inspects it; the cloud sweep supplies the
            # provider id and zone when the instance exists.
            result.update({
                'vmid': spec.vmid,
                'vm_name': vm_name,
                'vm_display_name': config['name'],
                'vm_type': backend_name,
                'node': backend_name,
                'memory': config['memory'],
                'cores': config['cores'],
                'storage': config['storage'],
                'is_entry_point': config['is_entry_point'],
            })
        return result


def _survivor_entry(vm_info, *, deployment_group_name, owning_identifier, user_id,
                    owner_group_id, koth_game_id, staff_managed):
    """The cleanup record of a guest a failed deploy may have left: enough
    identity for the expiry daemon to find it again through its own backend
    after a restart."""
    return {
        'vmid': vm_info['vmid'],
        'node': vm_info['node'],
        'vm_name': vm_info['vm_name'],
        'vm_type': vm_info['vm_type'],
        'template_name': (f"{FAILED_DEPLOY_MARKER}/{deployment_group_name}/"
                          f"{vm_info.get('vm_display_name', 'unknown')}"),
        'student_name': owning_identifier,
        'created_by_user_id': user_id,
        'owner_group_id': owner_group_id,
        'koth_game_id': koth_game_id,
        # A staff lab's leftover stays out of its members' reach too.
        'staff_managed': bool(staff_managed),
        'memory': vm_info.get('memory'),
        'cores': vm_info.get('cores'),
        'storage': vm_info.get('storage'),
        'is_entry_point': bool(vm_info.get('is_entry_point', False)),
        'backend': _entry_backend(vm_info),
        'provider_id': vm_info.get('provider_id'),
        'deployment_id': vm_info.get('deployment_id'),
        'network_slot': vm_info.get('network_slot'),
        # The fixed address the guest may still hold blocks it for others.
        **({'lab_address': vm_info['lab_address']} if vm_info.get('lab_address') else {}),
    }


def _persist_failed_deploy_leftovers(
        vm_results, destroyed_vmids, *, deployment_group_name,
        owning_identifier, user_id, owner_group_id=None, koth_game_id=None,
        staff_managed=False, deployment_id=None):
    """Commit promptly-expiring records for every uncertain cleanup result.

    If the database refuses the commit, the survivors go to the durable
    fallback file (app/untracked_survivors.py) for import once it is back,
    and LeftoversTrackedInFile propagates (the database error itself when
    the file refused them too), so their admission reservations stay held.
    """
    survivors = []
    seen_vmids = set()
    for vm_info in vm_results:
        vmid = vm_info.get('vmid')
        if (vmid is None or vmid in destroyed_vmids or vmid in seen_vmids
                or not vm_info.get('node')
                or not vm_info.get('vm_type')):
            continue
        seen_vmids.add(vmid)
        survivors.append(vm_info)

    if not survivors:
        return []

    entries = [_survivor_entry(
        vm_info, deployment_group_name=deployment_group_name,
        owning_identifier=owning_identifier, user_id=user_id,
        owner_group_id=owner_group_id, koth_game_id=koth_game_id,
        staff_managed=staff_managed) for vm_info in survivors]
    retry_at = datetime.now() - timedelta(seconds=1)
    # A live row of another deployment already tracks its guest; rewriting
    # it would hand that guest this deploy's owner, lab and staff bit.
    foreign = set()
    try:
        for entry in entries:
            record = VMRecord.query.filter_by(vmid=entry['vmid']).first()
            if (record is not None and not record.destroyed
                    and (deployment_id is None
                         or record.deployment_id != deployment_id)):
                logger.error(
                    "Failed-deploy survivor VM %s is tracked by another "
                    "deployment's record; leaving that record untouched",
                    entry['vmid'])
                foreign.add(entry['vmid'])
                continue
            track_survivor(entry, retry_at, record=record)
        db.session.commit()
    except Exception as error:
        db.session.rollback()
        logger.exception(
            "Could not commit cleanup tracking for surviving VMIDs %s; "
            "their admission reservations remain held",
            sorted(seen_vmids),
        )
        try:
            path = record_untracked_survivors(
                [entry for entry in entries if entry['vmid'] not in foreign],
                reason=f"tracking commit failed ({type(error).__name__})")
        except Exception:
            logger.critical(
                "Surviving VMIDs %s are UNTRACKED: neither the database nor "
                "the fallback file took them. Only the orphan reaper, after "
                "the guests' Expires: time plus grace, will remove them.",
                sorted(seen_vmids), exc_info=True)
        else:
            logger.error(
                "Recorded surviving VMIDs %s in %s; they are imported for "
                "immediate expiry once the database answers",
                sorted(seen_vmids), path)
            raise LeftoversTrackedInFile(error) from error
        raise
    return survivors


def _finalize_failed_deployment(
        vm_results, *, admission,
        deployment_group_name, owning_identifier, user_id,
        owner_group_id=None, koth_game_id=None, backend_name=BACKEND_PROXMOX,
        staff_managed=False):
    """Clean a failed deployment and transfer survivors into VMRecords. Returns
    (destroyed VMIDs, VMIDs that are not confirmed gone); each of those has a
    cleanup record or keeps its launch claim.

    `admission` keeps renewing until every guest is gone or tracked, and only
    then frees the capacity; when this raises, its leases stay held.
    """
    deployment_id = admission.deployment_id
    on_proxmox = backend_name == BACKEND_PROXMOX
    attempted_vms = list(vm_results)
    admission.renew()
    if on_proxmox:
        # What is proven to be this deployment's gets its cleanup record here.
        launch_claims.settle_now(deployment_id=deployment_id)
    try:
        destroyed = _cleanup_with_sweep(
            vm_results,
            attempted_vms=attempted_vms,
            backend_name=backend_name,
            deployment_id=deployment_id,
        )
    except Exception:
        destroyed = set()
        logger.exception(
            "Failed-deploy cleanup aborted; tracking every known guest "
            "for immediate expiry retry")
    _mark_cleaned_records_destroyed(destroyed)
    survivors = _persist_failed_deploy_leftovers(
        attempted_vms,
        # A Proxmox machine with an open claim is not proven to be ours, or not
        # to be gone: the claim stands for it.
        destroyed | (_claimed_by(deployment_id) if on_proxmox else set()),
        deployment_group_name=deployment_group_name,
        owning_identifier=owning_identifier,
        user_id=user_id,
        owner_group_id=owner_group_id,
        koth_game_id=koth_game_id,
        staff_managed=staff_managed,
        deployment_id=deployment_id,
    )
    if not on_proxmox:
        launch_claims.settle_now(deployment_id=deployment_id)
    left = {vm['vmid'] for vm in survivors} | _claimed_by(deployment_id)
    if not on_proxmox and not left:
        # Every launched instance is confirmed gone, so nothing uses the
        # deployment's network. With a survivor or an unsettled launch it
        # stays until that is retired, or for the sweeper.
        try:
            db.session.rollback()
            get_backend(backend_name).cleanup_deployment(deployment_id)
        except Exception:
            logger.exception("Could not clean up deployment %s of %s; the "
                             "sweeper will retry", deployment_id,
                             backend_name)
    admission.release_admissions()
    if not on_proxmox:
        # Slot networks carry no deployment id, so only this release keeps a
        # failed deploy from leaking its subnet. After the
        # bundle's own admissions are gone, which would otherwise hold it.
        for slot in sorted({vm['network_slot'] for vm in vm_results
                            if vm.get('network_slot') is not None}):
            vm_provisioning.release_slot_if_unused(backend_name, slot)
    return destroyed, sorted(left)


def _claimed_by(deployment_id):
    try:
        return launch_claims.vmids_of(deployment_id)
    except SQLAlchemyError:
        logger.exception("The launch claims of deployment %s cannot be read", deployment_id)
        return set()


class LeftoversTrackedInFile(Exception):
    """The database refused a failed deploy's cleanup tracking and the
    survivors went to the durable fallback file instead: they are tracked,
    so the deployment's VMID lease may go. `original` is the database
    error."""

    def __init__(self, original):
        super().__init__('cleanup tracking went to the fallback file')
        self.original = original


class DeployFailed(Exception):
    """Raised by deploy_bundle when one or more VMs failed to clone.

    By the time this is raised, every partially-created VM is either
    confirmed deleted or committed as a promptly-expiring cleanup record;
    the message lists which templates failed and why. `reason` is what the
    people who launched it read, one of lab_jobs.REASONS.
    """

    def __init__(self, message, reason='error'):
        super().__init__(message)
        self.reason = reason


class CommitUnknown(DeployFailed):
    """The machines run, and nobody can say whether their records were
    committed. Nothing was removed."""

    def __init__(self):
        super().__init__(LAB_COMMIT_UNKNOWN, 'not_recorded')


class BundleRefused(DeployFailed):
    """Admission turned the deployment away: nothing was created. `refusal`
    is the backend's AdmissionRefused."""

    def __init__(self, refusal, machines):
        super().__init__(f"failed to create {machines}/{machines} VM(s) "
                         f"({refusal}); nothing was created")
        self.refusal = refusal


class LabAddressInUse(DeployFailed):
    """A fixed lab address of this deploy is held on its network; nothing
    was reserved or created."""


LAB_ADDRESS_TAKEN = 'Another lab on this network already uses {address}; destroy it first'
LAB_ADDRESS_CLEANUP = ('A machine from an earlier failed deploy is still being cleaned up; '
                       'try again in a few minutes')


LAB_ADDRESS_UNRESOLVED = ('A machine from an earlier failed deploy may still use {address}; '
                          'an administrator must check it first')
LAB_ADDRESS_UNREADABLE = ('A failed deploy left a machine whose record cannot be read, so it may use any '
                          'fixed address and no lab with fixed addresses can start. An administrator '
                          'must check the lines in the .corrupt file beside the failed-deploy survivor '
                          'file and delete those of machines that are gone')
LAB_ADDRESS_UNKNOWN = ('The failed-deploy survivor files cannot be read, so this lab\'s '
                       'addresses cannot be checked; nothing was changed')
LAB_NETWORK_BUSY = ('Another deploy on this lab network is in progress; '
                    'try again when it finishes')


LAUNCH_UNSETTLED = ('A machine from an earlier try may still have been started, so nothing was '
                    'changed. The portal finds out by itself, which can take up to 30 minutes. '
                    'Then you can launch again.')


def _unsettled_launch_refusal(launches, lab=None):
    """Refuse while one of the owner's unsettled `launches` (of `lab` only, when
    given) may have started a machine nobody knows of: another try could start
    a second one."""
    if any(lab is None or _record_of_lab(name, lab) for name in launches):
        return jsonify({'success': False, 'error': LAUNCH_UNSETTLED}), 409
    return None


def _only_failed_deploy_leftovers(records):
    """True when every one of `records` (at least one) is the cleanup row of
    an earlier failed deploy. The expiry pass removes those on its own, so the
    owner is told to wait, not to destroy a deployment they cannot see."""
    return bool(records) and all(
        (record.template_name or '').startswith(FAILED_DEPLOY_MARKER + '/')
        for record in records)


def _lab_address_refusal(addresses):
    """None, or why one of `addresses` cannot be used now: (for staff, one of
    lab_jobs.REASONS). A live record holds an address (a failed deploy's
    cleanup row too), and so does a survivor entry not yet imported or a
    launch nobody confirmed. The address string encodes its VLAN.

    Recovery moves a survivor from the pending files into a cleanup row, so
    the files are read first and the records after, on a transaction of
    their own: on MySQL the caller's may hold a snapshot older than the
    row recovery committed after the files were read.
    """
    if not addresses:
        return None
    try:
        pending = _unrecorded_guests()
        unparsed, unknown = unparsed_lab_addresses()
    except OSError:
        logger.exception("Could not read the failed-deploy survivor files")
        return LAB_ADDRESS_UNKNOWN, 'tell_staff'
    if unparsed & addresses:
        return LAB_ADDRESS_UNRESOLVED.format(address=min(unparsed & addresses)), 'tell_staff'
    if unknown:
        return LAB_ADDRESS_UNREADABLE, 'tell_staff'
    table = VMRecord.__table__
    with db.engine.connect() as connection:
        held = connection.execute(
            select(table.c.lab_address, table.c.template_name, table.c.replaced_at)
            .where(table.c.destroyed.is_(False), table.c.lab_address.in_(sorted(addresses)))
            .order_by(table.c.vmid)).all()
    for address, template_name, replaced_at in held:
        if (replaced_at is None
                and not (template_name or '').startswith(FAILED_DEPLOY_MARKER + '/')):
            return LAB_ADDRESS_TAKEN.format(address=address), 'address_taken'
    if held or any(entry.get('lab_address') in addresses for entry in pending):
        return LAB_ADDRESS_CLEANUP, 'in_the_way'
    return None


def _start_ordered_lab(created_vms, lease_check, progress=NO_PROGRESS):
    """Start every machine wave by wave, each a confirmed start, the next wave
    only once the machines it waits for pass their checks. The order and the
    checks come from the results' start_wave and ready_check, the same facts
    the records keep. `lease_check` raises StartOrderFailed(reason 'lease')
    once a reservation lapsed, so the deploy ends in cleanup instead of
    committing machines whose place another deploy may already hold."""
    backend = get_backend(BACKEND_PROXMOX)
    by_name = {vm['vm_display_name']: vm for vm in created_vms}
    members = [lab_order.OrderMember(
        name=vm['vm_display_name'], wave=vm['start_wave'],
        ready=ReadyCheck.decode(vm['ready_check']) if vm.get('ready_check') else None)
        for vm in sorted(created_vms, key=lambda vm: vm['vm_index'])]

    def start(member, stage_deadline):
        vm = by_name[member.name]
        progress.begin('start', member.name)
        ref = VMRef(vmid=vm['vmid'], vm_name=vm['vm_name'], vm_type=vm['vm_type'],
                    location=vm['node'], backend=BACKEND_PROXMOX,
                    deployment_id=vm.get('deployment_id'))
        try:
            backend.start_new(ref, deadline=stage_deadline, heartbeat=lease_check)
        except StartOrderFailed as error:
            if error.reason == 'lease':
                raise
            raise StartOrderFailed(member.name, error.reason) from None
        progress.done('start', member.name)

    def wait(member, deadline):
        vm = by_name[member.name]
        progress.begin('ready', member.name)
        result = wait_ready(member.ready, machine=member.name, connect=backend.connect,
                            node=vm['node'], vmid=vm['vmid'], address=vm.get('lab_address'),
                            lab_mac=vm.get('lab_mac'), deadline=deadline,
                            keeper_check=lease_check)
        if result.ok:
            progress.done('ready', member.name)
        return result

    lab_order.start_in_order(members, start=start, wait_ready=wait, keeper_check=lease_check)
    lease_check()


def _lab_bundle_plans(templates, *, lab_dns, internal_vlan, entry_vlan):
    """The NIC plan of each machine (None for a lab without address or dns)."""
    lab = {'templates': templates, 'dns': lab_dns}
    if not lab_network.uses_lab_network(lab):
        return [None] * len(templates)
    dns_host = lab_network.dns_host_of(templates, lab_dns)
    return [lab_network.nic_plan(template, lab_dns_host=dns_host, internal_vlan=internal_vlan,
                                 entry_vlan=entry_vlan)
            for template in templates]


def _lab_record_facts(templates):
    """(start_wave, ready_check) per machine, from the catalog at deploy time."""
    waves = lab_order.plan_start_order(templates)
    if waves is None:
        return [(None, None)] * len(templates)
    named = set(lab_order.named_machines(templates))
    facts = []
    for template in templates:
        block = lab_order.machine_block(template)
        name = lab_order.machine_label(block)
        ready = None
        if name in named:
            check, _errors = parse_ready(block['ready'])
            ready = check.encode()
        facts.append((waves[name], ready))
    return facts


def deploy_bundle(*, deployment_group_name, templates, owning_identifier,
                  entry_vlan, internal_vlan, uptime_minutes, user_id,
                  load_balancing_config=None, owner_group_id=None,
                  koth_game_id=None, backend_name=BACKEND_PROXMOX,
                  staff_managed=False, lab_dns=None, tier=None, skipped=(),
                  replaces=(), progress=NO_PROGRESS):
    """Parallel-create a bundle of templates and persist VMRecord rows.

    This is the same orchestration the /create handler uses (admission,
    per-node ZFS clone semaphores, ThreadPoolExecutor across templates,
    cleanup on partial failure). KOTH calls this so its VMs go through the
    exact same code path as a regular group-mode lab.

    Parameters:
        deployment_group_name: stored in VMRecord.template_name as
            "<deployment_group_name>/<template_display_name>".
        templates: catalog machine entries from templates.yaml; each is
            resolved to `backend_name`'s block.
        owning_identifier: stored in VMRecord.student_name. For student
            deploys, this is the student login_id; for group deploys, the
            group slug; for KOTH, the game id stringified or 'koth'.
        entry_vlan / internal_vlan: per-deployment VLAN tags (a cloud
            backend's network slots).
        uptime_minutes: initial expiration window.
        user_id: created_by_user_id on the VMRecord (the admin/student
            who clicked deploy).
        load_balancing_config: deployment_group's load_balancing dict.
        owner_group_id: set for group-mode deploys (drives the group-naming
            path in create_single_vm_task and the FK on VMRecord).
        koth_game_id: set for KOTH deploys. Mutually exclusive with
            owner_group_id from a naming standpoint (koth wins).
        backend_name: the backend every machine of the bundle runs on.
        staff_managed: written onto every VMRecord, failed-deploy leftovers
            included; True for a staff deploy of an admin_only group.
        lab_dns: the group's `dns` key, the machine every machine of the
            lab uses as its DNS server (app/lab_network.py).
        tier: the deploy_order tier (app.deploy_order.Tier) being tried, whose
            thresholds admission applies; None for a lab without an order.
        skipped: the tiers passed over before it, for the event log.
        replaces: the owner's machines on a backend that is down, as
            MachineIdentity, which this deployment replaces: marked in the same
            commit, so a failed deployment leaves them as they were.
        progress: told of each step (lab_jobs.Progress). A game has none.

    Returns: list[VMRecord] in the same order the templates were submitted
    (insertion order preserved by collecting via a dict, not as_completed).

    Raises: DeployFailed on any template clone failure (already cleaned up),
    or before anything is reserved when the lab's keys are refused here
    (LabAddressInUse when one of its fixed addresses is held). BundleRefused
    alone means that no create was sent to the backend.
    """
    # Every caller, KOTH included, gets the catalog rules with its real context.
    lab = {'display_name': deployment_group_name, 'templates': templates}
    if lab_dns is not None:
        lab['dns'] = lab_dns
    lab_errors = lab_catalog_errors(lab, backend=backend_name, koth=koth_game_id is not None)
    if lab_errors:
        raise DeployFailed('; '.join(lab_errors), 'tell_staff')
    lab_plans = [None] * len(templates)
    lab_addresses = set()
    uses_lab_network = lab_network.uses_lab_network(lab)
    if uses_lab_network:
        refusal = (lab_network.activation_error()
                   or lab_network.internal_vlan_error(internal_vlan))
        if refusal:
            raise DeployFailed(refusal, 'tell_staff')
        lab_plans = _lab_bundle_plans(templates, lab_dns=lab_dns,
                                      internal_vlan=internal_vlan, entry_vlan=entry_vlan)
        lab_addresses = {lab_network.lab_address(internal_vlan, plan.host)
                         for plan in lab_plans if plan is not None and plan.host is not None}
    # Deploys claiming fixed addresses on one network run one at a time, from
    # the address check through their record commit or cleanup tracking: the
    # owner's deploy lock does not cover another owner moved onto the same
    # network. Process-local like that lock (the portal runs one worker),
    # taken after it and never waited for, so two deploys cannot deadlock.
    network_lock = None
    if lab_addresses:
        network_lock = _acquire_deploy_lock(f"lab-network/{internal_vlan}")
        if network_lock is None:
            raise LabAddressInUse(LAB_NETWORK_BUSY, 'network_busy')
    try:
        refusal = _lab_address_refusal(lab_addresses)
        if refusal:
            raise LabAddressInUse(*refusal)
        return _create_and_commit_bundle(
            deployment_group_name=deployment_group_name, templates=templates,
            owning_identifier=owning_identifier, entry_vlan=entry_vlan,
            internal_vlan=internal_vlan, uptime_minutes=uptime_minutes, user_id=user_id,
            load_balancing_config=load_balancing_config, owner_group_id=owner_group_id,
            koth_game_id=koth_game_id, backend_name=backend_name,
            staff_managed=staff_managed, lab_plans=lab_plans,
            uses_lab_network=uses_lab_network, tier=tier, skipped=skipped,
            replaces=replaces, progress=progress)
    finally:
        if network_lock is not None:
            network_lock.release()


LAB_START_FAILED = 'the lab could not be started'
LAB_RECORDS_FAILED = "the lab's machines were created but could not be recorded"
LAB_LEFTOVERS_IN_FILE = ('the machines that could not be removed are recorded for '
                         'cleanup once the database answers')
LAB_LEFTOVERS_UNTRACKED = ('the machines that could not be removed could not be recorded '
                           'for cleanup; an administrator must remove them')


def _create_and_commit_bundle(*, deployment_group_name, templates, owning_identifier,
                              entry_vlan, internal_vlan, uptime_minutes, user_id,
                              load_balancing_config, owner_group_id, koth_game_id,
                              backend_name, staff_managed, lab_plans, uses_lab_network,
                              tier, skipped, replaces, progress):
    """deploy_bundle once its checks passed: admit every machine or none,
    reserve VMIDs, create, start an ordered lab in waves, commit the records,
    or clean up."""
    get_backend(backend_name)  # refuse a disabled backend first
    try:
        needs = _machine_needs(templates, backend_name)
    except TemplateConfigError as error:
        raise DeployFailed(str(error), 'tell_staff') from None
    if tier is None:
        progress.begin('reserve')
    # Whenever Proxmox is enabled the allocator must see its inventory, even
    # for a cloud bundle: VMIDs are one namespace, and a manually created
    # Proxmox guest must not share one with a cloud VM. A cloud-only portal
    # has no cluster to read. A cloud tier of a deploy_order does not wait for
    # a Proxmox that is down: the stored high-water mark and every record still
    # bound the block, and a guest made by hand since the last allocation that
    # takes the same number is on another backend, where no path confuses them.
    inventory = None
    if BACKEND_PROXMOX in enabled_backends() and (
            tier is None or backend_name == BACKEND_PROXMOX
            or backend_health.check(BACKEND_PROXMOX).state == backend_health.UP):
        inventory = get_backend(BACKEND_PROXMOX)
    # One connection for the inventory, the admission and the allocation.
    with ExitStack() as session:
        proxmox = None
        if inventory is not None:
            try:
                session.enter_context(vm_provisioning.provider_session(inventory))
                proxmox = inventory.connect()
            except Exception as error:
                if tier is None:
                    raise
                if backend_name == BACKEND_PROXMOX:
                    raise _before_create(error, len(templates)) from None
                # As when Proxmox was already known to be down; see above.
                logger.warning("Allocating VMIDs without the Proxmox inventory: %s",
                               staff_reason(error))
                if gave_no_answer(error):
                    backend_health.report_unreachable(BACKEND_PROXMOX, staff_reason(error))
        try:
            admission = vm_provisioning.BundleAdmission.open(
                backend_name, needs, deployment_id=uuid4().hex,
                load_balancing_config=load_balancing_config,
                limits=tier.limits if tier is not None else NO_LIMITS)
        except AdmissionRefused as refusal:
            raise BundleRefused(refusal, len(templates)) from None
        # Only now it is known that this tier of an order takes the lab.
        progress.begin('reserve')
        try:
            try:
                base_vmid = get_next_available_vmid(
                    proxmox,
                    count=len(templates),
                    reservation_id=admission.deployment_id,
                )
            except Exception as error:
                if (tier is None or backend_name == BACKEND_PROXMOX
                        or not gave_no_answer(error)):
                    raise
                # Proxmox went away since its last check; see above.
                backend_health.report_unreachable(BACKEND_PROXMOX, staff_reason(error))
                base_vmid = get_next_available_vmid(
                    None, count=len(templates), reservation_id=admission.deployment_id)
            admission.hold_vmids()
            node_semaphores = None
            if backend_name == BACKEND_PROXMOX:
                node_semaphores = get_node_clone_semaphores(
                    n['node'] for n in proxmox.nodes.get())
            progress.done('reserve')
        except BaseException as error:
            admission.close()
            if tier is not None and isinstance(error, Exception):
                raise _before_create(error, len(templates)) from None
            raise
    try:
        with launch_claims.attempt(admission.deployment_id):
            return _create_admitted_bundle(
                admission=admission, base_vmid=base_vmid, node_semaphores=node_semaphores,
                deployment_group_name=deployment_group_name, templates=templates,
                owning_identifier=owning_identifier, entry_vlan=entry_vlan,
                internal_vlan=internal_vlan, uptime_minutes=uptime_minutes, user_id=user_id,
                owner_group_id=owner_group_id, koth_game_id=koth_game_id,
                backend_name=backend_name, staff_managed=staff_managed, lab_plans=lab_plans,
                uses_lab_network=uses_lab_network, tier=tier, skipped=skipped,
                replaces=replaces, progress=progress)
    finally:
        admission.close()


LAB_COMMIT_UNKNOWN = ('the lab was created, but the database did not confirm its records; nothing '
                      'was removed. Check My Labs in a few minutes')


def _commit_outcome(deployment_id, machines):
    """What became of a commit that raised: True when the deployment's records
    are there, False when they are not, None when nobody can say. The lost
    answer may have been a success."""
    table = VMRecord.__table__
    for attempt in range(3):
        if attempt:
            time.sleep(1)
        try:
            with db.engine.begin() as connection:
                # Locking: a commit the server is still working on is waited
                # for instead of being read as absent.
                found = connection.execute(
                    select(table.c.vmid).where(table.c.deployment_id == deployment_id)
                    .with_for_update()).all()
            if len(found) in (0, machines):
                return bool(found)
        except Exception:
            logger.exception("Could not read back deployment %s", deployment_id)
    return None


def _create_admitted_bundle(*, admission, base_vmid, node_semaphores,
                            deployment_group_name, templates, owning_identifier,
                            entry_vlan, internal_vlan, uptime_minutes, user_id,
                            owner_group_id, koth_game_id, backend_name,
                            staff_managed, lab_plans, uses_lab_network,
                            tier, skipped, replaces, progress):
    """Create, start and record an admitted deployment, or clean it up.
    `admission` holds its leases throughout; the caller closes it."""
    lab_facts = _lab_record_facts(templates)
    # Machines of an ordered lab are cloned stopped and started in waves.
    ordered = any(wave is not None for wave, _ready in lab_facts)
    # A failure of a lab using these keys reports fixed text: database and
    # provider errors carry SQL parameters such as its fixed addresses.
    fixed_failure_text = uses_lab_network or ordered
    flask_app = current_app._get_current_object()

    def lease_check():
        try:
            admission.check()
        except vm_provisioning.LeaseLost:
            raise StartOrderFailed('', 'lease') from None

    def finalize_failed(vm_results, failure, reason):
        """_finalize_failed_deployment; returns the VMIDs left. With fixed
        failure text, cleanup tracking that only the fallback file took
        releases the VMID lease (the survivors are tracked) and, like
        tracking nobody took, ends in DeployFailed(`failure` + fixed text)."""
        progress.cleanup()
        try:
            _destroyed, left = _finalize_failed_deployment(
                vm_results,
                admission=admission,
                deployment_group_name=deployment_group_name,
                owning_identifier=owning_identifier,
                user_id=user_id,
                owner_group_id=owner_group_id,
                koth_game_id=koth_game_id,
                backend_name=backend_name,
                staff_managed=staff_managed,
            )
        except LeftoversTrackedInFile as tracked:
            if not fixed_failure_text:
                raise tracked.original
            admission.release_vmids()
            raise DeployFailed(f"{failure}; {LAB_LEFTOVERS_IN_FILE}", reason) from None
        except Exception:
            if not fixed_failure_text:
                raise
            raise DeployFailed(f"{failure}; {LAB_LEFTOVERS_UNTRACKED}", reason) from None
        admission.release_vmids()
        if left:
            progress.fail('cleanup', reason='left')
        else:
            progress.done('cleanup')
        return left

    vm_assignments = [
        (idx + 1, template, base_vmid + idx)
        for idx, template in enumerate(templates)
    ]
    too_large = [vmid for (_idx, _template, vmid), plan in zip(vm_assignments, lab_plans)
                 if plan is not None and lab_network.needs_vmid_mac(plan)
                 and not lab_network.vmid_fits(vmid)]
    if too_large:
        raise DeployFailed(f'VMID {too_large[0]} does not fit a lab MAC (24 bits); '
                           'nothing was created', 'tell_staff')
    logger.info(
        f"deploy_bundle: {deployment_group_name} ({len(templates)} VMs) "
        f"on {backend_name}, "
        f"vmids {base_vmid}-{base_vmid + len(templates) - 1}, "
        f"owning={owning_identifier!r} group={owner_group_id} "
        f"koth={koth_game_id}"
    )

    initial_expiration = (
        datetime.now() + timedelta(minutes=uptime_minutes))
    created_vms = []
    failed_vms = []

    owner_facts = dict(
        deployment_group_name=deployment_group_name, owning_identifier=owning_identifier,
        user_id=user_id, owner_group_id=owner_group_id, koth_game_id=koth_game_id,
        staff_managed=staff_managed)
    # Before anything is sent: after a restart nobody else knows which
    # deployment this launch was.
    progress.deployment(admission.deployment_id, backend_name)
    # No transaction stays open while the provider works, which takes minutes.
    db.session.rollback()
    max_workers = min(len(vm_assignments), MAX_CONCURRENT_WORKERS)
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        admission.creating = True
        futures = {}
        for idx, template, vmid in vm_assignments:
            # Only a lab using the keys passes them, so every other
            # deploy calls the task exactly as before.
            lab_options = {}
            if lab_plans[idx - 1] is not None:
                lab_options['lab_plan'] = lab_plans[idx - 1]
            if ordered:
                lab_options['defer_start'] = True
            if progress is not NO_PROGRESS:
                lab_options['progress'] = progress
            try:
                future = executor.submit(
                    create_single_vm_task,
                    idx, template, vmid,
                    owning_identifier, admission.locations[idx - 1],
                    entry_vlan, internal_vlan,
                    initial_expiration, node_semaphores,
                    owner_group_id, koth_game_id, flask_app,
                    admission.deployment_id, backend_name,
                    reservation_id=admission.reservation_ids[idx - 1],
                    owner_facts=owner_facts,
                    **lab_options,
                )
            except Exception as submit_error:
                logger.exception(
                    "Could not submit VM %s for creation", vmid)
                failed_vms.append({
                    'success': False,
                    'error': f'executor submission failed: {submit_error}',
                    'reason': 'error',
                    'template_name': template.get(
                        'name', f'vm{idx}'),
                    'vm_index': idx,
                    '_backend': backend_name,
                    'deployment_id': admission.deployment_id,
                    'provider_id': None,
                    'network_slot': None,
                })
                break
            futures[future] = (idx, template, vmid)
        for future in as_completed(futures):
            result = future.result()
            (created_vms if result['success'] else failed_vms).append(result)

    for result in created_vms + failed_vms:
        start_wave, ready_check = lab_facts[result['vm_index'] - 1]
        if start_wave is not None:
            result['start_wave'] = start_wave
            result['ready_check'] = ready_check

    if failed_vms:
        leftover = finalize_failed(
            created_vms + failed_vms,
            f"failed to create {len(failed_vms)}/{len(vm_assignments)} VM(s)",
            failed_vms[0].get('reason', 'error'))
        details = ", ".join(
            f"{vm['template_name']}: {vm['error']}"
            for vm in failed_vms)
        cleanup_msg = (
            "cleanup of created VMs succeeded" if not leftover
            else f"cleanup retained {len(leftover)} VM(s) for immediate "
                 f"expiry retry (vmids: {leftover})")
        raise DeployFailed(
            f"failed to create {len(failed_vms)}/"
            f"{len(vm_assignments)} VM(s) ({details}); {cleanup_msg}",
            failed_vms[0].get('reason', 'error'))

    if ordered:
        # Wave by wave, under the same leases as the creates. A lapse here is
        # final: nothing is committed on a place that may be someone else's.
        try:
            admission.renew()
            _start_ordered_lab(created_vms, lease_check, progress)
        except Exception as error:
            reason = lab_jobs.classify(error)
            if isinstance(error, StartOrderFailed):
                if error.reason != 'lease':
                    progress.fail('start' if error.reason == 'start' else 'ready',
                                  error.machine, error=error)
                failure = str(error)
                by_name = {vm['vm_display_name']: vm for vm in created_vms}
                logger.error(
                    "deploy_bundle: %s for %r did not start: %s (address %s); "
                    "cleaning up", deployment_group_name, owning_identifier, error,
                    by_name.get(error.machine, {}).get('lab_address'))
            else:
                failure = LAB_START_FAILED
                logger.exception("deploy_bundle: %s for %r did not start; cleaning up",
                                 deployment_group_name, owning_identifier)
            leftover = finalize_failed(created_vms, failure, reason)
            cleanup_msg = (
                "cleanup of created VMs succeeded" if not leftover
                else f"cleanup retained {len(leftover)} VM(s) for immediate "
                     f"expiry retry (vmids: {leftover})")
            raise DeployFailed(f"{failure}; {cleanup_msg}", reason) from None

    # Recompute expiration from now so the countdown reflects when VMs
    # are ready, not when the request was received.
    expiration_time = (
        datetime.now() + timedelta(minutes=uptime_minutes))
    vm_records = []
    committing = False
    progress.begin('record')
    try:
        by_index = {vm['vm_index']: vm for vm in created_vms}
        for idx, template, _vmid in vm_assignments:
            vm_info = by_index[idx]
            rec = log_vm_to_database(
                vm_info, deployment_group_name, owning_identifier,
                expiration_time, user_id, owner_group_id, koth_game_id,
                staff_managed=staff_managed, template=template)
            if tier is not None:
                rec.deploy_tier = tier.number
            vm_records.append(rec)
        if replaces:
            now = datetime.now()
            # expires_at too, so a rollback to a release that does not know
            # replaced_at still destroys them.
            VMRecord.query.filter(
                or_(*(machine.is_live() for machine in replaces)),
            ).update({'replaced_at': now, 'expires_at': now}, synchronize_session=False)
        if skipped:
            deploy_order_log.stage(
                deployment_group_name=deployment_group_name, owner=owning_identifier,
                outcome=deploy_order_log.PLACED, tier=tier, skipped=skipped,
                deployment_id=admission.deployment_id)
        launch_claims.drop_recorded(
            admission.deployment_id, [rec.vmid for rec in vm_records])
        if ordered:
            # The last moment a lost lease can still stop the commit.
            lease_check()
        # Last: from here to the commit this holds the row of the job.
        progress.stage_recorded(db.session)
        committing = True
        db.session.commit()
    except Exception as db_error:
        logger.error(
            "deploy_bundle: DB logging failed; rolling back: %s",
            db_error)
        db.session.rollback()
        committed = (_commit_outcome(admission.deployment_id, len(vm_assignments))
                     if committing else False)
        if committed is None:
            # The records, and the mark on a lab they replace, may exist.
            # Every lease and claim stays, so nothing takes the machines'
            # place, and the expiry pass or the orphan reaper settles them.
            logger.critical(
                "The commit of deployment %s (vmids %s) is unconfirmed; its machines "
                "were left running", admission.deployment_id,
                [vm['vmid'] for vm in created_vms])
            raise CommitUnknown() from None
        if committed:
            logger.warning("Deployment %s committed although the answer was lost",
                           admission.deployment_id)
            vm_records = VMRecord.query.filter_by(
                deployment_id=admission.deployment_id).order_by(VMRecord.vmid).all()
        else:
            if fixed_failure_text:
                failure = (str(db_error) if isinstance(db_error, StartOrderFailed)
                           else LAB_RECORDS_FAILED)
            else:
                failure = f"VMs created in Proxmox but DB logging failed: {db_error}"
            reason = lab_jobs.classify(db_error)
            leftover = finalize_failed(created_vms, failure, reason)
            cleanup_msg = (
                "all VMs have been cleaned up" if not leftover
                else f"cleanup retained {len(leftover)} VM(s) for immediate "
                     f"expiry retry (vmids: {leftover})")
            if fixed_failure_text:
                raise DeployFailed(f"{failure}; {cleanup_msg}", reason) from None
            raise DeployFailed(f"{failure}; {cleanup_msg}", reason)

    progress.done('record')
    admission.stop()
    if admission.lapsed and backend_name != BACKEND_PROXMOX:
        # Live, launched VMs are committed regardless; a lapsed lease
        # only means the idle step may have stopped their router before
        # the commit protected it, so start it again.
        logger.warning(
            "Admission reservation(s) %s lapsed before the %s records "
            "committed; re-ensuring the router", sorted(admission.lapsed),
            backend_name)
        try:
            vm_provisioning.ensure_router_running(backend_name)
        except Exception:
            logger.exception("Could not re-ensure the %s router after "
                             "its admission lapsed", backend_name)
    admission.release_admissions()
    admission.release_vmids()
    return vm_records


def log_vm_to_database(vm_info, deployment_group_name, student_name, expiration_time, user_id,
                       owner_group_id=None, koth_game_id=None, staff_managed=False, *, template):
    """Stage one VMRecord; the bundle orchestrator owns the transaction.

    The backend identity is what lets every later lifecycle path find and
    destroy the guest after a restart. `template` is the machine's entry in
    the catalog of now: what people read about the machine later must not
    change with the catalog.
    """
    # Lazy: lab_view imports app.tasks, which imports the routes.
    from ..lab_view import hides_address
    backend_name = vm_info.get('_backend') or BACKEND_PROXMOX
    vm_record = VMRecord(
        vmid=vm_info['vmid'],
        vm_name=vm_info['vm_name'],
        vm_type=vm_info['vm_type'],
        node=vm_info['node'],
        template_name=f"{deployment_group_name}/{vm_info['vm_display_name']}",
        student_name=student_name,
        memory=vm_info['memory'],
        cores=vm_info['cores'],
        storage=vm_info['storage'],
        ip_address=None,  # Queried live
        created_at=datetime.now(),
        expires_at=expiration_time,
        created_by_user_id=user_id,
        is_entry_point=vm_info.get('is_entry_point', False),
        owner_group_id=owner_group_id,
        koth_game_id=koth_game_id,
        backend=backend_name,
        networks=','.join(networks_of(template, backend_name)),
        address_hidden=hides_address(template),
        catalog_name=str(template.get('name', 'vm')),
        provider_id=vm_info.get('provider_id'),
        deployment_id=vm_info.get('deployment_id'),
        network_slot=vm_info.get('network_slot'),
        staff_managed=bool(staff_managed),
        lab_address=vm_info.get('lab_address'),
        start_wave=vm_info.get('start_wave'),
        ready_check=vm_info.get('ready_check'),
    )
    db.session.add(vm_record)
    return vm_record


# ============================================================================
# Main Route
# ============================================================================

@dataclass(frozen=True)
class _DeployTarget:
    """What one /create puts where, decided and locked before any backend."""
    deployment_group_name: str
    templates: list
    owning_identifier: str
    owner_group_id: Optional[int]
    entry_vlan: Optional[int]
    internal_vlan: Optional[int]
    uptime_minutes: int
    user_id: int
    load_balancing_config: Optional[dict]
    # For a student group; False for a group-mode lab an administrator
    # launches just for themselves.
    group_mode: bool
    staff_managed: bool
    lab_dns: Optional[str]


class _BackendVanished(Exception):
    """A backend stopped answering before any create was sent to it. The
    message says why, for staff."""


class _BackendRefused(Exception):
    """A backend answered, before any create was sent to it, with something an
    operator has to fix. The message says what, for staff."""


def _before_create(error, machines):
    """What a failure before any create means for a deploy_order."""
    detail = staff_reason(error)
    if gave_no_answer(error):
        return _BackendVanished(detail)
    return BundleRefused(AdmissionRefused('No suitable nodes available', detail), machines)


def _clear_the_way(target, backend_name, progress, *, ordered=False) -> Optional[Ended]:
    """Make sure nothing on `backend_name` is in the way of the deploy.
    Returns how the launch ends here, or None to go on. In a deploy_order an
    inventory that cannot be read raises _BackendVanished or _BackendRefused."""
    if target.group_mode and backend_name == BACKEND_PROXMOX:
        # Checked under the lock on the fresh database snapshot; a
        # watchdog or rollback may have closed admission meanwhile.
        refusal = network_protection.deployment_refusal(
            target.entry_vlan, target.internal_vlan)
        if refusal:
            return Ended(FAILED, 'not_protected', refusal)

    # Pre-flight: refuse names another deployment holds (conflict),
    # detect an already-fully-deployed state (idempotent retry —
    # no-op and report success) or a partially-deployed state
    # (orphans from a prior failed deploy — destroy them, then
    # redeploy fresh). Compares by exact VM-name match and acts only
    # on guests the records prove are this lab's or nobody's.
    status, existing = _preflight_deployment_group(
        target.templates,
        owning_identifier=target.owning_identifier,
        deployment_group_name=target.deployment_group_name,
        owner_group_id=target.owner_group_id,
        backend_name=backend_name,
        staff_managed=target.staff_managed, ordered=ordered)

    if status == 'unavailable':
        return Ended(FAILED, 'unreachable', (
            f"Could not check the {backend_name} inventory for machines already using this "
            "lab's names"))

    if status == 'conflict':
        names = ', '.join(sorted(vm.get('name') or str(vm['vmid']) for vm in existing))
        logger.warning(
            "Pre-flight: %s for %r refused; another deployment tracks "
            "%s", target.deployment_group_name, target.owning_identifier, names)
        return Ended(FAILED, 'name_taken', f'Another lab already uses the machine name {names}')

    if status == 'already_deployed':
        logger.info(
            "Deploy no-op: %s for %r is already fully deployed (%d VMs present on %s and "
            "tracked in DB).", target.deployment_group_name, target.owning_identifier,
            len(existing), backend_name)
        return Ended(DONE, launch=launch_key(VMRecord.query.filter_by(
            vmid=existing[0]['vmid'], destroyed=False).one()))

    if status == 'partial' and _any_in_use(existing):
        # Only an administrator's own copy gets here: every other launch beside
        # a live lab of its owner was refused before the job began.
        names = ', '.join(sorted(vm['name'] for vm in existing))
        return Ended(FAILED, 'copy_incomplete', f'Still there: {names}')

    if status == 'partial':
        logger.warning(
            "Pre-flight: %s for %r is partial (%d/%d VMs present) — destroying stragglers "
            "before redeploy.", target.deployment_group_name, target.owning_identifier,
            len(existing), len(target.templates))
        progress.extra('clear')
        taken = []
        cleaned = cleanup_vms([
            {'vmid': vm['vmid'], 'node': vm['node'],
             'vm_type': vm['vm_type'],
             'vm_name': vm.get('name'),
             'backend': backend_name,
             'provider_id': vm.get('provider_id'),
             'network_slot': vm.get('network_slot'),
             'deployment_id': vm.get('deployment_id')}
            for vm in existing],
            # Checked again under each guest's lifecycle lock: a
            # record another deploy committed since the pre-flight
            # makes the guest that deploy's.
            owns=_deployment_owner(
                deployment_group_name=target.deployment_group_name,
                owning_identifier=target.owning_identifier,
                owner_group_id=target.owner_group_id,
                backend_name=backend_name,
                staff_managed=target.staff_managed),
            conflicts=taken)
        failed = [vm for vm in existing if vm['vmid'] not in cleaned]
        _mark_cleaned_records_destroyed(cleaned)
        if taken:
            names = ', '.join(sorted(vm.get('vm_name') or str(vm['vmid']) for vm in taken))
            progress.fail('clear', reason='name_taken')
            return Ended(FAILED, 'name_taken', (
                f'Another lab already uses the machine name {names}; it was left untouched'))
        if failed:
            names = ', '.join(vm.get('name') or str(vm['vmid']) for vm in failed)
            progress.fail('clear', reason='in_the_way')
            return Ended(FAILED, 'in_the_way', (
                f'{len(failed)} VM(s) of an earlier try could not be destroyed (likely locked '
                f'or stuck): {names}'))
        progress.done('clear')
    return None


def _bundle_arguments(target, backend_name):
    return dict(
        deployment_group_name=target.deployment_group_name,
        templates=target.templates,
        owning_identifier=target.owning_identifier,
        entry_vlan=target.entry_vlan,
        internal_vlan=target.internal_vlan,
        uptime_minutes=target.uptime_minutes,
        user_id=target.user_id,
        load_balancing_config=target.load_balancing_config,
        owner_group_id=target.owner_group_id,
        backend_name=backend_name,
        staff_managed=target.staff_managed,
        lab_dns=target.lab_dns,
    )


def _deploy_on(target, backend_name, progress) -> Ended:
    """Deploy on the one backend a lab without a deploy_order runs on."""
    ended = _clear_the_way(target, backend_name, progress)
    if ended is not None:
        return ended
    deploy_bundle(**_bundle_arguments(target, backend_name), progress=progress)
    return Ended(DONE)


# How old the word that a replaced lab is still out of reach may be.
REPLACEMENT_CHECK_SECONDS = 2


def _deploy_in_order(target, order, replaces, progress) -> Ended:
    """Deploy on the first tier that answers and has room.

    A tier is passed over only before any create was sent to it: when it is
    verifiably full, or, unless on_unavailable is stop, when it gives no
    usable answer. Anything an operator has to fix ends the search, because
    going on would hide it and may cost money, and so does a create that
    failed, because a machine may exist there after all.
    """
    log = dict(deployment_group_name=target.deployment_group_name,
               owner=target.owning_identifier)
    tiers = {tier.backend: tier for tier in order.tiers}
    # Where the machines this deployment replaces are.
    sources = {backend for (backend,) in db.session.query(VMRecord.backend).filter(
        or_(*(machine.is_live() for machine in replaces)))} if replaces else set()

    def stop(tier, detail, *, alert=True, reason='needs_staff'):
        logger.error("Deploy order: %s for %r stopped at tier %d (%s): %s",
                     target.deployment_group_name, target.owning_identifier,
                     tier.number, tier.backend, detail)
        deploy_order_log.record_problem(
            **log, outcome=deploy_order_log.STOPPED, tier=tier, skipped=skipped,
            detail=detail, alert=alert)
        return Ended(FAILED, reason, f'{tier.backend}: {detail}')

    def skip(tier, state, detail):
        skipped.append(deploy_order_log.skipped_tier(tier, state, detail))
        progress.note(f'{backend_health.NAMES[tier.backend]}: {state}, {detail}')

    skipped = []
    # The lab may already run on a tier further down (an administrator's
    # second click, a machine a crash left), or on a backend the order no
    # longer names: found from its records, so the search starts no twin.
    for backend_name, finished in sorted(_backends_holding(target, replaces).items()):
        if backend_name not in tiers:
            if not finished:
                return Ended(FAILED, 'in_the_way', LAB_ADDRESS_CLEANUP)
            return Ended(FAILED, 'runs_already', (
                f'This lab already runs on {backend_health.NAMES[backend_name]}, which is not in '
                'its deploy_order.'))
        if backend_health.known_unreachable(backend_name):
            continue
        try:
            ended = _clear_the_way(target, backend_name, progress, ordered=True)
        except _BackendVanished as gone:
            backend_health.report_unreachable(backend_name, str(gone))
            return Ended(FAILED, 'unreachable', f'{backend_name}: {gone}')
        except _BackendRefused as refused:
            return stop(tiers[backend_name], str(refused))
        if ended is not None:
            return ended

    for tier in order.tiers:
        # Asked again right before a machine is started: the old lab is deleted
        # once the new one is recorded.
        returned = {name for name in sources if backend_health.check(
            name, max_age=REPLACEMENT_CHECK_SECONDS).state != backend_health.DOWN}
        health = backend_health.check(tier.backend)
        if tier.backend in sources and health.state != backend_health.DOWN:
            returned.add(tier.backend)
        if returned:
            return Ended(FAILED, 'old_lab_back', (
                f'{_place_name(returned, for_staff=True)} can be reached again'))
        if health.state == backend_health.REFUSED:
            # The change to this state raised its own alert.
            return stop(tier, health.reason, alert=False)
        down = health.reason if health.state == backend_health.DOWN else None
        if down is None:
            try:
                progress.plan_for(tier.backend)
                ended = _clear_the_way(target, tier.backend, progress, ordered=True)
                if ended is not None:
                    return ended
                deploy_bundle(**_bundle_arguments(target, tier.backend), tier=tier,
                              skipped=skipped, replaces=replaces, progress=progress)
                return Ended(DONE)
            except _BackendVanished as gone:
                down = backend_health.report_unreachable(tier.backend, str(gone)).reason
            except _BackendRefused as refused:
                return stop(tier, str(refused))
            except LabAddressInUse as held:
                return Ended(FAILED, held.reason, str(held))
            except BundleRefused as refused:
                if isinstance(refused.refusal, CapacityExhausted):
                    logger.info("Deploy order: tier %d (%s) is full: %s",
                                tier.number, tier.backend, refused.refusal.detail)
                    skip(tier, deploy_order_log.FULL, refused.refusal.detail)
                    continue
                if isinstance(refused.refusal, PlacementUndecided):
                    # Not full: going on could buy a machine there is room for.
                    return stop(tier, refused.refusal.detail, reason='undecided')
                if not isinstance(refused.refusal, InventoryUnavailable):
                    return stop(tier, refused.refusal.detail)
                down = refused.refusal.detail
            except DeployFailed as failed:
                try:
                    deploy_order_log.record_problem(
                        **log, outcome=deploy_order_log.FAILED, tier=tier, skipped=skipped,
                        detail=str(failed))
                except Exception:
                    db.session.rollback()
                    logger.exception("Could not record the failed deployment")
                raise
        logger.warning("Deploy order: tier %d (%s) is down: %s",
                       tier.number, tier.backend, down)
        if _may_hold_untracked_leftovers(target, tier.backend):
            return Ended(FAILED, 'in_the_way', LAB_ADDRESS_CLEANUP)
        skip(tier, deploy_order_log.DOWN, down)
        if order.on_unavailable == deploy_order.STOP:
            break

    deploy_order_log.stage(**log, outcome=deploy_order_log.NO_ROOM, skipped=skipped)
    db.session.commit()
    is_full = any(entry['state'] == deploy_order_log.FULL for entry in skipped)
    return Ended(FAILED, 'no_place' if is_full else 'unreachable')


def _backends_holding(target, replaces=()):
    """{backend: whether a finished machine is there} for the live machines of
    exactly this deployment, without those it `replaces`."""
    owned = (VMRecord.owner_group_id == target.owner_group_id
             if target.owner_group_id is not None else
             and_(VMRecord.owner_group_id.is_(None),
                  VMRecord.student_name == target.owning_identifier))
    records = VMRecord.query.filter(
        owned, VMRecord.destroyed == False,  # noqa: E712
        VMRecord.replaced_at.is_(None), VMRecord.koth_game_id.is_(None)).all()
    holding = {}
    for record in records:
        if (MachineIdentity.of(record) not in replaces
                and _record_of_lab(record.template_name, target.deployment_group_name)
                and bool(record.staff_managed) == target.staff_managed):
            finished = not record.template_name.startswith(f'{FAILED_DEPLOY_MARKER}/')
            holding[record.backend] = holding.get(record.backend, False) or finished
    return holding


def _may_hold_untracked_leftovers(target, backend_name) -> bool:
    """Whether a backend may still hold a machine of this owner that only the
    survivor files know: then it must not be passed over. The expiry pass
    imports those within a minute, and as records they count against the
    owner's limit."""
    try:
        return any(
            entry.get('student_name') == target.owning_identifier
            and entry.get('owner_group_id') == target.owner_group_id
            and (entry.get('backend') or BACKEND_PROXMOX) == backend_name
            for entry in pending_survivors())
    except OSError:
        logger.exception("Could not read the failed-deploy survivor files")
        return True


def _lab_names(records):
    marker = f'{FAILED_DEPLOY_MARKER}/'
    return sorted({record.template_name.removeprefix(marker).rsplit('/', 1)[0]
                   for record in records})


def _replacement_confirmation(user, deployment_group_name, blocking):
    """What confirms one offer: this user replacing exactly these machines with
    this lab. An offer left open in a tab confirms nothing else."""
    return hashlib.sha256(json.dumps([
        user.id, deployment_group_name,
        sorted(MachineIdentity.of(record) for record in blocking),
    ]).encode('utf-8')).hexdigest()


def _place_name(backends, *, for_staff):
    """What to call the backends a lab runs on. Students are never told where a
    lab with a deploy_order landed."""
    if not for_staff:
        return 'the place it runs on'
    return ' and '.join(backend_health.NAMES[name] for name in sorted(backends))


def _replacement(user, blocking, order, deployment_group_name, confirmation):
    """Whether this deployment may replace machines the owner cannot reach.

    Returns (machines to replace, refusal response or None). `blocking` are
    the owner's live machines that would refuse the deployment. They may be
    replaced only when every one is on a backend whose labs nobody can reach
    (its API may still answer), the order allows another backend, and the owner
    sent the confirmation of exactly this offer. An
    owner has one replacement at a time: until the replaced machines are
    destroyed no further one starts, so an owner never holds more than one
    usable and one lost deployment, however often a backend goes away.
    """
    if order is None or order.on_unavailable != deploy_order.NEXT:
        return [], None
    down = {name for name in {record.backend for record in blocking}
            if name in enabled_backends()
            and backend_health.check(name).state == backend_health.DOWN}
    if any(record.backend not in down for record in blocking):
        return [], None
    if all(tier.backend in down for tier in order.tiers):
        return [], None
    labs = ', '.join(_lab_names(blocking))
    where = _place_name(down, for_staff=user.is_admin)
    lost = VMRecord.query.filter(
        VMRecord.created_by_user_id == user.id, VMRecord.owner_group_id.is_(None),
        VMRecord.destroyed == False,  # noqa: E712
        VMRecord.replaced_at.isnot(None)).first()
    if lost is not None:
        return [], (jsonify({
            'success': False,
            'error': (f'Your lab {labs} cannot be reached because {where} is down, and it '
                      'already replaced an earlier one. Another replacement is possible once '
                      'the earlier lab has been removed.')}), 409)
    expected = _replacement_confirmation(user, deployment_group_name, blocking)
    if confirmation != expected:
        changed = 'Your labs changed since you were asked. ' if confirmation else ''
        when = ('when that place is back' if down & backend_health.unreachable_backends()
                else 'within a few minutes')
        return [], (jsonify({
            'success': False,
            'replacement_available': True,
            'replacement_confirmation': expected,
            'error': (f'{changed}Your lab {labs} cannot be reached because {where} is down. You '
                      'can start a replacement somewhere else. The old lab and any work on '
                      f'it are deleted {when}.')}), 409)
    return [MachineIdentity.of(record) for record in blocking], None


def _launch_for_self(user, deployment_group, form):
    """Whether this launch of a group-mode lab is an administrator's own.

    Returns (just for the requester, refusal response or None). An
    administrator says it with deploy_for=me, or names a student group with
    group_slug, and is asked when the request says neither: a lab must not
    land on a default. A student's group is never a choice; /create has
    already refused a student's request that makes one.
    """
    choice = form.get('deploy_for', '').strip()
    slug = form.get('group_slug', '').strip()

    def refuse(message, status=400):
        return False, (jsonify({'success': False, 'error': message}), status)

    if not user.is_admin:
        return False, None
    if choice not in ('', 'me', 'group'):
        return refuse(CHOOSE_WHO_FOR)
    if choice != 'me':
        if slug:
            return False, None
        return refuse(CHOOSE_GROUP if choice else CHOOSE_WHO_FOR)
    if slug:
        return refuse(CHOOSE_ONE)
    if needs_student_group(deployment_group):
        return refuse(NEEDS_GROUP)
    if user.entry_vlan_tag is None or user.internal_vlan_tag is None:
        return refuse(NO_OWN_NETWORKS, 409)
    return True, None


REQUEST_KEY_WRONG = 'Reload the page and try again.'
REQUEST_USED = ('This request was already used for another launch. Reload the page and try '
                'again.')
UNEXPECTED = 'An unexpected error occurred'


def _refused(error, status, **more):
    return jsonify({'success': False, 'error': error, **more}), status


def _answer_of_request(job, form):
    """The answer to a request whose key belongs to `job` already: the page that
    sent it twice gets the same job, unless it asks for something else."""
    slug = form.get('group_slug', '').strip() or None
    if lab_jobs.same_launch(job, form.get('deployment_group', '').strip(),
                            _choice_in(form), slug):
        return lab_job_view.answer_to_start(job.id)
    return _refused(REQUEST_USED, 409)


def _choice_in(form):
    """Whom an administrator launches a group lab for: 'me' or 'group'."""
    return (form.get('deploy_for', '').strip()
            or ('group' if form.get('group_slug', '').strip() else None))


@vm_creation_bp.route('/create', methods=['POST'])
@login_required
@lab_jobs.lab_change
def create_vm():
    """
    Launch a lab: POST deployment_group, and for administrators deploy_for
    ('me' or 'group') and group_slug for a group lab. `request_key`, 32 hex
    digits made by the page, makes a repeated request find its first launch.

    Everything that can be refused is refused here. The launch itself is a job
    (app/lab_jobs.py): the answer is 202 with the job while it runs, and GET
    /api/jobs says what becomes of it.
    """
    # The decorator validated the revocable session user.
    user = get_authenticated_user()
    student_name = user.login_id.lower()
    user_id = user.id
    is_admin = bool(user.is_admin)

    request_key = request.form.get('request_key', '').strip() or None
    if request_key is not None and not lab_jobs.is_request_key(request_key):
        return _refused(REQUEST_KEY_WRONG, 400)
    known = lab_jobs.job_of_request(user_id, request_key)
    if known is not None:
        return _answer_of_request(known, request.form)

    # KOTH pause-other-deployments gate: if an active KOTH game has the
    # pause flag set, block non-admin deployments until the game ends.
    from ..models import KothGame
    paused = KothGame.query.filter_by(is_active=True,
                                      pause_other_deployments=True).first()
    if paused and not (user and user.is_admin):
        return _refused('Deployments paused: KOTH game in progress.', 409)

    # Get request parameters
    deployment_group_name = request.form.get('deployment_group', '').strip()
    if not deployment_group_name:
        return jsonify({'success': False, 'error': 'Deployment group required'})

    # A form that an administrator opened may be sent after the role is gone.
    # Its target must not silently become the account's own group. Refused
    # before any lab is looked up, so the answer says nothing about labs.
    if not user.is_admin and any(request.form.get(field, '').strip()
                                 for field in ('deploy_for', 'group_slug')):
        return jsonify({'success': False, 'error': CHOICE_IS_STAFF_ONLY}), 403

    try:
        # Load deployment group configuration
        config = load_template_config()

        # The name is looked up only among the labs this user may use, before
        # anything else about it is decided or touched. A student gets the
        # same answer, after the same database work, for a hidden lab as for
        # a missing one, so a guessed name does not reveal that it exists.
        deployment_group = LabAccess(user, config).resolve(deployment_group_name)
        if deployment_group is None:
            if not user.is_admin:
                return jsonify({'success': False, 'error': LAB_NOT_AVAILABLE}), 403
            if deployment_group_name.casefold() in ambiguous_display_names(config):
                return jsonify({'success': False, 'error': (
                    f'Deployment group {deployment_group_name} cannot be deployed: '
                    'display names must be unique, ignoring case')})
            return jsonify({'success': False, 'error': f'Deployment group {deployment_group_name} not found'})
        catalog_errors = (admin_only_errors(config, deployment_group)
                          + requires_group_errors(deployment_group))
        if catalog_errors:
            return jsonify({'success': False, 'error': '; '.join(catalog_errors)})
        staff_managed = deployment_group.get('admin_only') is True
        group_mode = get_group_mode(deployment_group)
        if group_mode:
            for_self, refusal = _launch_for_self(user, deployment_group, request.form)
            if refusal is not None:
                return refusal
            # From here on it is an individual deploy like any other.
            group_mode = not for_self

        # The backend decides which checks apply, so it is resolved before
        # any of them; a group no backend can run is refused with the
        # errors the admin's template listing shows.
        order, backend_errors = deploy_order.evaluate(
            config, deployment_group, enabled_backends())
        if order is None and not backend_errors:
            backend_errors = validate_group_backends(deployment_group, enabled_backends())
        if backend_errors:
            return jsonify({'success': False, 'error': '; '.join(backend_errors)})
        if order is not None:
            backend_names = [tier.backend for tier in order.tiers]
        else:
            backend_names = [resolve_group_backend(deployment_group)]
            lab_errors = lab_catalog_errors(
                deployment_group, backend=backend_names[0], koth=False)
            if lab_errors:
                return jsonify({'success': False, 'error': '; '.join(lab_errors)})
        # Before the lock and the pre-flight's cleanup of an earlier partial
        # deploy: on a site the jumpbox does not serve, nothing is touched.
        if lab_network.uses_lab_network(deployment_group):
            refusal = lab_network.activation_error()
            if refusal:
                return jsonify({'success': False, 'error': refusal}), 409

        # An individual deploy lands on the requester's own pair. An admin's
        # group deploy lands on the named group's pair, checked below, so a
        # staff account needs none of its own. A student needs one in group
        # mode too: every roster student has a pair.
        if BACKEND_PROXMOX in backend_names and not (group_mode and user.is_admin):
            valid, error = validate_user_vlans(user)
            if not valid:
                return jsonify({'success': False, 'error': error}), 409
            logger.info(f"User {user.login_id}: entry_vlan={user.entry_vlan_tag}, internal_vlan={user.internal_vlan_tag}")

        templates = deployment_group.get('templates', [])
        if not templates:
            return jsonify({'success': False, 'error': 'No templates configured'})

        uptime_minutes = deployment_group.get('uptime_minutes', 4320)
        load_balancing_config = deployment_group.get('load_balancing')

        # Determine group_mode vs individual mode and set VLAN / owning
        # identifiers. This part only finds the target, so the deploy lock
        # can be named; every slot, duplicate and conflict check runs under
        # the lock, on rows read after it.
        was_admin = bool(user.is_admin)

        if group_mode:
            if not user.is_admin:
                membership = StudentGroupMember.query.filter_by(user_id=user.id).first()
                if not membership:
                    return jsonify({'success': False,
                                    'error': "You are not in a student group; group-mode labs are unavailable."})
                group = db.session.get(StudentGroup, membership.group_id)
            else:
                slug = request.form['group_slug'].strip()
                group = StudentGroup.query.filter_by(name=slug).first()
                if not group:
                    return jsonify({'success': False,
                                    'error': f'no group with slug {slug!r}'})

            entry_vlan = group.entry_vlan_tag
            internal_vlan = group.internal_vlan_tag
            owning_identifier = group.name
            owner_group_id = group.id
            if BACKEND_PROXMOX in backend_names and (entry_vlan is None or internal_vlan is None):
                return jsonify({
                    'success': False,
                    'error': (f"Group {group.name!r} has no VLAN pair assigned. "
                              f"Please contact an administrator.")}), 409
        else:
            entry_vlan = user.entry_vlan_tag
            internal_vlan = user.internal_vlan_tag
            owning_identifier = student_name
            owner_group_id = None

        if any(name != BACKEND_PROXMOX for name in backend_names):
            # A cloud configures no VLANs, but the owner's tags are its
            # network-slot identities, so it cannot deploy without both.
            missing = [name for name, tag in (('entry_vlan_tag', entry_vlan),
                                              ('internal_vlan_tag', internal_vlan))
                       if tag is None]
            if missing:
                return jsonify({
                    'success': False,
                    'error': (f"Cloud deployment needs {' and '.join(missing)} "
                              f"assigned. Please contact an administrator.")})

        # Per-target deploy lock — prevents two concurrent deploys for the
        # same student/group from racing through the pre-flight check (both
        # would see "fresh" and both would kick off clones with the same
        # names). It is process-local, which covers every request because
        # the portal runs one worker.
        prefix = _vm_name_prefix(owning_identifier=owning_identifier,
                                 owner_group_id=owner_group_id)
        deploy_lock = _acquire_deploy_lock(prefix)
        if deploy_lock is None:
            # Perhaps by this very request, sent twice at the same moment. On
            # MySQL the transaction so far sees nothing of that.
            db.session.rollback()
            known = lab_jobs.job_of_request(user_id, request_key)
            if known is not None:
                return _answer_of_request(known, request.form)
            user = get_authenticated_user()
            running = user and lab_job_view.shown_job(user, lab_jobs.jobs_of_app().running_job(
                LAUNCH, owner_group_id=owner_group_id, owner_name=owning_identifier))
            return _refused(
                f"Another deploy for {owning_identifier!r} is already in progress. Please wait "
                "for it to complete.", 409, **({'job': running} if running else {}))

        vm_names = set()
        is_handed_over = False
        try:
            # End the transaction the checks above read in. On MySQL its
            # REPEATABLE READ snapshot may predate a deploy or a membership
            # change committed while this request waited for the lock.
            db.session.rollback()
            # The same request may have got its lab while this one waited.
            known = lab_jobs.job_of_request(user_id, request_key)
            if known is not None:
                return _answer_of_request(known, request.form)
            replaces, refusal = _locked_deploy_refusal(
                user_id=user_id, was_admin=was_admin,
                deployment_group_name=deployment_group_name,
                policy=launch_policy(deployment_group),
                group_mode=group_mode, staff_managed=staff_managed,
                target=(owner_group_id, owning_identifier, entry_vlan,
                        internal_vlan),
                order=order,
                replacement_confirmation=request.form.get('replacement_confirmation', ''))
            if refusal is not None:
                return refusal

            names = set().union(*(_expected_vm_names(
                templates, owning_identifier=owning_identifier,
                owner_group_id=owner_group_id, backend_name=name)
                for name in backend_names))
            if not _claim_vm_names(names):
                return _refused(
                    "Another lab with the same machine names is being deployed; nothing was "
                    "changed. Try again when it finishes.", 409)
            vm_names = names

            target = _DeployTarget(
                deployment_group_name=deployment_group_name, templates=templates,
                owning_identifier=owning_identifier, owner_group_id=owner_group_id,
                entry_vlan=entry_vlan, internal_vlan=internal_vlan,
                uptime_minutes=uptime_minutes, user_id=user_id,
                load_balancing_config=load_balancing_config, group_mode=group_mode,
                staff_managed=staff_managed, lab_dns=deployment_group.get('dns'))

            def work(progress):
                if order is None:
                    return _deploy_on(target, backend_names[0], progress)
                return _deploy_in_order(target, order, replaces, progress)

            plan = lab_jobs.LaunchPlan(templates, backend_names, has_order=order is not None)
            place = backend_names[0] if order is None else None
            # Nothing of this request may hold a connection while the job works.
            db.session.rollback()
            job_id = lab_jobs.jobs_of_app().start(lab_jobs.NewJob(
                kind=LAUNCH, lab_name=deployment_group_name, user_id=user_id,
                owner_name=owning_identifier, owner_group_id=owner_group_id,
                machines=plan.machines(place), steps=plan.steps(backend_names[0]), plan=plan,
                backend=place, staff_only=staff_managed, request_key=request_key,
                choice=_choice_in(request.form) if get_group_mode(deployment_group) else None,
            ), work, release=[lambda: _release_vm_names(names), deploy_lock.release])
            is_handed_over = True
        except lab_jobs.SameRequest:
            return _answer_of_request(
                lab_jobs.job_of_request(user_id, request_key), request.form)
        except lab_jobs.TooManyJobs:
            return _refused(lab_jobs.TOO_MANY, 503)
        except lab_jobs.NotStored:
            return _refused(lab_jobs.NOT_STORED, 503)
        finally:
            # A job gives back both when its work is over.
            if not is_handed_over:
                _release_vm_names(vm_names)
                deploy_lock.release()
        return lab_job_view.answer_to_start(job_id)

    except Exception as e:
        logger.exception('The launch of %r by %s failed', deployment_group_name, student_name)
        return jsonify({'success': False, 'error': str(e) if is_admin else UNEXPECTED})


def _roster_gives_away(user):
    """True when somebody who has not registered yet is to get one of the
    networks of `user`. A registered student's account holds their networks,
    and no two accounts hold the same."""
    tags = (user.entry_vlan_tag, user.internal_vlan_tag)
    return db.session.query(StudentWhitelist.id).filter(
        StudentWhitelist.login_id != user.login_id,
        or_(StudentWhitelist.entry_vlan_tag.in_(tags),
            StudentWhitelist.internal_vlan_tag.in_(tags)),
        ~select(User.id).where(User.login_id == StudentWhitelist.login_id).exists(),
    ).first() is not None


def _locked_deploy_refusal(*, user_id, was_admin, deployment_group_name,
                           policy, group_mode, staff_managed, target, order,
                           replacement_confirmation):
    """Decide who may deploy what into the target, on rows read now.

    Called under the target's deploy lock after the request's transaction
    ended, so it sees every deploy and membership change that committed
    while the request waited. Returns (the machines this deployment
    replaces, error response or None to go on); only a lab with a
    deploy_order ever replaces any.
    `policy` (launch_policy) and `target`, which is (owner_group_id,
    owning_identifier, entry_vlan, internal_vlan), are as found before the
    lock.
    """
    owner_group_id, owning_identifier, entry_vlan, internal_vlan = target
    # Recovery turns a claim into a record in one commit. With the claims read
    # first and every record below on a newer snapshot, one of the two shows it.
    launches = launch_claims.of_owner(owning_identifier, owner_group_id)
    db.session.rollback()
    user = db.session.get(User, user_id)
    if user is None or user.disabled:
        return [], (jsonify({'success': False, 'error': 'Authentication required'}), 401)
    if staff_managed and not user.is_admin:
        return [], (jsonify({'success': False, 'error': LAB_NOT_AVAILABLE}), 403)
    if bool(user.is_admin) != was_admin:
        # The role decided whose group (the member's or the named one) this
        # deploy targets.
        return [], (jsonify({'success': False, 'error': ACCOUNT_CHANGED}), 409)
    # Access is decided again on the assignments and the catalog as they are
    # now: the lab may have been assigned to others, disabled or removed
    # while the request waited.
    current = LabAccess(user, load_template_config()).resolve(deployment_group_name)
    if current is None:
        return [], (jsonify({'success': False, 'error': LAB_NOT_AVAILABLE}), 403)
    if launch_policy(current) != policy:
        # The target and the staff mark were decided by the old settings.
        return [], (jsonify({'success': False, 'error': LAB_CHANGED}), 409)

    # An administrator may hold any number of labs, so only this lab's count.
    refusal = _unsettled_launch_refusal(
        launches,
        lab=deployment_group_name if user.is_admin or staff_managed else None)
    if refusal is not None:
        return [], refusal

    if not group_mode:
        if (user.entry_vlan_tag, user.internal_vlan_tag) != (entry_vlan, internal_vlan):
            # The machines would start on networks the account has lost.
            return [], (jsonify({'success': False, 'error': ACCOUNT_CHANGED}), 409)
        if _roster_gives_away(user):
            return [], (jsonify({'success': False, 'error': NETWORKS_OF_ANOTHER}), 409)
        owned = VMRecord.query.filter_by(
            created_by_user_id=user.id, destroyed=False,
            owner_group_id=None,
        ).filter(VMRecord.replaced_at.is_(None)).all()
        if user.is_admin:
            # An administrator may hold any number of labs, but not two of one
            # because its backend stopped answering.
            owned = [record for record in owned if order is not None
                     and _record_of_lab(record.template_name, deployment_group_name)]
        if not owned:
            return [], None
        if not user.is_admin and any(record.staff_managed for record in owned):
            # Left from when the account was an administrator's. It cannot see
            # that lab, and nothing new starts beside it on the same networks.
            return [], (jsonify({'success': False, 'error': STAFF_LAB_RUNNING}), 409)
        replaces, refusal = _replacement(
            user, owned, order, deployment_group_name, replacement_confirmation)
        if replaces or refusal is not None or user.is_admin:
            return replaces, refusal
        if _only_failed_deploy_leftovers(owned):
            return [], (jsonify({'success': False, 'error': LAB_ADDRESS_CLEANUP}), 409)
        return [], jsonify({
            'success': False,
            'error': 'You already have an active deployment group. Please destroy your existing VMs before launching a new one.'
        })

    if not user.is_admin:
        membership = StudentGroupMember.query.filter_by(user_id=user.id).first()
        if membership is None or membership.group_id != owner_group_id:
            return [], (jsonify({'success': False, 'error': GROUP_CHANGED}), 409)
    group = db.session.get(StudentGroup, owner_group_id)
    if group is None or (group.name, group.entry_vlan_tag,
                         group.internal_vlan_tag) != (
                             owning_identifier, entry_vlan, internal_vlan):
        return [], (jsonify({'success': False, 'error': GROUP_CHANGED}), 409)

    live = VMRecord.query.filter_by(owner_group_id=group.id, destroyed=False)
    if staff_managed:
        # Staff labs sit beside the group's own lab, one of each per group.
        duplicate = any(
            (record.template_name or '').startswith(f"{deployment_group_name}/")
            for record in live.filter_by(staff_managed=True).all())
        if duplicate:
            return [], jsonify({
                'success': False,
                'error': (f"Group {group.name!r} already has an active "
                          f"staff-managed deployment of "
                          f"{deployment_group_name!r}. Destroy it "
                          f"before redeploying.")})
        return [], None

    # A staff-managed lab never takes the group's one ordinary slot.
    ordinary = live.filter_by(staff_managed=False).all()
    if _only_failed_deploy_leftovers(ordinary):
        return [], (jsonify({'success': False, 'error': LAB_ADDRESS_CLEANUP}), 409)
    if ordinary:
        if user.is_admin:
            return [], jsonify({
                'success': False,
                'error': (f"Group {group.name!r} already has an active deployment of "
                          f"{deployment_group_name!r}. Destroy it before redeploying.")})
        return [], jsonify({
            'success': False,
            'error': (f"Your group already has an active deployment of "
                      f"{deployment_group_name!r}. Any member can destroy it.")})
    return [], None
