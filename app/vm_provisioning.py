"""Backend-generic VM provisioning: admit, network, create, destroy, retire.

Callers hold VMSpec/VMRef values and never a provider client. The create
order is fixed: admit the whole deployment (BundleAdmission) -> start the
router -> ensure the slot network -> create. For a cloud backend the router lock is held only around
ensure_router_running() and the slot lock only around ensure_slot(); create()
runs holding neither, because the router lock would otherwise serialize every
launch on the backend (a class of 90 waiting one launch each) and stall the
expiry loop's router step behind it. What keeps the router up instead: the
admission reservation is inserted before ensure_router_running() and renewed
until the VMRecord commits, and the router is stopped only when, under the
router lock, no live record and no unexpired reservation exists for that
backend. No path takes the router lock while holding a slot lock.

Proxmox has no router or slot networks (its hooks are no-ops), so it takes
neither lock. A router-less cloud (has_router() False: the VPN reaches the
labs through routing the portal does not manage) skips the router step and
its lock entirely.
"""

import logging
import threading
from contextlib import nullcontext
from typing import (
    Any, Callable, ContextManager, Mapping, Optional, Sequence, Set,
)

from app import coordination, launch_claims, proxmox_service
from app.backends import backend_for, get_backend
from app.backends.base import (
    BACKEND_PROXMOX, NO_LIMITS, DestroyPolicy, LaunchedVM, LaunchRefused,
    MachineNeed, SlotNetworkMissing, TierLimits, VMBackend, VMRef, VMSpec,
)
from app.backends.cloud_common import router_lock_key, slot_lock_key
from app.lab_jobs import NO_PROGRESS, NoProgress
from app.models import NodeMemoryReservation, VMIDReservation, VMRecord, db
from app.proxmox_service import vm_lifecycle_lock

logger = logging.getLogger(__name__)


class LeaseLost(RuntimeError):
    """A reservation of a deployment in progress lapsed."""


def _ensure_slot(backend: VMBackend, spec: VMSpec) -> None:
    with vm_lifecycle_lock(slot_lock_key(spec.backend, spec.network_slot)):
        backend.ensure_slot(spec.network_slot)


class BundleAdmission:
    """Every lease of one deployment: an admission reservation per machine
    and, once allocated, the VMID reservation.

    One background renewer holds them all from admission until the records
    commit or cleanup has tracked what is left: a machine may wait behind a
    clone limit, a provider call may outlast the lease (AWS's running
    waiter), and a lapsed cloud admission could let the idle step stop the
    router under a launch. A thread like every helper of the deploy: a
    greenlet under gevent. A lease that lapsed stays lapsed, whatever a later
    renewal says, because another deployment may have been given its place.
    """

    def __init__(self, backend: VMBackend, deployment_id: str,
                 reservation_ids: Sequence[str], locations: Sequence[str]):
        self.backend = backend
        self.deployment_id = deployment_id
        self.reservation_ids = tuple(reservation_ids)
        # One location per machine, in template order.
        self.locations = tuple(locations)
        # Set once a create may have left a guest: from then on close() keeps
        # the leases, and only a commit or a finished cleanup releases them.
        self.creating = False
        self.lapsed: Set[str] = set()
        self.vmids_lapsed = False
        self._holds_vmids = False
        self._holds_admissions = True
        self._stopped = threading.Event()
        self._renewer = threading.Thread(
            target=self._renew_until_stopped, name='deployment-lease-renewer',
            daemon=True)

    @classmethod
    def open(cls, backend_name: str, needs: Sequence[MachineNeed], *,
             deployment_id: str, load_balancing_config: Optional[Mapping],
             limits: TierLimits = NO_LIMITS) -> 'BundleAdmission':
        """Admit every machine or none (AdmissionRefused) and start renewing."""
        backend = get_backend(backend_name)
        # open_reservations() reads the deployment out of this name.
        reservation_ids = [f'{deployment_id}:{index}' for index in range(len(needs))]
        locations = backend.admit_bundle(
            needs, reservation_ids=reservation_ids,
            load_balancing_config=load_balancing_config, limits=limits)
        admission = cls(backend, deployment_id, reservation_ids, locations)
        try:
            admission._renewer.start()
        except Exception:
            admission.release_admissions()
            raise
        return admission

    def _renew_until_stopped(self) -> None:
        # Lazy: app.routes imports this module.
        from app.routes import vm_creation
        while not self._stopped.wait(vm_creation.RESERVATION_HEARTBEAT_SECONDS):
            self.renew()

    def renew(self) -> None:
        """Renew everything held now. A renewal that raises is a lapse too:
        nobody can say the lease held."""
        if self._holds_vmids and not self._renewed(
                proxmox_service.renew_vmid_reservation, self.deployment_id):
            self.vmids_lapsed = True
        if self._holds_admissions:
            for reservation_id in self.reservation_ids:
                if not self._renewed(self.backend.renew_admission, reservation_id):
                    self.lapsed.add(reservation_id)

    @staticmethod
    def _renewed(renew: Callable[[str], bool], lease: str) -> bool:
        try:
            renewed = renew(lease)
        except Exception:
            logger.exception("Could not renew reservation %s", lease)
            return False
        if not renewed:
            logger.error("Reservation %s lapsed while its deployment was in progress", lease)
        return bool(renewed)

    def hold_vmids(self) -> None:
        """The deployment now also owns a VMID reservation under its id."""
        self._holds_vmids = True

    def check(self) -> None:
        """Raise when any lease of the deployment ever lapsed."""
        if self.lapsed or self.vmids_lapsed:
            raise LeaseLost(f'a reservation of deployment {self.deployment_id} lapsed')

    def stop(self) -> None:
        self._stopped.set()
        if self._renewer.ident is not None:
            self._renewer.join()

    def release_admissions(self) -> None:
        self._holds_admissions, held = False, self._holds_admissions
        for reservation_id in self.reservation_ids if held else ():
            self.backend.release_admission(reservation_id)

    def release_vmids(self) -> None:
        self._holds_vmids, held = False, self._holds_vmids
        if held:
            proxmox_service.release_vmid_reservation(self.deployment_id)

    def close(self) -> None:
        """Stop renewing. Leases of a deployment that may have left guests
        nobody tracks stay in the ledger until their TTL."""
        self.stop()
        if not self.creating:
            self.release_admissions()
            self.release_vmids()


def ensure_router_running(backend_name: str) -> None:
    """Start `backend_name`'s router under its lifecycle lock, held only for
    the start: the admission reservation, not this lock, protects the launch;
    nothing for a backend without one."""
    backend = get_backend(backend_name)
    if not backend.has_router():
        return
    with vm_lifecycle_lock(router_lock_key(backend_name)):
        backend.ensure_router_running()


def create_vm(spec: VMSpec, *, location: str,
              heartbeat: Callable[[], None],
              create_options: Optional[Mapping[str, Any]] = None,
              claim: Optional[Mapping[str, Any]] = None,
              progress: NoProgress = NO_PROGRESS) -> LaunchedVM:
    """Prepare the network and create an admitted machine on `location`.

    The caller holds the admission (BundleAdmission) and releases it, never
    this function: a create that raised may still have left a provider
    resource that failed-deploy cleanup must resolve first. `heartbeat`
    renews the machine's lease and raises once it lapsed; for a cloud backend
    it also runs around each step here, so a launch its lease no longer
    covers is a failed create. `create_options` are extra keyword arguments
    for this backend's create() (Proxmox: its clone semaphores and claim
    callback). `claim` is the cleanup record of the machine (track_survivor's
    entry): it is committed as a launch claim before the request goes out, and
    nothing is sent when that fails. `progress` is told when a cloud's network
    is ready.
    """
    backend = get_backend(spec.backend)
    options = dict(create_options or {})
    if spec.backend == BACKEND_PROXMOX:
        if claim is not None:
            options.update(on_claim=_claiming(claim, options.get('on_claim')),
                           on_task=lambda vmid, upid: launch_claims.accepted(
                               vmid, claim['deployment_id'], upid))
        return backend.create(spec, location, heartbeat=heartbeat, **options)

    if claim is not None:
        options['before_send'] = lambda request_id: launch_claims.record(claim, request_id)

    progress.begin('network')
    try:
        if backend.has_router():
            with vm_lifecycle_lock(router_lock_key(spec.backend)):
                # The wait for the lock may have outlived the lease.
                heartbeat()
                backend.ensure_router_running()
        _ensure_slot(backend, spec)
        heartbeat()
    except Exception as error:
        progress.fail('network', error=error)
        raise
    progress.done('network')
    try:
        try:
            launched = backend.create(spec, location, heartbeat=heartbeat, **options)
        except SlotNetworkMissing:
            # Reached only if this create's admission lapsed, or the subnet
            # was deleted out of band: release_slot_if_unused and the
            # reaper's slot recheck both refuse while any unexpired
            # admission exists on the backend, and ours was inserted before
            # ensure_slot. Re-ensure once.
            logger.warning("Slot %s of %s vanished before launch of VM %s; "
                           "re-ensuring it once", spec.network_slot,
                           spec.backend, spec.vmid)
            _ensure_slot(backend, spec)
            launched = backend.create(spec, location, heartbeat=heartbeat, **options)
    except LaunchRefused:
        launch_claims.release(spec.vmid, spec.deployment_id)
        raise
    # The caller's cleanup resolves the instance by VMID when this raises, so
    # none bills unfound.
    heartbeat()
    return launched


def _claiming(claim: Mapping[str, Any], heard: Optional[Callable]) -> Callable:
    """Proxmox's on_claim callback that commits a launch claim for each VMID a
    create tries, and withdraws it when Proxmox refused the create. `heard` is
    the caller's own callback; it hears only of attempts that are claimed."""
    claimed = None

    def on_claim(vmid: Optional[int], node: Optional[str]) -> None:
        nonlocal claimed
        if vmid is None:
            launch_claims.release(claimed, claim['deployment_id'])
        else:
            try:
                launch_claims.record({**claim, 'vmid': vmid, 'node': node},
                                     f"{claim['deployment_id']}-{vmid}")
            except Exception:
                # Nothing was sent, and only the answer to the commit may be lost.
                launch_claims.release(vmid, claim['deployment_id'])
                raise
        claimed = vmid
        if heard is not None:
            heard(vmid, node)
    return on_claim


def destroy_vm(ref: VMRef, policy: DestroyPolicy) -> None:
    """Destroy a guest the caller has just seen in the provider's inventory."""
    backend_for(ref).destroy(ref, policy)
    launch_claims.release(ref.vmid, ref.deployment_id)


def provider_session(backend: VMBackend) -> ContextManager:
    """One provider connection for several operations on one guest.

    Proxmox opens a connection per operation (a login each); a lifecycle
    path that inspects then destroys, or a list of labs, groups them into
    one, as the routes always did. Backends without connections of their
    own need nothing.
    """
    session = getattr(backend, 'session', None)
    return session() if session is not None else nullcontext()


def release_slot_if_unused(backend: str, slot: int) -> bool:
    """Release a cloud slot network that no VM uses or is about to use.

    Never raises: a slot left behind is reaped by the orphan sweeper. Returns
    whether the network is gone.
    """
    try:
        with vm_lifecycle_lock(slot_lock_key(backend, slot)):
            # Before the records, which a claim may turn into.
            claimed = (backend, slot) in launch_claims.network_slots()
            # End the REPEATABLE READ snapshot taken before the lock.
            db.session.rollback()
            in_use = VMRecord.query.filter_by(
                backend=backend, network_slot=slot, destroyed=False).first()
            # An unexpired admission on this backend may be about to launch
            # into the slot; its create re-ensures a slot released anyway.
            admitting = NodeMemoryReservation.query.filter(
                NodeMemoryReservation.node == backend,
                NodeMemoryReservation.expires_at > coordination.lease_clock(),
            ).first()
            if claimed or in_use is not None or admitting is not None:
                return False
            # No transaction stays open while the provider works.
            db.session.rollback()
            get_backend(backend).release_slot(slot)
            return True
    except Exception:
        logger.exception("Could not release slot %s of backend %s; the "
                         "sweeper will retry", slot, backend)
        return False


def after_record_retired(ref: VMRef) -> bool:
    """Clean up what a retired record's deployment and slot no longer need.

    Call after the retirement commits. Never raises: leftovers belong to the
    orphan sweeper, and the retirement itself already succeeded. Returns
    whether both networks are gone; False also when something still uses one.
    """
    is_done = True
    if ref.deployment_id:
        try:
            db.session.rollback()
            live = VMRecord.query.filter_by(
                deployment_id=ref.deployment_id, destroyed=False).first()
            allocating = VMIDReservation.query.filter(
                VMIDReservation.reservation_id == ref.deployment_id,
                VMIDReservation.expires_at > coordination.lease_clock(),
            ).first()
            is_unused = (live is None and allocating is None
                         and not launch_claims.of_deployment(ref.deployment_id))
            # No transaction stays open while the provider works.
            db.session.rollback()
            if is_unused:
                backend_for(ref).cleanup_deployment(ref.deployment_id)
            else:
                is_done = False
        except Exception:
            is_done = False
            logger.exception("Could not clean up deployment %s of backend %s; "
                             "the sweeper will retry", ref.deployment_id,
                             ref.backend)
    if ref.backend != BACKEND_PROXMOX and ref.network_slot is not None:
        is_done = release_slot_if_unused(ref.backend, ref.network_slot) and is_done
    return is_done
