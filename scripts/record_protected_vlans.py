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
from scripts.headscale_policy import egress_fingerprint  # noqa: E402


def _fingerprints(live):
    if not isinstance(live, dict):
        return False, None, None
    digest = live.get('file_sha256')
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)):
        return False, None, None
    active = live.get('active')
    if type(active) is not bool or 'file_sha256' not in live or 'table' not in live:
        return False, None, None
    try:
        table = egress_fingerprint(live['table']) if active and live['table'] is not None else None
    except (ValueError, AttributeError, TypeError):
        return False, None, None
    return True, digest, table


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
    readable, file_sha256, table_sha256 = _fingerprints(data.get('live'))
    if argv == ['--refresh']:
        problem = network_protection.refresh(data['revision'], data['observed_at'],
                                             file_sha256, table_sha256, readable=readable)
        if problem:
            raise ValueError(f'{problem}; {network_protection.APPLY_HINT}')
        return None

    vlans = data.get('vlans')
    if not isinstance(vlans, list) or not (readable and file_sha256 and table_sha256):
        raise ValueError('expected VLAN tags and readable jumpbox file and table checksums')
    network_protection.record(vlans, revision=data['revision'], observed_at=data['observed_at'],
                              file_sha256=file_sha256, table_sha256=table_sha256)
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
