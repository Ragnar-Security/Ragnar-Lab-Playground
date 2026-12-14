"""Read jumpbox protection over the operator's SSH connection, as root."""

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


def listing(result):
    return json.loads(result.stdout) if result.returncode == 0 else None


def main(args):
    root = os.environ.get('JUMPBOX_SYSROOT', '')
    protection_path = '/etc/jumpbox/tailnet-protection.json'
    protection = read_file(Path(root + protection_path))
    active = run('systemctl', 'is-active', '--quiet', 'jumpbox-lab-egress.service')
    table_cmd = ('nft', '-j', 'list', 'table', 'inet', 'jumpbox_lab_egress')
    result = {
        'file_sha256': hashlib.sha256(protection).hexdigest() if protection is not None else None,
        'active': active.returncode == 0,
        'table': listing(run(*table_cmd)),
    }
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
        result.update(files=files, expected_table=listing(scratch))
    print(json.dumps(result))


if __name__ == '__main__':
    main(sys.argv[1:])
