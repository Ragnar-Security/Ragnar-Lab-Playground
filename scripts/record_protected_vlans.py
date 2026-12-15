#!/usr/bin/env python3
"""Manage the protected VLAN baseline and its live verification in the portal.

Only a successful apply publishes a baseline. The watchdog can renew it by
matching the jumpbox observation, or invalidate it without removing tags.
The operator scripts use --snapshot before a remote read so the portal can
bound the age of the observation and detect an apply or rollback in between.
"""

import contextlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app, network_protection  # noqa: E402
from scripts.headscale_policy import nft_table_fingerprint  # noqa: E402


def _fingerprints(live):
    if not isinstance(live, dict):
        return False, None, None, None
    digest = live.get('file_sha256')
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)):
        return False, None, None, None
    active = live.get('active')
    ssh_active = live.get('ssh_active')
    if type(active) is not bool or type(ssh_active) is not bool or not {
            'file_sha256', 'table', 'ssh_table'}.issubset(live):
        return False, None, None, None
    try:
        table = nft_table_fingerprint(live['table']) if active and live['table'] is not None else None
        ssh = nft_table_fingerprint(live['ssh_table']) if ssh_active and live['ssh_table'] is not None else None
    except (ValueError, AttributeError, TypeError):
        return False, None, None, None
    return True, digest, table, ssh


def _run(argv):
    if argv == ['--show']:
        return json.dumps({'vlans': sorted(network_protection.protected_tags()),
                           'verification_problem': network_protection.verification_problem()})
    if argv == ['--snapshot']:
        return json.dumps(network_protection.snapshot())
    if argv == ['--begin-apply']:
        return json.dumps({'revision': network_protection.invalidate(applying=True)})
    if argv == ['--invalidate']:
        network_protection.invalidate()
        return 'Protection marked unverified. The recorded VLAN tags have not changed.'
    if argv == ['--cancel-apply']:
        network_protection.cancel_apply(sys.stdin.read().strip())
        return None

    data = json.load(sys.stdin)
    if not isinstance(data, dict):
        raise ValueError('expected a protection observation on stdin')
    readable, file_sha256, table_sha256, ssh_sha256 = _fingerprints(data.get('live'))
    if argv == ['--refresh']:
        access_ok = data.get('jumpbox_check_passed')
        problem = network_protection.refresh(data['revision'], data['observed_at'],
                                             file_sha256, table_sha256, ssh_sha256,
                                             readable=readable,
                                             jumpbox_check_passed=access_ok if type(access_ok) is bool else None)
        if problem:
            if problem == network_protection.REFUSALS['unreachable']:
                raise ValueError(f'{problem}; restore access and run scripts/headscale_peer_watchdog.sh again')
            raise ValueError(f'{problem}; {network_protection.APPLY_HINT}')
        return None

    vlans = data.get('vlans')
    if not isinstance(vlans, list) or not (readable and file_sha256 and table_sha256):
        raise ValueError('expected VLAN tags and readable jumpbox file and table checksums')
    if vlans and not ssh_sha256:
        raise ValueError('the jumpbox staff-only SSH filter is missing or inactive')
    network_protection.record(vlans, revision=data['revision'], observed_at=data['observed_at'],
                              file_sha256=file_sha256, table_sha256=table_sha256,
                              ssh_sha256=ssh_sha256 if vlans else None)
    tags = sorted(set(vlans))
    return f"recorded {len(tags)} protected VLAN(s): {', '.join(map(str, tags)) or 'none'}"


def main(argv=()) -> int:
    argv = list(argv)
    if argv not in ([], ['--show'], ['--snapshot'], ['--begin-apply'], ['--cancel-apply'],
                    ['--invalidate'], ['--refresh']):
        print('usage: record_protected_vlans.py [--show | --snapshot | --begin-apply | '
              '--cancel-apply | --invalidate | --refresh]', file=sys.stderr)
        return 2
    try:
        with contextlib.redirect_stdout(sys.stderr):
            app = create_app(start_background_tasks=False)
            with app.app_context():
                message = _run(argv)
    except Exception as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1
    if message is not None:
        print(message)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
