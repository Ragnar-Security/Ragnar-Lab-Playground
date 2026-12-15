"""Secret-free QEMU guest agent calls, made on proxmoxer's HTTP session.

Measured on Proxmox VE 9:
  POST agent/ping                   200 {"data": {"result": {}}} once the agent
                                    runs; 500 "QEMU guest agent is not running"
                                    before
  GET agent/network-get-interfaces  200 {"data": {"result": [{name,
                                    hardware-address, ip-addresses: [{ip-address,
                                    ip-address-type, prefix}]}]}}; 500 while the
                                    agent is down

The calls use the client's authenticated session directly rather than
proxmoxer's request path, which accepts any 2xx, follows redirects and logs
every response body at DEBUG. Exactly 200 answers; 500 means not running
yet; every other answer (a redirect, another 2xx, 401 or 403 without the
VM.GuestAgent.Audit privilege, a proxy's 596, a body of another shape)
fails at once with AgentUnavailable, never waited out. Nothing from a
response body reaches a log line or an error string: the errors have fixed
text and are raised `from None`.
"""

import json
import logging
from contextlib import contextmanager
from typing import List, Optional, Tuple

from .backends.base import BackendError

logger = logging.getLogger(__name__)

# Seconds an agent call may take when its caller gives no shorter bound.
CALL_SECONDS = 10
_NOT_RUNNING = object()

class AgentUnavailable(BackendError):
    """The guest agent answered in a way that will not become 'ready'."""

    def __init__(self):
        super().__init__('the guest agent gave an answer that cannot become ready')


class CallTimedOut(Exception):
    """An agent call outlived the time `bounded` allowed it."""


def _socket_patched() -> bool:
    try:
        import gevent.monkey
    except ImportError:
        return False
    return gevent.monkey.is_module_patched('socket')


@contextmanager
def bounded(remaining: float):
    """Bound the calls inside to `remaining` seconds under the production
    gevent worker, where proxmoxer's own 300 s session timeout would
    otherwise apply; a no-op with plain threads (tests, `flask run`).
    Raises CallTimedOut when the time runs out."""
    if not _socket_patched():
        yield
        return
    import gevent
    timer = gevent.Timeout(max(0.0, remaining))
    timer.start()
    try:
        yield
    except gevent.Timeout as expired:
        if expired is not timer:
            raise
        raise CallTimedOut() from None
    finally:
        timer.close()


def _call(proxmox, method: str, node: str, vmid: int, command: str,
          timeout: Optional[float]):
    """The `data` of a 200 answer, or _NOT_RUNNING for a 500."""
    resource = proxmox.nodes(node).qemu(vmid).agent(command)
    seconds = CALL_SECONDS if timeout is None else max(0.1, min(CALL_SECONDS, timeout))
    try:
        store = resource._store
        response = store['session'].request(method, store['base_url'],
                                            allow_redirects=False, timeout=seconds)
        status = response.status_code
    except Exception as error:
        logger.info("Guest agent %s of VM %s failed (%s)", command, vmid, type(error).__name__)
        raise AgentUnavailable() from None
    if status == 500:
        return _NOT_RUNNING
    if status != 200:
        logger.info("Guest agent %s of VM %s answered HTTP %s", command, vmid, status)
        raise AgentUnavailable()
    try:
        body = json.loads(response.content)
        if not isinstance(body, dict) or 'data' not in body:
            raise ValueError('no data')
    except ValueError:
        logger.info("Guest agent %s of VM %s gave an unexpected answer", command, vmid)
        raise AgentUnavailable() from None
    return body['data']


def agent_ping(proxmox, node: str, vmid: int, timeout: Optional[float] = None) -> bool:
    """True when the agent answers, False while it is not running yet."""
    answer = _call(proxmox, 'POST', node, vmid, 'ping', timeout)
    if answer is _NOT_RUNNING:
        return False
    if answer != {'result': {}}:
        logger.info("Guest agent ping of VM %s gave an unexpected answer", vmid)
        raise AgentUnavailable()
    return True


def _pairs(answer) -> List[Tuple[str, str]]:
    """(hardware-address, IPv4 address) for every NIC that has a hardware address."""
    result = answer.get('result') if isinstance(answer, dict) else None
    if not isinstance(result, list):
        raise ValueError('no interface list')
    pairs = []
    for interface in result:
        if not isinstance(interface, dict):
            raise ValueError('interface is not an object')
        addresses = interface.get('ip-addresses', [])
        if not isinstance(addresses, list):
            raise ValueError('ip-addresses is not a list')
        mac = interface.get('hardware-address')
        # Windows lists its loopback without one.
        if not isinstance(mac, str):
            continue
        for address in addresses:
            if (isinstance(address, dict) and address.get('ip-address-type') == 'ipv4'
                    and isinstance(address.get('ip-address'), str)):
                pairs.append((mac.lower(), address['ip-address']))
    return pairs


def agent_interfaces(proxmox, node: str, vmid: int,
                     timeout: Optional[float] = None) -> Optional[List[Tuple[str, str]]]:
    """(hardware-address, IPv4) pairs the agent reports, or None while it is
    not running."""
    answer = _call(proxmox, 'GET', node, vmid, 'network-get-interfaces', timeout)
    if answer is _NOT_RUNNING:
        return None
    try:
        return _pairs(answer)
    except ValueError:
        logger.info("Guest agent interfaces of VM %s gave an unexpected answer", vmid)
        raise AgentUnavailable() from None
