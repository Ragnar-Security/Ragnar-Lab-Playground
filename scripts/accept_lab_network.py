#!/usr/bin/env python3
r"""Activate fixed lab addresses and lab DNS after the jumpbox serves them.

`jumpbox_configure.sh --apply` with LAB_FIXED_HOSTS prints
`lab network fingerprint: <sha256>`, the SHA-256 of the lab-hosts file it
installed. This script renders the same file from the portal's own
VLAN_BANDS and LAB_FIXED_HOSTS and compares the two. It also reads the whole
Proxmox cluster: the datacenter mac_prefix must be set and must not overlap
the lab MAC families (02:4c, 06:4c, 0a:4c), and no guest or template NIC,
running or pending, may already use a family MAC.

Proxmox shows a credential only the guests it may audit and hides mac_prefix
without Sys.Audit on /, so the script first proves its credential sees the
whole cluster (Sys.Audit on /, VM.Audit on /vms). The portal's own token
usually does not, and should not be widened for this: give the script a
one-off read-only token, for example with the PVEAuditor role on /, through
PROXMOX_AUDIT_USER, PROXMOX_AUDIT_TOKEN_ID and PROXMOX_AUDIT_TOKEN_SECRET.

    docker compose run --rm -e PROXMOX_AUDIT_USER -e PROXMOX_AUDIT_TOKEN_ID \
        -e PROXMOX_AUDIT_TOKEN_SECRET vm-automation \
        python scripts/accept_lab_network.py <sha256> [--apply]

--apply records the fingerprint; until then, and whenever either side's
VLAN_BANDS or LAB_FIXED_HOSTS changes, labs that use `address` or `dns` are
refused. Exit status: 0 match, 1 mismatch, conflict or incomplete view,
2 bad input.
"""

import argparse
import importlib
import os
import re
import sys
from datetime import datetime
from typing import Iterable, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from proxmoxer import ProxmoxAPI  # noqa: E402

from app import create_app, lab_network, production_policy  # noqa: E402
from app.models import LabNetworkActivation, db  # noqa: E402
from app.proxmox_service import get_proxmox_connection  # noqa: E402

AUDIT_ENV = ('PROXMOX_AUDIT_USER', 'PROXMOX_AUDIT_TOKEN_ID', 'PROXMOX_AUDIT_TOKEN_SECRET')
AUDIT_HINT = ('use a one-off read-only token that has them (for example the PVEAuditor role '
              'on / with propagation) through PROXMOX_AUDIT_USER, PROXMOX_AUDIT_TOKEN_ID and '
              'PROXMOX_AUDIT_TOKEN_SECRET; do not widen the portal\'s own token')
_FINGERPRINT = re.compile(r'[0-9a-f]{64}')
_NIC_KEY = re.compile(r'net\d+')
_MAC = re.compile(r'(?<![0-9A-Fa-f:])[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}(?![0-9A-Fa-f:])')
_FAMILIES = ('02:4c', '06:4c', '0a:4c')


class BadInput(Exception):
    pass


def _config():
    return importlib.import_module('app.config')


def audit_connection() -> Optional[ProxmoxAPI]:
    """A connection with the one-off audit token, or None when none is given."""
    values = {name: (os.environ.get(name) or '').strip() for name in AUDIT_ENV}
    if not any(values.values()):
        return None
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise BadInput(f'set all of {", ".join(AUDIT_ENV)} for the audit token, or none '
                       f'(missing: {", ".join(missing)})')
    # Checked before a request: the HTTP library refuses a value with a line
    # break in an error that quotes the whole Authorization header.
    problems = production_policy.proxmox_token_problems(*values.values(), production=False)
    if problems:
        raise BadInput('; '.join(
            f'{key} {problem}'.replace('PROXMOX_', 'PROXMOX_AUDIT_') for key, problem in problems))
    config = _config()
    return ProxmoxAPI(config.PROXMOX_HOST, user=values['PROXMOX_AUDIT_USER'],
                      token_name=values['PROXMOX_AUDIT_TOKEN_ID'],
                      token_value=values['PROXMOX_AUDIT_TOKEN_SECRET'],
                      verify_ssl=config.proxmox_tls_verify(), timeout=60)


def prefix_overlaps(prefix: str) -> bool:
    """True when MACs under the cluster's mac_prefix can fall in a lab family."""
    octets = [octet.lower().zfill(2) for octet in prefix.split(':') if octet]
    return any(all(a == b for a, b in zip(octets, family.split(':'))) for family in _FAMILIES)


def _privileges(proxmox, path: str) -> dict:
    return (proxmox.access.permissions.get(path=path) or {}).get(path) or {}


def visibility_problems(proxmox) -> List[str]:
    """Why this credential may not see the whole cluster, or [] when it does."""
    problems = []
    # A 0 means the privilege is held on this path but does not propagate.
    # Datacenter options are checked at /; VM.Audit must cover /vms/<id>.
    if 'Sys.Audit' not in _privileges(proxmox, '/'):
        problems.append('the credential lacks Sys.Audit on /, so Proxmox hides the '
                        f'datacenter mac_prefix from it; {AUDIT_HINT}')
    if not _privileges(proxmox, '/vms').get('VM.Audit'):
        problems.append('the credential lacks VM.Audit on /vms with propagation, so Proxmox '
                        f'lists only some guests to it; {AUDIT_HINT}')
    return problems


def cluster_nic_macs(proxmox) -> Iterable[Tuple[int, str, str]]:
    """(vmid, NIC key, lower-case MAC) for every NIC of every guest and template,
    from both the running configuration and any pending change."""
    for row in proxmox.cluster.resources.get(type='vm'):
        kind = row.get('type')
        if kind not in ('qemu', 'lxc'):
            continue
        guest = getattr(proxmox.nodes(row['node']), kind)(row['vmid'])
        for item in guest.pending.get():
            key = item.get('key', '')
            if not _NIC_KEY.fullmatch(key):
                continue
            for value in (item.get('value'), item.get('pending')):
                if isinstance(value, str):
                    for mac in _MAC.findall(value):
                        yield int(row['vmid']), key, mac.lower()


def cluster_conflicts(proxmox) -> List[str]:
    problems = visibility_problems(proxmox)
    if problems:
        return problems
    prefix = str((proxmox.cluster.options.get() or {}).get('mac_prefix') or '')
    if not prefix:
        problems.append('the datacenter sets no mac_prefix, so new NICs get random '
                        'locally administered MACs that can fall in a lab family; set one '
                        f'(Datacenter > Options > MAC address prefix); with a restricted '
                        f'credential, {AUDIT_HINT}')
    elif prefix_overlaps(prefix):
        problems.append(f'the datacenter mac_prefix {prefix} overlaps the lab MAC families '
                        f'{", ".join(_FAMILIES)}; choose another prefix')
    netgen = _config().jumpbox_netgen()
    seen = set()
    for vmid, key, mac in cluster_nic_macs(proxmox):
        if netgen.is_lab_mac(mac) and (vmid, key, mac) not in seen:
            seen.add((vmid, key, mac))
            problems.append(f'VMID {vmid} {key} uses {mac}, a lab network MAC; change that '
                            'MAC first (no existing NIC may use one)')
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
        try:
            proxmox = audit_connection() or get_proxmox_connection()
        except BadInput as error:
            print(f'ERROR: {error}', file=sys.stderr)
            return 2
        blockers += cluster_conflicts(proxmox)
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
