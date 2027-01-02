"""
Proxmox API service module
Handles all interactions with the Proxmox API
"""

from contextlib import contextmanager
from dataclasses import dataclass
import errno
import hashlib
import importlib
import re
import threading
import time
import logging
import traceback
from typing import Optional, Dict, List, Any, Sequence, Tuple
import requests
from proxmoxer import ProxmoxAPI
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
import urllib3
from . import coordination
from . import production_policy
from .backends.base import (
    BACKEND_PROXMOX, NO_LIMITS, MachineNeed, TierLimits, causes, connection_failed,
    is_unreachable)
from .config import (
    DISTRIBUTED_VM_LOCKS, PROXMOX_HOST, PROXMOX_USER, PROXMOX_PASSWORD,
    PROXMOX_TOKEN_ID, PROXMOX_TOKEN_SECRET, proxmox_tls_verify,
)
from .models import NodeMemoryReservation, VMIDReservation, VMRecord, db

logger = logging.getLogger(__name__)


# Active creates renew this lease every minute. Fifteen minutes is long enough
# to survive one five-minute clone plus transient scheduler stalls, while a
# crashed path eventually heals without a process restart.
RESERVATION_TTL_SECONDS = 15 * 60

# Node-memory and VMID reservations live in the application database (see
# app/coordination.py), so every worker admits and allocates against the
# same ledger. VMID reservations bridge the gap between taking a cluster/DB
# inventory and committing VMRecord rows.
_NODE_RESERVATIONS = NodeMemoryReservation.__table__
_VMID_RESERVATIONS = VMIDReservation.__table__

# Longer than any lifecycle body (a stop plus a destroy, each bounded by
# wait_for_proxmox_task's 300 s), so only a stuck holder makes a waiter fail.
VM_LIFECYCLE_LOCK_TIMEOUT_SECONDS = 30 * 60

# Every mutation of a guest is serialized by VMID. Greenlets of one worker
# queue on a process lock (monkey-patched threading locks coordinate
# greenlets as well as helper threads); with DISTRIBUTED_VM_LOCKS on MySQL a
# named server lock then excludes other workers. Entries are
# reference-counted so the table does not grow forever as the allocation
# high-water mark advances.
_vm_lifecycle_locks: Dict[int, Dict[str, Any]] = {}
_vm_lifecycle_locks_guard = threading.Lock()


@contextmanager
def _process_vm_lifecycle_lock(key: int):
    # Under gevent's monkey patching get_ident() names the greenlet.
    me = threading.get_ident()
    with _vm_lifecycle_locks_guard:
        entry = _vm_lifecycle_locks.get(key)
        if entry is not None and entry['owner'] == me:
            # The lock is not reentrant: waiting here would wait for itself
            # forever, with the VMID locked for every other path too.
            raise RuntimeError(
                f'vm_lifecycle_lock({key}) is already held by this greenlet; '
                'nested acquisition of the same VMID would never return')
        if entry is None:
            entry = {'lock': threading.Lock(), 'users': 0, 'owner': None}
            _vm_lifecycle_locks[key] = entry
        entry['users'] += 1
    try:
        with entry['lock']:
            entry['owner'] = me
            try:
                yield
            finally:
                entry['owner'] = None
    finally:
        with _vm_lifecycle_locks_guard:
            entry['users'] -= 1
            if entry['users'] == 0 and _vm_lifecycle_locks.get(key) is entry:
                _vm_lifecycle_locks.pop(key)


def _mysql_engine_or_none():
    from flask import has_app_context
    if not has_app_context():
        return None
    engine = db.engine
    return engine if engine.dialect.name == 'mysql' else None


def _vm_lifecycle_lock_name(engine, key: int) -> str:
    """GET_LOCK names are global to the MySQL server, so a staging database
    on the same server must not share them. A database name too long for
    MySQL's limit is replaced by a digest of it."""
    database = engine.url.database or ''
    name = f'vm-lifecycle-{database}-{key}'
    if len(name) > coordination.MYSQL_LOCK_NAME_MAX_LENGTH:
        digest = hashlib.sha256(database.encode()).hexdigest()[:16]
        name = f'vm-lifecycle-{digest}-{key}'
    return name


@contextmanager
def vm_lifecycle_lock(vmid: int):
    """Serialize allocation/destruction decisions for one VMID.

    With DISTRIBUTED_VM_LOCKS on MySQL this also holds
    GET_LOCK('vm-lifecycle-<database>-<vmid>') across workers, on a second
    pool connection. Otherwise (the one-worker default, SQLite, callers
    without an app context) it is the process lock only. Re-entering a VMID
    this greenlet already holds raises RuntimeError.
    """
    key = int(vmid)
    with _process_vm_lifecycle_lock(key):
        engine = _mysql_engine_or_none() if DISTRIBUTED_VM_LOCKS else None
        if engine is None:
            yield
            return
        with coordination.mysql_named_lock(
                engine, _vm_lifecycle_lock_name(engine, key),
                VM_LIFECYCLE_LOCK_TIMEOUT_SECONDS):
            yield


def _clear_vmid_reservations() -> None:
    """Clear VMID reservations and the high-water mark for deterministic tests."""
    coordination.reset_for_tests(
        [_VMID_RESERVATIONS], state_rows=[coordination.VMID_ALLOCATOR])


def release_vmid_reservation(reservation_id: Optional[str]) -> bool:
    """Release VMIDs after their VMRecords commit or cleanup completes."""
    if not reservation_id:
        return False
    return coordination.release_lease(_VMID_RESERVATIONS, reservation_id)


def renew_vmid_reservation(reservation_id: Optional[str]) -> bool:
    """Keep an active VMID allocation alive for another TTL window."""
    if not reservation_id:
        return False
    return coordination.renew_lease(
        _VMID_RESERVATIONS, reservation_id, RESERVATION_TTL_SECONDS)


def _purge_expired_vmid_reservations(conn, now: float) -> None:
    expired = conn.execute(
        select(_VMID_RESERVATIONS.c.reservation_id,
               _VMID_RESERVATIONS.c.vmid)
        .where(_VMID_RESERVATIONS.c.expires_at <= now)).all()
    if not expired:
        return
    leaked: Dict[str, List[int]] = {}
    for reservation_id, vmid in expired:
        leaked.setdefault(reservation_id, []).append(vmid)
    for reservation_id, vmids in leaked.items():
        logger.warning("Expired leaked VMID reservation %s (%s)",
                       reservation_id, sorted(vmids))
    conn.execute(delete(_VMID_RESERVATIONS)
                 .where(_VMID_RESERVATIONS.c.expires_at <= now))


def is_vmid_reserved(vmid: int) -> bool:
    """Return whether an unexpired create in any worker owns ``vmid``.

    Fails closed: if the ledger cannot be read, the orphan reaper must keep
    the guest.
    """
    try:
        normalized_vmid = int(vmid)
    except (TypeError, ValueError):
        return False
    now = coordination.lease_clock()
    query = select(_VMID_RESERVATIONS.c.vmid).where(
        _VMID_RESERVATIONS.c.vmid == normalized_vmid,
        _VMID_RESERVATIONS.c.expires_at > now)
    try:
        with coordination.current_engine().connect() as conn:
            row = conn.execute(query).first()
    except SQLAlchemyError:
        logger.warning("Could not read VMID reservations; treating VM %s as "
                       "reserved", normalized_vmid, exc_info=True)
        return True
    return row is not None


def _clear_node_reservations() -> None:
    """Clear admission reservations (used to isolate deterministic tests)."""
    coordination.reset_for_tests([_NODE_RESERVATIONS])


def release_node_reservation(reservation_id: Optional[str]) -> bool:
    """Release a pending admission reservation after success or failure."""
    if not reservation_id:
        return False
    return coordination.release_lease(_NODE_RESERVATIONS, reservation_id)


def renew_node_reservation(reservation_id: Optional[str]) -> bool:
    """Keep an active creation reservation alive for another TTL window."""
    if not reservation_id:
        return False
    return coordination.renew_lease(
        _NODE_RESERVATIONS, reservation_id, RESERVATION_TTL_SECONDS)


def open_reservations(conn, now: float) -> List[Any]:
    """Every (reservation_id, node, memory_bytes) that still stands for a
    machine without a record, inside an admission transaction.

    A bundle's leases are named '<deployment>:<n>' and released just after
    its records commit. Between the two the machines would count twice, and a
    deployment admitted at that moment would be turned away early.
    """
    table = _NODE_RESERVATIONS
    expired = conn.execute(
        select(table.c.reservation_id, table.c.node, table.c.memory_bytes)
        .where(table.c.expires_at <= now)).all()
    for reservation_id, node, memory_bytes in expired:
        logger.warning(
            "Expired leaked admission reservation %s on %s (%.2fGB)",
            reservation_id, node, memory_bytes / (1024 ** 3))
    if expired:
        conn.execute(delete(table).where(table.c.expires_at <= now))
    rows = conn.execute(select(
        table.c.reservation_id, table.c.node, table.c.memory_bytes)).all()
    if not rows or not coordination.is_application_database(conn.engine):
        return rows
    records = VMRecord.__table__
    recorded = set(conn.execute(
        select(records.c.deployment_id)
        .where(records.c.destroyed == False,  # noqa: E712
               records.c.deployment_id.in_(
                   {row.reservation_id.partition(':')[0] for row in rows}))
    ).scalars())
    return [row for row in rows
            if row.reservation_id.partition(':')[0] not in recorded]


def _reserved_by_node(reservations) -> Dict[str, int]:
    totals: Dict[str, int] = {}
    for row in reservations:
        totals[row.node] = totals.get(row.node, 0) + int(row.memory_bytes)
    return totals


def live_machine_count(conn, backend: str) -> int:
    """The portal's live records on `backend`, inside an admission transaction."""
    # The process-local store (no app context) has no VMRecords.
    if not coordination.is_application_database(conn.engine):
        return 0
    records = VMRecord.__table__
    return int(conn.execute(
        select(func.count())
        .select_from(records)
        .where(records.c.backend == backend,
               records.c.destroyed == False)  # noqa: E712
    ).scalar_one())


def _apply_memory_admission(
        nodes: List[Dict[str, Any]],
        vm_records: List[Any],
        guest_resources: List[Dict[str, Any]],
        reserved_by_node: Dict[str, int]) -> List[Dict[str, Any]]:
    """Annotate node snapshots with app-owned commitment and reservations."""
    guest_memory: Dict[int, int] = {}
    for guest in guest_resources or []:
        try:
            guest_memory[int(guest['vmid'])] = max(0, int(guest.get('mem', 0)))
        except (KeyError, TypeError, ValueError):
            continue

    committed_by_node: Dict[str, int] = {}
    for record in vm_records:
        if getattr(record, 'destroyed', False):
            continue
        node = getattr(record, 'node', None)
        try:
            vmid = int(record.vmid)
            configured = max(0, int(record.memory or 0)) * 1024 * 1024
        except (AttributeError, TypeError, ValueError):
            continue
        unrealized = max(0, configured - guest_memory.get(vmid, 0))
        committed_by_node[node] = committed_by_node.get(node, 0) + unrealized

    annotated = []
    for original in nodes:
        node = dict(original)
        node_name = node['node']
        available = node.get('memory_available', node.get('memory_free', 0))
        committed = committed_by_node.get(node_name, 0)
        reserved = reserved_by_node.get(node_name, 0)
        node['memory_available'] = available
        node['memory_committed'] = committed
        node['memory_reserved'] = reserved
        node['memory_effective_available'] = available - committed - reserved
        annotated.append(node)
    return annotated


def _load_live_vm_records(conn) -> List[Any]:
    # Read inside the admission transaction, which began after the admission
    # lock: every VMRecord committed before another worker released its
    # reservation is visible, so that memory is counted once, not zero times.
    # The process-local store (no app context) has no VMRecords.
    if not coordination.is_application_database(conn.engine):
        return []
    records = VMRecord.__table__
    return conn.execute(
        select(records.c.vmid, records.c.node, records.c.memory,
               records.c.destroyed)
        .where(records.c.destroyed == False)).all()  # noqa: E712


def is_proxmox_not_found(exc: Exception) -> bool:
    """Return whether an error hints that the requested VM may be absent.

    This is never sufficient evidence for retiring a VMRecord: corrupt
    configs produce the same ``does not exist`` response while the guest
    remains in cluster inventory. Call ``confirm_proxmox_absence`` before
    treating this hint as terminal.
    """
    return (
        getattr(exc, 'status_code', None) == 404
        or 'does not exist' in str(exc).lower()
    )


class ProxmoxClientError(Exception):
    """A Proxmox client error whose message has its credentials removed.

    The original exception is not chained: a printed traceback includes a
    chained exception's message, unredacted. Its `status_code` is kept,
    because callers decide on it (is_proxmox_not_found).
    """

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code

    @classmethod
    def from_error(cls, error: BaseException) -> 'ProxmoxClientError':
        if isinstance(error, ProxmoxClientError):
            return error
        if isinstance(error, requests.RequestException):
            return connection_failure(error)
        return cls(describe_error(error), getattr(error, 'status_code', None))


class ProxmoxConnectionError(ProxmoxClientError):
    """Proxmox gave no usable connection. Students see the message, so it is
    always the same text; `detail`, without credentials, is for staff only."""

    def __init__(self, detail: str = '', status_code: Optional[int] = None):
        super().__init__("The lab server cannot be reached right now. Try again later.",
                         status_code)
        self.detail = detail


class ProxmoxUnreachable(ProxmoxConnectionError):
    """Proxmox did not answer at all. `timed_out` is whether finding that out
    took a timeout, so that asking again at once would take another."""
    unreachable = True

    def __init__(self, detail: str = '', *, timed_out: bool = False):
        super().__init__(detail)
        self.timed_out = timed_out


def gave_no_answer(error: BaseException) -> bool:
    """Whether `error` leaves open what Proxmox (or the backend whose error it
    is) would have said: no connection, a timeout, or a failure on the server's
    side. A rejected credential, a missing permission or an untrusted
    certificate is an answer an operator must fix, so those are False.

    Wider than is_unreachable(), which only means that the whole server is
    silent: a deploy goes to the next backend for both."""
    if is_unreachable(error):
        return True
    status = getattr(error, 'status_code', None)
    if isinstance(status, int):
        return status >= 500
    return connection_failed(error)


def staff_reason(error: BaseException) -> str:
    """Why `error` happened, without credentials, for staff only."""
    return getattr(error, 'detail', '') or describe_error(error)


REDACTED = '[redacted]'
# Header and cookie values that carry a credential, in an error message or a
# repr of a request: an API token, a ticket, or the CSRF token paired with it.
_CREDENTIAL_FIELDS = re.compile(
    r'(PVEAPIToken=|PVEAuthCookie=|CSRFPreventionToken[\'"]?\s*[:=]\s*[\'"]?)[^\s\'",;]*')


def redact_credentials(text: str) -> str:
    """`text` with the configured Proxmox secrets and any token, ticket or
    CSRF value replaced by a marker.

    A rejected Authorization header is quoted back by the HTTP stack, so an
    exception message or traceback can hold the token secret verbatim, or
    with its control characters escaped the way repr() writes them.
    """
    for secret in (PROXMOX_TOKEN_SECRET, PROXMOX_PASSWORD):
        if not secret:
            continue
        for form in {secret, secret.strip(), repr(secret)[1:-1]}:
            if form:
                text = text.replace(form, REDACTED)
    return _CREDENTIAL_FIELDS.sub(lambda match: match.group(1) + REDACTED, text)


def describe_error(error: BaseException) -> str:
    """One-line description of a Proxmox client error, safe to log."""
    return redact_credentials(f"{type(error).__name__}: {error}")


def redacted_traceback(error: BaseException) -> str:
    """The full traceback of `error`, chained causes included, safe to log."""
    return redact_credentials(''.join(
        traceback.format_exception(type(error), error, error.__traceback__)))


def _timed_out(error: BaseException) -> bool:
    # The kernel reports its own timeouts, "no route to host" for one after
    # several seconds without an ARP answer, as plain connection errors.
    return any(isinstance(cause, (requests.Timeout, urllib3.exceptions.ReadTimeoutError))
               or getattr(cause, 'errno', None) in (errno.ETIMEDOUT, errno.EHOSTUNREACH)
               for cause in causes(error))


def connection_failure(error: BaseException) -> ProxmoxConnectionError:
    """Log why Proxmox gave no usable connection and return the error to
    raise. Raise it outside the handler of `error`, whose text is unredacted."""
    detail = describe_error(error)
    logger.error("Proxmox connection failed: %s", detail)
    if connection_failed(error):
        return ProxmoxUnreachable(detail, timed_out=_timed_out(error))
    return ProxmoxConnectionError(detail, getattr(error, 'status_code', None))


# Seconds to wait for a connection, for the login or first answer on it, for a
# read, and for a change such as a clone or a delete, which may take minutes.
CONNECT_TIMEOUT_SECONDS = 10
OPEN_TIMEOUT_SECONDS = 10
READ_TIMEOUT_SECONDS = 15
CHANGE_TIMEOUT_SECONDS = 300


class _DeadlineSession:
    """proxmoxer's HTTP session with a deadline that suits each request, and
    connection errors that are typed and safe to show."""

    def __init__(self, session, connect: float, read: float):
        self._session = session
        self._read = (connect, read)
        self._change = (connect, CHANGE_TIMEOUT_SECONDS)

    def request(self, method, url, timeout=None, **kwargs):
        if timeout is None:
            timeout = self._read if method == 'GET' else self._change
        try:
            return self._session.request(method, url, timeout=timeout, **kwargs)
        except requests.RequestException as error:
            failure = connection_failure(error)
        raise failure


def get_proxmox_connection(timeout: Optional[float] = None) -> ProxmoxAPI:
    """
    Create and return a Proxmox API connection

    Uses token authentication if credentials are provided, otherwise falls back to password auth.
    Either way the server has answered once: a caller never gets a client for
    a server that is unreachable.

    `timeout` replaces the seconds allowed for the connect, the login and each
    read, for example for a quick health check. Changes keep theirs.

    Returns:
        ProxmoxAPI: Connected Proxmox API instance

    Raises:
        ProxmoxUnreachable: If Proxmox does not answer.
        ProxmoxConnectionError: If the token settings are malformed, or
        Proxmox refuses the login or its certificate is not trusted.
    """
    # A malformed token would only fail inside a later request, with an error
    # that quotes the Authorization header. Refuse it before it is used. The
    # production-only UUID rule is startup's concern: it is about a usable
    # secret, not a safe header.
    token_problems = production_policy.proxmox_token_problems(
        PROXMOX_USER, PROXMOX_TOKEN_ID, PROXMOX_TOKEN_SECRET, production=False)
    if token_problems:
        detail = "; ".join(f"{key} {problem}" for key, problem in token_problems)
        logger.error("Refusing to connect to Proxmox: %s", detail)
        raise ProxmoxConnectionError(detail)
    verify = proxmox_tls_verify()
    connect = timeout or CONNECT_TIMEOUT_SECONDS
    opening = (connect, timeout or OPEN_TIMEOUT_SECONDS)
    try:
        if PROXMOX_TOKEN_ID and PROXMOX_TOKEN_SECRET:
            proxmox = ProxmoxAPI(
                PROXMOX_HOST,
                user=PROXMOX_USER,
                token_name=PROXMOX_TOKEN_ID,
                token_value=PROXMOX_TOKEN_SECRET,
                verify_ssl=verify,
                timeout=opening
            )
            # A password logs in here; a token client has sent nothing yet.
            proxmox.version.get()
        else:
            proxmox = ProxmoxAPI(
                PROXMOX_HOST,
                user=PROXMOX_USER,
                password=PROXMOX_PASSWORD,
                verify_ssl=verify,
                timeout=opening
            )
    except Exception as e:
        failure = connection_failure(e)
    else:
        proxmox._store['session'] = _DeadlineSession(
            proxmox._store['session'], connect, timeout or READ_TIMEOUT_SECONDS)
        return proxmox
    # Raised outside the handler so the client's exception, which would print
    # unredacted, is not attached even as context.
    raise failure


# --- cluster VM inventory ---------------------------------------------------
# One `cluster/resources` call answers "does this vmid exist anywhere in the
# cluster?" for every VM at once. It is the only authority we have for that
# question: a per-VM `config.get()` cannot tell a deleted VM apart from a
# corrupted config or a network blip, because Proxmox answers all three with
# a 5xx. Deleting a database row on the strength of a failed config read is
# what used to orphan live VMs — see `_verify_vm_exists`.
_vm_index_lock = threading.Lock()
_vm_index_cache: Optional[Dict[int, Dict[str, Any]]] = None
_vm_index_fetched_at = 0.0
VM_INDEX_MAX_AGE = 8.0
# Freshness a caller must demand before acting on "this vmid is absent".
# Short enough that the answer is current; long enough that one `/list`
# render with several unreadable VMs still costs one cluster call, not one
# per VM.
VM_INDEX_DECISION_MAX_AGE = 1.0
# How old a fallback snapshot may be before it stops being served at all.
# Serving an ancient snapshot during an outage makes every VM read as
# present, so the page shows a healthy class while nothing is reachable.
VM_INDEX_STALE_CEILING = 120.0


def get_cluster_vm_index(proxmox: ProxmoxAPI, *,
                         max_age: float = VM_INDEX_MAX_AGE,
                         allow_stale: bool = True
                         ) -> Dict[int, Dict[str, Any]]:
    """`{vmid: {vmid, name, node, type, status}}` for every VM in the cluster.

    Cached, because a single `/list` render asks about dozens of VMs.

    Callers deciding whether a VM is GONE must pass
    `max_age=VM_INDEX_DECISION_MAX_AGE, allow_stale=False`. With
    `allow_stale=True` an API failure falls back to the last good
    snapshot, which is fine for display but catastrophic for a delete
    decision: during a Proxmox outage an old snapshot would "confirm"
    that a live VM is absent, which is the exact data loss this guards
    against. `allow_stale=False` raises instead, and the caller degrades
    to "unknown". ProxmoxUnreachable is always raised: whatever the caller
    asks next would only wait for another timeout.
    """
    global _vm_index_cache, _vm_index_fetched_at
    now = time.monotonic()
    with _vm_index_lock:
        if (_vm_index_cache is not None
                and now - _vm_index_fetched_at < max_age):
            return _vm_index_cache
    failure = None
    try:
        rows = proxmox.cluster.resources.get(type='vm')
    except Exception as e:
        failure = ProxmoxClientError.from_error(e)
    if failure is not None:
        # Raised here, outside the handler, so the client's exception is not
        # even attached as context: every caller logs or wraps this one.
        if not allow_stale or is_unreachable(failure):
            raise failure
        with _vm_index_lock:
            age = now - _vm_index_fetched_at
            if _vm_index_cache is not None and age < VM_INDEX_STALE_CEILING:
                logger.warning("cluster/resources failed (%s); using a %.1fs-old "
                               "snapshot", failure, age)
                return _vm_index_cache
            if _vm_index_cache is not None:
                # Past the ceiling the snapshot stops being a useful answer
                # and becomes a lie that hides the outage: every VM would
                # short-circuit to PRESENT and the dashboard would report a
                # healthy class while nothing is reachable. Note that
                # _vm_index_fetched_at is NOT refreshed on this path, so the
                # age keeps growing for as long as the outage lasts.
                logger.error("cluster/resources failed (%s) and the cached "
                             "snapshot is %.0fs old, past the %.0fs ceiling; "
                             "reporting the outage instead", failure, age,
                             VM_INDEX_STALE_CEILING)
        raise failure
    index: Dict[int, Dict[str, Any]] = {}
    for row in rows or []:
        try:
            vmid = int(row['vmid'])
        except (KeyError, TypeError, ValueError):
            continue
        index[vmid] = {
            'vmid': vmid,
            'name': row.get('name'),
            'node': row.get('node'),
            'type': row.get('type'),
            'status': row.get('status'),
        }
        # ProxmoxBackend.list_managed must tell templates from guests without
        # a per-guest config read. Only when the row reports it, so an entry
        # for a row without the field keeps exactly its previous shape.
        if 'template' in row:
            index[vmid]['template'] = row['template']
    with _vm_index_lock:
        _vm_index_cache = index
        _vm_index_fetched_at = time.monotonic()
    return index


_GENERATION_LINE = re.compile(r'^Deployment: (\S+)(?: (\S+))?\s*$', re.MULTILINE)


def guest_description(expires_at, deployment_id: Optional[str] = None,
                      generation: Optional[str] = None) -> str:
    """The notes of a guest. The orphan reaper parses the first line. The
    second ties the guest to the deployment that made it: a name and a VMID
    can come back on another guest, for example from a backup."""
    text = f'Expires: {expires_at.isoformat()}'
    if deployment_id:
        text += f'\nDeployment: {deployment_id}' + (f' {generation}' if generation else '')
    return text


def described_generation(config: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """(deployment id, generation) from a guest's notes; None where absent."""
    description = config.get('description')
    match = _GENERATION_LINE.search(description) if isinstance(description, str) else None
    return match.groups() if match else (None, None)


def is_deployments_own_guest(proxmox: ProxmoxAPI, vmid: int, *, node: str, vm_type: str,
                             deployment_id: Optional[str]) -> bool:
    """Whether the guest is the very one `deployment_id` created. Proxmox gives
    a QEMU guest a new vmgenid when it is cloned or restored, so a copy that
    kept the notes still differs. Raises when the config cannot be read."""
    config = getattr(proxmox.nodes(node), vm_type)(vmid).config.get()
    made_by, generation = described_generation(config)
    return (deployment_id is not None and made_by == deployment_id
            and (config.get('vmgenid') or None) == generation)


def launched_by(config: Dict[str, Any], vm_type: str,
                deployment_id: Optional[str]) -> Optional[bool]:
    """Whether the guest with this config is the one `deployment_id` asked for.

    None while nobody can tell: the guest is being created, and Proxmox writes
    its name and its notes in one step later on. The notes get the vmgenid only
    once the clone is done, so a guest without one there is still ours; a
    restored copy, whose vmgenid differs, is not."""
    made_by, generation = described_generation(config)
    if deployment_id and made_by == deployment_id:
        return generation in (None, config.get('vmgenid') or None)
    named = config.get('hostname' if vm_type == 'lxc' else 'name')
    return False if named or made_by else None


def reservation_backend(node: str) -> str:
    """The backend an admission reservation is for: a cloud reserves under its
    own name, Proxmox under the name of a node."""
    from .config import CLOUD_BACKENDS
    return node if node in CLOUD_BACKENDS else BACKEND_PROXMOX


VM_GUEST_MATCH = 'match'
VM_GUEST_ABSENT = 'absent'
VM_GUEST_MISMATCH = 'mismatch'
VM_GUEST_UNKNOWN = 'unknown'


def _configured_guest_name(
        proxmox: ProxmoxAPI, vmid: int, *, node: str, vm_type: str
) -> Tuple[Optional[str], Optional[Exception]]:
    """(name, None) from the guest's own config on `node`, the name None when
    the config has none; (None, error) when the config cannot be read.

    The config file is written by the clone itself, so it is authoritative
    the moment the clone returns; `/cluster/resources` takes its `name` from
    pvestatd's ~10 s status broadcast instead.
    """
    try:
        config = getattr(proxmox.nodes(node), vm_type)(vmid).config.get()
        return config.get('hostname' if vm_type == 'lxc' else 'name'), None
    except Exception as error:
        logger.warning("Cannot read config of VM %s on %s to verify its "
                       "identity: %s", vmid, node, describe_error(error))
        return None, error


def inspect_vm_guest(proxmox: ProxmoxAPI, vmid: int, *, node: str,
                     vm_name: str, vm_type: str) -> str:
    """Read fresh inventory and verify the VMID still names the intended guest.

    A replacement at the same VMID must never inherit a stale destroy request.
    ``unknown`` fails closed when inventory cannot be read.

    For about 10 s after a clone, `/cluster/resources` reports the guest's
    `name` as empty, or as the previous guest's name at a reused VMID: node
    and type come from the cluster's VM list and are current, the name comes
    from the periodic status broadcast. The guest's own config on the
    expected node therefore decides, whatever name is listed. A config that
    names another guest, or none, refuses.

    A guest whose config Proxmox reports as unusable has no name to read, and
    matches by its listed one: creating a guest writes its config first, so
    the guest that replaced another always has a config that answers. A read
    that merely failed (timeout, refused login) says nothing: ``unknown``.

    Raises ProxmoxUnreachable when Proxmox itself does not answer, so that a
    caller with more guests can stop.
    """
    try:
        index = get_cluster_vm_index(
            proxmox, max_age=0, allow_stale=False)
    except ProxmoxUnreachable:
        raise
    except Exception as error:
        logger.warning(
            "Cannot verify identity for VM %s before mutation: %s",
            vmid, describe_error(error))
        return VM_GUEST_UNKNOWN

    try:
        entry = index.get(int(vmid))
    except (TypeError, ValueError):
        return VM_GUEST_UNKNOWN
    if entry is None:
        return VM_GUEST_ABSENT
    if entry.get('node') == node and entry.get('type') == vm_type:
        # Imported lazily: app.routes imports this module.
        from .routes.utils import _looks_unreadable
        listed = entry.get('name')
        configured, error = _configured_guest_name(
            proxmox, int(vmid), node=node, vm_type=vm_type)
        if is_unreachable(error):
            # Perhaps only this guest's node is silent. This raises when
            # Proxmox is.
            get_cluster_vm_index(proxmox, max_age=0, allow_stale=False)
        if error is None and configured == vm_name:
            if listed != vm_name:
                logger.info(
                    "VM %s: inventory still lists name %r; its config names %s",
                    vmid, listed, vm_name)
            return VM_GUEST_MATCH
        if error is not None and listed == vm_name:
            return (VM_GUEST_MATCH if _looks_unreadable(error)
                    else VM_GUEST_UNKNOWN)
        logger.warning(
            "Refusing to mutate VMID %s: expected %s/%s/%s, found %s/%s/%s "
            "(config name %r)",
            vmid, node, vm_type, vm_name,
            entry.get('node'), entry.get('type'), entry.get('name'),
            configured)
        return VM_GUEST_MISMATCH
    logger.warning(
        "Refusing to mutate VMID %s: expected %s/%s/%s, found %s/%s/%s",
        vmid, node, vm_type, vm_name,
        entry.get('node'), entry.get('type'), entry.get('name'))
    return VM_GUEST_MISMATCH


def confirm_proxmox_absence(proxmox: ProxmoxAPI, vmid: int,
                            error: Optional[Exception] = None) -> bool:
    """Confirm an absence-like error against a fresh, non-stale inventory."""
    if error is not None and not is_proxmox_not_found(error):
        return False
    try:
        index = get_cluster_vm_index(
            proxmox, max_age=0, allow_stale=False)
        return int(vmid) not in index
    except Exception as inventory_error:
        logger.warning(
            "Could not confirm absence of VM %s after %s: %s",
            vmid, error and describe_error(error), describe_error(inventory_error))
        return False


def reset_cluster_vm_index() -> None:
    """Forget the cached inventory.

    Call after creating or destroying VMs so the next lookup reflects the
    change instead of an up-to-8s-old snapshot. Matters most on the
    destroy path: Proxmox reuses vmids, and a stale entry would make a
    brand-new VM look present on the strength of its predecessor.
    """
    global _vm_index_cache, _vm_index_fetched_at
    with _vm_index_lock:
        _vm_index_cache = None
        _vm_index_fetched_at = 0.0


def wait_for_proxmox_task(proxmox: ProxmoxAPI, node: str, upid: str,
                          timeout: int = 300, poll_interval: int = 3) -> Dict[str, Any]:
    """
    Monitor a Proxmox task until completion

    Args:
        proxmox: ProxmoxAPI connection
        node: Node where task is running
        upid: Task UPID returned from async operations
        timeout: Max seconds to wait (default 5 minutes)
        poll_interval: Seconds between status checks

    Returns:
        dict: {'success': bool, 'status': str, 'error': str}

    Raises:
        TimeoutError: If task exceeds timeout
    """
    start_time = time.time()

    while time.time() - start_time < timeout:
        try:
            task_status = proxmox.nodes(node).tasks(upid).status.get()
            status = task_status.get('status')
            exitstatus = task_status.get('exitstatus')

            if status == 'stopped':
                if exitstatus == 'OK':
                    return {'success': True, 'status': status}
                else:
                    error = task_status.get('errors', 'Unknown error')
                    return {'success': False, 'status': status, 'error': error}

            time.sleep(poll_interval)

        except Exception as e:
            logger.warning("Failed to check task status: %s", describe_error(e))
            time.sleep(poll_interval)

    raise TimeoutError(f"Task {upid} did not complete within {timeout}s")


class VMIDRangeExhausted(RuntimeError):
    """VMID_RANGE has no room left for the requested contiguous block."""


def get_next_available_vmid(
        proxmox: Optional[ProxmoxAPI] = None, *,
        count: int = 1,
        reservation_id: str) -> int:
    """Reserve and return the first VMID in a contiguous free block.

    The block comes from one transaction holding the allocator row, which
    also stores the high-water mark, so two workers or greenlets can never
    receive overlapping blocks. The mark, not the inventory snapshot,
    serializes the app's own allocations; the Proxmox read therefore runs
    before the lock and never holds it across a network call.

    ``proxmox`` is None on a portal without Proxmox: there is no cluster
    inventory to avoid, and the mark, every VMRecord and the live
    reservations still bound the block.

    ``reservation_id`` may be reused to extend a deployment's reservation
    when a defensive duplicate-VMID retry needs a fresh ID. Callers release
    it only after every VMRecord commits or cleanup has completed.

    With ``VMID_RANGE`` set to (lo, hi), every source of the high-water value
    counts only VMIDs inside [lo, hi], so a portal beside production never
    follows production's VMIDs upward; the block starts at lo at the latest
    and VMIDRangeExhausted is raised, before anything is reserved, when it
    would pass hi. The stored mark never decreases in either mode.
    """
    if count < 1:
        raise ValueError('VMID reservation count must be at least 1')
    if not reservation_id:
        raise ValueError('VMID reservation identifier is required')
    settings = importlib.import_module('app.config')
    if settings.VMID_RANGE_ERROR:
        raise ValueError(settings.VMID_RANGE_ERROR)
    vmid_range = settings.VMID_RANGE

    def counted(vmid: int) -> bool:
        return vmid_range is None or vmid_range[0] <= vmid <= vmid_range[1]

    inventory_max = 0
    rows = proxmox.cluster.resources.get(type='vm') if proxmox is not None else []
    for row in rows or []:
        try:
            vmid = int(row['vmid'])
        except (KeyError, TypeError, ValueError):
            continue
        if counted(vmid):
            inventory_max = max(inventory_max, vmid)

    engine = coordination.current_engine()
    table = _VMID_RESERVATIONS

    def max_in_range(conn, column):
        query = select(func.max(column))
        if vmid_range is not None:
            query = query.where(column.between(*vmid_range))
        return conn.execute(query).scalar()

    def allocate(conn) -> int:
        now = coordination.lease_clock()
        _purge_expired_vmid_reservations(conn, now)
        mark = coordination.read_state(conn, coordination.VMID_ALLOCATOR)
        max_vmid = max(inventory_max, mark if counted(mark) else 0)
        # Destroyed rows remain unique-indexed, so the database is part of
        # the allocation namespace even after the Proxmox guest is gone.
        if coordination.is_application_database(engine):
            db_max = max_in_range(conn, VMRecord.__table__.c.vmid)
            if db_max is not None:
                max_vmid = max(max_vmid, int(db_max))
        reserved_max = max_in_range(conn, table.c.vmid)
        if reserved_max is not None:
            max_vmid = max(max_vmid, int(reserved_max))

        if vmid_range is None:
            base_vmid = max_vmid + 1
        else:
            low, high = vmid_range
            base_vmid = max(low - 1, max_vmid) + 1
            # Raised inside the locked transaction, before any insert, so
            # the rollback leaves every reservation and the mark untouched.
            if base_vmid + count - 1 > high:
                raise VMIDRangeExhausted(
                    f'VMID_RANGE {low}-{high} has no room for {count} more '
                    f'VMID(s) after {base_vmid - 1}')
        expires_at = now + RESERVATION_TTL_SECONDS
        conn.execute(insert(table), [
            {'vmid': vmid, 'reservation_id': reservation_id,
             'expires_at': expires_at}
            for vmid in range(base_vmid, base_vmid + count)
        ])
        # A reused identifier keeps one expiry for all of its VMIDs.
        conn.execute(
            update(table)
            .where(table.c.reservation_id == reservation_id)
            .values(expires_at=expires_at))
        # Unset, base_vmid is already above the mark, so this is the plain
        # write; a range below the mark must not lower it for an unranged run.
        coordination.write_state(
            conn, coordination.VMID_ALLOCATOR, max(mark, base_vmid + count - 1))
        return base_vmid

    base_vmid = coordination.run_locked(
        engine, coordination.VMID_ALLOCATOR, allocate)
    coordination.remember_lease_engine(table, reservation_id, engine)
    return base_vmid


def get_node_resources(proxmox: ProxmoxAPI, node_name: str) -> Dict[str, Any]:
    """
    Get resource usage statistics for a specific node

    Args:
        proxmox: Proxmox API connection
        node_name: Name of the node

    Returns:
        dict: Resource usage with keys:
            - cpu_usage (float): CPU usage percentage (0-100)
            - memory_usage (float): Memory usage percentage (0-100)
            - memory_available (int): Reclaimable memory in bytes
            - memory_free (int): Legacy alias for memory_available
            - memory_linux_free (int): Linux MemFree in bytes
            - memory_used (int): Memory in use in bytes
            - memory_total (int): Total memory in bytes
            - cpu_count (int): Number of CPU cores
            - online (bool): Whether node is online
            - read_error (Exception): why the status could not be read; the
              key is absent when it was
    """
    try:
        status = proxmox.nodes(node_name).status.get()
        
        # Calculate usage percentages
        cpu_usage = status.get('cpu', 0) * 100  # Convert to percentage
        memory = status.get('memory', {})
        memory_total = memory.get('total', 1)
        memory_used = memory.get('used', 0)
        # Linux MemFree excludes cache and ZFS ARC. Admission uses
        # MemAvailable, while retaining the old memory_free key as an alias
        # because the admin JSON endpoint already exposes that name.
        memory_linux_free = memory.get('free', 0)
        # A missing or null 'available' falls back to total - used; a real 0
        # stays 0. Clamp bad data into [0, total] so a corrupt report can
        # neither go negative nor claim more memory than the node has.
        memory_available = memory.get('available')
        if memory_available is None:
            memory_available = memory_total - memory_used
        memory_available = max(0, min(memory_available, memory_total))
        memory_usage = (memory_used / memory_total * 100) if memory_total > 0 else 0
        
        # Node is online if we can get its status and it has valid uptime
        is_online = status.get('uptime', 0) > 0
        
        return {
            'node': node_name,
            'cpu_usage': round(cpu_usage, 2),
            'memory_usage': round(memory_usage, 2),
            'memory_available': memory_available,
            'memory_free': memory_available,
            'memory_linux_free': memory_linux_free,
            'memory_used': memory_used,
            'memory_total': memory_total,
            'cpu_count': status.get('cpuinfo', {}).get('cpus', 1),
            'online': is_online
        }
    except Exception as e:
        logger.error("Error getting node resources for %s: %s", node_name, describe_error(e))
        return {
            'node': node_name,
            'cpu_usage': 100.0,
            'memory_usage': 100.0,
            'memory_available': 0,
            'memory_free': 0,
            'memory_linux_free': 0,
            'memory_used': 0,
            'memory_total': 1,
            'cpu_count': 1,
            'online': False,
            'read_error': e,
        }


def read_nodes(proxmox: ProxmoxAPI) -> Tuple[List[Dict[str, Any]], Optional[Exception]]:
    """(one get_node_resources() row per cluster node, the error that cut the
    list short or None). `listed_offline` marks a node the cluster itself
    reports as down, whose failed status read is expected."""
    rows = []
    try:
        for node in proxmox.nodes.get():
            row = get_node_resources(proxmox, node['node'])
            row['listed_offline'] = node.get('status') == 'offline'
            rows.append(row)
    except Exception as e:
        logger.error("Error getting cluster resources: %s", describe_error(e))
        return rows, e
    return rows, None


def get_all_nodes_resources(proxmox: ProxmoxAPI) -> List[Dict[str, Any]]:
    """
    Get resource usage for all nodes in the cluster

    Args:
        proxmox: Proxmox API connection

    Returns:
        list: List of dictionaries containing resource info for each node
    """
    return read_nodes(proxmox)[0]


def promised_memory(node: Dict[str, Any]) -> int:
    """Bytes in use on an admission-annotated node plus what the portal's
    machines there may still claim."""
    return node['memory_used'] + node['memory_committed'] + node['memory_reserved']


def _unsuitable(node: Dict[str, Any], required_memory_mb: int, required_cores: int,
                cpu_threshold: float, memory_threshold: float,
                max_memory_percent: Optional[float] = None) -> Optional[str]:
    """Why the machine cannot go on `node` now, or None when it can.

    max_memory_percent: the node may not end above this share of its memory
    with the machine on it, promised memory included; None for no such limit.
    """
    if not node['online']:
        return 'offline'
    if node['cpu_usage'] > cpu_threshold:
        return f"CPU usage {node['cpu_usage']}% exceeds threshold {cpu_threshold}%"
    if node['memory_usage'] > memory_threshold:
        return f"Memory usage {node['memory_usage']}% exceeds threshold {memory_threshold}%"

    # Preserve the existing 10% headroom, but apply it to effective
    # availability after app-owned ramp-up commitments and reservations.
    required_memory_bytes = max(0, required_memory_mb) * 1024 * 1024 * 1.1
    effective = node.get(
        'memory_effective_available',
        node.get('memory_available', node.get('memory_free', 0)))
    if effective < required_memory_bytes:
        return (
            'insufficient effective memory '
            '(%.2fGB available, %.2fGB committed, %.2fGB reserved, '
            '%.2fGB effective; need %.2fGB including buffer)' % (
                node.get('memory_available', 0) / (1024 ** 3),
                node.get('memory_committed', 0) / (1024 ** 3),
                node.get('memory_reserved', 0) / (1024 ** 3),
                effective / (1024 ** 3),
                required_memory_bytes / (1024 ** 3)))
    if max_memory_percent is not None:
        promised = promised_memory(node) + max(0, required_memory_mb) * 1024 * 1024
        if promised * 100 > max_memory_percent * node['memory_total']:
            return f'it would end above {max_memory_percent:g}% of its memory'
    if node['cpu_count'] < required_cores:
        return (f"Insufficient CPU cores ({node['cpu_count']} cores, "
                f"need {required_cores})")
    return None


def _filter_suitable_nodes(all_nodes: List[Dict[str, Any]], required_memory_mb: int,
                           required_cores: int, cpu_threshold: float, memory_threshold: float,
                           max_memory_percent: Optional[float] = None
                           ) -> List[Dict[str, Any]]:
    """The nodes the machine can go on now; the log says why the others not."""
    suitable_nodes = []
    for node in all_nodes:
        reason = _unsuitable(node, required_memory_mb, required_cores,
                             cpu_threshold, memory_threshold, max_memory_percent)
        if reason is None:
            suitable_nodes.append(node)
        else:
            logger.info("Skipping %s: %s", node['node'], reason)
    return suitable_nodes


def _score_nodes(nodes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Score nodes by resources left after commitments and reservations.

    Higher score indicates better resource availability.
    Weight factors: CPU (30%), Memory % (30%), Effective Memory GB (40%)

    Args:
        nodes: Nodes to score (modifies in-place)

    Returns:
        list: Nodes with 'score' field added, sorted by score (descending)
    """
    for node in nodes:
        cpu_score = 100 - node['cpu_usage']
        memory_score = 100 - node['memory_usage']
        effective_memory_gb = node.get(
            'memory_effective_available',
            node.get('memory_available', node.get('memory_free', 0)),
        ) / (1024 ** 3)

        node['score'] = (
            (cpu_score * 0.3)
            + (memory_score * 0.3)
            + (effective_memory_gb * 10 * 0.4)
        )

    # Sort by score (highest first)
    nodes.sort(key=lambda x: x['score'], reverse=True)
    return nodes


def _select_node_weighted_random(scored_nodes: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Select node using weighted random distribution.

    Nodes with higher scores have higher probability of selection,
    but lower-scored nodes can still be selected to distribute load.

    Args:
        scored_nodes: Nodes with 'score' field, sorted by score

    Returns:
        dict: Selected node
    """
    import random

    if len(scored_nodes) == 1:
        return scored_nodes[0]

    total_score = sum(node['score'] for node in scored_nodes)

    if total_score > 0:
        # Weighted random selection
        rand = random.uniform(0, total_score)
        cumulative = 0

        for node in scored_nodes:
            cumulative += node['score']
            if rand <= cumulative:
                return node

    # Fallback: return first (highest scored) node
    return scored_nodes[0]


def machines_in_use(backends: Sequence[str]) -> Dict[str, int]:
    """Live machines, open reservations and unsettled launches per backend, as
    admission counts them against max_vms and the caps."""
    from .launch_claims import uncounted

    def count(conn):
        reservations = open_reservations(conn, coordination.lease_clock())
        return {name: live_machine_count(conn, name) + sum(
            reservation_backend(row.node) == name
            for row in reservations) + uncounted(conn, name, reservations)
            for name in backends}
    return coordination.run_locked(
        coordination.current_engine(), coordination.NODE_ADMISSION, count)


def promised_memory_percent(proxmox: ProxmoxAPI) -> Dict[str, float]:
    """{online node: percent of its memory in use or promised}, as admission
    compares it with max_memory_percent. Raises when the cluster is unread."""
    guests = list(proxmox.cluster.resources.get(type='vm') or [])
    nodes, error = read_nodes(proxmox)
    if error is not None:
        raise error

    def annotate(conn):
        return _apply_memory_admission(
            nodes, _load_live_vm_records(conn), guests,
            _reserved_by_node(open_reservations(conn, coordination.lease_clock())))
    annotated = coordination.run_locked(
        coordination.current_engine(), coordination.NODE_ADMISSION, annotate)
    return {node['node']: round(promised_memory(node) * 100 / max(1, node['memory_total']), 1)
            for node in annotated if node['online']}


PLACED = 'placed'
FULL = 'full'
# No usable inventory: whether the cluster is full is unknown.
UNAVAILABLE = 'unavailable'
# Something an operator has to fix; waiting or going elsewhere hides it.
REFUSED = 'refused'
# The bounded search ended before it could tell whether the bundle fits.
UNDECIDED = 'undecided'

# Steps of the exact search, which runs under the admission lock: about a
# tenth of a second at most.
PLACEMENT_SEARCH_STEPS = 20_000


@dataclass(frozen=True)
class PlacementResult:
    # One node per machine, in the order asked; None unless outcome is PLACED.
    placements: Optional[List[str]]
    outcome: str
    detail: str = ''


def _eligible(need: MachineNeed, nodes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [node for node in nodes
            if not need.locations or node['node'] in need.locations]


def _place_bundle(needs, nodes, pick, **thresholds) -> Optional[List[str]]:
    """One node per machine, or None. Each placed machine's memory counts
    against the next, and the machine with the fewest nodes to choose from
    goes first, so an unconstrained one cannot take its only place."""
    nodes = [dict(node) for node in nodes]
    order = sorted(range(len(needs)), key=lambda index: (
        len(_eligible(needs[index], nodes)), -needs[index].memory_mb, index))
    placements: List[Optional[str]] = [None] * len(needs)
    for index in order:
        need = needs[index]
        suitable = _filter_suitable_nodes(
            _eligible(need, nodes), need.memory_mb, need.cores, **thresholds)
        if not suitable:
            return None
        chosen = pick(_score_nodes(suitable))
        # A negative size must never become a negative reservation, which
        # would hand capacity to every later caller.
        promised = max(0, need.memory_mb) * 1024 * 1024
        chosen['memory_reserved'] += promised
        chosen['memory_effective_available'] -= promised
        placements[index] = chosen['node']
    return placements


class _SearchExhausted(Exception):
    """The exact search used up its steps without an answer."""


def _place_exactly(needs, nodes, **thresholds) -> Optional[List[str]]:
    """One node per machine, or None when no assignment fits.

    _place_bundle never takes a choice back, so it can miss the one split that
    fits. This tries every split. The largest machine goes first: the 10 %
    headroom is asked of each machine as it is placed, so on any one node that
    order succeeds whenever some order does. Raises _SearchExhausted.
    """
    order = sorted(range(len(needs)), key=lambda index: (-needs[index].memory_mb, index))
    nodes = [dict(node) for node in nodes]
    placements: List[Optional[str]] = [None] * len(needs)
    dead_ends = set()
    steps = 0

    def place(position):
        nonlocal steps
        if position == len(order):
            return True
        state = (position, tuple(node['memory_reserved'] for node in nodes))
        if state in dead_ends:
            return False
        need = needs[order[position]]
        promised = max(0, need.memory_mb) * 1024 * 1024
        for node in _eligible(need, nodes):
            steps += 1
            if steps > PLACEMENT_SEARCH_STEPS:
                raise _SearchExhausted()
            if _unsuitable(node, need.memory_mb, need.cores, **thresholds) is not None:
                continue
            node['memory_reserved'] += promised
            node['memory_effective_available'] -= promised
            placements[order[position]] = node['node']
            if place(position + 1):
                return True
            node['memory_reserved'] -= promised
            node['memory_effective_available'] += promised
        dead_ends.add(state)
        return False

    return placements if place(0) else None


def _denied(error: Optional[BaseException]) -> bool:
    return error is not None and not gave_no_answer(error)


def _placement_failure(needs, nodes, list_error, guest_error,
                       limits: TierLimits) -> PlacementResult:
    """Why the bundle found no place. FULL needs positive evidence: every
    node it could use was read, is online or known to be down, and is large
    enough in principle."""
    def result(outcome, detail):
        return PlacementResult(None, outcome, detail)

    if list_error is not None:
        return result(REFUSED if _denied(list_error) else UNAVAILABLE,
                      'the cluster nodes could not be read')
    if not nodes:
        return result(UNAVAILABLE, 'the cluster lists no usable node')
    for need in needs:
        eligible = _eligible(need, nodes)
        if not eligible:
            return result(REFUSED, 'no node of the cluster may run a machine of this lab '
                                   '(template_locations, fixed_node)')
        unread = [node for node in eligible
                  if 'read_error' in node and not node.get('listed_offline')]
        if any(_denied(node['read_error']) for node in unread):
            return result(REFUSED, 'the portal may not read the node status')
        if unread:
            return result(UNAVAILABLE, f"node {unread[0]['node']} could not be read")
        online = [node for node in eligible if node['online']]
        if not online:
            return result(UNAVAILABLE, 'no node this lab can run on is online')
        if not any(node['cpu_count'] >= need.cores
                   and node['memory_total'] >= need.memory_mb * 1024 * 1024 * 1.1
                   for node in online):
            if len(online) < len(eligible):
                return result(UNAVAILABLE, 'the only nodes large enough are offline')
            return result(REFUSED, 'no node is large enough for a machine of this lab')
    if guest_error is not None:
        # Every guest was charged its full memory, so "full" may be wrong.
        return result(REFUSED if _denied(guest_error) else UNAVAILABLE,
                      'the memory use of the guests could not be read')
    used = ', '.join(
        f"{node['node']} {promised_memory(node) * 100 / max(1, node['memory_total']):.0f}%"
        for node in nodes if node['online'])
    limit = (f', limit {limits.max_memory_percent:g}%'
             if limits.max_memory_percent is not None else '')
    return result(FULL, f'no room on any node (memory promised: {used}{limit})')


def plan_bundle_placement(proxmox: ProxmoxAPI,
                          needs: Sequence[MachineNeed],
                          *,
                          reservation_ids: Sequence[str] = (),
                          load_balancing_config: Optional[Dict[str, Any]] = None,
                          limits: TierLimits = NO_LIMITS) -> PlacementResult:
    """Place every machine of one deployment, or none, and reserve its memory.

    One inventory snapshot serves the whole deployment. App-owned live
    VMRecords bridge the gap between configured RAM and the memory each guest
    has touched so far. Pending reservations bridge the earlier gap between
    placement and VMRecord commit.

    With ``reservation_ids`` (one per machine) the capacity check and every
    ledger insert are one lock-protected transaction. The caller must release
    those identifiers after the VMRecords commit or after every
    failure/cleanup path.
    """
    from .config import (
        CLOUD_BACKENDS, CPU_THRESHOLD, MEMORY_THRESHOLD, ENABLE_LOAD_BALANCING,
        FIXED_NODE)

    settings = load_balancing_config or {}
    lb_enabled = settings.get('enabled', ENABLE_LOAD_BALANCING)
    fixed_node = settings.get('fixed_node', FIXED_NODE)
    thresholds = {
        'cpu_threshold': settings.get('cpu_threshold', CPU_THRESHOLD),
        'memory_threshold': settings.get('memory_threshold', MEMORY_THRESHOLD),
        'max_memory_percent': limits.max_memory_percent,
    }
    logger.info(
        "Placing %d machine(s) (memory=%dMB, cpu threshold=%.1f%%, "
        "memory threshold=%.1f%%)",
        len(needs), sum(need.memory_mb for need in needs),
        thresholds['cpu_threshold'], thresholds['memory_threshold'])

    guest_error = None
    try:
        guest_resources = list(
            proxmox.cluster.resources.get(type='vm') or [])
    except Exception as error:
        # Treat unknown current usage as zero. That charges every live record
        # its full configured RAM and therefore fails closed during an outage.
        logger.warning(
            "Unable to read cluster VM memory usage; charging full app-owned "
            "commitment: %s", describe_error(error))
        guest_resources, guest_error = [], error
    nodes, list_error = read_nodes(proxmox)

    # Admission reservations are keyed by node name, and a cloud backend
    # reserves under its own name ('aws', 'gcp'), so a Proxmox node with that
    # name would share the cloud's ledger and miscount both. Never admit to it.
    shadowed = sorted(node['node'] for node in nodes
                      if str(node.get('node', '')).lower() in CLOUD_BACKENDS)
    if shadowed:
        logger.error("Refusing Proxmox node(s) %s: a node may not be named after a "
                     "cloud backend (%s)", ', '.join(shadowed), ', '.join(CLOUD_BACKENDS))
        nodes = [node for node in nodes
                 if str(node.get('node', '')).lower() not in CLOUD_BACKENDS]
    if not lb_enabled and fixed_node and nodes:
        logger.info("Load balancing disabled; restricting admission to %s",
                    fixed_node)
        needs = [MachineNeed(
            need.memory_mb, need.cores,
            # An impossible location, not (), which would mean any node.
            (fixed_node,) if not need.locations or fixed_node in need.locations
            else ('',)) for need in needs]

    engine = coordination.current_engine()
    table = _NODE_RESERVATIONS

    def admit(conn):
        # A process left on an older VLAN layout must not place labs.
        from .vlan_allocator import check_layout_current
        check_layout_current(conn)
        now = coordination.lease_clock()
        if reservation_ids and conn.execute(
                select(table.c.reservation_id)
                .where(table.c.reservation_id.in_(reservation_ids))
        ).first():
            raise ValueError(
                f"Duplicate node reservation identifier in {list(reservation_ids)}")

        reservations = open_reservations(conn, now)
        if limits.max_vms is not None:
            from .launch_claims import uncounted
            in_use = (live_machine_count(conn, BACKEND_PROXMOX)
                      + sum(reservation_backend(row.node) == BACKEND_PROXMOX
                            for row in reservations)
                      + uncounted(conn, BACKEND_PROXMOX, reservations))
            if in_use + len(needs) > limits.max_vms:
                return PlacementResult(
                    None, FULL, f'{in_use} of {limits.max_vms} machines in use')
        annotated = _apply_memory_admission(
            nodes, _load_live_vm_records(conn), guest_resources,
            _reserved_by_node(reservations))
        for node in annotated:
            logger.info(
                "Node %s memory: free=%.2fGB available=%.2fGB "
                "committed=%.2fGB reserved=%.2fGB effective=%.2fGB",
                node['node'],
                node.get('memory_linux_free', 0) / (1024 ** 3),
                node['memory_available'] / (1024 ** 3),
                node['memory_committed'] / (1024 ** 3),
                node['memory_reserved'] / (1024 ** 3),
                node['memory_effective_available'] / (1024 ** 3),
            )

        placements, undecided = None, False
        if lb_enabled:
            placements = _place_bundle(
                needs, annotated, _select_node_weighted_random, **thresholds)
        if placements is None:
            # The random pass may have spent a node a later machine needed.
            placements = _place_bundle(
                needs, annotated, lambda scored: scored[0], **thresholds)
        if placements is None and len(needs) > 1:
            try:
                placements = _place_exactly(needs, annotated, **thresholds)
            except _SearchExhausted:
                undecided = True
        if placements is None:
            failure = _placement_failure(
                needs, annotated, list_error, guest_error, limits)
            if undecided and failure.outcome == FULL:
                return PlacementResult(None, UNDECIDED, (
                    f'whether its {len(needs)} machines fit on the nodes could not be '
                    f'told within {PLACEMENT_SEARCH_STEPS} steps'))
            return failure
        if reservation_ids:
            conn.execute(insert(table), [
                {'reservation_id': reservation_id, 'node': node,
                 'memory_bytes': max(0, need.memory_mb) * 1024 * 1024,
                 'expires_at': now + RESERVATION_TTL_SECONDS}
                for reservation_id, node, need in zip(
                    reservation_ids, placements, needs, strict=True)])
        return PlacementResult(placements, PLACED)

    result = coordination.run_locked(engine, coordination.NODE_ADMISSION, admit)
    if result.outcome != PLACED:
        logger.info("No placement (%s): %s", result.outcome, result.detail)
        return result
    for reservation_id in reservation_ids:
        coordination.remember_lease_engine(table, reservation_id, engine)
    logger.info("Placed on %s%s", ', '.join(result.placements),
                f" (reservations {', '.join(reservation_ids)})" if reservation_ids else "")
    return result
