"""
VM Creation routes module - REFACTORED FOR CLARITY
Handles VM creation from deployment groups with parallel processing
"""

from contextlib import contextmanager, nullcontext
import importlib
from flask import Blueprint, request, jsonify, current_app, has_app_context
from datetime import datetime, timedelta
import time
import re
import logging
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import threading
from types import SimpleNamespace
from typing import Dict
from uuid import uuid4

logger = logging.getLogger(__name__)

from sqlalchemy import or_, select

from ..models import db, VMRecord
from ..proxmox_service import (
    get_next_available_vmid,
    is_vmid_reserved,
    release_vmid_reservation,
    renew_vmid_reservation,
    wait_for_proxmox_task,
    vm_lifecycle_lock,
)
from .. import network_protection, vm_provisioning
from ..auth import login_required, get_authenticated_user
from .. import lab_network, lab_order
from ..lab_network import lab_catalog_errors
from ..lab_readiness import ReadyCheck, StartOrderFailed, parse_ready, wait_ready
from ..backends import enabled_backends, get_backend
from ..backends.base import (
    BACKEND_PROXMOX, GUEST_ABSENT, GUEST_MATCH, DestroyPolicy, LabNic, VMRef, VMSpec,
)
from ..backends.template_spec import (
    backend_block, machine_name, resolve_group_backend, validate_group_backends,
)
from ..utils import sanitize_name
from ..lab_access import LabAccess
from ..template_manager import (
    admin_only_errors, ambiguous_display_names, get_group_mode,
    launch_policy, load_template_config, needs_student_group, requires_group_errors,
)
from ..models import StudentGroup, StudentGroupMember, StudentWhitelist, User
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
OWN_COPY_INCOMPLETE = ('Part of your copy of {lab} is still there: {machines}. Nothing was changed. '
                       'Destroy that copy first, then launch the lab again.')
SURVIVORS_UNREADABLE = ('Could not check for machines left from an earlier launch; '
                        'nothing was changed. Try again shortly.')
NETWORKS_OF_ANOTHER = ('The roster gives your lab networks to a student, who could reach this lab. '
                       'Choose a student group, or have your account\'s networks changed.')
# template_name prefix of the promptly-expiring records a failed deploy
# leaves for guests its cleanup could not confirm gone.
FAILED_DEPLOY_MARKER = 'failed-deploy-leftover'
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
                        internal_vlan_tag=None, entry_vlan_tag=None):
    """Create LXC container with VLAN configuration"""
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
        'description': f"Expires: {expiration_time.isoformat()}",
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
                   lab_nic=None):
    """Create QEMU VM by cloning from template. `lab_nic` (a LabNic) appends
    lab MACs to the NIC strings; it never adds, removes or reorders a NIC."""
    lab_macs = _lab_nic_macs(config, lab_nic, entry_vlan_tag)

    # Use source node for local storage
    if source_node != target_node:
        target_node = source_node
        logger.info(f"Using source node {source_node} for local storage")

    # Clone VM
    full_clone = 1 if config.get('full_clone', True) else 0
    logger.info(f"Cloning VM {vmid} from template {source_vmid} "
                f"({'full' if full_clone else 'linked'})...")
    clone_args = {'newid': vmid, 'name': vm_name, 'full': full_clone}
    # Proxmox takes a target storage only for full clones. Without a
    # storage_locations entry for this node, omit it so the clone lands on the
    # template's own storage; the legacy 'local-lvm' default exists on neither node.
    node_storage = config.get('storage_locations', {}).get(source_node)
    if full_clone and node_storage:
        clone_args['storage'] = node_storage
    task_upid = proxmox.nodes(source_node).qemu(source_vmid).clone.post(**clone_args)

    # Wait for clone to complete
    task_result = wait_for_proxmox_task(proxmox, source_node, task_upid, timeout=300)
    if not task_result['success']:
        raise Exception(f"Clone failed: {task_result.get('error', 'Unknown')}")

    logger.info(f"Clone completed for VM {vmid}")

    # Configure VM
    proxmox.nodes(target_node).qemu(vmid).config.put(
        memory=config['memory'],
        cores=config['cores'],
        description=f"Expires: {expiration_time.isoformat()}"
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
                    # to remove the uncommitted guest during a DB outage. The
                    # caller's exact name plus fresh inventory remain the
                    # identity boundary in that case.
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
                node = record.node
                vm_type = record.vm_type
                vm_name = record.vm_name
                identity_fields = {
                    'backend': record.backend or BACKEND_PROXMOX,
                    'provider_id': record.provider_id,
                    'deployment_id': record.deployment_id,
                    'network_slot': record.network_slot,
                }

            if vm_name is None:
                logger.error(
                    "cleanup_vms: refusing to mutate VM %s without an "
                    "expected guest name", vmid)
                continue

            ref = VMRef(vmid=vmid, vm_name=vm_name, vm_type=vm_type,
                        location=node, **identity_fields)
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


def _pending_claims(vmid, name):
    """Pending survivor entries naming this guest, by vmid or by name.

    Raises OSError when the survivor files cannot be read.
    """
    return [entry for entry in pending_survivors()
            if entry.get('vmid') == vmid
            or (name is not None and entry.get('vm_name') == name)]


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
        claims = _pending_claims(vm_info.get('vmid'), None)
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


def _may_sweep(vm, owns, deployment_id):
    """True when a guest found only by its name may join a failed deploy's
    cleanup: no create in progress, live record or pending survivor entry
    says it is another deployment's. Anything that cannot be checked is left
    out."""
    # The reservation before the record: a create releases it only after its
    # record committed, so one of the two reads sees that create.
    if is_vmid_reserved(vm['vmid'], besides=deployment_id):
        return False
    if has_app_context():
        try:
            record = VMRecord.query.filter_by(
                vmid=vm['vmid'], destroyed=False).first()
        except Exception:
            logger.exception("Sweep: could not read the record of VM %s",
                             vm['vmid'])
            return False
        if record is not None and not owns(record):
            return False
    try:
        claims = _pending_claims(vm['vmid'], vm.get('name'))
    except OSError:
        logger.exception("Sweep: survivor files unreadable for VM %s",
                         vm['vmid'])
        return False
    return all(owns(_survivor_view(entry)) for entry in claims)


def _sweep_proxmox_by_name(payload, *, prefix, templates, owning_identifier,
                           owner_group_id, koth_game_id, owns, deployment_id):
    """Add Proxmox guests with this deployment's exact names to `payload`.

    A name is not proof: a guest another deployment's create, record or
    pending survivor entry claims is left out, whatever it is called.
    """
    expected_names = _expected_vm_names(
        templates,
        owning_identifier=owning_identifier,
        owner_group_id=owner_group_id,
        koth_game_id=koth_game_id,
    )
    known = {(vm['vmid'], vm['node']) for vm in payload}
    for vm in named_instances(get_backend(BACKEND_PROXMOX), prefix):
        if (vm.get('name') in expected_names
                and (vm['vmid'], vm['node']) not in known):
            if not _may_sweep(vm, owns, deployment_id):
                logger.error(
                    "Sweep: %s (VM %s) carries this deployment's name but "
                    "belongs to another; leaving it untouched",
                    vm.get('name'), vm['vmid'])
                continue
            matching_template = next(
                (
                    template for template in templates
                    if vm['name'] in _expected_vm_names(
                        [template],
                        owning_identifier=owning_identifier,
                        owner_group_id=owner_group_id,
                        koth_game_id=koth_game_id,
                    )
                ),
                {},
            )
            config = extract_template_config(
                backend_block(matching_template, BACKEND_PROXMOX))
            payload.append({
                'vmid': vm['vmid'],
                'node': vm['node'],
                'vm_type': vm['vm_type'],
                'vm_name': vm['name'],
                'vm_display_name': config['name'],
                'memory': config['memory'],
                'cores': config['cores'],
                'storage': config['storage'],
                'is_entry_point': config['is_entry_point'],
            })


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


def _cleanup_with_sweep(created_vms, *, templates, owning_identifier,
                        owner_group_id=None, koth_game_id=None,
                        attempted_vms=None, backend_name=BACKEND_PROXMOX,
                        deployment_id=None):
    """Clean every guest this deployment may own; return only confirmed deletions.

    A Proxmox bundle also sweeps its exact names; a cloud bundle matches
    the backend's instances by deployment and VMID instead, and never sweeps
    Proxmox by name (a same-named Proxmox lab of the same owner is not this
    deployment's). ``attempted_vms`` receives the complete cleanup payload
    when supplied so callers can durably track any guest whose deletion
    remains uncertain.

    Only guests this attempt (``deployment_id``) can own are destroyed: a
    guest whose live record or pending survivor entry belongs to another
    deployment is neither swept nor cleaned, even when its name matches.
    """
    owns = _attempt_owner(deployment_id)
    prefix = _vm_name_prefix(owning_identifier=owning_identifier,
                             owner_group_id=owner_group_id,
                             koth_game_id=koth_game_id)
    payload = [
        vm for vm in created_vms
        if vm.get('vmid') is not None
        and vm.get('node')
        and vm.get('vm_type')
    ]
    try:
        if backend_name == BACKEND_PROXMOX:
            _sweep_proxmox_by_name(
                payload, prefix=prefix, templates=templates,
                owning_identifier=owning_identifier,
                owner_group_id=owner_group_id, koth_game_id=koth_game_id,
                owns=owns, deployment_id=deployment_id)
        else:
            _sweep_cloud_by_deployment(payload, created_vms, backend_name)
    except Exception:
        logger.exception(
            "_cleanup_with_sweep: %s inventory sweep failed for %r "
            "(falling back to known VM results only)", backend_name, prefix)
    if attempted_vms is not None:
        attempted_vms.extend(payload)
    destroyed = cleanup_vms(payload, owns=owns)
    attempted = [item['vmid'] for item in payload]
    failed = [vmid for vmid in attempted if vmid not in destroyed]
    if failed:
        logger.error(
            "_cleanup_with_sweep: %d/%d VM(s) could not be destroyed for "
            "prefix %r: %s — durable cleanup tracking required",
            len(failed), len(attempted), prefix, failed)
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
                                staff_managed=False):
    """Inspect `backend_name` for VMs the new deploy would shadow. Returns one of:

    - ('unavailable', []) — the inventory or the failed-deploy survivor files
      could not be read, so nothing can be told apart. The caller refuses
      and changes nothing.
    - ('conflict', list[vm]) — a guest with one of this deploy's names
      belongs to another deployment: a live record or a pending survivor
      entry of another owner, another lab, another backend, or a
      staff-managed lab where this one is not (or the reverse), a record
      whose provider identity differs, or a create that still reserves the
      VMID. The caller refuses and changes nothing.
    - ('already_deployed', list[vm]) — every expected VM name is present and
      each is tracked by a live record of this lab. Caller should no-op and
      report success; double-clicking deploy is a free retry.
    - ('partial', list[vm]) — some expected names exist, or some existing
      ones have no live record. Every listed guest is untracked or this
      lab's. Caller should destroy the returned list, then proceed with a
      fresh deploy of all templates.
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
        pending = pending_survivors()
    except OSError:
        logger.exception("Pre-flight could not read the failed-deploy "
                         "survivor files for %r", prefix)
        return ('unavailable', [])
    # The inventory below is one backend's, and the same name on another one
    # is a machine of another lab. The records are read after the survivor
    # lines and on a transaction of their own, because recovery removes a line
    # once its row committed.
    table = VMRecord.__table__
    with db.engine.connect() as connection:
        named = connection.execute(
            select(table.c.vmid, table.c.vm_name, table.c.backend)
            .where(table.c.destroyed.is_(False), table.c.vm_name.in_(expected_names))).all()
    elsewhere = [
        {'vmid': vmid, 'name': name} for vmid, name, backend in named
        if (backend or BACKEND_PROXMOX) != backend_name
    ] + [
        {'vmid': entry.get('vmid'), 'name': entry['vm_name']}
        for entry in pending
        if entry.get('vm_name') in expected_names
        and (entry.get('backend') or BACKEND_PROXMOX) != backend_name
    ]
    if elsewhere:
        return ('conflict', elsewhere)
    try:
        inventory = named_instances(get_backend(backend_name), prefix)
    except Exception:
        # Without the inventory a guest of another lab cannot be told from
        # a free name, so the deploy stops here instead of meeting it later.
        logger.exception("Pre-flight inventory read failed for %r", prefix)
        return ('unavailable', [])
    existing = [vm for vm in inventory if vm.get('name') in expected_names]
    if not existing:
        return ('fresh', [])

    owns = _deployment_owner(
        deployment_group_name=deployment_group_name,
        owning_identifier=owning_identifier, owner_group_id=owner_group_id,
        koth_game_id=koth_game_id, backend_name=backend_name,
        staff_managed=staff_managed)
    # Before the records: a create releases its reservation only after its
    # record committed. The allocator never hands out a VMID a guest already
    # uses, so cleanup under the lifecycle lock need only re-read the record.
    reserved = {vm['vmid'] for vm in existing if is_vmid_reserved(vm['vmid'])}
    live = {
        record.vmid: record
        for record in VMRecord.query.filter(
            VMRecord.vmid.in_([vm['vmid'] for vm in existing]),
            VMRecord.destroyed == False,  # noqa: E712
        ).all()
    }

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
        # A failed deploy's survivor waiting in the fallback file is owned
        # by that deploy, though no record says so yet.
        claims = [entry for entry in pending
                  if entry.get('vmid') == vm['vmid']
                  or entry.get('vm_name') == vm.get('name')]
        if not claims and vm['vmid'] in reserved:
            conflicts.append(vm)
        elif not claims:
            untracked.append(vm['vmid'])
        elif all(owns(_survivor_view(entry)) for entry in claims):
            leftovers.append(vm['vmid'])
        else:
            conflicts.append(vm)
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


def create_single_vm_task(vm_index, template_config, assigned_vmid, student_name,
                          load_balancing_config, user_entry_vlan, user_internal_vlan,
                          expiration_time, node_semaphores, owner_group_id=None,
                          koth_game_id=None, flask_app=None,
                          vmid_reservation_id=None, backend_name=BACKEND_PROXMOX,
                          lab_plan=None, defer_start=False):
    """Create one VM on `backend_name` while holding its admission reservation.

    The caller owns a successful task's reservation and releases it only
    after the corresponding VMRecord commit. Failed task reservations are
    returned too, so bundle cleanup can finish before capacity is reusable.
    `node_semaphores` are Proxmox's per-node clone limits (None for a cloud
    bundle). Every result names its backend, admission reservation and
    deployment so finalization can release and clean up through it.
    """
    config = {}
    spec = None
    vm_name = None
    # (vmid, node) of a Proxmox guest this task may have created.
    claimed = None
    reservation_id = uuid4().hex
    identity = {
        '_backend': backend_name,
        '_reservation_id': reservation_id,
        '_vmid_reservation_id': vmid_reservation_id,
        'deployment_id': vmid_reservation_id,
    }
    if lab_plan is not None and lab_plan.host is not None:
        # On failure results too: a guest cleanup cannot delete keeps it.
        identity['lab_address'] = lab_network.lab_address(lab_plan.internal_tag, lab_plan.host)
    try:
        block = backend_block(template_config, backend_name)
        if backend_name == BACKEND_PROXMOX:
            config = extract_template_config(block)
            template = config
        else:
            # Name, entry point and the recorded sizes are catalog-level; the
            # provider's machine spec is the backend's own block.
            config = dict(extract_template_config(template_config),
                          storage=block['disk_gb'])
            template = block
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
            # One connection for this task's admission and clone, as the
            # task always opened.
            connection = backend.session()

        # ThreadPoolExecutor workers do not inherit Flask's app context.
        # Supplying it here gives each admission a fresh scoped DB session,
        # so a just-committed VMRecord is visible before its reservation is
        # released; the collision retry's allocation and distributed router
        # and slot locks need it too.
        with flask_app.app_context(), connection:
            _location, launched = vm_provisioning.create_vm(
                spec, reservation_id=reservation_id,
                load_balancing_config=load_balancing_config,
                heartbeat=heartbeat, create_options=create_options)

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
        return result
    except Exception as e:
        logger.error(f"Error creating VM {config.get('name', vm_index)}: {e}")
        result = {
            'success': False,
            'error': str(e),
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


def _admission_backend(result):
    # Results without a backend (test doubles of create_single_vm_task)
    # are Proxmox admissions, as every result was before backends existed.
    return get_backend(result.get('_backend') or BACKEND_PROXMOX)


def _release_vm_reservations(vm_results) -> None:
    for result in vm_results:
        _admission_backend(result).release_admission(
            result.get('_reservation_id'))


@contextmanager
def _heartbeat_deployment_reservations(vm_results, vmid_reservation_id):
    """Renew create leases until cleanup and survivor tracking finish.

    Yields the set of admission reservation ids whose renewal failed (False
    or raised) at least once; renewal goes on for the rest either way.
    """
    reservations = [
        (_admission_backend(result), result['_reservation_id'])
        for result in vm_results
        if result.get('_reservation_id')
    ]
    stopped = threading.Event()
    lapsed = set()

    def heartbeat():
        while not stopped.is_set():
            if vmid_reservation_id:
                renew_vmid_reservation(vmid_reservation_id)
            for backend, reservation_id in reservations:
                try:
                    renewed = backend.renew_admission(reservation_id)
                except Exception:
                    logger.exception("Could not renew admission reservation %s",
                                     reservation_id)
                    renewed = False
                if not renewed:
                    lapsed.add(reservation_id)
            stopped.wait(RESERVATION_HEARTBEAT_SECONDS)

    worker = threading.Thread(
        target=heartbeat,
        name='failed-deploy-reservation-heartbeat',
        daemon=True,
    )
    worker.start()
    try:
        yield lapsed
    finally:
        stopped.set()
        worker.join()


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

    marker_group = f"{FAILED_DEPLOY_MARKER}/{deployment_group_name}"
    entries = [
        {
            'vmid': vm_info['vmid'],
            'node': vm_info['node'],
            'vm_name': vm_info['vm_name'],
            'vm_type': vm_info['vm_type'],
            'template_name': (
                f"{marker_group}/"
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
            # Enough identity for the expiry daemon to find the guest again
            # through its own backend after a restart.
            'backend': _entry_backend(vm_info),
            'provider_id': vm_info.get('provider_id'),
            'deployment_id': vm_info.get('deployment_id'),
            'network_slot': vm_info.get('network_slot'),
            # The fixed address the guest may still hold blocks it for others.
            **({'lab_address': vm_info['lab_address']} if vm_info.get('lab_address') else {}),
        }
        for vm_info in survivors
    ]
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
        vm_results, *, vmid_reservation_id, templates,
        deployment_group_name, owning_identifier, user_id,
        owner_group_id=None, koth_game_id=None, backend_name=BACKEND_PROXMOX,
        staff_managed=False):
    """Clean a failed deployment and transfer survivors into VMRecords."""
    attempted_vms = list(vm_results)
    with _heartbeat_deployment_reservations(
            vm_results, vmid_reservation_id):
        try:
            destroyed = _cleanup_with_sweep(
                vm_results,
                templates=templates,
                owning_identifier=owning_identifier,
                owner_group_id=owner_group_id,
                koth_game_id=koth_game_id,
                attempted_vms=attempted_vms,
                backend_name=backend_name,
                deployment_id=vmid_reservation_id,
            )
        except Exception:
            destroyed = set()
            logger.exception(
                "Failed-deploy cleanup aborted; tracking every known guest "
                "for immediate expiry retry")
        _mark_cleaned_records_destroyed(destroyed)
        survivors = _persist_failed_deploy_leftovers(
            attempted_vms,
            destroyed,
            deployment_group_name=deployment_group_name,
            owning_identifier=owning_identifier,
            user_id=user_id,
            owner_group_id=owner_group_id,
            koth_game_id=koth_game_id,
            staff_managed=staff_managed,
            deployment_id=vmid_reservation_id,
        )
        if backend_name != BACKEND_PROXMOX and not survivors:
            # Every launched instance is confirmed gone, so nothing uses the
            # deployment's network. With a survivor it stays for that
            # record's retirement, or for the sweeper.
            try:
                get_backend(backend_name).cleanup_deployment(vmid_reservation_id)
            except Exception:
                logger.exception("Could not clean up deployment %s of %s; the "
                                 "sweeper will retry", vmid_reservation_id,
                                 backend_name)
    _release_vm_reservations(vm_results)
    if backend_name != BACKEND_PROXMOX:
        # Slot networks carry no deployment id, so only this release keeps a
        # failed deploy from leaking its subnet. After the
        # bundle's own admissions are gone, which would otherwise hold it.
        for slot in sorted({vm['network_slot'] for vm in vm_results
                            if vm.get('network_slot') is not None}):
            vm_provisioning.release_slot_if_unused(backend_name, slot)
    return destroyed, survivors




def _collect_vm_results(
        futures, created_vms, failed_vms, vmid_reservation_id=None) -> None:
    """Collect clone results while heartbeating deployment reservations."""
    pending = set(futures)
    while pending:
        done, pending = wait(
            pending,
            timeout=RESERVATION_HEARTBEAT_SECONDS,
            return_when=FIRST_COMPLETED,
        )
        if (vmid_reservation_id
                and not renew_vmid_reservation(vmid_reservation_id)):
            logger.error(
                "VMID reservation %s expired before bundle finalization",
                vmid_reservation_id)
        for future in done:
            result = future.result()
            (created_vms if result['success'] else failed_vms).append(result)

        # A fast VM can finish long before a slow sibling gets a clone slot.
        # Keep both successful and failed reservations until the orchestrator
        # can commit or clean up the whole bundle.
        for result in created_vms + failed_vms:
            reservation_id = result.get('_reservation_id')
            if (reservation_id
                    and not _admission_backend(result).renew_admission(
                        reservation_id)):
                logger.error(
                    "Admission reservation %s expired before bundle "
                    "finalization", reservation_id)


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
    the message lists which templates failed and why.
    """


class LabAddressInUse(DeployFailed):
    """A fixed lab address of this deploy is held on its network; nothing
    was reserved or created."""


LAB_ADDRESS_TAKEN = 'Another lab on this network already uses {address}; destroy it first'
LAB_ADDRESS_CLEANUP = ('A machine from an earlier failed deploy is still being cleaned up; '
                       'try again in a few minutes')


LAB_ADDRESS_UNRESOLVED = ('A machine from an earlier failed deploy may still use {address}; '
                          'an administrator must check it first')
LAB_ADDRESS_UNKNOWN = ('The failed-deploy survivor files cannot be read, so this lab\'s '
                       'addresses cannot be checked; nothing was changed')
LAB_NETWORK_BUSY = ('Another deploy on this lab network is in progress; '
                    'try again when it finishes')


def _only_failed_deploy_leftovers(records):
    """True when every one of `records` (at least one) is the cleanup row of
    an earlier failed deploy. The expiry pass removes those on its own, so the
    owner is told to wait, not to destroy a deployment they cannot see."""
    return bool(records) and all(
        (record.template_name or '').startswith(FAILED_DEPLOY_MARKER + '/')
        for record in records)


def _lab_address_refusal(addresses):
    """Why one of `addresses` cannot be used now, or None. A live record holds
    an address (a failed deploy's cleanup row too), and so does a survivor
    entry not yet imported. The address string encodes its VLAN.

    Recovery moves a survivor from the pending files into a cleanup row, so
    the files are read first and the records after, on a transaction of
    their own: on MySQL the caller's may hold a snapshot older than the
    row recovery committed after the files were read.
    """
    if not addresses:
        return None
    try:
        pending = pending_survivors()
        unresolved = unparsed_lab_addresses() & addresses
    except OSError:
        logger.exception("Could not read the failed-deploy survivor files")
        return LAB_ADDRESS_UNKNOWN
    if unresolved:
        return LAB_ADDRESS_UNRESOLVED.format(address=min(unresolved))
    table = VMRecord.__table__
    with db.engine.connect() as connection:
        held = connection.execute(
            select(table.c.lab_address, table.c.template_name)
            .where(table.c.destroyed.is_(False), table.c.lab_address.in_(sorted(addresses)))
            .order_by(table.c.vmid)).all()
    for address, template_name in held:
        if not (template_name or '').startswith(FAILED_DEPLOY_MARKER + '/'):
            return LAB_ADDRESS_TAKEN.format(address=address)
    if held or any(entry.get('lab_address') in addresses for entry in pending):
        return LAB_ADDRESS_CLEANUP
    return None


class _BundleLeaseKeeper:
    """Holds an ordered lab's VMID reservation and every admission lease from
    the end of its clones through its starts and record commit.

    Unlike _collect_vm_results, which only logs a failed renewal, a lapse
    here is final: check() then raises StartOrderFailed(reason 'lease'), so
    the deploy ends in cleanup instead of committing machines whose
    reservations another deploy may already hold.
    """

    def __init__(self, vm_results, vmid_reservation_id):
        self._leases = [(_admission_backend(result), result['_reservation_id'])
                        for result in vm_results if result.get('_reservation_id')]
        self._vmid_reservation_id = vmid_reservation_id
        self._stopped = threading.Event()
        self._lapsed = False
        self._worker = None
        self.active = False

    def _renew(self):
        # A renewal that raises is a lapse too: nobody can say the lease held.
        try:
            renewed = bool(renew_vmid_reservation(self._vmid_reservation_id))
        except Exception:
            logger.exception("Could not renew VMID reservation %s", self._vmid_reservation_id)
            renewed = False
        for backend, reservation_id in self._leases:
            try:
                renewed = backend.renew_admission(reservation_id) and renewed
            except Exception:
                logger.exception("Could not renew admission reservation %s", reservation_id)
                renewed = False
        if not renewed and not self._lapsed:
            logger.error("A reservation of deployment %s lapsed while its machines started",
                         self._vmid_reservation_id)
            self._lapsed = True

    def _loop(self):
        while not self._stopped.wait(RESERVATION_HEARTBEAT_SECONDS):
            self._renew()

    def open(self):
        self._renew()
        self.active = True
        self._worker = threading.Thread(target=self._loop, name='ordered-start-lease-keeper',
                                        daemon=True)
        self._worker.start()

    def close(self):
        self._stopped.set()
        if self._worker is not None:
            self._worker.join()
        self.active = False

    def check(self):
        if self._lapsed:
            raise StartOrderFailed('', 'lease')


def _start_ordered_lab(created_vms, keeper):
    """Start every machine wave by wave, each a confirmed start, the next wave
    only once the machines it waits for pass their checks. The order and the
    checks come from the results' start_wave and ready_check, the same facts
    the records keep."""
    backend = get_backend(BACKEND_PROXMOX)
    by_name = {vm['vm_display_name']: vm for vm in created_vms}
    members = [lab_order.OrderMember(
        name=vm['vm_display_name'], wave=vm['start_wave'],
        ready=ReadyCheck.decode(vm['ready_check']) if vm.get('ready_check') else None)
        for vm in sorted(created_vms, key=lambda vm: vm['vm_index'])]

    def start(member, stage_deadline):
        vm = by_name[member.name]
        ref = VMRef(vmid=vm['vmid'], vm_name=vm['vm_name'], vm_type=vm['vm_type'],
                    location=vm['node'], backend=BACKEND_PROXMOX,
                    deployment_id=vm.get('deployment_id'))
        try:
            backend.start_new(ref, deadline=stage_deadline, heartbeat=keeper.check)
        except StartOrderFailed as error:
            if error.reason == 'lease':
                raise
            raise StartOrderFailed(member.name, error.reason) from None

    def wait(member, deadline):
        vm = by_name[member.name]
        return wait_ready(member.ready, machine=member.name, connect=backend.connect,
                          node=vm['node'], vmid=vm['vmid'], address=vm.get('lab_address'),
                          lab_mac=vm.get('lab_mac'), deadline=deadline,
                          keeper_check=keeper.check)

    lab_order.start_in_order(members, start=start, wait_ready=wait, keeper_check=keeper.check)
    keeper.check()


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
                  staff_managed=False, lab_dns=None):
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

    Returns: list[VMRecord] in the same order the templates were submitted
    (insertion order preserved by collecting via a dict, not as_completed).

    Raises: DeployFailed on any template clone failure (already cleaned up),
    or before anything is reserved when the lab's keys are refused here
    (LabAddressInUse when one of its fixed addresses is held).
    """
    # Every caller, KOTH included, gets the catalog rules with its real context.
    lab = {'display_name': deployment_group_name, 'templates': templates}
    if lab_dns is not None:
        lab['dns'] = lab_dns
    lab_errors = lab_catalog_errors(lab, backend=backend_name, koth=koth_game_id is not None)
    if lab_errors:
        raise DeployFailed('; '.join(lab_errors))
    lab_plans = [None] * len(templates)
    lab_addresses = set()
    uses_lab_network = lab_network.uses_lab_network(lab)
    if uses_lab_network:
        refusal = (lab_network.activation_error()
                   or lab_network.internal_vlan_error(internal_vlan))
        if refusal:
            raise DeployFailed(refusal)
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
            raise LabAddressInUse(LAB_NETWORK_BUSY)
    try:
        refusal = _lab_address_refusal(lab_addresses)
        if refusal:
            raise LabAddressInUse(refusal)
        return _create_and_commit_bundle(
            deployment_group_name=deployment_group_name, templates=templates,
            owning_identifier=owning_identifier, entry_vlan=entry_vlan,
            internal_vlan=internal_vlan, uptime_minutes=uptime_minutes, user_id=user_id,
            load_balancing_config=load_balancing_config, owner_group_id=owner_group_id,
            koth_game_id=koth_game_id, backend_name=backend_name,
            staff_managed=staff_managed, lab_plans=lab_plans,
            uses_lab_network=uses_lab_network)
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
                              backend_name, staff_managed, lab_plans, uses_lab_network):
    """deploy_bundle once its checks passed: reserve VMIDs, clone, start an
    ordered lab in waves, commit the records, or clean up."""
    lab_facts = _lab_record_facts(templates)
    # Machines of an ordered lab are cloned stopped and started in waves.
    ordered = any(wave is not None for wave, _ready in lab_facts)
    # A failure of a lab using these keys reports fixed text: database and
    # provider errors carry SQL parameters such as its fixed addresses.
    fixed_failure_text = uses_lab_network or ordered
    get_backend(backend_name)  # refuse a disabled backend before reserving
    # Whenever Proxmox is enabled the allocator must see its inventory, even
    # for a cloud bundle: VMIDs are one namespace, and a manually created
    # Proxmox guest must not share one with a cloud VM. A cloud-only portal
    # has no cluster to read.
    proxmox = (get_backend(BACKEND_PROXMOX).connect()
               if BACKEND_PROXMOX in enabled_backends() else None)
    flask_app = current_app._get_current_object()
    vmid_reservation_id = uuid4().hex
    base_vmid = get_next_available_vmid(
        proxmox,
        count=len(templates),
        reservation_id=vmid_reservation_id,
    )
    vmid_safe_to_release = True

    def finalize_failed(vm_results, failure):
        """_finalize_failed_deployment; returns the survivors. With fixed
        failure text, cleanup tracking that only the fallback file took
        releases the VMID lease (the survivors are tracked) and, like
        tracking nobody took, ends in DeployFailed(`failure` + fixed text)."""
        nonlocal vmid_safe_to_release
        try:
            _destroyed, survivors = _finalize_failed_deployment(
                vm_results,
                vmid_reservation_id=vmid_reservation_id,
                templates=templates,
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
            vmid_safe_to_release = True
            raise DeployFailed(f"{failure}; {LAB_LEFTOVERS_IN_FILE}") from None
        except Exception:
            if not fixed_failure_text:
                raise
            raise DeployFailed(f"{failure}; {LAB_LEFTOVERS_UNTRACKED}") from None
        vmid_safe_to_release = True
        return survivors

    try:
        vm_assignments = [
            (idx + 1, template, base_vmid + idx)
            for idx, template in enumerate(templates)
        ]
        too_large = [vmid for (_idx, _template, vmid), plan in zip(vm_assignments, lab_plans)
                     if plan is not None and lab_network.needs_vmid_mac(plan)
                     and not lab_network.vmid_fits(vmid)]
        if too_large:
            raise DeployFailed(f'VMID {too_large[0]} does not fit a lab MAC (24 bits); '
                               'nothing was created')
        logger.info(
            f"deploy_bundle: {deployment_group_name} ({len(templates)} VMs) "
            f"on {backend_name}, "
            f"vmids {base_vmid}-{base_vmid + len(templates) - 1}, "
            f"owning={owning_identifier!r} group={owner_group_id} "
            f"koth={koth_game_id}"
        )

        node_semaphores = None
        if backend_name == BACKEND_PROXMOX:
            all_nodes = proxmox.nodes.get()
            node_semaphores = get_node_clone_semaphores(
                n['node'] for n in all_nodes)

        initial_expiration = (
            datetime.now() + timedelta(minutes=uptime_minutes))
        created_vms = []
        failed_vms = []

        max_workers = min(len(vm_assignments), MAX_CONCURRENT_WORKERS)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            vmid_safe_to_release = False
            futures = {}
            for idx, template, vmid in vm_assignments:
                # Only a lab using the keys passes them, so every other
                # deploy calls the task exactly as before.
                lab_options = {}
                if lab_plans[idx - 1] is not None:
                    lab_options['lab_plan'] = lab_plans[idx - 1]
                if ordered:
                    lab_options['defer_start'] = True
                try:
                    future = executor.submit(
                        create_single_vm_task,
                        idx, template, vmid,
                        owning_identifier, load_balancing_config,
                        entry_vlan, internal_vlan,
                        initial_expiration, node_semaphores,
                        owner_group_id, koth_game_id, flask_app,
                        vmid_reservation_id, backend_name,
                        **lab_options,
                    )
                except Exception as submit_error:
                    logger.exception(
                        "Could not submit VM %s for creation", vmid)
                    failed_vms.append({
                        'success': False,
                        'error': f'executor submission failed: {submit_error}',
                        'template_name': template.get(
                            'name', f'vm{idx}'),
                        'vm_index': idx,
                        '_backend': backend_name,
                        '_reservation_id': None,
                        '_vmid_reservation_id': vmid_reservation_id,
                        'deployment_id': vmid_reservation_id,
                        'provider_id': None,
                        'network_slot': None,
                    })
                    break
                futures[future] = (idx, template, vmid)
            if futures:
                _collect_vm_results(
                    futures, created_vms, failed_vms,
                    vmid_reservation_id)

        for result in created_vms + failed_vms:
            start_wave, ready_check = lab_facts[result['vm_index'] - 1]
            if start_wave is not None:
                result['start_wave'] = start_wave
                result['ready_check'] = ready_check

        if failed_vms:
            survivors = finalize_failed(
                created_vms + failed_vms,
                f"failed to create {len(failed_vms)}/{len(vm_assignments)} VM(s)")
            leftover = [vm['vmid'] for vm in survivors]
            details = ", ".join(
                f"{vm['template_name']}: {vm['error']}"
                for vm in failed_vms)
            cleanup_msg = (
                "cleanup of created VMs succeeded" if not leftover
                else f"cleanup retained {len(leftover)} VM(s) for immediate "
                     f"expiry retry (vmids: {leftover})")
            raise DeployFailed(
                f"failed to create {len(failed_vms)}/"
                f"{len(vm_assignments)} VM(s) ({details}); {cleanup_msg}")

        # An ordered lab starts here, wave by wave, while one lease keeper
        # holds every reservation through the starts, the record commit and,
        # on failure, until cleanup's own heartbeat holds them.
        keeper = None
        try:
            if ordered:
                try:
                    keeper = _BundleLeaseKeeper(created_vms, vmid_reservation_id)
                    keeper.open()
                    _start_ordered_lab(created_vms, keeper)
                except Exception as error:
                    if isinstance(error, StartOrderFailed):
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
                    survivors = finalize_failed(created_vms, failure)
                    leftover = [vm['vmid'] for vm in survivors]
                    cleanup_msg = (
                        "cleanup of created VMs succeeded" if not leftover
                        else f"cleanup retained {len(leftover)} VM(s) for immediate "
                             f"expiry retry (vmids: {leftover})")
                    raise DeployFailed(f"{failure}; {cleanup_msg}") from None

            # Recompute expiration from now so the countdown reflects when VMs
            # are ready, not when the request was received.
            expiration_time = (
                datetime.now() + timedelta(minutes=uptime_minutes))
            vm_records = []
            # A cloud admission must stay live until its VMRecord commits, or the
            # router idle step could stop the router under it.
            renewing = (nullcontext(set()) if backend_name == BACKEND_PROXMOX else
                        _heartbeat_deployment_reservations(
                            created_vms, vmid_reservation_id))
            try:
                with renewing as lapsed:
                    by_index = {vm['vm_index']: vm for vm in created_vms}
                    for idx, _template, _vmid in vm_assignments:
                        vm_info = by_index[idx]
                        rec = log_vm_to_database(
                            vm_info, deployment_group_name, owning_identifier,
                            expiration_time, user_id, owner_group_id, koth_game_id,
                            staff_managed=staff_managed)
                        vm_records.append(rec)
                    if keeper is not None:
                        # The last moment a lost lease can still stop the commit.
                        keeper.check()
                    db.session.commit()
            except Exception as db_error:
                logger.error(
                    "deploy_bundle: DB logging failed; rolling back: %s",
                    db_error)
                db.session.rollback()
                if fixed_failure_text:
                    failure = (str(db_error) if isinstance(db_error, StartOrderFailed)
                               else LAB_RECORDS_FAILED)
                else:
                    failure = f"VMs created in Proxmox but DB logging failed: {db_error}"
                survivors = finalize_failed(created_vms, failure)
                leftover = [vm['vmid'] for vm in survivors]
                cleanup_msg = (
                    "all VMs have been cleaned up" if not leftover
                    else f"cleanup retained {len(leftover)} VM(s) for immediate "
                         f"expiry retry (vmids: {leftover})")
                if fixed_failure_text:
                    raise DeployFailed(f"{failure}; {cleanup_msg}") from None
                raise DeployFailed(f"{failure}; {cleanup_msg}")

            if lapsed:
                # Live, launched VMs are committed regardless; a lapsed lease
                # only means the idle step may have stopped their router before
                # the commit protected it, so start it again.
                logger.warning(
                    "Admission reservation(s) %s lapsed before the %s records "
                    "committed; re-ensuring the router", sorted(lapsed),
                    backend_name)
                try:
                    vm_provisioning.ensure_router_running(backend_name)
                except Exception:
                    logger.exception("Could not re-ensure the %s router after "
                                     "its admission lapsed", backend_name)
            vmid_safe_to_release = True
            _release_vm_reservations(created_vms)
            return vm_records
        finally:
            if keeper is not None:
                keeper.close()
    finally:
        if vmid_safe_to_release:
            release_vmid_reservation(vmid_reservation_id)


def log_vm_to_database(vm_info, deployment_group_name, student_name, expiration_time, user_id,
                       owner_group_id=None, koth_game_id=None, staff_managed=False):
    """Stage one VMRecord; the bundle orchestrator owns the transaction.

    The backend identity is what lets every later lifecycle path find and
    destroy the guest after a restart.
    """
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
        backend=vm_info.get('_backend') or BACKEND_PROXMOX,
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


@vm_creation_bp.route('/create', methods=['POST'])
@login_required
def create_vm():
    """
    Create VMs from a deployment group

    SIMPLIFIED VERSION with extracted helper functions
    """
    # The decorator validated the revocable session user.
    user = get_authenticated_user()
    student_name = user.login_id.lower()
    user_id = user.id

    # KOTH pause-other-deployments gate: if an active KOTH game has the
    # pause flag set, block non-admin deployments until the game ends.
    from ..models import KothGame
    paused = KothGame.query.filter_by(is_active=True,
                                      pause_other_deployments=True).first()
    if paused and not (user and user.is_admin):
        return jsonify({'error': 'Deployments paused: KOTH game in progress.'}), 409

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
        backend_errors = validate_group_backends(deployment_group, enabled_backends())
        if backend_errors:
            return jsonify({'success': False, 'error': '; '.join(backend_errors)})
        backend_name = resolve_group_backend(deployment_group)
        lab_errors = lab_catalog_errors(deployment_group, backend=backend_name, koth=False)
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
        if backend_name == BACKEND_PROXMOX and not (group_mode and user.is_admin):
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
            if backend_name == BACKEND_PROXMOX and (entry_vlan is None or internal_vlan is None):
                return jsonify({
                    'success': False,
                    'error': (f"Group {group.name!r} has no VLAN pair assigned. "
                              f"Please contact an administrator.")}), 409
        else:
            entry_vlan = user.entry_vlan_tag
            internal_vlan = user.internal_vlan_tag
            owning_identifier = student_name
            owner_group_id = None

        if backend_name != BACKEND_PROXMOX:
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
            return jsonify({
                'success': False,
                'error': (f"Another deploy for {owning_identifier!r} is "
                          f"already in progress. Please wait for it to complete.")
            }), 409

        vm_names = set()
        try:
            # End the transaction the checks above read in. On MySQL its
            # REPEATABLE READ snapshot may predate a deploy or a membership
            # change committed while this request waited for the lock.
            db.session.rollback()
            refusal = _locked_deploy_refusal(
                user_id=user_id, was_admin=was_admin,
                deployment_group_name=deployment_group_name,
                policy=launch_policy(deployment_group),
                group_mode=group_mode, staff_managed=staff_managed,
                target=(owner_group_id, owning_identifier, entry_vlan,
                        internal_vlan))
            if refusal is not None:
                return refusal

            if group_mode and backend_name == BACKEND_PROXMOX:
                # Check under the lock on the fresh database snapshot; a
                # watchdog or rollback may have closed admission meanwhile.
                refusal = network_protection.deployment_refusal(entry_vlan, internal_vlan)
                if refusal:
                    return jsonify({'success': False, 'error': refusal}), 409

            names = _expected_vm_names(
                templates, owning_identifier=owning_identifier,
                owner_group_id=owner_group_id, backend_name=backend_name)
            if not _claim_vm_names(names):
                return jsonify({
                    'success': False,
                    'error': ("Another lab with the same machine names is being "
                              "deployed; nothing was changed. Try again when it "
                              "finishes."),
                }), 409
            vm_names = names

            # Pre-flight: refuse names another deployment holds (conflict),
            # detect an already-fully-deployed state (idempotent retry —
            # no-op and report success) or a partially-deployed state
            # (orphans from a prior failed deploy — destroy them, then
            # redeploy fresh). Compares by exact VM-name match and acts only
            # on guests the records prove are this lab's or nobody's.
            status, existing = _preflight_deployment_group(
                templates,
                owning_identifier=owning_identifier,
                deployment_group_name=deployment_group_name,
                owner_group_id=owner_group_id,
                backend_name=backend_name,
                staff_managed=staff_managed)

            if status == 'unavailable':
                return jsonify({
                    'success': False,
                    'error': (f"Could not check the {backend_name} inventory for "
                              f"machines already using this lab's names; "
                              f"nothing was changed. Try again shortly."),
                }), 503

            if status == 'conflict':
                names = ', '.join(sorted(
                    vm.get('name') or str(vm['vmid']) for vm in existing))
                logger.warning(
                    "Pre-flight: %s for %r refused; another deployment tracks "
                    "%s", deployment_group_name, owning_identifier, names)
                return jsonify({
                    'success': False,
                    'error': (f"Another lab already uses the machine name "
                              f"{names}; nothing was changed"),
                }), 409

            if status == 'already_deployed':
                logger.info(
                    f"Deploy no-op: {deployment_group_name} for "
                    f"{owning_identifier!r} is already fully deployed "
                    f"({len(existing)} VMs present on {backend_name} and "
                    f"tracked in DB).")
                return jsonify({
                    'success': True,
                    'already_deployed': True,
                    'message': (f"Deployment {deployment_group_name!r} is "
                                f"already in place — no changes made."),
                    'deployment_group': deployment_group_name,
                    'vm_count': len(existing),
                    'vms': [{'vm_name': vm.get('name'), 'vm_id': vm['vmid'],
                             'node': vm['node'], 'vm_type': vm['vm_type']}
                            for vm in existing],
                })

            if status == 'partial' and _any_in_use(existing):
                # Only an administrator's own copy gets here; the refusals
                # above stop every other launch beside a live one.
                return jsonify({
                    'success': False,
                    'error': OWN_COPY_INCOMPLETE.format(
                        lab=deployment_group_name,
                        machines=', '.join(sorted(vm['name'] for vm in existing))),
                }), 409

            if status == 'partial':
                logger.warning(
                    f"Pre-flight: {deployment_group_name} for "
                    f"{owning_identifier!r} is partial "
                    f"({len(existing)}/{len(templates)} VMs present) — "
                    f"destroying stragglers before redeploy.")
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
                        deployment_group_name=deployment_group_name,
                        owning_identifier=owning_identifier,
                        owner_group_id=owner_group_id,
                        backend_name=backend_name,
                        staff_managed=staff_managed),
                    conflicts=taken)
                failed = [vm for vm in existing if vm['vmid'] not in cleaned]
                _mark_cleaned_records_destroyed(cleaned)
                if taken:
                    names = ', '.join(sorted(
                        vm.get('vm_name') or str(vm['vmid']) for vm in taken))
                    return jsonify({
                        'success': False,
                        'error': (f"Another lab already uses the machine name "
                                  f"{names}; it was left untouched"),
                    }), 409
                if failed:
                    failed_names = ', '.join(
                        vm.get('name') or str(vm['vmid']) for vm in failed)
                    return jsonify({
                        'success': False,
                        'error': (f"Pre-flight cleanup failed for "
                                  f"{len(failed)} VM(s): {failed_names}. "
                                  f"These VMs could not be destroyed "
                                  f"(likely locked or stuck). Manual "
                                  f"intervention required.")
                    }), 409

            try:
                vm_records = deploy_bundle(
                    deployment_group_name=deployment_group_name,
                    templates=templates,
                    owning_identifier=owning_identifier,
                    entry_vlan=entry_vlan,
                    internal_vlan=internal_vlan,
                    uptime_minutes=uptime_minutes,
                    user_id=user_id,
                    load_balancing_config=load_balancing_config,
                    owner_group_id=owner_group_id,
                    backend_name=backend_name,
                    staff_managed=staff_managed,
                    lab_dns=deployment_group.get('dns'),
                )
            except LabAddressInUse as held:
                return jsonify({'success': False, 'error': str(held)}), 409
            result_vms = [{
                'vm_id': record.vmid,
                'vm_name': record.vm_name,
                'template_name': record.template_name.rsplit('/', 1)[-1],
                'vm_type': record.vm_type,
                'node': record.node,
                'memory': record.memory,
                'cores': record.cores,
                'storage': record.storage,
                'ip_address': 'Starting...',
                'expires_at': record.expires_at.isoformat(),
            } for record in vm_records]

            return jsonify({
                'success': True,
                'deployment_group': deployment_group_name,
                'vm_count': len(result_vms),
                'vms': result_vms,
                'output': f'Created {len(result_vms)} VM(s) successfully',
            })
        finally:
            _release_vm_names(vm_names)
            deploy_lock.release()

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


def _roster_gives_away(user):
    """True when a student who has not registered yet is to get one of the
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
                           policy, group_mode, staff_managed, target):
    """Decide who may deploy what into the target, on rows read now.

    Called under the target's deploy lock after the request's transaction
    ended, so it sees every deploy and membership change that committed
    while the request waited. Returns an error response, or None to go on.
    `policy` (launch_policy) and `target`, which is (owner_group_id,
    owning_identifier, entry_vlan, internal_vlan), are as found before the
    lock.
    """
    owner_group_id, owning_identifier, entry_vlan, internal_vlan = target
    leftovers = []
    if not group_mode and not was_admin:
        try:
            # Before the first row is read: recovery removes a line only once
            # its row committed, so a machine is in one of the two.
            leftovers = pending_survivors()
        except OSError:
            logger.exception("Could not read the failed-deploy survivor files")
            return jsonify({'success': False, 'error': SURVIVORS_UNREADABLE}), 503
    user = db.session.get(User, user_id)
    if user is None or user.disabled:
        return jsonify({'success': False, 'error': 'Authentication required'}), 401
    if staff_managed and not user.is_admin:
        return jsonify({'success': False, 'error': LAB_NOT_AVAILABLE}), 403
    if bool(user.is_admin) != was_admin:
        # The role decided whose group (the member's or the named one) this
        # deploy targets.
        return jsonify({'success': False, 'error': ACCOUNT_CHANGED}), 409
    # Access is decided again on the assignments and the catalog as they are
    # now: the lab may have been assigned to others, disabled or removed
    # while the request waited.
    current = LabAccess(user, load_template_config()).resolve(deployment_group_name)
    if current is None:
        return jsonify({'success': False, 'error': LAB_NOT_AVAILABLE}), 403
    if launch_policy(current) != policy:
        # The target and the staff mark were decided by the old settings.
        return jsonify({'success': False, 'error': LAB_CHANGED}), 409

    if not group_mode:
        if user.is_admin and _roster_gives_away(user):
            return jsonify({'success': False, 'error': NETWORKS_OF_ANOTHER}), 409
        if not user.is_admin:
            existing = VMRecord.query.filter_by(
                created_by_user_id=user.id, destroyed=False,
                owner_group_id=None,
            ).all()
            if (any(record.staff_managed for record in existing)
                    or any(entry.get('staff_managed') and entry.get('owner_group_id') is None
                           and entry.get('created_by_user_id') == user.id
                           for entry in leftovers)):
                # Left from when the account was an administrator's. It cannot see
                # that lab, and nothing new starts beside it on the same networks.
                return jsonify({'success': False, 'error': STAFF_LAB_RUNNING}), 409
            if _only_failed_deploy_leftovers(existing):
                return jsonify({'success': False, 'error': LAB_ADDRESS_CLEANUP}), 409
            if existing:
                return jsonify({
                    'success': False,
                    'error': 'You already have an active deployment group. Please destroy your existing VMs before launching a new one.'
                })
        return None

    if not user.is_admin:
        membership = StudentGroupMember.query.filter_by(user_id=user.id).first()
        if membership is None or membership.group_id != owner_group_id:
            return jsonify({'success': False, 'error': GROUP_CHANGED}), 409
    group = db.session.get(StudentGroup, owner_group_id)
    if group is None or (group.name, group.entry_vlan_tag,
                         group.internal_vlan_tag) != (
                             owning_identifier, entry_vlan, internal_vlan):
        return jsonify({'success': False, 'error': GROUP_CHANGED}), 409

    live = VMRecord.query.filter_by(owner_group_id=group.id, destroyed=False)
    if staff_managed:
        # Staff labs sit beside the group's own lab, one of each per group.
        duplicate = any(
            (record.template_name or '').startswith(f"{deployment_group_name}/")
            for record in live.filter_by(staff_managed=True).all())
        if duplicate:
            return jsonify({'success': False,
                            'error': (f"Group {group.name!r} already has an active "
                                      f"staff-managed deployment of "
                                      f"{deployment_group_name!r}. Destroy it "
                                      f"before redeploying.")})
        return None

    # A staff-managed lab never takes the group's one ordinary slot.
    ordinary = live.filter_by(staff_managed=False).all()
    if _only_failed_deploy_leftovers(ordinary):
        return jsonify({'success': False, 'error': LAB_ADDRESS_CLEANUP}), 409
    if ordinary:
        if user.is_admin:
            return jsonify({'success': False,
                            'error': (f"Group {group.name!r} already has an active deployment of "
                                      f"{deployment_group_name!r}. Destroy it before redeploying.")})
        return jsonify({'success': False,
                        'error': (f"Your group already has an active deployment of "
                                  f"{deployment_group_name!r}. Any member can destroy it.")})
    return None
