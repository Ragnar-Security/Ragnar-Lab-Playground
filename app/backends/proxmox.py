"""Proxmox VE behind the VMBackend contract.

An adapter, not a rewrite. Admission, identity, absence, inventory and task
waits are the incident-hardened functions in app.proxmox_service, the clone
and NIC helpers are the ones in app.routes.vm_creation, and the display
probes are the ones in app.routes.utils; this module only sequences them.
Every call goes through the module attribute so the existing patch points
(app.proxmox_service.ProxmoxAPI, .wait_for_proxmox_task, ...) still govern.

Callers hold vm_lifecycle_lock(vmid) around every mutation, as they do today.
"""

import functools
import logging
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from app import lab_network, lab_readiness, proxmox_service
from app.lab_readiness import StartOrderFailed
from app.vlan_allocator import VlanLayoutStale
from app.backends.base import (
    BACKEND_PROXMOX, GUEST_ABSENT, GUEST_MATCH, GUEST_MISMATCH,
    GUEST_UNKNOWN, LAUNCH_FOUND, LAUNCH_GONE, LAUNCH_UNSEEN, NO_LIMITS,
    PROBE_TIMEOUT_SECONDS, AdmissionRefused, BackendError, BackendUnreachable,
    CapacityExhausted, DestroyPolicy, DestroyRefused, InventoryUnavailable,
    LaunchedVM, LaunchUnproven, MachineNeed, ManagedResource, PlacementUndecided,
    TierLimits, VMRef, VMSpec, connection_failed, is_unreachable,
)

logger = logging.getLogger(__name__)

# Stop errors that mean the guest is already down (or already gone, which the
# delete then confirms against fresh inventory). The same classification the
# expiry daemon's stop has always used, so STRICT refuses exactly what it did.
_ALREADY_STOPPED_HINTS = (
    'already stopped', 'not running', 'does not exist', 'configuration file',
)

# After a connect that timed out, operations fail at once for this long. A
# request that handles several machines opens a connection for each, and
# would otherwise wait for every one of them. A refusal (a restarting API, a
# rejected login) is an answer and is asked again at once.
TIMEOUT_MEMORY_SECONDS = 15
# How long the one operation that asks again may take; longer than a connect
# and a login can.
RETRY_SECONDS = 30

PLACEMENT_UNDECIDED = ('It could not be worked out in time whether this lab fits on the servers; '
                       'nothing was changed. Try again in a few minutes.')

START_CONFIRM_SECONDS = 60
STOP_TIMEOUT_SECONDS = 60
DELETE_TIMEOUT_SECONDS = 120

# _stop outcomes. _GONE: fresh inventory proved the guest absent after the
# stop raised, so there is nothing left to delete.
_STOPPED = 'stopped'
_STOP_FAILED = 'stop_failed'
_GONE = 'gone'
# What _creation() found out about the create of a launch nobody confirmed.
_RUNNING = 'running'
_FAILED = 'failed'
_OVER = 'over'
# Entries read from a node's task log, which holds about two thousand.
TASKS_READ = 2000
# The display index memo outside session() (never memoised: nothing would
# clear it) and inside one before the first display read.
_NO_SESSION = object()
_UNREAD = object()


def _route_utils():
    # Imported lazily: app.routes imports every blueprint, and those import
    # the provisioning layer that imports this module.
    from app.routes import utils
    return utils


def _vmid_taken(error: Exception, vmid: int) -> bool:
    """Whether Proxmox refused a create because the VMID is in use, in its
    answer or as the exit status of the task, which then made nothing. Another
    thing that already exists, such as a disk, is no such refusal."""
    return re.search(rf'unable to create VM {vmid}: config file already exists'
                     rf'|\b(VM|CT) {vmid} already exists\b', str(error)) is not None


def _succeeded(exit_status) -> bool:
    return str(exit_status).startswith(('OK', 'WARNINGS'))


def _unread(what: str, error: Exception) -> BackendError:
    failure = BackendUnreachable if is_unreachable(error) else BackendError
    return failure(f'{what} could not be read: {proxmox_service.describe_error(error)}')


def _is_template(entry) -> bool:
    return entry.get('template') in (1, '1')


def _operation(method):
    """Run one lifecycle operation on a connection of its own.

    Nested operations (destroy's inspect, delete_resource's destroy) and
    operations inside session() reuse the connection already open.
    """
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self.session():
            return method(self, *args, **kwargs)
    return wrapper


class ProxmoxBackend:
    """VMBackend for Proxmox VE."""

    def __init__(self, name: str = BACKEND_PROXMOX, client=None):
        self.name = name
        # Tests and contract cases inject a fake that serves every call.
        self._injected = client
        # Greenlet-local under gevent's monkey patching: concurrent create
        # tasks share this instance but never each other's connection.
        self._local = threading.local()
        # What the last connects found, shared by every operation of this
        # process: until when to fail at once, and when Proxmox last answered.
        self._outage_guard = threading.Lock()
        self._silent_until = None
        self._answered_at = float('-inf')

    def connect(self):
        """A connection of the caller's own: the injected client, the one
        pinned by an open session(), or a new one.

        Never cached across operations. proxmoxer renews a password ticket
        only while it is still valid and does not keep the password, so a
        client left idle past the ticket lifetime can never authenticate
        again; a fresh connection per operation is what the routes always
        made. Raises ProxmoxConnectionError, without waiting when a connect
        timed out in the last TIMEOUT_MEMORY_SECONDS. Once those are over
        one caller asks again, and the others fail until it has an answer.
        """
        if self._injected is not None:
            return self._injected
        pinned = getattr(self._local, 'api', None)
        if pinned is not None:
            return pinned
        began = time.monotonic()
        with self._outage_guard:
            if self._silent_until is not None:
                if began < self._silent_until:
                    raise proxmox_service.ProxmoxUnreachable(timed_out=True)
                self._silent_until = began + RETRY_SECONDS
        try:
            api = proxmox_service.get_proxmox_connection()
        except Exception as error:
            self._note_connect(began, silent=getattr(error, 'timed_out', False))
            raise
        self._note_connect(began, silent=False)
        return api

    def _note_connect(self, began: float, *, silent: bool) -> None:
        now = time.monotonic()
        with self._outage_guard:
            if not silent:
                self._answered_at = now
                self._silent_until = None
            elif self._answered_at <= began:
                self._silent_until = now + TIMEOUT_MEMORY_SECONDS
            # Otherwise Proxmox answered someone else after this connect
            # began: the newer answer counts.

    @contextmanager
    def session(self):
        """Pin one connection for every operation run inside this block.

        Operations already open one each; a caller groups several (a create
        task's admit and create, a look at the running labs) to make one connection, as
        the route did. Display reads inside it share one cluster index.
        """
        if self._injected is not None or getattr(self._local, 'api', None) is not None:
            yield
            return
        self._local.api = self.connect()
        self._local.display_index = _UNREAD
        try:
            yield
        finally:
            self._local.api = None
            self._local.display_index = _NO_SESSION

    @property
    def _api(self):
        if self._injected is not None:
            return self._injected
        api = getattr(self._local, 'api', None)
        if api is None:
            raise RuntimeError('ProxmoxBackend client used outside an operation')
        return api

    def _endpoint(self, ref: VMRef):
        node = self._api.nodes(ref.location)
        return node.lxc(ref.vmid) if ref.vm_type == 'lxc' else node.qemu(ref.vmid)

    def _forget_guest(self, ref: VMRef) -> None:
        # Proxmox reuses VMIDs: a cached snapshot or address of this guest
        # must not describe the next one.
        proxmox_service.reset_cluster_vm_index()
        if getattr(self._local, 'display_index', _NO_SESSION) is not _NO_SESSION:
            self._local.display_index = _UNREAD
        _route_utils().invalidate_vm_ip_cache(ref.location, ref.vmid)

    # Admission and create

    def probe(self) -> None:
        try:
            # Not the session's connection, whose timeout suits a clone.
            api = (self._injected if self._injected is not None else
                   proxmox_service.get_proxmox_connection(timeout=PROBE_TIMEOUT_SECONDS))
            nodes = api.nodes.get()
        except Exception as error:
            failure = (BackendUnreachable if proxmox_service.gave_no_answer(error)
                       else BackendError)
            message = proxmox_service.staff_reason(error)
        else:
            if any(node.get('status', 'online') == 'online' for node in nodes):
                return
            failure, message = BackendUnreachable, 'no node is online'
        # Raised outside the handler: the client's exception, unredacted, is
        # not attached even as context.
        raise failure(f'Proxmox: {message}')

    @_operation
    def admit_bundle(self, needs: Sequence[MachineNeed], *,
                     reservation_ids: Sequence[str],
                     load_balancing_config: Optional[Mapping],
                     limits: TierLimits = NO_LIMITS) -> List[str]:
        try:
            result = proxmox_service.plan_bundle_placement(
                self._api, needs, reservation_ids=reservation_ids,
                load_balancing_config=load_balancing_config, limits=limits)
        except VlanLayoutStale as error:
            raise AdmissionRefused(str(error)) from None
        if result.outcome == proxmox_service.PLACED:
            return result.placements
        if result.outcome == proxmox_service.UNDECIDED:
            raise PlacementUndecided(PLACEMENT_UNDECIDED, result.detail)
        refusal = {
            proxmox_service.FULL: CapacityExhausted,
            proxmox_service.UNAVAILABLE: InventoryUnavailable,
        }.get(result.outcome, AdmissionRefused)
        raise refusal('No suitable nodes available', result.detail)

    def renew_admission(self, reservation_id: str) -> bool:
        return proxmox_service.renew_node_reservation(reservation_id)

    def release_admission(self, reservation_id: Optional[str]) -> bool:
        return proxmox_service.release_node_reservation(reservation_id)

    @staticmethod
    def _renew_leases(heartbeat: Callable[[], None], spec: VMSpec,
                      when: str) -> None:
        """Renew admission, then the bundle's VMID lease; raise if either lapsed.

        Queued work waits behind the per-node clone limit: without renewals a
        busy classroom outlives the leak-safety TTL and becomes invisible to
        admission control and the allocator.
        """
        try:
            heartbeat()
        except RuntimeError as error:
            raise RuntimeError(f'{error} {when}') from error
        if (spec.deployment_id
                and not proxmox_service.renew_vmid_reservation(spec.deployment_id)):
            raise RuntimeError(f'VMID reservation expired {when}')

    @_operation
    def create(self, spec: VMSpec, location: str, *,
               heartbeat: Callable[[], None],
               clone_semaphores: Optional[Mapping] = None,
               on_claim: Optional[Callable[[Optional[int], Optional[str]], None]] = None,
               on_task: Optional[Callable[[int, str], None]] = None
               ) -> LaunchedVM:
        """Clone or create the guest on `location`, configure it and start it.

        `clone_semaphores` maps node -> the shared per-node ZFS clone limit;
        a node without one clones unlimited, as it always has. `on_claim`
        hears (vmid, node) before each attempt that may leave a guest of ours
        behind, and (None, None) when Proxmox refused it before making
        anything, so failed-deploy cleanup targets only guests this create can
        own. `on_task` hears (vmid, UPID) once Proxmox has accepted an attempt.
        """
        # Lazy: app.routes.vm_creation imports the provisioning layer, which
        # imports this module.
        from app.routes import vm_creation
        claim = on_claim or (lambda vmid, node: None)
        config = dict(spec.template)
        node = location
        vmid = spec.vmid
        entry_vlan = spec.entry_slot if spec.is_entry_point else None
        internal_vlan = spec.internal_slot
        source_vmid = config['template_locations'].get(node) or config['source_vmid']

        if config['storage_locations'] and node in config['storage_locations']:
            config['storage_device'] = config['storage_locations'][node]
            logger.info(f"Using node-specific storage '{config['storage_device']}' for {node}")

        def create_guest(create, target_vmid):
            claim(target_vmid, node)
            running = False

            def accepted(upid):
                nonlocal running
                running = True
                if on_task is not None:
                    on_task(target_vmid, upid)

            try:
                return create(target_vmid, accepted)
            except Exception as error:
                # Any other error leaves open whether a task was started: an
                # internal error can strike right after it was.
                if _vmid_taken(error, target_vmid) or (
                        not running and getattr(error, 'status_code', None) in (400, 403)):
                    claim(None, None)
                raise

        def clone(target_vmid, accepted):
            return vm_creation.create_qemu_vm(
                self._api, node, node, target_vmid, spec.vm_name, source_vmid,
                config, spec.expires_at, internal_vlan, entry_vlan, lab_nic=spec.lab_nic,
                deployment_id=spec.deployment_id, on_task=accepted)

        def clone_with_collision_retry():
            nonlocal vmid
            try:
                return create_guest(clone, vmid)
            except Exception as error:
                if not _vmid_taken(error, vmid) or not spec.deployment_id:
                    raise
                vmid = proxmox_service.get_next_available_vmid(
                    self._api, reservation_id=spec.deployment_id)
                if (spec.lab_nic is not None and lab_network.needs_vmid_mac(spec.lab_nic.plan)
                        and not lab_network.vmid_fits(vmid)):
                    raise BackendError(f'VMID {vmid} does not fit a lab MAC (24 bits)')
                logger.warning(
                    "Clone VMID collision; retrying once with freshly "
                    "reserved VMID %s", vmid)
                return create_guest(clone, vmid)

        if config['type'] == 'lxc':
            self._renew_leases(heartbeat, spec, 'before create')
            create_guest(
                lambda target_vmid, accepted: vm_creation.create_lxc_container(
                    self._api, node, target_vmid, spec.vm_name, config,
                    spec.expires_at, internal_vlan, entry_vlan,
                    deployment_id=spec.deployment_id, on_task=accepted),
                vmid)
        elif config['type'] == 'qemu':
            if not source_vmid:
                raise Exception('QEMU template requires source_vmid')
            semaphore = (clone_semaphores or {}).get(node)
            if semaphore:
                acquired = False
                while not acquired:
                    acquired = semaphore.acquire(
                        timeout=vm_creation.RESERVATION_HEARTBEAT_SECONDS)
                    try:
                        self._renew_leases(
                            heartbeat, spec, 'while waiting for clone capacity')
                    except Exception:
                        if acquired:
                            semaphore.release()
                        raise
                try:
                    logger.info(
                        f"[VM {vmid}] Acquired clone semaphore for node {node}")
                    node = clone_with_collision_retry()
                finally:
                    semaphore.release()
                    logger.info(
                        f"[VM {vmid}] Released clone semaphore for node {node}")
            else:
                self._renew_leases(heartbeat, spec, 'before clone')
                logger.warning(
                    f"[VM {vmid}] No semaphore found for node {node}; "
                    "proceeding without clone limit")
                node = clone_with_collision_retry()
        else:
            raise Exception(f'Unsupported VM type: {config["type"]}')

        try:
            heartbeat()
        except RuntimeError as error:
            raise RuntimeError(f'{error} before VM start') from error
        # Once the clone exists, Proxmox inventory itself protects the VMID.
        # Renewal here is best effort; treating a just-expired lease as clone
        # failure would destroy a successfully-created guest.
        if spec.deployment_id:
            proxmox_service.renew_vmid_reservation(spec.deployment_id)
        if spec.defer_start:
            # An ordered lab starts its machines after every clone exists.
            logger.info(f"VM {vmid} ({spec.vm_name}) created on {node}; start deferred")
            return LaunchedVM(vmid=vmid, vm_type=config['type'], location=node,
                              network_slot=spec.network_slot, started=False)
        try:
            upid = vm_creation.start_vm(self._api, node, vmid, config['type'])
        except Exception as error:
            if not proxmox_service.gave_no_answer(error):
                raise
            logger.warning("Start of VM %s was not answered: %s", vmid,
                           proxmox_service.describe_error(error))
            started = False
        else:
            started = self._started(node, vmid, upid)
        logger.info(f"VM {vmid} ({spec.vm_name}) created on {node}, "
                    f"{'started' if started else 'start not confirmed'}")
        return LaunchedVM(vmid=vmid, vm_type=config['type'], location=node,
                          network_slot=spec.network_slot, started=started)

    def _started(self, node: str, vmid: int, upid: str) -> bool:
        """Whether the start task succeeded within START_CONFIRM_SECONDS. One
        that did not is no failed create: the guest exists and its owner can
        see that it is off."""
        try:
            task = proxmox_service.wait_for_proxmox_task(
                self._api, node, upid, timeout=START_CONFIRM_SECONDS, poll_interval=1)
        except TimeoutError as error:
            task = {'success': False, 'error': str(error)}
        if not task['success']:
            logger.warning("Start of VM %s is not confirmed: %s", vmid, task.get('error'))
        return task['success']

    # Launches nobody confirmed

    @_operation
    def trace_launches(self, launches: Sequence[Tuple[VMRef, str, float]]) -> list:
        """What became of each (ref, request id, seconds since it was sent), in
        order: trace_launch()'s answer, or the error that says why it is open.

        The creates are asked about first and the one inventory is read after
        them, because what had ended by then cannot add a guest to it later."""
        # The nodes that do not answer, and the creates running on the others.
        silent: Dict[str, BackendError] = {}
        running: Dict[Tuple[str, str], List[dict]] = {}
        answers = []
        for ref, request_id, _age in launches:
            answers.append(self._creation(ref, request_id, silent, running))
            if is_unreachable(answers[-1]):
                # Not one node but Proxmox: every further question would wait.
                return [answers[-1]] * len(launches)
        try:
            index = proxmox_service.get_cluster_vm_index(
                self._api, max_age=0, allow_stale=False)
        except Exception as error:
            return [_unread('the cluster inventory', error)] * len(launches)
        return [answer if isinstance(answer, Exception) else
                self._launch_outcome(launch, answer, index, silent)
                for launch, answer in zip(launches, answers)]

    def _launch_outcome(self, launch, creation: str, index, silent):
        ref, request_id, age = launch
        entry = index.get(ref.vmid)
        try:
            if creation == _RUNNING:
                raise LaunchUnproven(f'Proxmox is still creating a machine on {ref.location}'
                                     + (f' (task {request_id})'
                                        if request_id.startswith('UPID:') else ''))
            if entry is None:
                self._ask(ref.location, silent, 'the permissions of the portal',
                          lambda: self._require(f'/vms/{ref.vmid}', 'VM.Audit'))
                return (LAUNCH_GONE if creation == _FAILED else LAUNCH_UNSEEN), None
            identity, reason = self._ask(
                ref.location, silent, f'the config of VMID {ref.vmid}',
                lambda: self._identify(ref, entry, created=(request_id, age)))
        except BackendError as error:
            # Something is there, whatever it is.
            return error if entry is None else LaunchUnproven(
                f'VMID {ref.vmid} is on {entry["node"]}, but: {error}')
        if identity != GUEST_MATCH:
            return LaunchUnproven(f'VMID {ref.vmid} is on {entry["node"]}, but {reason}')
        return LAUNCH_FOUND, ManagedResource(
            backend=self.name, kind='instance', provider_id=str(ref.vmid),
            name=entry.get('name') or '', vmid=ref.vmid, location=ref.location,
            deployment_id=ref.deployment_id, status=entry.get('status'), vm_type=ref.vm_type)

    @staticmethod
    def _ask(node: str, silent: Dict[str, BackendError], what: str, read: Callable):
        """read(), or BackendError. A node that gives no answer is asked once:
        every other guest on it would wait for the same timeout."""
        if node in silent:
            raise silent[node]
        try:
            return read()
        except BackendError:
            raise
        except Exception as error:
            failure = _unread(f'{what} on {node}', error)
            # 595 and up: the cluster's proxy did not get through to the node.
            if connection_failed(error) or getattr(error, 'status_code', None) in range(595, 600):
                silent[node] = failure
        raise failure

    def _creation(self, ref: VMRef, request_id: str, silent, running):
        """Whether the create that may have made `ref` is _RUNNING, _FAILED or
        otherwise _OVER, or the error that leaves it open."""
        try:
            if request_id.startswith('UPID:'):
                task = self._ask(ref.location, silent, 'the create task',
                                 lambda: self._task_status(ref.location, request_id))
                if task is not None:
                    if task.get('status') != 'stopped':
                        return _RUNNING
                    return _OVER if _succeeded(task.get('exitstatus')) else _FAILED
            # Without its own task: whether any create still runs on the node.
            # Proxmox lists a clone under the VMID of its template, so which
            # machine a running one makes cannot be told.
            kind = 'vzcreate' if ref.vm_type == 'lxc' else 'qmclone'
            if (ref.location, kind) not in running:
                running[ref.location, kind] = [
                    row for row in self._ask(
                        ref.location, silent, 'the running tasks',
                        lambda: self._tasks(ref.location, source='active', typefilter=kind))
                    if not row.get('endtime')]
        except BackendError as error:
            return error
        return _RUNNING if any(
            kind == 'qmclone' or str(row.get('id')) == str(ref.vmid)
            for row in running[ref.location, kind]) else _OVER

    def _task_status(self, node: str, upid: str) -> Optional[dict]:
        """None when the node no longer has the task's log."""
        try:
            return self._api.nodes(node).tasks(upid).status.get()
        except Exception as error:
            if 'no such task' in str(error):
                return None
            raise

    def _tasks(self, node: str, **query) -> List[dict]:
        """Tasks from the node's log, which without Sys.Audit would silently
        leave out everybody else's."""
        self._require(f'/nodes/{node}', 'Sys.Audit')
        return self._api.nodes(node).tasks.get(limit=TASKS_READ, **query)

    def _require(self, path: str, privilege: str) -> None:
        if privilege not in (self._api.access.permissions.get(path=path).get(path) or {}):
            raise BackendError(f'the portal needs {privilege} on {path} to tell')

    def _identify(self, ref: VMRef, entry, created: Optional[Tuple[str, float]] = None
                  ) -> Tuple[str, str]:
        """Whether the guest listed as `entry` is the very one that
        ref.deployment_id created, by everything but its name, which its owner
        may change: (GUEST_MATCH, ''), or another GUEST_* and why not.

        Proxmox gives a QEMU guest a new vmgenid when it is cloned or restored,
        and the portal notes it once a clone is done, so a copy that kept the
        notes still differs. `created`, (request id, seconds since it was sent)
        of a launch nobody confirmed, allows for a clone the portal did not get
        to note it for. That one, and a container, which has no vmgenid, is
        proven by the node's task log. Raises when something cannot be read."""
        place = f"a {entry.get('type')} guest on {entry.get('node')}"
        if (entry.get('node'), entry.get('type')) != (ref.location, ref.vm_type):
            return GUEST_MISMATCH, f'it is now {place}'
        endpoint = self._endpoint(ref)
        config = endpoint.config.get()
        if _is_template(entry) or _is_template(config):
            return GUEST_MISMATCH, 'it is now a template'
        if config.get('lock') in ('clone', 'create'):
            return GUEST_UNKNOWN, 'its creation is not finished or ended half-way'
        made_by, noted = proxmox_service.described_generation(config)
        if not ref.deployment_id or made_by != ref.deployment_id:
            return GUEST_MISMATCH, 'its notes do not name this launch'
        generation = config.get('vmgenid')
        if ref.vm_type == 'qemu' and (noted or not generation or created is None):
            if noted and noted == generation:
                return GUEST_MATCH, ''
            return GUEST_MISMATCH, ('its notes are those of another machine' if noted
                                    else 'its notes do not say which copy it is')
        if not self._untouched_since_its_create(ref, created):
            return GUEST_MISMATCH, ('the task log of its node does not show that it is still '
                                    'the machine this launch created')
        if generation:
            # From here on the notes prove it. Refused if the config was
            # changed since it was read.
            endpoint.config.put(
                description=proxmox_service.with_generation(config['description'], generation),
                digest=config.get('digest'))
        return GUEST_MATCH, ''

    def _untouched_since_its_create(self, ref: VMRef, created) -> bool:
        """Whether the node's task log goes back to the guest's create and shows
        no destroy and no restore of its VMID since."""
        own = self._tasks(ref.location, source='all', vmid=ref.vmid)
        if any(row.get('type') in ('qmrestore', 'vzrestore')
               or row.get('type') in ('qmdestroy', 'vzdestroy') and _succeeded(row.get('status'))
               for row in own):
            return False
        if ref.vm_type == 'lxc':
            return any(row.get('type') == 'vzcreate' for row in own)
        request_id, age = created
        if request_id.startswith('UPID:'):
            return any(row.get('upid') == request_id for row in self._tasks(
                ref.location, source='all', typefilter='qmclone'))
        # The log drops the tasks that ended first. By the node's own clock.
        sent_at = int(self._api.nodes(ref.location).time.get()['time'] - age)
        return any(0 < row.get('endtime', 0) < sent_at for row in self._tasks(
            ref.location, source='all', until=sent_at))

    # Ordered start

    START_TASK_SECONDS = 120

    def start_new(self, ref: VMRef, *, deadline: float,
                  heartbeat: Callable[[], None]) -> None:
        """Start a guest create() left stopped and confirm it runs.

        On a connection of its own, opened inside the same failure boundary
        as the calls, so a refused login or an unreachable cluster is a
        failed start too. The start task must finish OK within 120 s and a
        fresh status read must say running, all before `deadline` (on
        lab_readiness.CLOCK); under the gevent worker every call is bounded
        by the time left. A start not confirmed raises StartOrderFailed with
        reason 'start', one confirmed too late or cut off with 'deadline'.
        `heartbeat` raises when the deploy's leases lapsed.
        """
        from app.guest_agent import CallTimedOut, bounded
        from app.routes import vm_creation

        clock = lab_readiness.CLOCK
        remaining = deadline - clock.now()
        if remaining <= 0:
            raise StartOrderFailed(ref.vm_name, 'deadline')
        heartbeat()
        try:
            with bounded(remaining), self.session():
                upid = vm_creation.start_vm(self._api, ref.location, ref.vmid, ref.vm_type)
                left = deadline - clock.now()
                task = proxmox_service.wait_for_proxmox_task(
                    self._api, ref.location, upid,
                    timeout=max(1, int(min(self.START_TASK_SECONDS, left))), poll_interval=1)
                running = (task['success']
                           and self._endpoint(ref).status.current.get().get('status')
                           == 'running')
        except CallTimedOut:
            logger.warning("Start of VM %s was cut off at the stage deadline", ref.vmid)
            raise StartOrderFailed(ref.vm_name, 'deadline') from None
        except Exception as error:
            logger.warning("Start of VM %s was not confirmed: %s", ref.vmid, type(error).__name__)
            running = False
        if not running:
            raise StartOrderFailed(ref.vm_name, 'start')
        if clock.now() > deadline:
            logger.warning("Start of VM %s was confirmed after the stage deadline", ref.vmid)
            raise StartOrderFailed(ref.vm_name, 'deadline')

    # Identity and destroy

    @_operation
    def inspect(self, ref: VMRef) -> str:
        if not ref.exact:
            return proxmox_service.inspect_vm_guest(
                self._api, ref.vmid, node=ref.location, vm_name=ref.vm_name,
                vm_type=ref.vm_type)
        try:
            entry = proxmox_service.get_cluster_vm_index(
                self._api, max_age=0, allow_stale=False).get(ref.vmid)
            if entry is None:
                return GUEST_ABSENT
            identity, reason = self._identify(ref, entry)
        except Exception as error:
            if is_unreachable(error):
                raise
            identity, reason = GUEST_UNKNOWN, proxmox_service.describe_error(error)
        if identity != GUEST_MATCH:
            logger.warning("VM %s on %s is not proven to be the one its deployment created: %s",
                           ref.vmid, ref.location, reason)
        return identity

    @_operation
    def vlan_tags(self, ref: VMRef) -> Set[int]:
        """The VLANs the guest's network devices are on, by its config."""
        return {int(tag) for key, value in self._endpoint(ref).config.get().items()
                if re.fullmatch(r'net\d+', key)
                for tag in re.findall(r'\btag=(\d+)', str(value))}

    def _wait(self, ref: VMRef, upid, timeout: int):
        # The 60 s stop / 120 s delete, 1 s poll every source path passes.
        return proxmox_service.wait_for_proxmox_task(
            self._api, ref.location, upid, timeout=timeout, poll_interval=1)

    def _stop(self, ref: VMRef, policy: DestroyPolicy) -> str:
        """_STOPPED, _STOP_FAILED (may still be running) or _GONE."""
        try:
            upid = self._endpoint(ref).status.stop.post()
            # Each source path's own wait condition: expiry (STRICT) has
            # always skipped the wait on a falsy UPID; admin bulk,
            # failed-deploy cleanup and student destroy always waited.
            if upid or policy is not DestroyPolicy.STRICT:
                result = self._wait(ref, upid, STOP_TIMEOUT_SECONDS)
                if not result.get('success'):
                    logger.warning("Stop task for VM %s failed: %s", ref.vmid,
                                   result.get('error', result.get('status')))
                    return _STOP_FAILED
            return _STOPPED
        except Exception as error:
            if policy is DestroyPolicy.STRICT:
                if any(hint in str(error).lower()
                       for hint in _ALREADY_STOPPED_HINTS):
                    logger.info("VM %s already stopped or not found", ref.vmid)
                    return _STOPPED
            elif policy is DestroyPolicy.BEST_EFFORT and (
                    proxmox_service.confirm_proxmox_absence(
                        self._api, ref.vmid, error)):
                # Failed-deploy cleanup has always confirmed a stop error
                # against fresh inventory and skipped the delete. Admin bulk
                # shares the policy and gains this on purpose: it used to
                # send a DELETE to a guest inventory had already proven gone.
                logger.info("VM %s confirmed absent after stop request",
                            ref.vmid)
                return _GONE
            logger.warning("Stop request for VM %s failed: %s", ref.vmid, error)
            return _STOP_FAILED

    def _delete(self, ref: VMRef, policy: DestroyPolicy,
                force_corrupt: bool) -> None:
        """Delete the guest; raise BackendError unless it is gone."""
        if not force_corrupt:
            kwargs = {}
        elif ref.vm_type == 'qemu':
            kwargs = {'purge': 1, 'skiplock': 1}
        else:
            kwargs = {'purge': 1, 'force': 1}
        try:
            upid = self._endpoint(ref).delete(**kwargs)
        except Exception as error:
            # A 'does not exist' answer is a hint, not proof: a corrupt
            # config says the same while the guest runs on.
            if proxmox_service.confirm_proxmox_absence(
                    self._api, ref.vmid, error):
                logger.info("VM %s confirmed absent after destroy request",
                            ref.vmid)
                return
            raise BackendError(f'destroy of VM {ref.vmid} failed: {error}') from error
        if upid is None and policy is DestroyPolicy.FORCE_CORRUPT:
            # Student destroy has only ever waited on a delete UPID it got
            # back; expiry, admin bulk and failed-deploy always waited.
            return
        try:
            result = self._wait(ref, upid, DELETE_TIMEOUT_SECONDS)
        except Exception as error:
            # The waiter raises only TimeoutError, which no source path ever
            # treated as absence: confirm_proxmox_absence refuses every error
            # that is not a 404 or "does not exist" before reading inventory.
            if proxmox_service.confirm_proxmox_absence(
                    self._api, ref.vmid, error):
                return
            raise BackendError(
                f'destroy task for VM {ref.vmid} did not finish: {error}') from error
        if not result.get('success'):
            raise BackendError(
                f"destroy task for VM {ref.vmid} failed: "
                f"{result.get('error', result.get('status'))}")

    @_operation
    def destroy(self, ref: VMRef, policy: DestroyPolicy) -> None:
        # Always a fresh identity read, even if the caller just inspected:
        # a replacement at the same VMID must never inherit this request.
        if not self._still_ours(ref):
            return

        force_corrupt = False
        if policy is DestroyPolicy.FORCE_CORRUPT:
            utils = _route_utils()
            state, error = utils._verify_vm_exists(
                self._api, ref.location, ref.vmid, ref.vm_type)
            force_corrupt = state == utils.VM_CONFIG_ERROR
            if force_corrupt:
                # A listed guest whose config cannot be read cannot be
                # stopped either; only a forced purge removes it.
                logger.warning("VM %s has config issues (%s); force deleting",
                               ref.vmid, error)

        if not force_corrupt:
            stopped = self._stop(ref, policy)
            if stopped == _GONE:
                self._forget_guest(ref)
                return
            if stopped == _STOP_FAILED:
                if policy is DestroyPolicy.STRICT:
                    # Expiry: a guest that would not stop may be
                    # mid-operation; the record stays and the next pass
                    # retries.
                    raise DestroyRefused(
                        f'VM {ref.vmid} did not stop; not deleting')
                logger.warning("VM %s did not stop; deleting anyway (%s)",
                               ref.vmid, policy.value)

        # The stop may have waited up to a minute: read the identity again
        # immediately before the delete, the one step that cannot be undone.
        if not self._still_ours(ref):
            return
        self._delete(ref, policy, force_corrupt)
        self._forget_guest(ref)

    def _still_ours(self, ref: VMRef) -> bool:
        """True while fresh inventory names `ref`'s guest; False (and the
        guest forgotten) when it is gone. Raises DestroyRefused when the
        VMID names another guest and BackendError when it cannot be read."""
        identity = self.inspect(ref)
        if identity == GUEST_ABSENT:
            self._forget_guest(ref)
            return False
        if identity == GUEST_MISMATCH:
            raise DestroyRefused(f'VMID {ref.vmid} no longer names {ref.vm_name}')
        if identity != GUEST_MATCH:
            raise BackendError(f'identity of VM {ref.vmid} could not be verified')
        return True

    @_operation
    def confirm_absent(self, ref: VMRef, error: Optional[Exception] = None) -> bool:
        absent = proxmox_service.confirm_proxmox_absence(
            self._api, ref.vmid, error)
        if absent:
            self._forget_guest(ref)
        return absent

    # Display reads: the cached index, so one list of labs costs
    # one cluster call however many VMs it shows, outage or not.

    def _display_index(self):
        """The cluster index for display reads, read once per session(): in
        an outage the first guest's read fails, not every guest's. Raises
        ProxmoxUnreachable when Proxmox does not answer."""
        memo = getattr(self._local, 'display_index', _NO_SESSION)
        if memo is not _NO_SESSION and memo is not _UNREAD:
            return memo
        try:
            index = proxmox_service.get_cluster_vm_index(self._api)
        except Exception as error:
            if is_unreachable(error):
                raise
            logger.warning("cluster inventory unavailable (%s); reading VM "
                           "configs directly", proxmox_service.describe_error(error))
            index = None
        if memo is _UNREAD:
            self._local.display_index = index
        return index

    def _display_state(self, ref: VMRef):
        """(state, diagnostic): `_verify_vm_exists`'s verdict and error text."""
        return _route_utils()._verify_vm_exists(
            self._api, ref.location, ref.vmid, ref.vm_type, index=self._display_index())

    def _addresses(self, ref: VMRef, state) -> List[str]:
        utils = _route_utils()
        if state == utils.VM_PRESENT:
            ips = utils._get_vm_ip_addresses(
                self._api, ref.location, ref.vmid, ref.vm_type)
        elif state == utils.VM_UNKNOWN:
            # Proxmox did not answer, so the agent would not either; a
            # seconds-old cached address beats none for a student mid-SSH.
            ips = utils._ip_cache_get((ref.location, ref.vmid)) or []
        else:
            return []
        # Lab addresses only; this also drops the ['N/A'] display sentinel.
        return [ip for ip in ips if ip.startswith('10.')]

    @staticmethod
    def _status_of(state, error) -> Tuple[str, Optional[str]]:
        """status() plus Proxmox's own error text, which the config-error
        webhook has always carried so an operator sees why the read failed."""
        utils = _route_utils()
        if state == utils.VM_PRESENT:
            # Presence, not power: what the list has always shown for a guest
            # Proxmox can read. The detail page asks power_state().
            return 'running', None
        if state == utils.VM_CONFIG_ERROR:
            return 'config_error', error
        if state == utils.VM_MISSING:
            return utils.VM_MISSING, error
        return 'unknown', error

    @_operation
    def ip_addresses(self, ref: VMRef) -> List[str]:
        state, _error = self._display_state(ref)
        return self._addresses(ref, state)

    @_operation
    def status(self, ref: VMRef) -> str:
        return self._status_of(*self._display_state(ref))[0]

    @_operation
    def display_read(self, ref: VMRef) -> Tuple[str, Optional[str], List[str]]:
        """(status, diagnostic, addresses) from one probe, as the list has
        always read a guest: an unknown one's addresses come from the cache,
        never from a second probe that would only time out again."""
        state, error = self._display_state(ref)
        return (*self._status_of(state, error), self._addresses(ref, state))

    @_operation
    def power_state(self, ref: VMRef) -> Tuple[Optional[str], Optional[int]]:
        """(status, uptime) from the guest's own status read, for the detail
        page: display_read reports presence, which says nothing about
        whether the guest is powered on. (None, None) when unread."""
        try:
            current = self._endpoint(ref).status.current.get()
        except Exception as error:
            logger.warning("power state of VM %s unavailable: %s",
                           ref.vmid, error)
            return None, None
        return current.get('status'), current.get('uptime')

    @_operation
    def set_expiry(self, ref: VMRef, expires_at: datetime) -> None:
        # A replacement at the same VMID must not get this guest's expiry:
        # the orphan reaper would destroy it by that date.
        if not self._still_ours(ref):
            raise BackendError(f'VM {ref.vmid} no longer exists')
        try:
            endpoint = self._endpoint(ref)
            endpoint.config.put(description=proxmox_service.guest_description(
                expires_at, *proxmox_service.described_generation(endpoint.config.get())))
        except Exception as error:
            raise BackendError(
                f'could not write expiry of VM {ref.vmid}: {error}') from error

    # Inventory

    @_operation
    def list_managed(self) -> List[ManagedResource]:
        """Every cluster guest, templates included, from one fresh read.

        Presence only: no per-guest config read, so no expiry. Reconcile
        needs presence, and the Proxmox orphan sweep reads `Expires:` itself.
        A failed read propagates; an empty list would mean "all gone".
        """
        index = proxmox_service.get_cluster_vm_index(
            self._api, max_age=0, allow_stale=False)
        return [
            ManagedResource(
                backend=self.name, kind='instance', provider_id=str(vmid),
                name=entry.get('name') or '', vmid=vmid,
                location=entry.get('node'), status=entry.get('status'),
                is_template=_is_template(entry), vm_type=entry.get('type'))
            for vmid, entry in sorted(index.items())]

    @_operation
    def delete_resource(self, resource: ManagedResource) -> None:
        if resource.backend != self.name or resource.kind != 'instance':
            raise BackendError(
                f'{resource.backend} {resource.kind} {resource.provider_id} '
                'is not a Proxmox instance')
        if resource.vmid is None:
            raise BackendError(f'resource {resource.provider_id} has no VMID')
        # The listing may be minutes old; recover vm_type from a fresh read
        # and let destroy() re-verify name and node against another.
        try:
            index = proxmox_service.get_cluster_vm_index(
                self._api, max_age=0, allow_stale=False)
        except Exception as error:
            raise BackendError(
                f'inventory unavailable for VM {resource.vmid}: '
                f'{proxmox_service.describe_error(error)}') from error
        entry = index.get(resource.vmid)
        if entry is None:
            return
        if resource.is_template or _is_template(entry):
            raise DestroyRefused(f'VMID {resource.vmid} is a template')
        ref = VMRef(vmid=resource.vmid, vm_name=resource.name,
                    vm_type=entry.get('type'), location=resource.location,
                    backend=self.name, provider_id=resource.provider_id)
        self.destroy(ref, DestroyPolicy.BEST_EFFORT)

    # Proxmox has no per-deployment network, slot network or router: a lab's
    # isolation is the VLAN tags on its guests' NICs.

    def cleanup_deployment(self, deployment_id: str) -> None:
        pass

    def ensure_slot(self, slot: int) -> None:
        pass

    def release_slot(self, slot: int) -> None:
        pass

    def has_router(self) -> bool:
        return False

    def ensure_router_running(self) -> None:
        pass

    def stop_router(self) -> bool:
        return False

    def router_stopped(self) -> bool:
        return True
