"""What "ready" means for a machine other machines of its lab start after.

A catalog machine declares `ready:` as a mapping:

    ready: {agent: true}                 the guest agent answers
    ready: {tcp: [53, 88, 389]}          every port accepts a connection
    ready: {agent: true, tcp: [22], timeout_seconds: 300}

A passing check is liveness: the guest is up, or a port listens. It decides
when the next machines start, nothing else. The check is stored on the
machine's record in the short encoded form below, so a later start repeats
it without reading the catalog.
"""

import logging
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Callable, List, Optional, Tuple

from . import koth_scanner
from .guest_agent import AgentUnavailable, CallTimedOut, agent_interfaces, agent_ping, bounded

logger = logging.getLogger(__name__)

# The clock every readiness wait and start deadline reads. Tests replace it.
CLOCK = SimpleNamespace(now=time.monotonic, sleep=time.sleep)
POLL_SECONDS = 5
TCP_CONNECT_SECONDS = 3
DEFAULT_TIMEOUT_SECONDS = 600
MIN_TIMEOUT_SECONDS = 30
MAX_TIMEOUT_SECONDS = 900
MAX_TCP_PORTS = 8
_KEYS = ('agent', 'tcp', 'timeout_seconds')


def _port(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 65535


@dataclass(frozen=True)
class ReadyCheck:
    agent: bool
    tcp: Tuple[int, ...]
    timeout_seconds: int

    def encode(self) -> str:
        """For example `agent;tcp=53,88,389;t=900`; at most 64 characters."""
        parts = ['agent'] if self.agent else []
        if self.tcp:
            parts.append('tcp=' + ','.join(str(port) for port in self.tcp))
        parts.append(f't={self.timeout_seconds}')
        return ';'.join(parts)

    @classmethod
    def decode(cls, text: str) -> 'ReadyCheck':
        """The inverse of encode(); ValueError for anything encode() cannot write."""
        agent, tcp, timeout = False, (), None
        for part in (text or '').split(';'):
            if part == 'agent' and not agent:
                agent = True
            elif part.startswith('tcp=') and not tcp:
                tcp = tuple(int(port) for port in part[4:].split(','))
            elif part.startswith('t=') and timeout is None:
                timeout = int(part[2:])
            else:
                raise ValueError(f'not a ready check: {text!r}')
        if timeout is None:
            raise ValueError(f'not a ready check: {text!r}')
        value = {'timeout_seconds': timeout}
        if agent:
            value['agent'] = True
        if tcp:
            value['tcp'] = list(tcp)
        check, errors = parse_ready(value)
        if errors:
            raise ValueError(f'not a ready check: {text!r}')
        return check


def parse_ready(value) -> Tuple[Optional[ReadyCheck], List[str]]:
    """The catalog's `ready:` value as a ReadyCheck, or None and the reasons.
    A key that is present must be well formed; only an absent key takes its
    default (no agent check, no ports, 600 s)."""
    if not isinstance(value, dict):
        return None, ['ready must be a mapping with agent: true and/or tcp: [ports]']
    errors = [f'unknown ready key {key!r}' for key in value if key not in _KEYS]
    agent = value.get('agent', False)
    if not isinstance(agent, bool):
        errors.append('ready.agent must be true or false')
    tcp = value.get('tcp', [])
    if 'tcp' in value and (not isinstance(tcp, list) or not tcp
                           or not all(_port(port) for port in tcp)):
        errors.append(f'ready.tcp must list 1-{MAX_TCP_PORTS} TCP port numbers 1-65535')
        tcp = []
    elif len(tcp) > MAX_TCP_PORTS:
        errors.append(f'ready.tcp lists {len(tcp)} ports; at most {MAX_TCP_PORTS}')
    else:
        errors.extend(f'ready.tcp lists port {port} twice'
                      for port in sorted({p for p in tcp if tcp.count(p) > 1}))
    timeout = value.get('timeout_seconds', DEFAULT_TIMEOUT_SECONDS)
    if (not isinstance(timeout, int) or isinstance(timeout, bool)
            or not MIN_TIMEOUT_SECONDS <= timeout <= MAX_TIMEOUT_SECONDS):
        errors.append(f'ready.timeout_seconds must be an integer '
                      f'{MIN_TIMEOUT_SECONDS}-{MAX_TIMEOUT_SECONDS}')
    if agent is not True and not tcp:
        errors.append('ready needs agent: true or at least one tcp port')
    if errors:
        return None, errors
    return ReadyCheck(agent=agent, tcp=tuple(tcp), timeout_seconds=timeout), []


@dataclass(frozen=True)
class ReadyResult:
    ok: bool
    reason: str


class StartOrderFailed(Exception):
    """An ordered lab could not start: a machine's start was not confirmed
    (reason 'start'), its readiness check did not pass in time ('guest
    agent', 'address', 'tcp <port>', 'deadline'), or the deploy's leases
    lapsed ('lease'). The text names the machine and the check, never an
    address."""

    def __init__(self, machine: str, reason: str, seconds: Optional[int] = None):
        self.machine, self.reason, self.seconds = machine, reason, seconds
        if reason == 'lease':
            text = 'the deploy lost its reservations while its machines were starting'
        elif seconds is not None:
            text = f'machine {machine} was not ready within {seconds} s ({reason})'
        else:
            text = f'machine {machine} failed to start ({reason})'
        super().__init__(text)


def _round(check: ReadyCheck, *, connect: Callable[[], object], node: str, vmid: int,
           address: Optional[str], lab_mac: Optional[str], deadline: float,
           now) -> Optional[str]:
    """One check round: None when every part passes, else the first failure.

    Only an agent check opens a provider connection, inside the time left;
    a connection that cannot be opened fails the wait at once, like an agent
    answer that cannot become ready."""
    if check.agent:
        try:
            with bounded(deadline - now()):
                try:
                    proxmox = connect()
                except Exception as error:
                    logger.info("No provider connection for the agent of VM %s (%s)",
                                vmid, type(error).__name__)
                    raise AgentUnavailable() from None
                if not agent_ping(proxmox, node, vmid, timeout=deadline - now()):
                    return 'guest agent'
                if address is not None:
                    pairs = agent_interfaces(proxmox, node, vmid, timeout=deadline - now())
                    if pairs is None:
                        return 'guest agent'
                    if (lab_mac, address) not in pairs:
                        return 'address'
        except CallTimedOut:
            return 'guest agent'
    for port in check.tcp:
        timeout = min(TCP_CONNECT_SECONDS, max(0.0, deadline - now()))
        if timeout <= 0 or koth_scanner.probe_port(address, port, timeout) != 'open':
            return f'tcp {port}'
    return None


def wait_ready(check: ReadyCheck, *, machine: str, connect: Callable[[], object], node: str,
               vmid: int,
               address: Optional[str], lab_mac: Optional[str], deadline: float,
               keeper_check: Callable[[], None], sleep=None, now=None) -> ReadyResult:
    """Poll the check every POLL_SECONDS until it passes or `deadline` (on
    `now`'s clock) passes. A pass seen after the deadline does not count.
    `keeper_check` runs before every round and fails the wait with 'lease'.
    `connect` opens a provider connection, for agent checks only. An agent
    answer that cannot become ready fails at once."""
    sleep = sleep or CLOCK.sleep
    now = now or CLOCK.now
    reason = 'deadline'
    while True:
        try:
            keeper_check()
        except StartOrderFailed:
            return ReadyResult(False, 'lease')
        if deadline - now() <= 0:
            logger.info("Machine %s (VM %s) was not ready by its deadline (%s)",
                        machine, vmid, reason)
            return ReadyResult(False, reason)
        try:
            failure = _round(check, connect=connect, node=node, vmid=vmid, address=address,
                             lab_mac=lab_mac, deadline=deadline, now=now)
        except AgentUnavailable:
            logger.info("Machine %s (VM %s): the guest agent cannot become ready", machine, vmid)
            return ReadyResult(False, 'guest agent')
        if failure is None:
            if now() <= deadline:
                return ReadyResult(True, '')
            return ReadyResult(False, reason)
        reason = failure
        sleep(max(0.0, min(POLL_SECONDS, deadline - now())))
