"""Which networks the machines of a lab are on, and how a person gets to them.

Pure functions. What they return is drawn by the pages, so they only say what
is known: a network that nobody recorded is None, and two groups of hosts are
connected only when a host is on both networks.
"""

from typing import Iterable, List, Mapping, Optional, Sequence, Tuple

from .backends.base import BACKEND_PROXMOX
from .lab_order import machine_block

# From the outside to the inside. A new network goes into this list at its
# place; nothing below counts on there being two.
NETWORKS = ('entry', 'internal')
LABELS = {'entry': 'external', 'internal': 'internal'}


def networks_of(template: Mapping, backend: str) -> Tuple[str, ...]:
    """The networks a machine of the catalog gets a card on when it is created
    on `backend`.

    `template` is the machine's entry in the catalog. On Proxmox its nested
    `proxmox:` block may change each of the keys; the blocks of the clouds
    hold none of them."""
    if backend != BACKEND_PROXMOX:
        # One card, as VMSpec.network_slot chooses it.
        return ('entry',) if template.get('entry_point') else ('internal',)
    block = machine_block(template)
    if not block.get('entry_point'):
        return ('internal',)
    # `internal_nic` is a setting of cloned machines. A container that is an
    # entry point always gets both cards.
    if block.get('type', 'lxc') == 'qemu' and not block.get('internal_nic', True):
        return ('entry',)
    return ('entry', 'internal')


def common_networks(template: Mapping, backends: Sequence[str]) -> Optional[Tuple[str, ...]]:
    """The networks a machine of the catalog gets a card on wherever its lab
    lands, or None when that depends on the place.

    For a lab with a deploy_order: before the launch nobody knows the place,
    and afterwards the networks would tell students which one it was."""
    found = {networks_of(template, backend) for backend in backends}
    return found.pop() if len(found) == 1 else None


def record_networks(record) -> Optional[Tuple[str, ...]]:
    """The networks of a launched machine, or None when they are not known:
    the machine is from before the portal recorded them, or from a release
    that knows a network this one does not."""
    stored = (record.networks or '').split(',')
    if not set(stored) <= set(NETWORKS):
        return None
    return tuple(name for name in NETWORKS if name in stored)


def path_of(hosts: Iterable[Mapping], *, router: Optional[str], vpn_mode: str) -> List[dict]:
    """The stops between a person and the machines of a lab, from the outside
    to the inside.

    `hosts` have a `name`, `networks` (None when not known) and `entry`.
    `router` is the region of the router in front of the lab, None without one.

    Hosts stand in the stop of their outermost network. `joined` says that the
    stop is reached through the one before it: the first one from the person or
    the router, a later one only if a host of the stop before is on its network
    too. Hosts whose networks are not known come last and are never joined.
    """
    by_network = {}
    for host in hosts:
        network = host['networks'][0] if host['networks'] else None
        by_network.setdefault(network, []).append(host)
    unknown = by_network.pop(None, None)

    stops = [{'kind': 'you', 'note': None if vpn_mode == 'none' else 'vpn'}]
    if router is not None:
        stops.append({'kind': 'router', 'note': router})
    before = None
    for network in sorted(by_network, key=NETWORKS.index):
        members = by_network[network]
        stops.append(_hosts_stop(
            network, members,
            joined=before is None or any(network in host['networks'] for host in before)))
        before = members
    if unknown:
        stops.append(_hosts_stop(None, unknown, joined=False))
    return stops


def _hosts_stop(network, members, *, joined):
    return {'kind': 'hosts', 'network': network, 'joined': joined,
            'hosts': [{'name': host['name'], 'entry': bool(host['entry'])} for host in members]}
