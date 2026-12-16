"""
Rotate students' reusable Headscale pre-auth keys. Run it through
scripts/rotate_headscale_keys.sh, which loads scripts/site.env first.

The default is a dry run: it reads the portal roster and Headscale and prints
the plan. --apply then works in an order chosen so that a failure at any step
leaves every student with a key that still works:

  1. create a new reusable key per student on Headscale;
  2. back up the Headscale host's students_with_keys.csv and replace it
     atomically (mode 0600) with the new keys, so the term changeover, which
     reads that file, agrees with the portal;
  3. write the new data/students_merged.csv locally (mode 0600);
  4. back up the portal's roster file and replace it atomically (mode 0640,
     group PORTAL_ROSTER_GID: the app container's group, see Dockerfile.prod);
  5. store the new keys in the portal database
     (scripts/update_headscale_keys.py inside the app container);
  6. only then expire the keys that were active before step 1.

--apply holds an exclusive lock on both hosts from before it reads the roster
until after step 6, so two rotations never interleave, and the term
changeover takes the same lock. Each lock is a directory made with mkdir
(atomic) holding an owner file with a random token; every mutating command
first checks that the token is still this run's, so a run whose lock was
broken stops instead of racing the run that broke it. A login the portal
database does not know keeps its old key and fails the run unless
--allow-partial is given.

Expiring a pre-auth key does not disconnect a node that already registered
with it; it only stops new registrations. Students who reinstall or add a
device after the rotation need the new key, which the portal now shows them.

Key values travel over SSH stdin/stdout only, never in arguments or logs.
Headscale 0.29.8 and later 0.29.x list shortened values. Select and expire
keys only by server-side key ID after verifying the owner user ID.

The same file also runs on the Headscale host: the orchestrator sends its own
source as `python3 -c <source> --remote <step>`, so the Headscale host needs
no copy of this repository. That side uses only the standard library and the
`docker compose exec -T headscale headscale` CLI.
"""

import argparse
import csv
import getpass
import hashlib
import io
import json
import os
import re
import secrets
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

FIELDNAMES = ['SIS User ID', 'SIS Login ID', 'email', 'headscale_key']
APP_SERVICE = 'vm-automation'
UPDATE_SCRIPT = 'scripts/update_headscale_keys.py'
SSH_OPTIONS = ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10']
# The live roster carries reusable VPN keys, so it is delivered as mode 0640
# with the group PORTAL_ROSTER_GID names: the app container can read it,
# other accounts on the portal host cannot. The container runs as uid/gid
# 1000 (Dockerfile.prod pins both), hence the default.
DEFAULT_ROSTER_GID = '1000'
# Shared with scripts/term_changeover.sh, so a rotation and a changeover
# never change the rosters at the same time.
LOCK_NAME = '.rotate.lock'
KEY_FILE = 'students_with_keys.csv'
KEY_INDEX = 'students_with_keys.ids'
# A lock this old belongs to a run that died; --break-stale-lock may take it.
# No real rotation comes close: it takes minutes, plus the confirmation prompt.
STALE_LOCK_HOURS = 6
REQUIRED = (
    'PORTAL_HOST', 'PORTAL_DIR', 'PORTAL_COMPOSE',
    'HEADSCALE_HOST', 'HEADSCALE_DIR', 'HEADSCALE_KEEP_USER', 'HEADSCALE_STAFF',
    'KEY_DAYS', 'REMOTE_BACKUP_DIR',
)


class Abort(Exception):
    """Stop with a message; the message must already say what state remains."""


def mask(key):
    return '...' + key[-4:] if len(key) > 8 else '...'


def scrub(text, secrets):
    for secret in secrets:
        if secret:
            text = text.replace(secret, mask(secret))
    return text


# --- Headscale host side ------------------------------------------------------

def _headscale(*args):
    return subprocess.run(
        ['docker', 'compose', 'exec', '-T', 'headscale', 'headscale', *args],
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
    )


def _require_headscale_version():
    proc = _headscale('version')
    line = proc.stdout.partition('\n')[0]
    match = re.fullmatch(r'headscale version v?0\.29\.([0-9]+)(?:\+[0-9A-Za-z.-]+)?', line)
    if proc.returncode != 0 or not match or int(match[1]) < 8:
        raise RuntimeError('Unsupported or unavailable Headscale version. Upgrade Headscale to '
                           '0.29.8 or a later 0.29.x first; 0.30 and later are not supported.')


def _epoch(value):
    if value is None:
        return None
    if isinstance(value, dict):
        return int(value['seconds']) + int(value.get('nanos', 0)) / 1e9
    return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


def _id(value):
    return type(value) is int and value > 0


def _created_at(row):
    stamp = row['created_at']
    sec, nanos = stamp['seconds'], stamp.get('nanos', 0)
    if type(sec) is not int or type(nanos) is not int or not 0 <= nanos < 10**9:
        raise ValueError
    return f'{sec}:{nanos}'


def _list_headscale(noun):
    proc = _headscale(noun, 'list', '-o', 'json')
    try:
        if proc.returncode != 0:
            raise ValueError
        result = json.loads(proc.stdout)
        if result is None:
            return []
        if isinstance(result, list) and all(isinstance(row, dict) for row in result):
            return result
    except ValueError:
        pass
    raise RuntimeError(f'headscale {noun} list failed or returned invalid JSON')


def _list_keys():
    """Return {key ID: (owner ID or None, live)}. List values are never read."""
    result = {}
    now = time.time()
    for row in _list_headscale('preauthkeys'):
        kid = row.get('id')
        owner = row.get('user')
        uid = owner.get('id') if isinstance(owner, dict) else None
        if not _id(kid) or kid in result or (owner is not None and not _id(uid)):
            raise RuntimeError('headscale preauthkeys list returned an invalid or duplicate identity')
        try:
            expiry = _epoch(row.get('expiration'))
        except (TypeError, ValueError, KeyError, AttributeError):
            raise RuntimeError('headscale preauthkeys list returned an invalid expiration') from None
        live = (row.get('reusable') or not row.get('used')) and (expiry is None or expiry > now)
        result[kid] = uid, live
    return result


def remote_inventory(request):
    ids, seen = {}, set()
    for user in _list_headscale('users'):
        uid, name = user.get('id'), user.get('name')
        if not _id(uid) or uid in seen or not isinstance(name, str) or not name or name in ids:
            raise RuntimeError('headscale users list returned an invalid or duplicate identity')
        ids[name] = uid
        seen.add(uid)
    users, missing, by_owner = {}, [], {}
    for login in request['logins']:
        if login not in ids:
            missing.append(login)
        else:
            by_owner[ids[login]] = users[login] = {'id': ids[login], 'active_key_ids': []}
    for kid, (uid, live) in _list_keys().items():
        if live and uid in by_owner:
            by_owner[uid]['active_key_ids'].append(kid)
    return {'users': users, 'missing': missing}


def _fence(request):
    """Stop unless this run still holds the lock in HEADSCALE_DIR (the working
    directory): checked before every change, not only when a step starts."""
    owner = os.path.join(os.getcwd(), LOCK_NAME, 'owner')
    try:
        with open(owner, encoding='utf-8') as handle:
            lines = handle.read().splitlines()
    except OSError:
        lines = []
    if f"token={request['lock_token']}" not in lines:
        raise RuntimeError(f"the rotation lock {os.path.dirname(owner)} is no longer held by "
                           "this run; stopping")


def remote_create(request):
    keys = {}
    for login, user_id in request['users'].items():
        _fence(request)
        proc = _headscale('preauthkeys', 'create', '--user', str(user_id), '--reusable',
                          '--expiration', request['expiration'], '-o', 'json')
        try:
            row = json.loads(proc.stdout) if proc.returncode == 0 else {}
            key, kid, uid = row['key'], row['id'], row['user']['id']
            if (not _id(uid) or uid != user_id or not _id(kid) or not isinstance(key, str)
                    or not key or any(c.isspace() or c == ',' for c in key)):
                raise ValueError
            stamp = _created_at(row)
        except (ValueError, KeyError, TypeError, AttributeError):
            # Stop at the first failure: every extra key would be a live
            # credential that nobody receives. Headscale's own output is not
            # shown: whatever its shape, it can carry the new key.
            print(f"creating a key for {login} failed (headscale exit status "
                  f"{proc.returncode}; its output is not shown because it can hold a key)",
                  file=sys.stderr)
            return {'keys': keys, 'failed': login}
        keys[login] = {'value': key, 'id': kid, 'created_at': stamp}
    return {'keys': keys, 'failed': None}


def remote_expire(request):
    current = _list_keys()
    expired, failed, attempted = {}, {}, {}
    for login, item in request['users'].items():
        uid, replacement = item['id'], item['replacement_id']
        wanted = set(item['key_ids'])
        if (not _id(uid) or not _id(replacement) or replacement in wanted
                or current.get(replacement) != (uid, True)):
            failed[login] = 'no verified live replacement'
            continue
        if any(not _id(kid) or (kid in current and current[kid][0] != uid) for kid in wanted):
            failed[login] = 'an old key ID does not belong to this user'
            continue
        expired[login] = 0
        for kid in sorted(wanted):
            if current.get(kid) != (uid, True):
                continue
            _fence(request)
            proc = _headscale('preauthkeys', 'expire', '--id', str(kid))
            if proc.returncode != 0:
                failed[login] = f'key ID {kid} (headscale exit status {proc.returncode})'
                break
            attempted[kid] = login
    if attempted:
        current = _list_keys()
        for kid, login in attempted.items():
            if kid in current and current[kid][1]:
                failed[login] = f'key ID {kid} is still live'
            else:
                expired[login] += 1
    return {'expired': expired, 'failed': failed}


def _key_artifact(path, *, index=False):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError(f'{path} must be a regular file owned by this account')
    if index and stat.S_IMODE(info.st_mode) != 0o600:
        raise RuntimeError(f'{path} must have mode 600')
    return Path(path).read_bytes()


def _write_new(content, directory, prefix, suffix=''):
    fd, path = tempfile.mkstemp(dir=directory, prefix=prefix, suffix=suffix)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        os.unlink(path)
        raise
    return Path(path)


def remote_keyfile(request):
    """Back up and replace the key CSV and its index, without exposing keys."""
    rows = request['rows']
    prior_csv = _key_artifact(KEY_FILE)
    prior_index = _key_artifact(KEY_INDEX, index=True)
    index = json.loads(prior_index) if prior_index is not None else {}
    if not isinstance(index, dict) or any(
            not re.fullmatch('[0-9a-f]{64}', digest) or not isinstance(pair, list)
            or len(pair) != 3 or not all(map(_id, pair[:2]))
            or not isinstance(pair[2], str) or not re.fullmatch(r'-?[0-9]+:[0-9]{1,9}', pair[2])
            for digest, pair in index.items()):
        raise RuntimeError(f'{KEY_INDEX} is not a valid key ID index')
    out, seen, kept = [], set(), {}
    for number, line in enumerate((prior_csv or b'').decode('utf-8').splitlines(), 1):
        if not line.strip():
            continue
        parts = [part.strip() for part in line.split(',')]
        if len(parts) != 3 or not parts[0] or not parts[2]:
            raise RuntimeError(f'{KEY_FILE} line {number} is not a valid key row')
        name, email, value = parts
        login = name.lower()
        if login in seen:
            raise RuntimeError(f'{KEY_FILE} line {number} repeats a login')
        seen.add(login)
        digest = hashlib.sha256(value.encode()).hexdigest()
        if digest in index:
            kept[digest] = index[digest]
        out.append(f"{name},{email},{rows[login]['value']}" if login in rows else line)
    for login in sorted(rows.keys() - seen):
        out.append(f"{login},{rows[login]['email']},{rows[login]['value']}")
    for row in rows.values():
        kept[hashlib.sha256(row['value'].encode()).hexdigest()] = [
            row['user_id'], row['id'], row['created_at'],
        ]
    content = ''.join(line + '\n' for line in out).encode('utf-8')

    backups, stages = {}, {}
    _fence(request)
    try:
        for name, data in ((KEY_INDEX, prior_index), (KEY_FILE, prior_csv)):
            if data is not None:
                backup_dir = request['backup_dir']
                os.makedirs(backup_dir, mode=0o700, exist_ok=True)
                os.chmod(backup_dir, 0o700)
                prefix = f"headscale-keys-pre-rotation-{request['stamp']}."
                backups[name] = _write_new(data, backup_dir, prefix, Path(name).suffix)
        for name, data in ((KEY_INDEX, json.dumps(kept).encode()), (KEY_FILE, content)):
            stages[name] = _write_new(data, '.', '.students_with_keys.')
        # Keep the previous file's entries until the new CSV is in place.
        directory = os.open('.', os.O_RDONLY | os.O_DIRECTORY)
        try:
            for name in (KEY_INDEX, KEY_FILE):
                _fence(request)
                os.replace(stages[name], name)
                os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        for path in stages.values():
            path.unlink(missing_ok=True)
    return {'updated': len(rows.keys() & seen), 'added': len(rows.keys() - seen),
            'backups': {name: str(path) for name, path in backups.items()}}


REMOTE_STEPS = {'inventory': remote_inventory, 'create': remote_create,
                'keyfile': remote_keyfile, 'expire': remote_expire}


def remote_main(step):
    try:
        _require_headscale_version()
        result = {} if step == 'version' else REMOTE_STEPS[step](json.load(sys.stdin))
    except RuntimeError as error:  # this file's own messages, which never quote a key
        print(f"{step} failed: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # report the class only: the text may quote a key
        print(f"{step} failed: {type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


# --- workstation side ---------------------------------------------------------

def _ssh(host, command, stdin_text=''):
    return subprocess.run(['ssh', *SSH_OPTIONS, host, command],
                          input=stdin_text, capture_output=True, text=True)


def _ssh_bytes(host, command, data):
    """As _ssh, with stdin passed byte for byte (a file whose hash matters)."""
    proc = subprocess.run(['ssh', *SSH_OPTIONS, host, command], input=data, capture_output=True)
    proc.stdout = proc.stdout.decode('utf-8', 'replace')
    proc.stderr = proc.stderr.decode('utf-8', 'replace')
    return proc


def _retention(env):
    return (f"    retention: holds live VPN pre-auth keys until they expire "
            f"(KEY_DAYS={env['KEY_DAYS']}); delete it then "
            f"(docs/TERM_CHANGEOVER.md, \"Backup retention\").")


def _relay(stderr, secrets=()):
    stderr = scrub(stderr.strip(), secrets)
    if stderr:
        print('  ' + stderr.replace('\n', '\n  '), file=sys.stderr)


def _operator():
    try:
        user = getpass.getuser()
    except Exception:  # no login name in this environment
        user = 'unknown'
    return (f"{user}@{socket.gethostname()} pid={os.getpid()} "
            f"started={time.strftime('%Y-%m-%d %H:%M:%S %z')}")


class HostLock:
    """An exclusive rotation lock on one host, held across many SSH calls.

    The lock is a directory: mkdir either creates it or fails, atomically. Its
    `owner` file names the run (operator, workstation, pid, start time) and a
    random token. Staleness is the directory's age on the host itself, so a
    workstation's clock cannot make a live lock look stale.
    """

    def __init__(self, host, directory, token, label):
        self.host, self.label, self.token = host, label, token
        self.path = directory.rstrip('/') + '/' + LOCK_NAME
        self.q_path = shlex.quote(self.path)
        self.q_owner = shlex.quote(self.path + '/owner')
        self.held = False

    def where(self):
        return f"{self.host}:{self.path}"

    def fence(self, cleanup=''):
        """Shell line that stops a command unless this run still owns the lock."""
        lost = f"the rotation lock {self.path} is no longer held by this run; stopping"
        cleanup = f"{cleanup}; " if cleanup else ''
        return (f"[ \"$(sed -n 's/^token=//p' {self.q_owner} 2>/dev/null)\" = "
                f"{shlex.quote(self.token)} ] || "
                f"{{ {cleanup}printf '%s\\n' {shlex.quote(lost)} >&2; exit 75; }}")

    def acquire(self, break_stale):
        """Take the lock. Breaking a stale one is atomic: the stale directory is
        renamed aside to a name only this run uses, so of two runs breaking it
        at once only one moves it; that run checks it moved the stale lock it
        saw (same token, still stale) and not a lock another run just took,
        moves it back if not, and finally checks that the lock it took holds
        its own token."""
        minutes = STALE_LOCK_HOURS * 60
        token = shlex.quote(self.token)
        proc = _ssh(self.host, f"""lock={self.q_path}
            owner={self.q_owner}
            aside={shlex.quote(self.path + '.broken.' + self.token)}
            stale() {{ [ -n "$(find "$1" -maxdepth 0 -mmin +{minutes} 2>/dev/null)" ]; }}
            token_of() {{ sed -n 's/^token=//p' "$1/owner" 2>/dev/null; }}
            take() {{
                mkdir -m 700 "$lock" 2>/dev/null || return 1
                printf 'token=%s\\nby=%s\\n' {token} {shlex.quote(_operator())} > "$owner"
                [ "$(token_of "$lock")" = {token} ]
            }}
            if take; then echo ACQUIRED; exit 0; fi
            seen=$(token_of "$lock")
            if [ {int(bool(break_stale))} = 1 ] && stale "$lock" && mv -T "$lock" "$aside" 2>/dev/null; then
                if [ "$(token_of "$aside")" = "$seen" ] && stale "$aside"; then
                    echo BROKE
                    cat "$aside/owner" 2>/dev/null || true
                    rm -rf -- "$aside"
                    if take; then exit 0; fi
                elif ! mv -T "$aside" "$lock" 2>/dev/null; then
                    echo "the lock $lock was taken by another run while this one broke a stale lock; its directory is now $aside" >&2
                fi
            fi
            if stale "$lock"; then echo STALE; else echo HELD; fi
            cat "$owner" 2>/dev/null || true
            exit 3""")
        lines = proc.stdout.splitlines()
        if proc.returncode == 0 and lines and lines[0] in ('ACQUIRED', 'BROKE'):
            self.held = True
            if lines[0] == 'BROKE':
                print(f"  WARNING: broke the stale rotation lock {self.where()} "
                      f"({self._owner(lines[1:])})", file=sys.stderr)
            return
        markers = [i for i, line in enumerate(lines) if line in ('HELD', 'STALE')]
        if proc.returncode != 3 or not markers:
            _relay(proc.stderr)
            raise Abort(f"could not take the rotation lock {self.where()}. Nothing was changed.")
        state, owner = lines[markers[-1]], self._owner(lines[markers[-1] + 1:])
        message = (f"another roster change (a key rotation or a term changeover) holds the "
                   f"{self.label} lock {self.where()} ({owner}). Nothing was changed. ")
        if state == 'STALE':
            message += (f"The lock is older than {STALE_LOCK_HOURS} hours. If that run is no "
                        "longer running, re-run with --break-stale-lock.")
        else:
            message += (f"Wait for it to finish. A lock left by a run that died can be broken "
                        f"with --break-stale-lock once it is {STALE_LOCK_HOURS} hours old, or "
                        f"removed by hand (rm -r {self.path}) after confirming no rotation or "
                        "changeover runs.")
        raise Abort(message)

    @staticmethod
    def _owner(lines):
        by = [line[3:] for line in lines if line.startswith('by=')]
        return 'held by ' + by[0] if by else 'owner unknown'

    def release(self):
        """Remove the lock only if it is still ours; never raise."""
        if not self.held:
            return
        self.held = False
        proc = _ssh(self.host, f"""if [ "$(sed -n 's/^token=//p' {self.q_owner} 2>/dev/null)" = {shlex.quote(self.token)} ]; then
                rm -rf {self.q_path}
            else
                echo NOT-OURS
            fi""")
        if proc.returncode != 0:
            print(f"  WARNING: could not release the rotation lock {self.where()}; remove it "
                  "by hand after confirming no rotation runs.", file=sys.stderr)
        elif 'NOT-OURS' in proc.stdout:
            print(f"  WARNING: the rotation lock {self.where()} now belongs to another run; "
                  "left it in place.", file=sys.stderr)


class Rotation:
    def __init__(self, env, only, apply, allow_partial=False, break_stale_lock=False):
        self.env = env
        self.apply = apply
        self.only = only
        self.allow_partial = allow_partial
        self.break_stale_lock = break_stale_lock
        self.q = {name: shlex.quote(env[name]) for name in REQUIRED}
        self.repo_root = Path(__file__).resolve().parent.parent
        self.local_csv = self.repo_root / 'data' / 'students_merged.csv'
        self.portal_data = env['PORTAL_DIR'].rstrip('/') + '/data'
        self.portal_csv = self.portal_data + '/students_merged.csv'
        self.gid = env.get('PORTAL_ROSTER_GID') or DEFAULT_ROSTER_GID
        self.new_keys = {}
        # One token for both hosts identifies this run in each lock's owner file.
        token = secrets.token_hex(16)
        self.headscale_lock = HostLock(env['HEADSCALE_HOST'], env['HEADSCALE_DIR'], token, 'Headscale')
        self.portal_lock = HostLock(env['PORTAL_HOST'], env['PORTAL_DIR'].rstrip('/') + '/data',
                                    token, 'portal')

    @staticmethod
    def fenced(lock, command, cleanup=''):
        """Prefix a remote command with the lock check while the lock is held."""
        return f"{lock.fence(cleanup)}\n{command}" if lock.held else command

    # Headscale host --------------------------------------------------------
    # What a failure at each Headscale step leaves behind, for the error message.
    AFTERMATH = {
        'version': "Nothing was changed.",
        'inventory': "Nothing was changed.",
        'create': ("Nothing was distributed and no key was expired; the next successful "
                   "run expires any unused new keys."),
        'keyfile': ("The Headscale key file is unchanged, nothing was distributed and no key "
                    "was expired; the next successful run expires the unused new keys."),
        'expire': ("Students already have their new keys; old keys not yet expired still "
                   "work. Re-run --apply to finish."),
    }

    def headscale(self, step, payload):
        if self.headscale_lock.held:
            payload = dict(payload, lock_token=self.headscale_lock.token)
        source = Path(__file__).read_text(encoding='utf-8')
        command = (f"cd {self.q['HEADSCALE_DIR']} && "
                   f"python3 -c {shlex.quote(source)} --remote {step}")
        command = self.fenced(self.headscale_lock, command)
        proc = _ssh(self.env['HEADSCALE_HOST'], command, json.dumps(payload))
        _relay(proc.stderr, self.new_keys.values())
        try:
            if proc.returncode != 0:
                raise ValueError
            return json.loads(proc.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise Abort(f"the Headscale '{step}' step failed on {self.env['HEADSCALE_HOST']}. "
                        + self.AFTERMATH[step])

    # Portal host -----------------------------------------------------------
    def compose_exec(self, *command):
        return (f"cd {self.q['PORTAL_DIR']} && docker compose -f {self.q['PORTAL_COMPOSE']} "
                f"exec -T {APP_SERVICE} " + ' '.join(shlex.quote(c) for c in command))

    def read_roster(self):
        proc = _ssh(self.env['PORTAL_HOST'], f"cat {shlex.quote(self.portal_csv)}")
        if proc.returncode != 0:
            raise Abort(f"cannot read {self.portal_csv} on {self.env['PORTAL_HOST']}.")
        reader = csv.DictReader(io.StringIO(proc.stdout, newline=''))
        fields = reader.fieldnames or []
        if not set(FIELDNAMES) <= set(fields):
            raise Abort(f"{self.portal_csv} lacks the columns {FIELDNAMES}.")
        rows = list(reader)
        logins = [row['SIS Login ID'].strip().lower() for row in rows]
        if not rows:
            raise Abort(f"{self.portal_csv} has no students.")
        if len(set(logins)) != len(logins):
            raise Abort(f"{self.portal_csv} repeats a login; fix the roster first.")
        return fields, rows

    def update_script_present(self):
        proc = _ssh(self.env['PORTAL_HOST'], self.compose_exec('test', '-f', UPDATE_SCRIPT))
        return proc.returncode == 0

    def sweep(self):
        """Remove staging files an interrupted run left. Runs under both
        locks, so no other rotation or changeover can still be using them."""
        removed = 0
        for path in self.local_csv.parent.glob('.students_merged-*.tmp'):
            path.unlink()
            removed += 1
        staging = shlex.quote(self.portal_data + '/.changeover')
        data = shlex.quote(self.portal_data)
        for lock, host, command in (
            (self.portal_lock, self.env['PORTAL_HOST'],
             f"set -e\n"
             f"a=$(find {staging} -maxdepth 1 -type f -name 'students_merged.*' -print -delete 2>/dev/null | wc -l)\n"
             f"b=$(find {data} -maxdepth 1 -type f -name '.students_merged-rotation-*.tmp' -print -delete | wc -l)\n"
             f"echo $((a + b))"),
            (self.headscale_lock, self.env['HEADSCALE_HOST'],
             f"set -e\ncd {self.q['HEADSCALE_DIR']}\n"
             f"find . -maxdepth 1 -type f -name '.students_with_keys.*' -print -delete | wc -l"),
        ):
            proc = _ssh(host, self.fenced(lock, command))
            if proc.returncode != 0:
                _relay(proc.stderr)
                raise Abort(f"could not remove stale staging files on {host}. Nothing was changed.")
            removed += int(proc.stdout.strip() or 0)
        if removed:
            print(f"  removed {removed} staging file(s) an interrupted run left")

    def update_key_file(self, rows, stamp, issued, users):
        """Step 2: install the new keys and their IDs on Headscale."""
        emails = {row['SIS Login ID'].strip().lower(): row['email'].strip() for row in rows}
        result = self.headscale('keyfile', {
            'rows': {login: dict(row, email=emails[login], user_id=users[login]['id'])
                     for login, row in issued.items()},
            'backup_dir': self.env['REMOTE_BACKUP_DIR'],
            'stamp': stamp,
        })
        host = self.env['HEADSCALE_HOST']
        for name in (KEY_INDEX, KEY_FILE):
            backup = result['backups'].get(name)
            if backup:
                print(f"  backup: {host}:{backup}")
                if name == KEY_FILE:
                    print(_retention(self.env))
            else:
                print(f"  absent-before: {host}:{self.env['HEADSCALE_DIR'].rstrip('/')}/{name}")
        print(f"  updated {result['updated']} and added {result['added']} row(s) in "
              f"{host}:{self.env['HEADSCALE_DIR'].rstrip('/')}/{KEY_FILE} (mode 0600)")

    def deliver(self, data, digest, stamp):
        backup_dir = self.env['REMOTE_BACKUP_DIR']
        backup = f"{backup_dir.rstrip('/')}/students_merged-pre-rotation-{stamp}.csv"
        staging = shlex.quote(self.portal_data + '/.changeover')
        live, q_backup = shlex.quote(self.portal_csv), shlex.quote(backup)
        proc = _ssh(self.env['PORTAL_HOST'], self.fenced(self.portal_lock, f"""set -e
            umask 077
            mkdir -p {self.q['REMOTE_BACKUP_DIR']}
            chmod 700 {self.q['REMOTE_BACKUP_DIR']}
            cp {live} {q_backup}
            chmod 600 {q_backup}"""))
        if proc.returncode != 0:
            _relay(proc.stderr)
            raise Abort("backing up the portal roster failed. Headscale has unused new keys; "
                        "nothing else changed and no key was expired.")
        print(f"  portal roster backup: {self.env['PORTAL_HOST']}:{backup}")
        print(_retention(self.env))
        # The same staging as term_changeover.sh: a new mktemp file in the
        # private data/.changeover, its hash checked before anything else,
        # then its group and mode set and checked, and only then renamed
        # over the live file. The container never sees a half-written roster,
        # and a failure at any step removes the staged file. chgrp needs the
        # SSH account to own the file and belong to the group (or be root).
        gid = self.gid
        replace = f"""set -e
            umask 077
            test ! -L {staging}
            mkdir -p {staging}
            chmod 700 {staging}
            staged=$(mktemp {staging}/students_merged.XXXXXXXXXX)
            trap 'rm -f -- "$staged"' EXIT
            cat > "$staged"
            test "$(sha256sum "$staged" | cut -d' ' -f1)" = {digest}
            chgrp {gid} "$staged"
            chmod 640 "$staged"
            got=$(stat -c '%u %g %a' "$staged")
            if [ "$got" != "$(id -u) {gid} 640" ]; then
                echo "the staged roster has owner, group and mode $got, not $(id -u) {gid} 640" >&2
                exit 1
            fi
            {self.portal_lock.fence()}
            mv -f -- "$staged" {live}
            trap - EXIT"""
        proc = _ssh_bytes(self.env['PORTAL_HOST'], self.fenced(self.portal_lock, replace),
                          Path(data).read_bytes())
        if proc.returncode != 0:
            _relay(proc.stderr, self.new_keys.values())
            raise Abort("replacing the portal roster failed. The database still holds the old "
                        "keys and no key was expired, so every student's key still works.")

    def update_database(self, targets):
        rows = io.StringIO()
        writer = csv.writer(rows)
        for login in targets:
            writer.writerow([login, self.new_keys[login]])
        proc = _ssh(self.env['PORTAL_HOST'],
                    self.fenced(self.portal_lock, self.compose_exec('python', UPDATE_SCRIPT)),
                    rows.getvalue())
        _relay(proc.stderr, self.new_keys.values())
        try:
            if proc.returncode != 0:
                raise ValueError
            return json.loads(proc.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise Abort("the portal database update failed; it rolls back as one transaction. "
                        "Old keys were NOT expired, so every student's current key keeps working. "
                        "The portal roster file already carries the new keys. Fix the database, "
                        "then re-run --apply: it issues fresh keys and expires all older ones.")

    # Steps -------------------------------------------------------------------
    def write_local(self, fields, rows):
        self.local_csv.parent.mkdir(mode=0o700, exist_ok=True)
        previous = os.umask(0o077)
        try:
            handle = tempfile.NamedTemporaryFile(
                'w', dir=self.local_csv.parent, prefix='.students_merged-', suffix='.tmp',
                delete=False, encoding='utf-8', newline='')
            try:
                with handle:
                    writer = csv.DictWriter(handle, fieldnames=fields)
                    writer.writeheader()
                    writer.writerows(rows)
                os.chmod(handle.name, 0o600)
                os.replace(handle.name, self.local_csv)
            except BaseException:
                # The staged copy holds every new key: never leave it behind.
                Path(handle.name).unlink(missing_ok=True)
                raise
        finally:
            os.umask(previous)
        return hashlib.sha256(self.local_csv.read_bytes()).hexdigest()

    def confirm(self, count):
        if not sys.stdin.isatty():
            raise Abort("--apply needs --yes when no one is at the terminal to confirm.")
        answer = input(f"Rotate {count} students' keys now? Type 'rotate' to continue: ")
        if answer.strip() != 'rotate':
            raise Abort("not confirmed; nothing was changed.")

    def run(self, yes):
        print(f"Mode: {'APPLY' if self.apply else 'DRY RUN (read-only)'}")
        self.headscale('version', {})
        # A dry run writes nothing, so it takes no lock. --apply takes both
        # locks before it reads the roster and keeps them through the expiry:
        # a run that read the roster before another run replaced it would
        # write stale keys back over the newer ones.
        try:
            if self.apply:
                self.headscale_lock.acquire(self.break_stale_lock)
                self.portal_lock.acquire(self.break_stale_lock)
            self._rotate(yes)
        finally:
            self.portal_lock.release()
            self.headscale_lock.release()

    def _rotate(self, yes):
        fields, rows = self.read_roster()
        protected = {self.env['HEADSCALE_KEEP_USER'].strip().lower()}
        protected |= {s.strip().lower() for s in self.env['HEADSCALE_STAFF'].split(',') if s.strip()}
        roster = [row['SIS Login ID'].strip().lower() for row in rows]
        targets = [login for login in roster if login not in protected]
        if self.only is not None:
            bad = [f"{login} is not on the portal roster" for login in self.only if login not in roster]
            bad += [f"{login} is protected by HEADSCALE_KEEP_USER/HEADSCALE_STAFF"
                    for login in self.only if login in protected]
            if bad:
                raise Abort('--only: ' + '; '.join(bad) + '. Nothing was changed.')
            targets = [login for login in targets if login in self.only]
        if not targets:
            raise Abort("no student to rotate.")

        inventory = self.headscale('inventory', {'logins': targets})
        users = inventory['users']
        old_count = sum(len(users[login]['active_key_ids']) for login in users)

        print(f"Portal roster: {len(rows)} rows; protected and skipped: "
              f"{', '.join(sorted(protected & set(roster))) or 'none'}")
        print(f"Students to rotate: {len(targets)}")
        for login in targets:
            if login in users:
                print(f"  {login}: {len(users[login]['active_key_ids'])} active key(s) to expire")
            else:
                print(f"  {login}: NO HEADSCALE USER")
        print(f"New keys: reusable, expiring in {self.env['KEY_DAYS']}. "
              f"Old keys to expire after the portal is updated: {old_count}")

        problems = []
        if inventory['missing']:
            problems.append("no Headscale user for: " + ', '.join(inventory['missing'])
                            + " (create them, or leave them out with --only)")
        if not self.update_script_present():
            problems.append(f"cannot find {UPDATE_SCRIPT} in the running portal container "
                            f"('{APP_SERVICE}'); deploy an image that includes it first")
        if problems:
            raise Abort('; '.join(problems) + '. Nothing was changed.')

        if not self.apply:
            print("\nDry run: nothing was changed. Re-run with --apply to rotate.")
            return
        if not yes:
            self.confirm(len(targets))
        self.sweep()

        # pid + randomness: two runs in the same second never share a temp
        # file or overwrite each other's backup.
        stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{secrets.token_hex(4)}"
        print("\n[1/6] Creating new keys on Headscale")
        created = self.headscale('create', {
            'users': {login: users[login]['id'] for login in targets},
            'expiration': self.env['KEY_DAYS'],
        })
        issued = created['keys']
        self.new_keys = {login: row['value'] for login, row in issued.items()}
        if created['failed'] or set(self.new_keys) != set(targets):
            raise Abort(f"key creation stopped at {created['failed']}. Nothing was distributed and "
                        "no key was expired; the next successful run expires the unused new keys.")
        print(f"  created {len(self.new_keys)} reusable keys")

        print("[2/6] Replacing the Headscale key file")
        self.update_key_file(rows, stamp, issued, users)

        print("[3/6] Writing the new roster locally")
        for row in rows:
            login = row['SIS Login ID'].strip().lower()
            if login in self.new_keys:
                row['headscale_key'] = self.new_keys[login]
        digest = self.write_local(fields, rows)
        print(f"  wrote {self.local_csv} (mode 0600)")

        print("[4/6] Replacing the portal roster file")
        self.deliver(self.local_csv, digest, stamp)
        print("  verified: the portal roster matches the local file")

        print("[5/6] Updating the portal database")
        result = self.update_database(targets)
        print(f"  updated {len(result['updated'])}, already current {len(result['unchanged'])}, "
              f"not in the database {len(result['unknown'])}")

        print("[6/6] Expiring the old keys")
        stored = set(result['updated']) | set(result['unchanged'])
        expire = {login: {'id': users[login]['id'], 'key_ids': users[login]['active_key_ids'],
                          'replacement_id': issued[login]['id']}
                  for login in targets if login in stored and users[login]['active_key_ids']}
        outcome = self.headscale('expire', {'users': expire}) if expire else {'expired': {}, 'failed': {}}
        expired = sum(outcome['expired'].values())
        print(f"  expired {expired} old key(s) for {len(outcome['expired'])} student(s)")

        print("\nSummary")
        print(f"  rotated: {len(self.new_keys)} students; new keys in {self.local_csv}")
        failures = []
        if result['unknown']:
            # Logins only, never keys. Their old keys stay live: expiring a key
            # the portal cannot replace would strand the student.
            unknown = ', '.join(result['unknown'])
            if self.allow_partial:
                print("  WARNING (--allow-partial): not in the portal database, old keys left "
                      "active: " + unknown)
            else:
                failures.append(
                    "not in the portal database, so their old keys were left active: " + unknown
                    + ". Add them to the portal and re-run --apply --only <logins>, or accept "
                    "this with --allow-partial")
        if outcome['failed']:
            failures.append(
                "expiring old keys failed for: "
                + ', '.join(f"{login} ({outcome['failed'][login]})" for login in sorted(outcome['failed']))
                + ". Those students already have new keys; their old keys still work. "
                "Re-run --apply --only <logins> to finish")
        if failures:
            raise Abort('the rotation is incomplete; ' + '. '.join(failures) + '.')


def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog='rotate_headscale_keys.sh',
        description='Rotate students\' reusable Headscale pre-auth keys. Dry run by default.')
    parser.add_argument('--apply', action='store_true', help='make the changes')
    parser.add_argument('--yes', action='store_true', help='skip the interactive confirmation')
    parser.add_argument('--only', metavar='LOGIN,...',
                        help='rotate only these roster logins (e.g. one test account)')
    parser.add_argument('--allow-partial', action='store_true',
                        help='exit 0 even when a roster login is missing from the portal '
                             'database (its old key stays active)')
    parser.add_argument('--break-stale-lock', action='store_true',
                        help=f'take over a rotation lock older than {STALE_LOCK_HOURS} hours '
                             'left by a run that died')
    args = parser.parse_args(argv)
    if args.only is not None:
        args.only = [s.strip().lower() for s in args.only.split(',') if s.strip()]
        if not args.only:
            parser.error('--only needs at least one login')
    return args


def main(argv):
    if argv[:1] == ['--remote']:
        return remote_main(argv[1])
    # Progress lines and relayed remote errors must interleave in order.
    sys.stdout.reconfigure(line_buffering=True)
    args = parse_args(argv)
    missing = [name for name in REQUIRED if not os.environ.get(name)]
    if missing:
        print(f"ERROR: required configuration variable {missing[0]} is unset; "
              "set it in the environment or scripts/site.env", file=sys.stderr)
        return 1
    if not (os.environ.get('PORTAL_ROSTER_GID') or DEFAULT_ROSTER_GID).isdigit():
        print("ERROR: PORTAL_ROSTER_GID must be a numeric group ID", file=sys.stderr)
        return 1
    # Refuse before contacting any host: an unattended --apply must be explicit.
    if args.apply and not args.yes and not sys.stdin.isatty():
        print("ERROR: --apply needs --yes when no one is at the terminal to confirm.",
              file=sys.stderr)
        return 1
    rotation = Rotation(os.environ, args.only, args.apply,
                        allow_partial=args.allow_partial, break_stale_lock=args.break_stale_lock)
    try:
        rotation.run(args.yes)
    except Abort as error:
        print(f"ERROR: {scrub(str(error), rotation.new_keys.values())}", file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
