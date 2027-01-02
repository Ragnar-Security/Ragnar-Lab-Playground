"""Fixed addresses and lab DNS for multi-machine labs on Proxmox.

Catalog keys:

    machine  address: 10         host 10 on the lab's internal network
    group    dns: dc             every machine's DNS server is machine dc
    machine  start_after: [dc]   start once dc is ready (app/lab_order.py)
    machine  ready: {...}        what ready means (app/lab_readiness.py)

The jumpbox serves a static file of reservations keyed by MAC
(docs/JUMPBOX.md, "Fixed lab addresses"); the portal writes those MACs onto
the clone's existing NICs. Both compute them with scripts/jumpbox_netgen.py,
which app.config loads once. `address` and `dns` need LAB_FIXED_HOSTS and an
activated site; `start_after` and `ready: {agent: true}` need neither.
"""

import functools
import importlib
from dataclasses import dataclass
from typing import List, Mapping, Optional, Sequence

from . import lab_order
from .lab_readiness import parse_ready
from .utils import sanitize_name

MACHINE_KEYS = ('address', 'start_after', 'ready')
NOT_ACTIVATED = ('Lab networks are not activated on this site '
                 '(run scripts/accept_lab_network.py after applying the jumpbox)')


def _config():
    return importlib.import_module('app.config')


def _netgen():
    return _config().jumpbox_netgen()


def fixed_hosts() -> Optional[range]:
    """LAB_FIXED_HOSTS as a range of host numbers, or None when it is unset."""
    return _netgen().parse_fixed_hosts(_config().LAB_FIXED_HOSTS, dhcp_start=None)


@functools.lru_cache(maxsize=8)
def _render_fingerprint(bands_spec: str, fixed_spec: str, empty_entry_dns: bool) -> Optional[str]:
    netgen = _netgen()
    hosts = netgen.parse_fixed_hosts(fixed_spec, dhcp_start=None)
    if hosts is None:
        return None
    bands = netgen.parse_bands(bands_spec or netgen.DEFAULT_BANDS)
    return netgen.lab_hosts_fingerprint(
        netgen.render_lab_hosts(bands, hosts, empty_entry_dns=empty_entry_dns))


def site_fingerprint() -> Optional[str]:
    """SHA-256 of the lab-hosts file the jumpbox renders for this portal's
    VLAN_BANDS and LAB_FIXED_HOSTS; None when LAB_FIXED_HOSTS is unset."""
    config = _config()
    return _render_fingerprint(config.VLAN_BANDS, config.LAB_FIXED_HOSTS,
                               _netgen().EMPTY_ENTRY_DNS)


def activation_error() -> Optional[str]:
    """None when the recorded activation matches this portal's render."""
    from .models import LabNetworkActivation, db
    expected = site_fingerprint()
    row = db.session.get(LabNetworkActivation, 1)
    if expected is None or row is None or row.fingerprint != expected:
        return NOT_ACTIVATED
    return None


def _uses_any_key(group: Mapping, blocks) -> bool:
    if group.get('dns') is not None:
        return True
    return any(key in source for template, block in blocks for source in (template, block)
               for key in MACHINE_KEYS)


def _address_value(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def lab_catalog_errors(group: Mapping, *, backend: Optional[str], koth: bool) -> List[str]:
    """Every catalog rule for `address`, `dns`, `start_after` and `ready`, and
    for every lab, with or without them, that each machine has its own name.

    `backend` is the group's resolved backend, or None when the backend check
    has already reported the group; `koth` is True wherever the group runs as
    a KOTH game, and a group declaring koth_mode counts as one everywhere.
    Activation is a deploy-time fact and is not checked here.
    """
    prefix = f"deployment_group {group.get('display_name', '<unnamed>')!r}: "
    templates = [t for t in group.get('templates') or [] if isinstance(t, Mapping)]
    blocks = [(template, lab_order.machine_block(template)) for template in templates]
    # Two machines with one VM name could not be told apart afterwards: by
    # cleanup, a KOTH box's record, or the lab keys that name a machine.
    from .backends.template_spec import machine_name
    names = [sanitize_name(str(machine_name(template, backend or 'proxmox')))
             for template in templates]
    twice = sorted({name for name in names if names.count(name) > 1})
    if twice:
        return [prefix + f'machine name {name} is used twice; every machine of a lab needs '
                'its own name (case and characters other than letters, digits and hyphens '
                'do not count)' for name in twice]
    try:
        hosts = fixed_hosts()
        hosts_error = None
    except ValueError as error:
        hosts, hosts_error = None, str(error)
    errors = []
    netgen = _netgen()
    if hosts is not None:
        for _template, block in blocks:
            mac = block.get('static_mac')
            if isinstance(mac, str) and netgen.is_lab_mac(mac):
                errors.append(f"machine {block.get('name')}: static_mac {mac} is a lab network MAC "
                              "(02:4c, 06:4c and 0a:4c are reserved while LAB_FIXED_HOSTS is set)")
    # A cloud machine's own block too: a key there would be ignored in silence.
    cloud = [(template, template[backend]) for template in templates
             if isinstance(template.get(backend), Mapping)]
    if not _uses_any_key(group, blocks + cloud):
        return [prefix + error for error in errors]

    if koth or group.get('koth_mode'):
        return [prefix + 'address, dns, start_after and ready cannot be used in a koth game']
    if backend is not None and backend != 'proxmox':
        return [prefix + f'lab networks (address, dns, start_after, ready) need the proxmox '
                f'backend, not {backend}']

    names = [str(block.get('name', '<unnamed>')) for _t, block in blocks]
    dns = group.get('dns')
    addresses = {}
    for (_template, block), name in zip(blocks, names):
        used = [key for key in MACHINE_KEYS if key in block]
        if dns is not None:
            # The group's dns gives every machine of the lab a lab MAC.
            used.append('the group dns')
        if block.get('type', 'lxc') == 'lxc' and used:
            errors.append(f"machine {name}: {', '.join(used)} is not supported on LXC machines")
        has_internal_nic = not block.get('entry_point') or block.get('internal_nic', True)
        if 'address' in block:
            address = _address_value(block['address'])
            if address is None:
                errors.append(f'machine {name}: address must be an integer host number')
            elif hosts is None:
                errors.append(f'machine {name}: address needs LAB_FIXED_HOSTS, '
                              f'{hosts_error or "which this site does not set"}')
            elif address not in hosts:
                errors.append(f'machine {name}: address {address} is outside LAB_FIXED_HOSTS '
                              f'{hosts.start}-{hosts.stop - 1}')
            else:
                addresses.setdefault(address, []).append(name)
            if not has_internal_nic:
                errors.append(f'machine {name}: address needs the internal network NIC, and an '
                              'entry point with internal_nic: false has no internal network NIC')
        # net0 receives a generated MAC without an entry NIC, and in every
        # machine of a lab with lab DNS.
        if block.get('static_mac') and (dns is not None
                                        or ('address' in block and not block.get('entry_point'))):
            errors.append(f'machine {name}: static_mac cannot be combined with a lab MAC '
                          '(address on a machine without an entry NIC, or dns on its group)')
        if dns is not None and not has_internal_nic:
            errors.append(f'machine {name} has no internal network NIC, so it cannot reach '
                          'the lab DNS server')
        if 'ready' in block:
            check, ready_errors = parse_ready(block['ready'])
            errors.extend(f'machine {name}: {error}' for error in ready_errors)
            if check is not None and check.tcp and 'address' not in block:
                errors.append(f'machine {name}: ready.tcp needs address, the fixed address '
                              'its ports are checked at')
    for address, holders in addresses.items():
        if len(holders) > 1:
            errors.append(f"address {address} is used by {' and '.join(holders)}")

    if dns is not None:
        if not isinstance(dns, str):
            errors.append('dns must name one machine of the group')
        elif dns not in names:
            errors.append(f'dns names unknown machine {dns!r}')
        else:
            if hosts is None:
                errors.append(f'dns needs LAB_FIXED_HOSTS, '
                              f'{hosts_error or "which this site does not set"}')
            if 'address' not in blocks[names.index(dns)][1]:
                errors.append(f'dns server {dns} has no address')

    order_errors = lab_order.validate_start_order(group)
    errors.extend(order_errors)
    if not order_errors and not errors:
        errors.extend(_stage_deadline_errors(templates, blocks))
    return [prefix + error for error in errors]


def _stage_deadline_errors(templates, blocks) -> List[str]:
    """The waits of one ordered deploy must fit the start stage: each wave
    waits as long as the slowest named machine in it."""
    waves = lab_order.plan_start_order(templates)
    if waves is None:
        return []
    longest = {}
    for name in lab_order.named_machines(templates):
        block = next(b for _t, b in blocks if str(b.get('name')) == name)
        check, _ = parse_ready(block['ready'])
        longest[waves[name]] = max(longest.get(waves[name], 0), check.timeout_seconds)
    total = sum(longest.values())
    if total > lab_order.LAB_START_STAGE_SECONDS:
        return [f'start_after waits up to {total} s in total, over the stage deadline of '
                f'{lab_order.LAB_START_STAGE_SECONDS} s']
    return []


@dataclass(frozen=True)
class LabNicPlan:
    internal_tag: int
    host: Optional[int]
    dns_host: Optional[int]
    # Whether the clone gets an entry NIC: an entry point deployed with an
    # entry VLAN. Its MAC matters only in a lab with lab DNS.
    entry_nic: bool = False


def uses_lab_network(group: Mapping) -> bool:
    """True when the lab uses `address` or `dns`, which need an activated site."""
    if group.get('dns') is not None:
        return True
    return any(lab_order.machine_block(t).get('address') is not None
               for t in group.get('templates') or [] if isinstance(t, Mapping))


def _address_of(template: Mapping) -> Optional[int]:
    return _address_value(lab_order.machine_block(template).get('address'))


def dns_host_of(templates: Sequence[Mapping], dns: Optional[str]) -> Optional[int]:
    """The host number of the machine a lab names as its DNS server."""
    if dns is None:
        return None
    for template in templates:
        if str(lab_order.machine_block(template).get('name')) == dns:
            return _address_of(template)
    return None


def nic_plan(template: Mapping, *, lab_dns_host: Optional[int], internal_vlan: int,
             entry_vlan: Optional[int] = None) -> Optional[LabNicPlan]:
    """The lab MACs one machine needs, or None when its lab uses neither
    address nor dns and its NICs stay exactly as they are. `entry_vlan` is
    the deployment's entry VLAN; only an entry point gets an entry NIC on it."""
    host = _address_of(template)
    if host is None and lab_dns_host is None:
        return None
    entry_nic = bool(lab_order.machine_block(template).get('entry_point')) and entry_vlan is not None
    return LabNicPlan(internal_tag=internal_vlan, host=host, dns_host=lab_dns_host,
                      entry_nic=entry_nic)


def internal_mac(plan: LabNicPlan, vmid: int) -> str:
    if plan.host is not None:
        return _netgen().fixed_mac(plan.internal_tag, plan.host, plan.dns_host or 0)
    return _netgen().member_mac(vmid, plan.dns_host)


def uses_entry_mac(plan: LabNicPlan) -> bool:
    """True when the plan puts a lab MAC on an entry NIC."""
    return plan.entry_nic and plan.dns_host is not None and _netgen().EMPTY_ENTRY_DNS


def entry_nic_mac(plan: LabNicPlan, vmid: int) -> Optional[str]:
    """The entry NIC's MAC in a lab with lab DNS, which the jumpbox answers
    with no DNS server; None without an entry NIC, without lab DNS, or while
    that answer is off."""
    return _netgen().entry_mac(vmid) if uses_entry_mac(plan) else None


def vmid_fits(vmid: int) -> bool:
    """True when a VMID fits the 24 bits a VMID-derived lab MAC holds."""
    return vmid < _netgen().MAX_VMID


def needs_vmid_mac(plan: LabNicPlan) -> bool:
    """True when a MAC of this plan is built from the clone's VMID."""
    return plan.host is None or uses_entry_mac(plan)


def internal_vlan_error(internal_vlan: Optional[int]) -> Optional[str]:
    """Why the jumpbox serves no fixed address or lab DNS on this VLAN, or None."""
    netgen = _netgen()
    bands = netgen.parse_bands(_config().VLAN_BANDS or netgen.DEFAULT_BANDS)
    if internal_vlan in netgen.band_tags(bands, netgen.INTERNAL_BANDS):
        return None
    return (f'internal VLAN {internal_vlan} is not in the internal or group-internal band, '
            'where the jumpbox serves fixed addresses and lab DNS')


def lab_address(internal_vlan: int, host: int) -> str:
    netgen = _netgen()
    bands = netgen.parse_bands(_config().VLAN_BANDS or netgen.DEFAULT_BANDS)
    return netgen.host_address(internal_vlan, bands, host)
