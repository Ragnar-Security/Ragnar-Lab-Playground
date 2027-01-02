"""The provider-neutral VM lifecycle contract.

Every backend (Proxmox, AWS, GCP) implements VMBackend; routes and tasks hold
only VMRef/VMSpec values and never a provider client. Semantics every
backend shares:

- inspect/destroy/confirm_absent accept a VMRef whose provider_id is None and
  resolve the guest from site/VMID identity: a create that raised after
  launch leaves a record without a provider id, and that guest must still be
  findable or it bills forever.
- destroy verifies identity first and never deletes a mismatching guest.
- set_expiry raises BackendError on failure; callers that want best effort
  catch it, so a failed write can never be counted as a success.

This module imports nothing from the app, so any module may import it.
"""

import enum
import ssl
from dataclasses import dataclass
from datetime import datetime
from typing import (
    Any, Callable, Iterator, List, Mapping, Optional, Protocol, Sequence, Tuple,
)

BACKEND_PROXMOX = 'proxmox'
BACKEND_AWS = 'aws'
BACKEND_GCP = 'gcp'
KNOWN_BACKENDS = (BACKEND_PROXMOX, BACKEND_AWS, BACKEND_GCP)

# The same strings as proxmox_service.VM_GUEST_*, so either set compares equal.
GUEST_MATCH = 'match'
GUEST_ABSENT = 'absent'
GUEST_MISMATCH = 'mismatch'
GUEST_UNKNOWN = 'unknown'


# trace_launch() verdicts. LAUNCH_UNSEEN is no proof that nothing was launched:
# an inventory may list a new instance late.
LAUNCH_FOUND = 'found'
LAUNCH_GONE = 'gone'
LAUNCH_UNSEEN = 'unseen'

# How the lab name of a cleanup record starts: the expiry pass destroys its
# machine, which no finished launch recorded.
FAILED_DEPLOY_MARKER = 'failed-deploy-leftover'


class DestroyPolicy(enum.Enum):
    STRICT = 'strict'                # expiry: refuse delete when stop fails
    BEST_EFFORT = 'best_effort'      # admin bulk, failed deploy: delete despite stop error
    FORCE_CORRUPT = 'force_corrupt'  # student destroy: force delete of corrupt-config guest


class BackendError(Exception):
    """Base of every backend failure."""


class BackendNotEnabled(BackendError):
    """The backend is unknown, disabled, or has no implementation."""


class BackendUnreachable(BackendError):
    """The provider's API gave no answer: a refused connection, a timeout, no
    route, or a server-side failure. Never raised for an answer that rejects
    the request (credentials, permissions, quota, an invalid argument)."""
    unreachable = True


def is_unreachable(error: BaseException) -> bool:
    """Whether an adapter's error says its provider gave no answer."""
    return bool(getattr(error, 'unreachable', False))


def causes(error: Optional[BaseException]) -> Iterator[BaseException]:
    """`error` and everything it was raised from or wraps, the outermost
    first. HTTP libraries hand the original on as an argument or `reason`."""
    seen, pending = set(), [error]
    while pending:
        error = pending.pop(0)
        if not isinstance(error, BaseException) or id(error) in seen:
            continue
        seen.add(id(error))
        yield error
        pending += [error.__cause__ or error.__context__, getattr(error, 'reason', None),
                    *error.args]


def certificate_refused(error: BaseException) -> bool:
    """Whether the server's certificate failed verification: something
    answered, but the address or the trust settings are wrong, or it is
    someone else. Client libraries wrap that in their connection errors."""
    return any(isinstance(cause, ssl.SSLCertVerificationError)
               or 'CERTIFICATE_VERIFY_FAILED' in str(cause) for cause in causes(error))


def connection_failed(error: BaseException) -> bool:
    """Whether an HTTP client error means no answer came back."""
    import requests  # not at module level: a cloud-only portal may never need it
    if certificate_refused(error):
        return False
    return isinstance(error, (requests.ConnectionError, requests.Timeout,
                              ConnectionError, TimeoutError))


class AdmissionRefused(BackendError):
    """No capacity was reserved, and nothing was created. `detail` is for
    staff; the message may reach a student."""

    def __init__(self, message: str, detail: str = ''):
        super().__init__(message)
        self.detail = detail or message


class CapacityExhausted(AdmissionRefused):
    """Every place the deployment could run was read successfully and is full."""


class PlacementUndecided(AdmissionRefused):
    """The inventory was read, but whether the deployment fits was not worked
    out in the time allowed. Neither full nor a mistake: try again."""


class InventoryUnavailable(AdmissionRefused):
    """The backend gave no inventory to place the deployment by: whether it
    is full is unknown."""


class DestroyRefused(BackendError):
    """The policy or an identity check forbade the delete."""


class LaunchRefused(BackendError):
    """A cloud create that certainly left no machine: the request was answered
    with a refusal. Any other failure after it was sent leaves that open."""


class LaunchUnproven(BackendError):
    """trace_launch() saw that something is at the VMID, or still on its way
    there, but not that it is the launch. Nothing may be removed, and the
    launch must not be given up."""


class SlotNetworkMissing(BackendError):
    """A cloud create found its slot network gone (released after ensure_slot).

    Distinct so the caller can re-ensure the slot and retry once.
    """


@dataclass(frozen=True)
class VMRef:
    vmid: int
    vm_name: str
    vm_type: str
    location: str
    backend: str
    provider_id: Optional[str] = None
    deployment_id: Optional[str] = None
    network_slot: Optional[int] = None
    # True where a guest that only looks like this one must not do: inspect()
    # then answers GUEST_MATCH only for the very guest its deployment created,
    # and GUEST_MISMATCH when that cannot be proven. Every destroy of a guest
    # that no finished launch recorded asks for that.
    exact: bool = False

    @classmethod
    def from_record(cls, record) -> 'VMRef':
        """Build from a VMRecord or any object with its attributes.

        getattr defaults keep pre-migration rows and legacy test objects
        working: they lack the backend columns and are Proxmox guests.
        """
        on_proxmox = (getattr(record, 'backend', None) or BACKEND_PROXMOX) == BACKEND_PROXMOX
        lab = getattr(record, 'template_name', None) or ''
        return cls(
            vmid=record.vmid,
            vm_name=record.vm_name,
            vm_type=record.vm_type,
            location=record.node,
            backend=getattr(record, 'backend', None) or BACKEND_PROXMOX,
            provider_id=getattr(record, 'provider_id', None),
            deployment_id=getattr(record, 'deployment_id', None),
            network_slot=getattr(record, 'network_slot', None),
            exact=on_proxmox and lab.startswith(f'{FAILED_DEPLOY_MARKER}/'),
        )


@dataclass(frozen=True)
class MachineNeed:
    """What one machine of a deployment asks of admission."""
    memory_mb: int
    cores: int
    # Proxmox: the nodes that hold the machine's image. Empty means any node.
    locations: Tuple[str, ...] = ()


@dataclass(frozen=True)
class TierLimits:
    """A deploy_order entry's thresholds. They only tighten the backend's own
    limits; None leaves those as they are."""
    # Proxmox: no node ends above this share of its memory, counting the
    # memory promised to machines that have not touched it yet.
    max_memory_percent: Optional[float] = None
    # Every machine and reservation of the portal on the backend.
    max_vms: Optional[int] = None


NO_LIMITS = TierLimits()

# Seconds a health probe waits for a connection and for its answer, instead of
# the minutes a clone or a launch may take.
PROBE_TIMEOUT_SECONDS = 5


@dataclass(frozen=True)
class LabNic:
    """The lab MACs a Proxmox clone's existing NICs carry (app.lab_network.LabNicPlan)."""
    plan: Any


@dataclass(frozen=True)
class VMSpec:
    vmid: int
    vm_name: str
    display_name: str
    backend: str
    template: Mapping[str, Any]  # the backend's resolved template block
    memory_mb: int
    cores: int
    storage_gb: int
    is_entry_point: bool
    entry_slot: Optional[int]    # owner's entry VLAN tag; None when not an entry point
    internal_slot: int           # owner's internal VLAN tag
    expires_at: datetime
    deployment_id: str           # the bundle's vmid_reservation_id
    owner: str                   # student login / group slug / koth
    # Proxmox only: lab MACs for the NICs the clone already gets, and whether
    # the guest is left stopped for an ordered start after every clone exists.
    lab_nic: Optional[LabNic] = None
    defer_start: bool = False

    @property
    def network_slot(self) -> int:
        return self.entry_slot if self.is_entry_point else self.internal_slot


@dataclass(frozen=True)
class LaunchedVM:
    vmid: int
    vm_type: str
    location: str
    network_slot: int
    provider_id: Optional[str] = None
    # False when the start was requested but nobody saw it succeed.
    started: bool = True


@dataclass(frozen=True)
class ManagedResource:
    backend: str
    kind: str  # 'instance' | 'deployment-network' | 'slot-network'
    provider_id: str
    name: str
    vmid: Optional[int] = None
    location: Optional[str] = None
    deployment_id: Optional[str] = None
    network_slot: Optional[int] = None
    expires_at_epoch: Optional[float] = None
    created_at_epoch: Optional[float] = None
    status: Optional[str] = None
    is_template: bool = False
    # A Proxmox guest's 'qemu'/'lxc', which its identity check and a
    # survivor record need; None on the clouds, whose instances' vm_type is
    # the backend name.
    vm_type: Optional[str] = None


class VMBackend(Protocol):
    name: str

    def probe(self) -> None:
        """One cheap read under a short timeout. Raises BackendUnreachable
        when the backend cannot place or manage a machine now because it does
        not answer, and another BackendError when it answers but refuses the
        portal (credentials, permissions)."""
        ...

    def admit_bundle(self, needs: Sequence[MachineNeed], *,
                     reservation_ids: Sequence[str],
                     load_balancing_config: Optional[Mapping],
                     limits: TierLimits = NO_LIMITS) -> List[str]:
        """Reserve capacity for every machine of one deployment, or for none.

        One transaction; returns one location per need, in order. Raises
        CapacityExhausted when the backend is verifiably full,
        InventoryUnavailable when that cannot be told, and a plain
        AdmissionRefused for anything an operator has to fix."""
        ...

    def renew_admission(self, reservation_id: str) -> bool:
        ...

    def release_admission(self, reservation_id: Optional[str]) -> bool:
        ...

    def create(self, spec: VMSpec, location: str, *,
               heartbeat: Callable[[], None]) -> LaunchedVM:
        """A cloud also takes `before_send(request_id)`, called right before
        the one request that can start a machine; when it raises, nothing is
        sent. A cloud raises LaunchRefused when the provider's answer proves
        that nothing was launched. Proxmox, which may try a second VMID,
        takes `on_claim` and `on_task` instead."""
        ...

    def trace_launch(self, ref: VMRef, request_id: str
                     ) -> Tuple[str, Optional[ManagedResource]]:
        """What became of a launch, from one complete fresh read:
        (LAUNCH_FOUND, the live instance), (LAUNCH_GONE, None) when it is
        known to have ended and to have left nothing, or (LAUNCH_UNSEEN, None).
        Raises LaunchUnproven when the launch may still be under way, or the
        VMID is taken but not provably by it, and another BackendError when
        something that would tell cannot be read. Proxmox has trace_launches()
        instead, which answers for many launches from one inventory."""
        ...

    def inspect(self, ref: VMRef) -> str:
        """One of GUEST_MATCH / GUEST_ABSENT / GUEST_MISMATCH / GUEST_UNKNOWN."""
        ...

    def destroy(self, ref: VMRef, policy: DestroyPolicy) -> None:
        """Raises on failure, DestroyRefused when policy or identity forbids it."""
        ...

    def confirm_absent(self, ref: VMRef, error: Optional[Exception] = None) -> bool:
        ...

    def ip_addresses(self, ref: VMRef) -> List[str]:
        """[] when unknown; never ['N/A'] (the UI maps that)."""
        ...

    def status(self, ref: VMRef) -> str:
        """'running' | 'stopped' | 'starting' | 'unknown' | a provider string."""
        ...

    def set_expiry(self, ref: VMRef, expires_at: datetime) -> None:
        """Raises BackendError on failure."""
        ...

    def list_managed(self) -> List[ManagedResource]:
        ...

    def delete_resource(self, resource: ManagedResource) -> None:
        ...

    def cleanup_deployment(self, deployment_id: str) -> None:
        ...

    def ensure_slot(self, slot: int) -> None:
        ...

    def release_slot(self, slot: int) -> None:
        ...

    def has_router(self) -> bool:
        """Whether this site runs a router the portal starts and stops.
        False for Proxmox and for a router-less cloud (its VPN reaches the
        labs through routing the portal does not manage); callers then never
        call the three router methods below."""
        ...

    def ensure_router_running(self) -> None:
        ...

    def stop_router(self) -> bool:
        """Stop the site's router and wait until it is stopped. True only
        when this call issued the stop (False when it was already stopped
        or another caller's stop was in progress)."""
        ...

    def router_stopped(self) -> bool:
        """A fresh read: True only when the provider reports the router
        stopped (always True for a backend without one)."""
        ...
