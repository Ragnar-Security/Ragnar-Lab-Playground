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

from dataclasses import dataclass
from typing import List, Optional, Tuple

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
