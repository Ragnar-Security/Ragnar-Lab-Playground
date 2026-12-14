#!/usr/bin/python3 -I
"""Report live protection for the fixed, read-only watchdog sudo command."""

import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


def read_file(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def run(*args, stdin=None):
    return subprocess.run(args, input=stdin, capture_output=True, text=True, timeout=20)


def live_table(table):
    result = run('nft', '-j', 'list', 'table', 'inet', table)
    if result.returncode == 0:
        return json.loads(result.stdout)
    if 'No such file or directory' in result.stderr:
        return None
    sys.exit(f'Could not read the loaded {table} nftables table')


def active_service(unit):
    code = run('systemctl', 'is-active', '--quiet', unit).returncode
    if code not in (0, 3, 4):
        sys.exit(f'Could not read the state of {unit}')
    return code == 0


def main(args):
    # Only the operator's separate, privileged apply/dry run streams code on
    # stdin. The installed watchdog reader accepts no paths or other input.
    streamed = __file__ == '<stdin>'
    if not streamed:
        if args:
            sys.exit('the installed jumpbox protection reader takes no arguments')
        os.environ['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    root = os.environ.get('JUMPBOX_SYSROOT', '') if streamed else ''
    os.environ['LC_ALL'] = 'C'
    listeners = run('ss', '-Hlntup')
    result = {
        'ssh_active': active_service('jumpbox-ssh-filter.service'),
        'ssh_table': live_table('jumpbox_ssh'),
        'listeners': listeners.stdout if listeners.returncode == 0 else None,
    }
    if args == ['--access-only']:
        print(json.dumps(result))
        return
    protection_path = '/etc/jumpbox/tailnet-protection.json'
    protection = read_file(Path(root + protection_path))
    result.update(
        file_sha256=hashlib.sha256(protection).hexdigest() if protection is not None else None,
        active=active_service('jumpbox-lab-egress.service'),
        table=live_table('jumpbox_lab_egress'),
    )
    if args:
        # Only the apply/dry run compares the complete installed configuration
        # with a new render. The loaded table on the host is never changed here.
        rendered = base64.b64decode(args[0]).decode()
        scratch = run('unshare', '--net', 'sh', '-c',
                      'nft -f /dev/stdin && nft -j list table inet jumpbox_lab_egress', stdin=rendered)
        files = {}
        for path in args[1:]:
            contents = protection if path == protection_path else read_file(Path(root + path))
            files[path] = contents.decode() if contents is not None else None
        result.update(files=files, expected_table=json.loads(scratch.stdout) if scratch.returncode == 0 else None)
    print(json.dumps(result))


if __name__ == '__main__':
    main(sys.argv[1:])
