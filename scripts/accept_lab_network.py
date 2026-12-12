#!/usr/bin/env python3
"""Activate fixed lab addresses and lab DNS after the jumpbox serves them.

`jumpbox_configure.sh --apply` with LAB_FIXED_HOSTS prints
`lab network fingerprint: <sha256>`, the SHA-256 of the lab-hosts file it
installed. This script renders the same file from the portal's own
VLAN_BANDS and LAB_FIXED_HOSTS and compares the two. It also reads the
Proxmox cluster: the datacenter mac_prefix must not overlap the lab MAC
families (02:4c, 06:4c, 0a:4c), and no guest or template NIC may already use
a family MAC unless a live portal record owns that guest.

    docker compose run --rm vm-automation python scripts/accept_lab_network.py <sha256>           # dry run
    docker compose run --rm vm-automation python scripts/accept_lab_network.py <sha256> --apply

--apply records the fingerprint; until then, and whenever either side's
VLAN_BANDS or LAB_FIXED_HOSTS changes, labs that use `address` or `dns` are
refused. Exit status: 0 match, 1 mismatch or conflict, 2 bad input.
"""

import argparse
import importlib
import os
import re
import sys
from datetime import datetime
from typing import Iterable, List, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app, lab_network  # noqa: E402
from app.models import LabNetworkActivation, VMRecord, db  # noqa: E402
from app.proxmox_service import get_proxmox_connection  # noqa: E402

_FINGERPRINT = re.compile(r'[0-9a-f]{64}')
_NIC_KEY = re.compile(r'net\d+')
_MAC = re.compile(r'(?<![0-9A-Fa-f:])[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}(?![0-9A-Fa-f:])')
_FAMILIES = ('02:4c', '06:4c', '0a:4c')


def prefix_overlaps(prefix: str) -> bool:
    """True when MACs under the cluster's mac_prefix can fall in a lab family."""
    octets = [octet.lower().zfill(2) for octet in prefix.split(':') if octet]
    return any(all(a == b for a, b in zip(octets, family.split(':'))) for family in _FAMILIES)


def cluster_nic_macs(proxmox) -> Iterable[Tuple[int, str, str]]:
    """(vmid, NIC key, lower-case MAC) for every NIC of every guest and template."""
    for row in proxmox.cluster.resources.get(type='vm'):
        kind = row.get('type')
        if kind not in ('qemu', 'lxc'):
            continue
        guest = getattr(proxmox.nodes(row['node']), kind)(row['vmid'])
        for key, value in guest.config.get().items():
            if _NIC_KEY.fullmatch(key) and isinstance(value, str):
                for mac in _MAC.findall(value):
                    yield int(row['vmid']), key, mac.lower()


def cluster_conflicts(proxmox) -> List[str]:
    problems = []
    prefix = str((proxmox.cluster.options.get() or {}).get('mac_prefix') or '')
    if prefix and prefix_overlaps(prefix):
        problems.append(f'the datacenter mac_prefix {prefix} overlaps the lab MAC families '
                        f'{", ".join(_FAMILIES)}; choose another prefix')
    owned = {vmid for (vmid,) in db.session.query(VMRecord.vmid).filter(
        VMRecord.destroyed.is_(False), VMRecord.backend == 'proxmox')}
    netgen = importlib.import_module('app.config').jumpbox_netgen()
    for vmid, key, mac in cluster_nic_macs(proxmox):
        if netgen.is_lab_mac(mac) and vmid not in owned:
            problems.append(f'VMID {vmid} {key} uses {mac}, a lab network MAC, and no live '
                            'portal record owns it; change that MAC first')
    return problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('fingerprint', help='the line jumpbox_configure.sh --apply printed')
    parser.add_argument('--apply', action='store_true',
                        help='record the fingerprint (default: dry run)')
    args = parser.parse_args(argv)
    fingerprint = args.fingerprint.strip().lower()
    if not _FINGERPRINT.fullmatch(fingerprint):
        print('ERROR: the fingerprint is the 64 hex digits after "lab network fingerprint:"',
              file=sys.stderr)
        return 2

    app = create_app(start_background_tasks=False, check_vlan_layout=False)
    with app.app_context():
        expected = lab_network.site_fingerprint()
        if expected is None:
            print('ERROR: LAB_FIXED_HOSTS is not set in the portal\'s .env; set it to the '
                  'value in scripts/site.env first', file=sys.stderr)
            return 2
        print(f'jumpbox: {fingerprint}')
        print(f'portal:  {expected}')
        blockers = []
        if fingerprint != expected:
            blockers.append('the jumpbox fingerprint differs from the portal\'s render: '
                            'VLAN_BANDS or LAB_FIXED_HOSTS differ between scripts/site.env '
                            'and the portal\'s .env, or the jumpbox was not applied')
        blockers += cluster_conflicts(get_proxmox_connection())
        for blocker in blockers:
            print(f'BLOCKED: {blocker}', file=sys.stderr)
        if blockers:
            print('refused: nothing recorded.', file=sys.stderr)
            return 1
        if not args.apply:
            print('dry run: nothing recorded. Re-run with --apply to activate lab networks.')
            return 0
        row = db.session.get(LabNetworkActivation, 1)
        if row is None:
            row = LabNetworkActivation(id=1)
            db.session.add(row)
        row.fingerprint = expected
        row.accepted_at = datetime.now()
        db.session.commit()
        print('recorded: labs may now use address and dns.')
        return 0


if __name__ == '__main__':
    sys.exit(main())
