#!/usr/bin/env bash
# Run one roster changeover across Headscale and the production portal.
# Dry-run mode reads both hosts and makes no changes.
set -euo pipefail
# Every file this script writes holds keys, the roster or a database dump:
# created owner-only, whatever the caller's umask. The portal's copy is
# widened to its documented 0640 (group PORTAL_ROSTER_GID, the app
# container's) on delivery.
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
source "$SCRIPT_DIR/site_env.sh"

SITE_ENV_FILE="${SITE_ENV_FILE:-$SCRIPT_DIR/site.env}"
load_site_env "$SITE_ENV_FILE" \
    PORTAL_HOST PORTAL_DIR PORTAL_COMPOSE PORTAL_APP_CONTAINER \
    HEADSCALE_HOST HEADSCALE_DIR HEADSCALE_KEEP_USER HEADSCALE_STAFF \
    EMAIL_DOMAIN REMOTE_BACKUP_DIR KEY_DAYS HEADSCALE_DB \
    HEADSCALE_BASE_POLICY HEADSCALE_POLICY_FILE VLAN_BANDS PORTAL_ROSTER_GID
for name in PORTAL_HOST PORTAL_DIR PORTAL_COMPOSE PORTAL_APP_CONTAINER \
    HEADSCALE_HOST HEADSCALE_DIR HEADSCALE_KEEP_USER HEADSCALE_STAFF \
    EMAIL_DOMAIN REMOTE_BACKUP_DIR KEY_DAYS; do
    require_site_var "$name"
done

HEADSCALE_DB="${HEADSCALE_DB:-headscale/data/db.sqlite}"
for name in PORTAL_DIR HEADSCALE_DIR REMOTE_BACKUP_DIR; do
    [[ "${!name}" == /* ]] \
        || { printf 'ERROR: %s must be an absolute path\n' "$name" >&2; exit 1; }
done
for name in PORTAL_DIR PORTAL_COMPOSE PORTAL_APP_CONTAINER HEADSCALE_DIR \
    HEADSCALE_DB REMOTE_BACKUP_DIR; do
    [[ "${!name}" != *"'"* ]] \
        || { printf "ERROR: %s must not contain an apostrophe\n" "$name" >&2; exit 1; }
done
SSH_OPTIONS=(-o BatchMode=yes -o ConnectTimeout=10)
# The mounted roster is delivered as mode 0640 with this group so the app
# container can read it. The container runs as uid/gid 1000 (Dockerfile.prod
# pins both), hence the default. On the portal host it must be a dedicated
# service group (docs/TERM_CHANGEOVER.md, "The roster's group").
PORTAL_ROSTER_GID="${PORTAL_ROSTER_GID:-1000}"
[[ "$PORTAL_ROSTER_GID" =~ ^[0-9]+$ ]] \
    || { printf 'ERROR: PORTAL_ROSTER_GID must be a numeric group ID\n' >&2; exit 1; }
# Key rotation (rotate_headscale_keys.py) takes the same lock, a directory
# with this name in HEADSCALE_DIR and in PORTAL_DIR/data, so the two never
# change the rosters at the same time.
LOCK_NAME=.rotate.lock
# The helpers this script runs use the standard library only. It runs on a
# Linux filesystem (refuse_windows_filesystems), so a POSIX python3 is it.
PYTHON="$(command -v python3 || true)"
BUILD_MERGED="$SCRIPT_DIR/build_students_merged.py"
PURGE_SQL="$SCRIPT_DIR/purge_roster.sql"
APPLY_POLICY="$SCRIPT_DIR/apply_headscale_policy.sh"
# Stage 1's helper is this checkout's own, sent to the Headscale host with
# each run (run_headscale_helper), never a copy installed there earlier.
HEADSCALE_HELPER="$SCRIPT_DIR/headscale_term_changeover.sh"
HELPER_HASH=""
LOCAL_MERGED="$REPO_ROOT/data/students_merged.csv"
# Private (0700) staging for files on their way to a live path, next to it
# so the final rename is atomic; .gitignore excludes it.
LOCAL_STAGING="$REPO_ROOT/data/.changeover"
LOCAL_BACKUP_ROOT="$(git -C "$REPO_ROOT" rev-parse --absolute-git-dir 2>/dev/null || printf '%s/.git' "$REPO_ROOT")/term-changeover-backups"
APPLY=0
VERBOSE=0
CANVAS=""
TMP_DIR=""
STAMP=""
# The private copy of the Canvas export every stage reads, and its SHA-256.
ROSTER=""
ROSTER_HASH=""
LOCK_TOKEN=""
HELD_LOCKS=()
# Shell lines that stop a remote command unless this run still holds the
# lock on that host; empty in a dry run, which takes no lock.
HS_FENCE=""
PORTAL_FENCE=""
# Local staging files a failure or an interrupt must not leave behind.
CLEANUP_FILES=()

usage() {
    cat <<'EOF'
Usage: scripts/term_changeover.sh [--apply] [--verbose] CANVAS_EXPORT.csv

Change the Headscale and portal rosters for a new semester.

The default dry run reads both real hosts and writes nothing. It reports:
  - Headscale users to remove and create.
  - Roster files to replace.
  - Whitelist rows to delete and seed.
  - The Headscale policy change for the roster the portal holds now.
When stage 1 has keys to issue, stages 2-4 wait for them; the dry run then
ends with "Changes pending; run --apply."

Use --apply to create backups and perform the changeover. It first runs the
policy stage's preflight (apply_headscale_policy.sh --preflight) and refuses
before changing anything if the policy stage could not complete. Once the
portal holds the new roster, it expires every pre-auth key that was active
before the run and is not in the new roster. The script never changes a
Proxmox VM, a template, or a dojo repository.

Output names counts, not students; --verbose adds the logins.

Examples:
  scripts/term_changeover.sh ~/Downloads/canvas-gradebook.csv
  scripts/term_changeover.sh --apply ~/Downloads/2027-spring-gradebook.csv
EOF
}

die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

# The roster, the key file and their backups hold live VPN keys, and only a
# Linux filesystem enforces the owner-only modes they are written with: a
# Windows drive under WSL (9p/drvfs) or Git Bash/MSYS/Cygwin maps them to
# Windows ACLs instead. Best effort: the filesystem type comes from findmnt,
# else stat -f, and an unknown type is not refused.
WINDOWS_FILESYSTEMS=" 9p v9fs drvfs ntfs ntfs3 fuseblk vfat msdos exfat "
filesystem_type() {
    local path="$1"
    while [[ ! -e "$path" && "$path" != / ]]; do
        path="$(dirname "$path")"
    done
    findmnt -T "$path" -no FSTYPE 2>/dev/null | head -n1 \
        || stat -f -c %T "$path" 2>/dev/null || true
}
refuse_windows_filesystems() {
    local system path type
    system="$(uname -s 2>/dev/null || true)"
    case "$system" in
        MINGW*|MSYS*|CYGWIN*)
            die "This is Git Bash, MSYS or Cygwin ($system). Run the changeover from a Linux filesystem: a Linux host, or WSL with the checkout under the Linux home (never /mnt/c). docs/TERM_CHANGEOVER.md, \"Where it runs\"." ;;
    esac
    for path in "$REPO_ROOT/data" "$LOCAL_BACKUP_ROOT" "${TMPDIR:-/tmp}"; do
        type="$(filesystem_type "$path")"
        [[ -z "$type" || "$WINDOWS_FILESYSTEMS" != *" $type "* ]] \
            || die "$path is on a Windows-backed filesystem ($type), where owner-only modes do not protect the VPN keys. Run the changeover from a Linux filesystem: a Linux host, or WSL with the checkout under the Linux home (never /mnt/c). docs/TERM_CHANGEOVER.md, \"Where it runs\"."
    done
}

# Remove this run's lock on host $1 at path $2, only while it is still ours.
release_lock() {
    ssh "${SSH_OPTIONS[@]}" "$1" "if [ \"\$(sed -n 's/^token=//p' '$2/owner' 2>/dev/null)\" = '$LOCK_TOKEN' ]; then rm -rf -- '$2'; fi" \
        >/dev/null 2>&1 \
        || printf 'WARNING: could not release the roster lock %s:%s; once no rotation or changeover runs, remove it by hand.\n' "$1" "$2" >&2
}

cleanup() {
    local file entry
    for file in "${CLEANUP_FILES[@]}"; do
        rm -f -- "$file"
    done
    for entry in "${HELD_LOCKS[@]}"; do
        release_lock "${entry%%|*}" "${entry#*|}"
    done
    if [[ -n "$TMP_DIR" && -d "$TMP_DIR" ]]; then
        rm -rf -- "$TMP_DIR"
    fi
}
trap cleanup EXIT

while (($#)); do
    case "$1" in
        --apply)
            APPLY=1
            ;;
        --verbose)
            VERBOSE=1
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        --)
            shift
            [[ $# -eq 1 && -z "$CANVAS" ]] || die "Give exactly one Canvas export."
            CANVAS="$1"
            ;;
        -*)
            die "Unknown option: $1"
            ;;
        *)
            [[ -z "$CANVAS" ]] || die "Give exactly one Canvas export."
            CANVAS="$1"
            ;;
    esac
    shift
done

[[ -n "$CANVAS" ]] || { usage >&2; exit 2; }
refuse_windows_filesystems
# Canvas downloads to the Windows file system, so the operator copies a path
# like C:\Users\<you>\Downloads\...csv out of Explorer. This shell is WSL, where
# that path does not exist. Translate it instead of failing. A backslash form
# also loses its separators in some shells, so convert the slashes first.
if [[ ! -f "$CANVAS" && "$CANVAS" =~ ^[A-Za-z]:[\\/] ]]; then
    if command -v wslpath >/dev/null 2>&1; then
        CANVAS="$(wslpath -u "${CANVAS//\\//}" 2>/dev/null || echo "$CANVAS")"
    else
        drive="${CANVAS:0:1}"
        CANVAS="/mnt/${drive,,}/${CANVAS:3}"
        CANVAS="${CANVAS//\\//}"
    fi
fi

[[ -f "$CANVAS" ]] || die "Canvas export not found: $CANVAS"
[[ -x "$PYTHON" ]] || die "Python not found: $PYTHON"
[[ -f "$BUILD_MERGED" ]] || die "Merge tool not found: $BUILD_MERGED"
[[ -f "$PURGE_SQL" ]] || die "Purge SQL not found: $PURGE_SQL"
[[ -f "$APPLY_POLICY" ]] || die "Policy stage not found: $APPLY_POLICY"
[[ -f "$HEADSCALE_HELPER" ]] || die "Headscale helper not found: $HEADSCALE_HELPER"

# Runs on the Headscale host with one framed stdin: the helper's length in
# bytes on a line, the helper, the input's length on a line, then the input
# (the roster snapshot, or for --retire the key IDs to expire). It checks
# both SHA-256 digests (argv[1] and argv[2]) and lengths in memory, puts
# helper and input into sealed Linux memory files and runs
# `bash /proc/self/fd/<helper> /proc/self/fd/<input> [mode...]`. Nothing
# touches the host's disk, so no file can be swapped between the check and
# the run, and a killed run leaves nothing behind. The helper takes its
# roster as a path it reads more than once, hence a memory file for the
# roster too. Exit 3: wrong helper; exit 4: no memfd; exit 5: wrong input.
HEADSCALE_MEMFD_RUNNER='import hashlib, os, subprocess, sys
def refuse(code, text):
    sys.stderr.write("ERROR: on the Headscale host, " + text + "; nothing was changed.\n")
    sys.exit(code)
if not hasattr(os, "memfd_create"):
    refuse(4, "Python has no os.memfd_create (it needs Linux and Python 3.8 or later)")
expected, roster_expected, mode = sys.argv[1], sys.argv[2], sys.argv[3:]
stream = sys.stdin.buffer
size = int(stream.readline())
helper = stream.read(size)
digest = hashlib.sha256(helper).hexdigest()
if len(helper) != size or digest != expected:
    refuse(3, "the helper received has SHA-256 %s, not %s" % (digest, expected))
roster_size = int(stream.readline())
roster = stream.read(roster_size)
roster_digest = hashlib.sha256(roster).hexdigest()
if len(roster) != roster_size or stream.read(1) or roster_digest != roster_expected:
    refuse(5, "the roster received has SHA-256 %s, not %s" % (roster_digest, roster_expected))
def sealed(name, content):
    fd = os.memfd_create(name, os.MFD_CLOEXEC | getattr(os, "MFD_ALLOW_SEALING", 0))
    view = memoryview(content)
    while view:
        view = view[os.write(fd, view):]
    try:
        import fcntl
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK
                    | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE)
    except (ImportError, AttributeError, OSError):
        refuse(6, "the memory file could not be sealed against changes (it needs Linux and Python 3.8 or later)")
    return fd
helper_fd = sealed("headscale_term_changeover.sh", helper)
roster_fd = sealed("incoming-roster.csv", roster)
if hashlib.sha256(os.pread(helper_fd, size + 1, 0)).hexdigest() != expected:
    refuse(3, "the helper changed in memory")
child = subprocess.run(["bash", "/proc/self/fd/%d" % helper_fd, "/proc/self/fd/%d" % roster_fd] + mode,
                       pass_fds=(helper_fd, roster_fd), stdin=subprocess.DEVNULL)
sys.exit(child.returncode if child.returncode >= 0 else 128 - child.returncode)'

# The roster snapshot, checked once before anything else runs: real
# students only (read_canvas), no repeated login, none of the protected
# identities, which never get a student key. Writes the logins to argv[6]
# and prints the student count.
ROSTER_CHECK_PY='import contextlib,sys
sys.path.insert(0, sys.argv[2])
from scripts.build_students_merged import read_canvas
with contextlib.redirect_stdout(sys.stderr):
    students = read_canvas(sys.argv[1], sys.argv[3], verbose=sys.argv[5] == "1")
if not students:
    raise SystemExit("Canvas export has no real students")
logins = [login for _, login in students]
protected = {item.strip().lower(): item.strip() for item in sys.argv[4].split(",") if item.strip()}
hits = sorted({protected[login] for login in logins if login in protected})
if hits:
    raise SystemExit("the Canvas export lists the protected login(s) %s (HEADSCALE_KEEP_USER or "
                     "HEADSCALE_STAFF), which never get a student key; remove them from the export"
                     % ", ".join(hits))
with open(sys.argv[6], "w", encoding="utf-8") as out:
    out.write("".join(login + "\n" for login in logins))
print(len(students))'

# Runs on the Headscale host in HEADSCALE_DIR; stdin holds the roster's
# logins. Prints users, their key IDs and liveness, and the private key file
# and its ID index. The shortened values from the CLI are unused.
HEADSCALE_INVENTORY_PY='import base64, json, os, re, stat, subprocess, sys, time
from datetime import datetime
def headscale_inventory():
    def fail(text):
        sys.stderr.write("ERROR: " + text + "\n")
        sys.exit(1)
    # A JSON list of objects, or null: how Headscale prints an empty list.
    # Missing output or any other shape stops, without echoing the output.
    def headscale(*args):
        proc = subprocess.run(["docker", "compose", "exec", "-T", "headscale", "headscale", *args, "-o", "json"],
                              stdin=subprocess.DEVNULL, capture_output=True)
        if proc.returncode != 0:
            fail("headscale %s %s failed on the Headscale host" % args[:2])
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            data = False
        if data is None:
            return []
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            fail("headscale %s %s returned output of an unexpected shape" % args[:2])
        return data
    def checked(items, fields, what):
        for item in items:
            for name, kinds in fields.items():
                if not isinstance(item.get(name), kinds) or isinstance(item.get(name), bool) and bool not in kinds:
                    fail("headscale %s returned an entry without a valid %s" % (what, name))
        return items
    def epoch(value):
        if value is None:
            return None
        if isinstance(value, dict):
            return int(value["seconds"]) + int(value.get("nanos", 0)) / 1e9
        text = str(value).replace("Z", "+00:00")
        if "." in text:
            head, _, tail = text.partition(".")
            digits = "".join(c for c in tail if c.isdigit())
            text = head + "." + digits[:6] + tail[len(digits):]
        return int(datetime.fromisoformat(text).timestamp())
    def live(key, now):
        if not key.get("reusable") and key.get("used"):
            return False
        try:
            expiry = epoch(key.get("expiration"))
        except (TypeError, ValueError, AttributeError, KeyError):
            fail("headscale preauthkeys list returned an entry without a valid expiration")
        return expiry is None or expiry > now
    path = os.path.join(os.getcwd(), "students_with_keys.csv")
    content, mode = None, None
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    if info is not None:
        if stat.S_ISLNK(info.st_mode):
            fail(path + " is a symbolic link, not a regular file.")
        if not stat.S_ISREG(info.st_mode):
            fail(path + " is not a regular file.")
        try:
            with open(path, "rb") as handle:
                content = handle.read()
        except PermissionError:
            fail(path + " cannot be read.")
        if info.st_uid != os.getuid():
            fail("%s is owned by uid %d, not by this account (uid %d)." % (path, info.st_uid, os.getuid()))
        mode = "%o" % stat.S_IMODE(info.st_mode)
    index_path = "students_with_keys.ids"
    try:
        index_info = os.lstat(index_path)
    except FileNotFoundError:
        index = {}
    else:
        if (not stat.S_ISREG(index_info.st_mode) or index_info.st_uid != os.getuid()
                or stat.S_IMODE(index_info.st_mode) != 0o600):
            fail(index_path + " must be a regular file owned by this account with mode 600")
        try:
            with open(index_path, encoding="utf-8") as handle:
                index = json.load(handle)
            if not isinstance(index, dict) or any(
                    not re.fullmatch("[0-9a-f]{64}", digest) or not isinstance(pair, list)
                    or len(pair) != 3 or any(type(i) is not int or i < 1 for i in pair[:2])
                    or not isinstance(pair[2], str) or not re.fullmatch("-?[0-9]+:[0-9]{1,9}", pair[2])
                    for digest, pair in index.items()):
                raise ValueError
        except (OSError, ValueError):
            fail("cannot read " + index_path + " as a key ID index")
    wanted = set(sys.stdin.read().split())
    users = [{"id": user["id"], "name": user["name"]} for user in
             checked(headscale("users", "list"), {"id": (int,), "name": (str,)}, "users list")]
    if (any(user["id"] < 1 or not user["name"] for user in users)
            or len({user["name"] for user in users}) != len(users)
            or len({user["id"] for user in users}) != len(users)):
        fail("headscale users list returned an invalid or duplicate user identity")
    now = time.time()
    keys = {str(user["id"]): [] for user in users if user["name"] in wanted}
    seen = set()
    for key in checked(headscale("preauthkeys", "list"), {"id": (int,)}, "preauthkeys list"):
        if key["id"] < 1 or key["id"] in seen:
            fail("headscale preauthkeys list returned an invalid or duplicate key ID")
        seen.add(key["id"])
        owner = key.get("user")
        if owner is None:
            continue
        if not isinstance(owner, dict) or type(owner.get("id")) is not int or owner["id"] < 1:
            fail("headscale preauthkeys list returned a key without a valid owner ID")
        owned = keys.get(str(owner["id"]))
        if owned is not None:
            stamp = key.get("created_at")
            sec = stamp.get("seconds") if isinstance(stamp, dict) else None
            nanos = stamp.get("nanos", 0) if isinstance(stamp, dict) else None
            if type(sec) is not int or type(nanos) is not int or not 0 <= nanos < 10**9:
                fail("headscale preauthkeys list returned an invalid key creation time")
            owned.append({"id": key["id"], "live": live(key, now), "created_at": "%d:%d" % (sec, nanos)})
    print(json.dumps({"users": users, "keys": keys, "key_file_mode": mode, "key_index": index,
                      "key_file": None if content is None else base64.b64encode(content).decode()}))
headscale_inventory()'

# Compares the roster snapshot with that inventory. Writes every live key of
# a roster user to argv[5] as "<user id> TAB <key id> TAB <1 if the key file
# holds it, else 0>", and prints the counts, both plans (a count and the
# SHA-256 of the sorted logins, as the helper prints them), the key file's
# state and the SHA-256 of the portal roster the key file builds.
HEADSCALE_SUMMARY_PY='import base64,contextlib,csv,hashlib,io,json,sys
sys.path.insert(0, sys.argv[2])
from scripts.build_students_merged import read_canvas
with contextlib.redirect_stdout(io.StringIO()):
    students = read_canvas(sys.argv[1], sys.argv[4])
if not students:
    raise SystemExit("Canvas export has no real students")
logins = [login for _, login in students]
try:
    inventory = json.loads(sys.stdin.buffer.read())
    user_ids = {user["name"]: user["id"] for user in inventory["users"]}
    listed_keys = inventory["keys"]
    index = inventory["key_index"]
    key_text = base64.b64decode(inventory["key_file"]).decode("utf-8") if inventory["key_file"] else ""
    key_file_mode = inventory["key_file_mode"]
except (ValueError, KeyError, TypeError):
    raise SystemExit("Headscale inventory returned an invalid payload")
keys = {}
for number, row in enumerate(csv.reader(io.StringIO(key_text)), 1):
    if not row:
        continue
    if len(row) != 3 or not row[0].strip() or not row[2].strip():
        raise SystemExit(f"Headscale key file has an invalid row at line {number}")
    login = row[0].strip().lower()
    if login in keys:
        raise SystemExit(f"Headscale key file repeats {login}")
    keys[login] = (row[1].strip(), row[2].strip())
roster = set(logins)
protected = {item.strip() for item in sys.argv[3].split(",") if item.strip()}
names = set(user_ids)
remove = names - roster - protected
create = roster - names
missing_keys = roster - set(keys)
extra_keys = set(keys) - roster
def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
def plan(logins):
    logins = sorted(logins)
    return "%d %s" % (len(logins), sha("".join(login + "\n" for login in logins)))
dead_keys = unverified = retire_now = retire_all = 0
with open(sys.argv[5], "w", encoding="utf-8") as active:
    for login in sorted(roster & names):
        owner = user_ids[login]
        by_id = {key["id"]: key for key in listed_keys[str(owner)]}
        file_id = None
        if login in keys:
            pair = index.get(sha(keys[login][1]))
            if (pair is None or pair[0] != owner or pair[1] not in by_id
                    or pair[2] != by_id[pair[1]]["created_at"]):
                unverified += 1
            else:
                file_id = pair[1]
                dead_keys += not by_id[file_id]["live"]
        for key_id, key in by_id.items():
            if not key["live"]:
                continue
            in_file = int(key_id == file_id)
            active.write("%s\t%s\t%d\n" % (owner, key_id, in_file))
            retire_all += 1
            retire_now += 1 - in_file
if key_file_mode is None:
    key_file_state = "absent"
elif key_file_mode == "600":
    key_file_state = "ok"
else:
    key_file_state = "mode-" + key_file_mode
out = io.StringIO(newline="")
writer = csv.writer(out)
writer.writerow(["SIS User ID", "SIS Login ID", "email", "headscale_key"])
if not missing_keys:
    for uid, login in students:
        email, key = keys[login]
        writer.writerow([uid, login, email, key])
digest = sha(out.getvalue()) if not missing_keys else "unavailable"
print("\t".join(map(str, [len(students), len(remove), len(create), len(missing_keys), len(extra_keys),
                          dead_keys, unverified, retire_now, retire_all, plan(remove), plan(create),
                          key_file_state, digest])))'

# Compares the portal database with the roster snapshot and the key file.
# stdin: the key file, the whitelist (login, SIS ID, key) and the accounts
# (login, key, 1 for an administrator), each base64 on one line.
# Identities (login and SIS ID) are compared apart from keys: when only keys
# differ the portal keeps its accounts and gets the new keys in place, and
# only a changed identity set, which administrators do not count for, calls
# for a purge. Writes the "login,key" rows a key update needs to
# argv[4] and prints: whitelist rows, rows to delete and to seed, whether
# everything matches, whether the identities match, and the stale key count.
DB_SUMMARY_PY='import base64,contextlib,csv,io,sys
sys.path.insert(0, sys.argv[2])
from scripts.build_students_merged import read_canvas
with contextlib.redirect_stdout(io.StringIO()):
    students = read_canvas(sys.argv[1], sys.argv[3])
lines = sys.stdin.buffer.read().split(b"\n")
if len(lines) != 4 or lines[3]:
    raise SystemExit("Portal inventory returned an invalid payload")
def rows(line):
    text = base64.b64decode(line).decode("utf-8") if line else ""
    return [tuple(row.split("\t")) for row in text.splitlines() if row]
keys = {}
for row in csv.reader(io.StringIO(base64.b64decode(lines[0]).decode("utf-8"))):
    if row:
        keys[row[0].strip().lower()] = (row[1].strip(), row[2].strip())
key_of = {login: keys.get(login, ("", ""))[1] for _, login in students}
expected = sorted((login, uid, key_of[login]) for uid, login in students)
actual = sorted(rows(lines[1]))
accounts = rows(lines[2])
if any(len(row) != 3 for row in actual + accounts):
    raise SystemExit("Portal inventory returned an invalid payload")
identity_same = (sorted(row[:2] for row in actual) == sorted(row[:2] for row in expected)
                 and all(login in key_of for login, _, admin in accounts if admin == "0"))
stale = sum(1 for row in actual if row not in expected)
if identity_same:
    # Administrators too: the purge keeps their accounts, and the page shows
    # the key of the account, which would be expired with the old ones.
    stale += sum(1 for login, key, _ in accounts if key != key_of.get(login.lower(), key))
exact = identity_same and stale == 0
with open(sys.argv[4], "w", encoding="utf-8") as out:
    writer = csv.writer(out)
    for _, login in students:
        if key_of[login]:
            writer.writerow([login, key_of[login]])
print("\t".join(map(str, [len(actual), 0 if exact else len(actual), 0 if exact else len(expected),
                          int(exact), int(identity_same), stale])))'

# An administrator keeps the account and its VLAN pair through the purge, and
# the seed (scripts/init_db.py) leaves that pair out. Refuses an account that
# stays and is on the roster without a complete pair, with which no policy can
# be rendered, and, when argv[4] says that a purge comes, a roster that does
# not fit beside the administrators, which the restarted portal could not seed.
# stdin: login, entry and internal VLAN of each account that stays.
PAIR_CHECK_PY='import sys
sys.path.insert(0, sys.argv[1])
from scripts.build_students_merged import vlan_layout
layout = vlan_layout(sys.argv[2])
with open(sys.argv[3], encoding="utf-8") as handle:
    students = set(handle.read().split())
taken, own, incomplete = set(), 0, []
for line in sys.stdin.read().splitlines():
    if not line:
        continue
    login, entry, internal = line.split("\t")
    if login.lower() in students:
        if entry and internal:
            own += 1
        else:
            incomplete.append(login)
    taken.update(int(tag) - band.first for tag, band in
                 ((entry, layout.entry), (internal, layout.internal)) if tag)
if incomplete:
    raise SystemExit("account(s) on the roster without a VLAN pair of their own: %s. Give every "
                     "such account a free pair (docker exec %s python scripts/migrate_add_vlan.py), or "
                     "take the login out of the export" % (", ".join(sorted(incomplete)), sys.argv[5]))
if sys.argv[4] != "purge":
    raise SystemExit
free = layout.roster_max - sum(1 for index in taken if 0 <= index < layout.roster_max)
if len(students) - own > free:
    raise SystemExit("%d students need a VLAN pair, but administrators hold %d of the %d pairs, "
                     "so only %d are free" % (len(students) - own, layout.roster_max - free,
                                              layout.roster_max, free))'

# A missing host key is the usual first failure on a new machine. BatchMode
# turns it into "Host key verification failed", which does not say what to do.
# Name the host and say how to trust its key safely: the SSH channel carries
# every pre-auth key, so a key is trusted only once its fingerprint matches
# the one read on the host's own console, never as whatever answers first.
check_host() {
    local host="$1" label="$2" probe="$3"
    if ! ssh "${SSH_OPTIONS[@]}" "$host" "$probe" >/dev/null 2>&1; then
        if ! ssh "${SSH_OPTIONS[@]}" "$host" true >/dev/null 2>&1; then
            die "Cannot reach $label on $host.
  Check the host key first. This shell may not trust it yet. On the host's
  console (not over the network), read its fingerprint:
      ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
  Then connect once by hand and answer yes only if the fingerprint shown is
  the same:
      ssh $host true
  That also checks that your key is loaded."
        fi
        die "Reached $host, but $label did not answer.
  The host is up and your key works, so look at the service itself."
    fi
}

# Shell functions every remote probe below starts with. A failed check names
# what failed on stderr and exits non-zero.
PROBE_SH='fail() { printf "%s\n" "$*" >&2; exit 1; }
live_file() {
    if test -L "$1" || { test -e "$1" && ! test -f "$1"; }; then fail "$1 is not a regular file"; fi
    if test -e "$1" && ! test -r "$1"; then fail "$1 cannot be read"; fi
}
probe_dir() {
    probe=$(umask 077 && mktemp "$1/.probe.XXXXXXXXXX") || fail "cannot create a file in $1"
    mode=$(stat -c %a "$probe"); rm -f -- "$probe"
    test "$mode" = 600 || fail "a new file in $1 gets mode $mode, not 600"
}
backup_dir() {
    test ! -L "$1" || fail "$1 is a symbolic link"
    (umask 077 && mkdir -p "$1") && chmod 700 "$1" || fail "cannot create the backup directory $1"
    probe_dir "$1"
}'

# Everything a later stage writes or reads, checked before stage 1 changes
# Headscale, by doing it: each directory gets a probe file created and
# removed. --apply only, so a dry run writes nothing.
# - data/ is not in git, so a fresh checkout has none: it is created with the
#   mode the portal's own data/ has (docs/PRODUCTION_DEPLOYMENT.md, 755). A
#   symlinked data/ would send the roster outside the checkout: refused.
# - Each live file (local and portal roster, key file, Headscale database) is
#   absent or a regular, readable file, never a link.
# - The private staging directories and the backup directories accept a new
#   owner-only file, and on the portal host a file can be given group
#   PORTAL_ROSTER_GID, as the delivery does, and then has it.
# - The Headscale key file, when present, is owned by the SSH account (the
#   helper replaces it as that account).
# - On the portal host, data/ must already exist: the running portal
#   bind-mounts it, so a missing one is a wrong PORTAL_DIR, not something to
#   create.
prepare_apply_paths() {
    local probe
    [[ ! -L "$REPO_ROOT/data" ]] \
        || die "$REPO_ROOT/data is a symbolic link; the roster must stay in the checkout; nothing was changed."
    if [[ ! -d "$REPO_ROOT/data" ]]; then
        mkdir -m 755 "$REPO_ROOT/data" \
            || die "Could not create $REPO_ROOT/data for the local roster; nothing was changed."
        printf '  created %s (mode 755, as the portal'"'"'s data/)\n' "$REPO_ROOT/data"
    fi
    [[ -w "$REPO_ROOT/data" ]] || die "$REPO_ROOT/data is not writable; nothing was changed."
    if [[ -L "$LOCAL_MERGED" || ( -e "$LOCAL_MERGED" && ! -f "$LOCAL_MERGED" ) ]]; then
        die "$LOCAL_MERGED is not a regular file; nothing was changed."
    fi
    [[ ! -e "$LOCAL_MERGED" || -r "$LOCAL_MERGED" ]] \
        || die "$LOCAL_MERGED cannot be read; nothing was changed."
    [[ ! -L "$LOCAL_STAGING" ]] || die "$LOCAL_STAGING is a symbolic link; nothing was changed."
    mkdir -p -m 700 "$LOCAL_STAGING" && chmod 700 "$LOCAL_STAGING" \
        || die "Could not create the private staging directory $LOCAL_STAGING; nothing was changed."
    probe="$(mktemp "$LOCAL_STAGING/.probe.XXXXXXXXXX")" \
        || die "Could not create a file in $LOCAL_STAGING; nothing was changed."
    rm -f -- "$probe"
    mkdir -p "$LOCAL_BACKUP_ROOT" && probe="$(mktemp -d "$LOCAL_BACKUP_ROOT/.probe.XXXXXXXXXX")" \
        || die "Could not create a backup in $LOCAL_BACKUP_ROOT; nothing was changed."
    rmdir -- "$probe"

    ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "$PROBE_SH
        d='$PORTAL_DIR/data'
        { test -d \"\$d\" && ! test -L \"\$d\"; } || fail \"\$d must be a directory, not a link: the portal's bind mount\"
        test -w \"\$d\" || fail \"\$d is not writable\"
        live_file \"\$d/students_merged.csv\"
        test ! -L \"\$d/.changeover\" || fail \"\$d/.changeover is a symbolic link\"
        (umask 077 && mkdir -p \"\$d/.changeover\") && chmod 700 \"\$d/.changeover\" \
            || fail \"cannot create \$d/.changeover\"
        probe_dir \"\$d/.changeover\"
        probe=\$(umask 077 && mktemp \"\$d/.changeover/.probe.XXXXXXXXXX\") || fail \"cannot create a file in \$d/.changeover\"
        if ! { chgrp $PORTAL_ROSTER_GID \"\$probe\" && chmod 640 \"\$probe\" \
               && test \"\$(stat -c %g \"\$probe\")\" = $PORTAL_ROSTER_GID; }; then
            rm -f -- \"\$probe\"
            fail \"cannot give a file group $PORTAL_ROSTER_GID (PORTAL_ROSTER_GID, the app container's) in \$d\"
        fi
        rm -f -- \"\$probe\"
        backup_dir '$REMOTE_BACKUP_DIR'" \
        || die "On $PORTAL_HOST, $PORTAL_DIR/data must be a writable directory (the portal's bind mount), its roster a regular readable file, and staging, group $PORTAL_ROSTER_GID and $REMOTE_BACKUP_DIR must work (above); nothing was changed."

    ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" "$PROBE_SH
        cd '$HEADSCALE_DIR' || fail 'cannot enter $HEADSCALE_DIR'
        test -e '$HEADSCALE_DB' || fail '$HEADSCALE_DIR/$HEADSCALE_DB is missing'
        live_file '$HEADSCALE_DB'
        live_file students_with_keys.csv
        if test -e students_with_keys.csv && test \"\$(stat -c %u students_with_keys.csv)\" != \"\$(id -u)\"; then
            fail \"\$PWD/students_with_keys.csv is owned by uid \$(stat -c %u students_with_keys.csv), not by this account (uid \$(id -u))\"
        fi
        probe_dir .
        backup_dir '$REMOTE_BACKUP_DIR'" \
        || die "On $HEADSCALE_HOST, the Headscale database and key file must be regular readable files, the key file owned by the SSH account, and $HEADSCALE_DIR and $REMOTE_BACKUP_DIR must accept new owner-only files (above); nothing was changed."
}

# A line that stops a remote command unless this run still holds its lock in
# directory $1 on that host (exit 75): a run whose lock was broken stops
# instead of racing the run that broke it.
fence_line() {
    local lock="${1%/}/$LOCK_NAME"
    printf '%s' "[ \"\$(sed -n 's/^token=//p' '$lock/owner' 2>/dev/null)\" = '$LOCK_TOKEN' ] || { echo 'the roster lock $lock is no longer held by this run; stopping' >&2; exit 75; }"
}

# Take the roster lock in directory $2 on host $1; $3 names it in messages.
# The format (a directory made with mkdir, holding token= and by= lines) is
# the one rotate_headscale_keys.py uses, so each sees the other's lock.
acquire_lock() {
    local host="$1" lock="${2%/}/$LOCK_NAME" label="$3" by_q out owner
    printf -v by_q '%q' "$LOCK_BY"
    out="$(ssh "${SSH_OPTIONS[@]}" "$host" "lock='$lock'
        if mkdir -m 700 \"\$lock\" 2>/dev/null; then
            if printf 'token=%s\nby=%s\n' '$LOCK_TOKEN' $by_q > \"\$lock/owner\"; then echo ACQUIRED; exit 0; fi
            rm -rf -- \"\$lock\"
            exit 1
        fi
        echo HELD
        sed -n 's/^by=//p' \"\$lock/owner\" 2>/dev/null
        exit 3")" || true
    if [[ "$out" == ACQUIRED* ]]; then
        HELD_LOCKS+=("$host|$lock")
        return 0
    fi
    if [[ "$out" == HELD* ]]; then
        owner="${out#HELD}"
        owner="${owner#$'\n'}"
        die "Another roster change (a key rotation or a term changeover) holds the $label lock $host:$lock (held by ${owner:-an unknown run}); nothing was changed. Wait for it to finish. If that run died, confirm that no rotation or changeover runs, then remove the lock by hand: rm -r $lock"
    fi
    die "Could not take the $label lock $host:$lock; nothing was changed."
}

acquire_locks() {
    LOCK_TOKEN="$("$PYTHON" -c 'import secrets; print(secrets.token_hex(16))')"
    LOCK_BY="$(id -un 2>/dev/null || echo unknown)@$(hostname 2>/dev/null || echo unknown) pid=$$ term changeover"
    acquire_lock "$HEADSCALE_HOST" "$HEADSCALE_DIR" Headscale
    acquire_lock "$PORTAL_HOST" "$PORTAL_DIR/data" portal
    HS_FENCE="$(fence_line "$HEADSCALE_DIR")"
    PORTAL_FENCE="$(fence_line "$PORTAL_DIR/data")"
}

# Under the lock, so no other run can still be using them: remove staging
# files an interrupted run left (this script's, the helper's and the key
# rotation's), and give the Headscale key file mode 600 even when nothing
# else changes.
sweep_and_tighten() {
    local count=0 found
    found="$(find "$LOCAL_STAGING" -maxdepth 1 -type f -name 'students_merged.*' -print -delete | wc -l)"
    count=$((count + ${found:-0}))
    found="$(find "$REPO_ROOT/data" -maxdepth 1 -type f -name '.students_merged-*.tmp' -print -delete | wc -l)"
    count=$((count + ${found:-0}))
    found="$(ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "$PORTAL_FENCE
        set -e
        d='$PORTAL_DIR/data'
        a=\$(find \"\$d/.changeover\" -maxdepth 1 -type f -name 'students_merged.*' -print -delete | wc -l)
        b=\$(find \"\$d\" -maxdepth 1 -type f -name '.students_merged-rotation-*.tmp' -print -delete | wc -l)
        echo \$((a + b))")" \
        || die "Could not remove stale staging files on $PORTAL_HOST; nothing was changed."
    count=$((count + ${found:-0}))
    found="$(ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" "$HS_FENCE
        set -e
        cd '$HEADSCALE_DIR'
        n=\$(find . -maxdepth 1 -type f -name '.students_with_keys.*' -print -delete | wc -l)
        k=students_with_keys.csv
        if test -f \"\$k\" && ! test -L \"\$k\"; then chmod 600 \"\$k\"; fi
        echo \$n")" \
        || die "Could not remove stale staging files or tighten the key file on $HEADSCALE_HOST; nothing was changed."
    count=$((count + ${found:-0}))
    if ((count > 0)); then
        printf '  removed %s staging file(s) an interrupted run left.\n' "$count"
    fi
}

require_remote_access() {
    check_host "$HEADSCALE_HOST" "Headscale" \
        "cd '$HEADSCALE_DIR' && docker compose exec -T headscale headscale users list -o json"
    check_host "$PORTAL_HOST" "the production portal" \
        "cd '$PORTAL_DIR' && test -f '$PORTAL_COMPOSE' &&
        docker compose -f '$PORTAL_COMPOSE' exec -T db sh -c \
        'export MYSQL_PWD=\"\$MYSQL_PASSWORD\"; mysqladmin ping -h localhost -u\"\$MYSQL_USER\" --silent'"
}

# The key file, read the same way in both modes: absent prints nothing; a
# link, a non-regular file or an unreadable one is an error, never "absent"
# (--apply's preflight refuses the same paths).
KEY_FILE_B64_SH='k=students_with_keys.csv
if test -L "$k"; then
    echo "ERROR: $PWD/$k is a symbolic link, not a regular file." >&2; exit 1
elif test -e "$k"; then
    test -f "$k" || { echo "ERROR: $PWD/$k is not a regular file." >&2; exit 1; }
    test -r "$k" || { echo "ERROR: $PWD/$k cannot be read." >&2; exit 1; }
    base64 -w0 students_with_keys.csv
fi'

fetch_headscale_inventory() {
    local inventory_q
    printf -v inventory_q '%q' "$HEADSCALE_INVENTORY_PY"
    ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" "cd '$HEADSCALE_DIR' && python3 -c $inventory_q" \
        < "$TMP_DIR/logins"
}

fetch_headscale_keys_b64() {
    local payload
    payload="$(ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" "cd '$HEADSCALE_DIR' &&
        { $KEY_FILE_B64_SH
        }")" \
        || return 1
    printf '%s\n' "$payload"
}

# Also writes every live key of a roster user to $TMP_DIR/active-keys.
read_headscale_summary() {
    local summary
    summary="$(fetch_headscale_inventory | "$PYTHON" -c "$HEADSCALE_SUMMARY_PY" \
        "$ROSTER" "$REPO_ROOT" "$HEADSCALE_KEEP_USER,$HEADSCALE_STAFF,tagged-devices" "${VLAN_BANDS:-}" \
        "$TMP_DIR/active-keys")" \
        || die "Could not compare the Canvas and Headscale rosters (above); nothing was changed by this step."
    IFS=$'\t' read -r ROSTER_COUNT USERS_REMOVE USERS_CREATE KEYS_MISSING KEYS_EXTRA KEYS_DEAD \
        KEYS_UNVERIFIED RETIRE_NOW RETIRE_ALL PLAN_REMOVE PLAN_CREATE KEY_FILE_STATE DESIRED_HASH <<< "$summary"
}

# Run this checkout's helper on the Headscale host with input file $1 (the
# roster snapshot, or the key IDs to retire), its SHA-256 $2 as recorded when
# it was written (the host refuses other bytes), and the helper options after
# them. The helper changes Headscale only under this run's lock token.
run_headscale_helper() {
    local input="$1" input_hash="$2"
    shift 2
    local runner_q keep_user_q staff_q domain_q key_days_q
    local -a options=("$@")
    ((VERBOSE == 0)) || options+=(--verbose)
    printf -v runner_q '%q' "$HEADSCALE_MEMFD_RUNNER"
    printf -v keep_user_q '%q' "$HEADSCALE_KEEP_USER"
    printf -v staff_q '%q' "$HEADSCALE_STAFF"
    printf -v domain_q '%q' "$EMAIL_DOMAIN"
    printf -v key_days_q '%q' "$KEY_DAYS"
    ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" \
        "$HS_FENCE
        cd '$HEADSCALE_DIR' &&
        HEADSCALE_KEEP_USER=$keep_user_q HEADSCALE_STAFF=$staff_q \
        EMAIL_DOMAIN=$domain_q KEY_DAYS=$key_days_q ROSTER_LOCK_TOKEN='$LOCK_TOKEN' \
        python3 -c $runner_q $HELPER_HASH $input_hash ${options[*]}" \
        < <(wc -c < "$HEADSCALE_HELPER" | tr -d ' '; cat -- "$HEADSCALE_HELPER"
            wc -c < "$input" | tr -d ' '; cat -- "$input")
}

# Stage 1 changes Headscale when any user differs, or a key is missing,
# extra, expired or not verified. The apply and the dry-run preview both
# ask this, so the preview never says stages 2-4 are done while stage 1 is not.
headscale_changes_pending() {
    ((USERS_REMOVE + USERS_CREATE + KEYS_MISSING + KEYS_EXTRA + KEYS_DEAD + KEYS_UNVERIFIED > 0))
}

# The helper's dry run must plan exactly the removals and creations this
# script computed: the same users, not only the same number of them.
verify_helper_plan() {
    local output="$1" remove create
    remove="$(sed -n 's/^plan: remove //p' <<< "$output")"
    create="$(sed -n 's/^plan: create //p' <<< "$output")"
    [[ -n "$remove" && -n "$create" ]] \
        || die "The Headscale helper did not report its plan; nothing was changed."
    [[ "$remove" == "$PLAN_REMOVE" && "$create" == "$PLAN_CREATE" ]] \
        || die "Headscale plans disagree: the helper would remove ${remove%% *} and create ${create%% *} users, this script expects ${PLAN_REMOVE%% *} and ${PLAN_CREATE%% *} (equal counts mean different users); nothing was changed."
}

# Every artifact a stage replaces is reported in exactly one of two forms:
#   backup: <host>:<backup file>          a copy of the old file was written
#   absent-before: <host>:<original>      there was no old file; a rollback deletes it
# so a rollback restores by copy or by delete, never by guessing.
# Backups containing live keys carry their retention reminder.
report_artifact() {
    local state="$1" location="$2" original="$3"
    case "$state" in
        present)
            printf '  backup: %s\n' "$location"
            if [[ "$original" != */students_with_keys.ids ]]; then
                printf '    retention: holds live VPN pre-auth keys until they expire (KEY_DAYS=%s); delete it then (docs/TERM_CHANGEOVER.md, "Backup retention").\n' "$KEY_DAYS"
            fi
            ;;
        absent) printf '  absent-before: %s\n' "$original" ;;
        *) die "Could not tell whether $original existed before the change." ;;
    esac
}

# A backup is a new file mktemp creates (exclusively, 0600) under a name
# nobody can predict, never a timestamped name someone could create first.
# The remote side reports whether each of the key files was present.
backup_headscale() {
    local result db_backup file backup
    result="$(ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" "$HS_FENCE
        set -e
        umask 077
        mkdir -p '$REMOTE_BACKUP_DIR'
        chmod 700 '$REMOTE_BACKUP_DIR'
        cd '$HEADSCALE_DIR'
        db=\$(mktemp --suffix=.sqlite '$REMOTE_BACKUP_DIR/headscale-db-$STAMP.XXXXXXXXXX')
        keys='' index=''
        trap 'rm -f -- \"\$db\" \"\$keys\" \"\$index\"' EXIT
        docker compose stop headscale >/dev/null
        trap 'docker compose start headscale >/dev/null 2>&1 || true; rm -f -- \"\$db\" \"\$keys\" \"\$index\"' EXIT
        test -s '$HEADSCALE_DB'
        cat -- '$HEADSCALE_DB' > \"\$db\"
        if test -f students_with_keys.csv; then
            keys=\$(mktemp --suffix=.csv '$REMOTE_BACKUP_DIR/headscale-keys-$STAMP.XXXXXXXXXX')
            cat -- students_with_keys.csv > \"\$keys\"
        fi
        if test -f students_with_keys.ids; then
            index=\$(mktemp --suffix=.ids '$REMOTE_BACKUP_DIR/headscale-keys-$STAMP.XXXXXXXXXX')
            cat -- students_with_keys.ids > \"\$index\"
        fi
        docker compose start headscale >/dev/null
        test -s \"\$db\"
        trap - EXIT
        echo \"db=\$db\"
        echo \"students_with_keys.ids=\${index:-absent}\"
        echo \"students_with_keys.csv=\${keys:-absent}\"
        for attempt in \$(seq 1 30); do
            docker compose exec -T headscale headscale users list -o json >/dev/null 2>&1 && exit 0
            sleep 1
        done
        exit 1")" || die "The Headscale backup or restart failed."
    db_backup="$(sed -n 's/^db=//p' <<< "$result")"
    [[ "$db_backup" == /* ]] || die "The Headscale backup did not report its file."
    report_artifact present "$HEADSCALE_HOST:$db_backup" "$HEADSCALE_HOST:$HEADSCALE_DIR/$HEADSCALE_DB"
    for file in students_with_keys.ids students_with_keys.csv; do
        backup="$(awk -F= -v file="$file" '$1 == file { print substr($0, length(file) + 2) }' <<< "$result")"
        if [[ "$backup" == absent ]]; then
            report_artifact absent "" "$HEADSCALE_HOST:$HEADSCALE_DIR/$file"
        else
            [[ "$backup" == /* ]] || die "The Headscale backup did not report $file."
            report_artifact present "$HEADSCALE_HOST:$backup" "$HEADSCALE_HOST:$HEADSCALE_DIR/$file"
        fi
    done
}

portal_mysql() {
    local sql="$1"
    ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "cd '$PORTAL_DIR' &&
        docker compose -f '$PORTAL_COMPOSE' exec -T db sh -c \
        'export MYSQL_PWD=\"\$MYSQL_PASSWORD\"; exec mysql --batch --skip-column-names -u\"\$MYSQL_USER\" \"\$MYSQL_DATABASE\"'" <<< "$sql"
}

portal_mysql_file() {
    local file="$1"
    ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "$PORTAL_FENCE
        cd '$PORTAL_DIR' &&
        docker compose -f '$PORTAL_COMPOSE' exec -T db sh -c \
        'export MYSQL_PWD=\"\$MYSQL_PASSWORD\"; exec mysql --batch -u\"\$MYSQL_USER\" \"\$MYSQL_DATABASE\"'" < "$file"
}

fetch_portal_whitelist_b64() {
    local rows
    rows="$(portal_mysql "SELECT login_id, sis_user_id, COALESCE(headscale_key, '') FROM student_whitelist ORDER BY login_id;")" \
        || return 1
    printf '%s' "$rows" | base64 -w0
    printf '\n'
}

fetch_portal_accounts_b64() {
    local rows
    rows="$(portal_mysql "SELECT login_id, COALESCE(headscale_key, ''), is_admin FROM users ORDER BY login_id;")" \
        || return 1
    printf '%s' "$rows" | base64 -w0
    printf '\n'
}

# Also writes the rows a key update needs to $TMP_DIR/key-updates.
read_db_summary() {
    local summary
    summary="$({
        if [[ "${1:-}" == identities-only ]]; then
            printf '\n'
        else
            fetch_headscale_keys_b64 || exit 1
        fi
        fetch_portal_whitelist_b64 && fetch_portal_accounts_b64
    } | "$PYTHON" -c "$DB_SUMMARY_PY" "$ROSTER" "$REPO_ROOT" "${VLAN_BANDS:-}" "$TMP_DIR/key-updates")" \
        || die "Could not compare the portal whitelist with the roster."
    IFS=$'\t' read -r WHITELIST_CURRENT WHITELIST_DELETE WHITELIST_SEED WHITELIST_EXACT \
        IDENTITIES_SAME KEYS_STALE <<< "$summary"
}

# Group and KoTH machines can have an administrator as their creator, but
# the purge removes their ownership too. Use the catalog deployment name
# stored before the slash in template_name; VM hostnames embed logins.
report_student_deployment_activity() {
    local outcome="$1" activity
    # Read leases and VM records in one snapshot so a create finishing
    # between two queries cannot disappear from both. Count shared lease
    # IDs once, using the same fractional epoch seconds as the leases.
    activity="$(portal_mysql "
        SELECT 0 AS kind,
            (SELECT COUNT(*) FROM koth_games WHERE status='deploying') +
            (SELECT COUNT(*) FROM (
                SELECT reservation_id FROM vmid_reservations WHERE expires_at > UNIX_TIMESTAMP(NOW(6))
                UNION
                SELECT reservation_id FROM node_memory_reservations WHERE expires_at > UNIX_TIMESTAMP(NOW(6))
                UNION
                SELECT deployment_id FROM launch_claims
                UNION
                SELECT COALESCE(launch_key, id) FROM lab_jobs WHERE state NOT IN ('done', 'failed')
            ) AS reservations)
        UNION ALL
        SELECT 1, COALESCE(NULLIF(SUBSTRING_INDEX(vm.template_name, '/', 1), ''), '(unnamed deployment)')
        FROM vm_records AS vm LEFT JOIN users AS creator ON creator.id=vm.created_by_user_id
        WHERE vm.destroyed IS NOT TRUE
          AND (creator.is_admin=0 OR vm.owner_group_id IS NOT NULL OR vm.koth_game_id IS NOT NULL)
        ORDER BY kind;")" \
        || die "Could not check for live student machines or deployments in progress. $outcome"
    local -a rows
    mapfile -t rows <<< "$activity"
    IN_PROGRESS="${rows[0]#*$'\t'}"
    [[ "${rows[0]}" == $'0\t'* && "$IN_PROGRESS" =~ ^[0-9]+$ ]] \
        || die "The deployment activity check did not return a count. $outcome"
    LIVE_STUDENT_COUNT=$((${#rows[@]} - 1))
    printf '  live student machines: %s\n' "$LIVE_STUDENT_COUNT"
    if ((LIVE_STUDENT_COUNT > 0)); then
        printf '%s\n' "${rows[@]:1}" | LC_ALL=C sort -u | sed $'s/^1\t/    deployment: /'
    fi
    printf '  deployments in progress: %s\n' "$IN_PROGRESS"
}

require_no_student_deployment_activity() {
    local outcome="$1" action=""
    report_student_deployment_activity "$outcome"
    if ((IN_PROGRESS > 0)); then
        action="Wait for deployments in progress to finish. "
    fi
    if ((LIVE_STUDENT_COUNT > 0)); then
        action+="Destroy the live student machines through the portal. "
    fi
    [[ -z "$action" ]] || die "Refusing to purge. ${action}Re-run when clear (docs/TERM_CHANGEOVER.md). $outcome"
}

require_pairs_for_roster() {
    # Only a purge removes the accounts that are no administrator's.
    local rows purge=purge staying="WHERE is_admin=1"
    ((IDENTITIES_SAME == 0)) || { purge=keep; staying=""; }
    rows="$(portal_mysql "SELECT login_id, COALESCE(entry_vlan_tag, ''), COALESCE(internal_vlan_tag, '') FROM users $staying ORDER BY login_id;")" \
        || die "Could not read the accounts' VLAN pairs. Nothing was changed."
    printf '%s\n' "$rows" | "$PYTHON" -c "$PAIR_CHECK_PY" "$REPO_ROOT" "${VLAN_BANDS:-}" "$TMP_DIR/logins" \
        "$purge" "$PORTAL_APP_CONTAINER" \
        || die "The roster does not go together with the accounts' networks (above). Nothing was changed."
}

file_hash_local() {
    "$PYTHON" -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$1"
}

# A live roster's state: its SHA-256 when it is a regular file with the mode
# it must have, else `missing`, `not-a-regular-file` or `mode-<octal>`. A
# file with the right content and a wider mode is therefore replaced, not
# reported as done.
local_roster_state() {
    "$PYTHON" -c 'import hashlib, os, stat, sys
try:
    info = os.lstat(sys.argv[1])
except FileNotFoundError:
    raise SystemExit(print("missing"))
if not stat.S_ISREG(info.st_mode):
    raise SystemExit(print("not-a-regular-file"))
mode = stat.S_IMODE(info.st_mode)
if mode != 0o600:
    raise SystemExit(print(f"mode-{mode:o}"))
print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$LOCAL_MERGED"
}

# The portal roster's state, as local_roster_state, plus `group-<gid>` when
# its group is not PORTAL_ROSTER_GID.
file_hash_portal() {
    ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "f='$PORTAL_DIR/data/students_merged.csv'
        if test -L \"\$f\" || { test -e \"\$f\" && ! test -f \"\$f\"; }; then printf not-a-regular-file
        elif ! test -e \"\$f\"; then printf missing
        elif test \"\$(stat -c %a \"\$f\")\" != 640; then printf 'mode-%s' \"\$(stat -c %a \"\$f\")\"
        elif test \"\$(stat -c %g \"\$f\")\" != $PORTAL_ROSTER_GID; then printf 'group-%s' \"\$(stat -c %g \"\$f\")\"
        else sha256sum \"\$f\" | cut -d' ' -f1; fi"
}

# Why a roster state is not the desired one, for the dry-run report.
state_reason() {
    case "$1" in
        mode-*) printf ' (mode %s, not %s)' "${1#mode-}" "$2" ;;
        group-*) printf ' (group %s, not %s)' "${1#group-}" "$PORTAL_ROSTER_GID" ;;
        missing|not-a-regular-file) printf ' (%s)' "${1//-/ }" ;;
    esac
}

build_merged_file() {
    ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" "cat '$HEADSCALE_DIR/students_with_keys.csv'" > "$TMP_DIR/students_with_keys.csv"
    # VLAN_BANDS as load_site_env resolved it (environment, else site.env);
    # empty means the default bands, as jumpbox_configure.sh reads it.
    local -a verbose=()
    ((VERBOSE == 0)) || verbose=(--verbose)
    "$PYTHON" "$BUILD_MERGED" --bands "${VLAN_BANDS:-}" "${verbose[@]}" "$ROSTER" \
        "$TMP_DIR/students_with_keys.csv" "$TMP_DIR/students_merged.csv"
    local count
    count="$("$PYTHON" -c 'import csv,sys; print(sum(1 for _ in csv.DictReader(open(sys.argv[1], encoding="utf-8"))))' "$TMP_DIR/students_merged.csv")"
    [[ "$count" == "$ROSTER_COUNT" ]] || die "The merged file has $count rows, not $ROSTER_COUNT."
    [[ "$(file_hash_local "$TMP_DIR/students_merged.csv")" == "$DESIRED_HASH" ]] \
        || die "The merged file does not match the inspected roster."
}

# Every file written here is new: a backup or staging file mktemp creates
# (exclusively, 0600), renamed over the live file only once complete, and
# removed if anything fails first. Only the portal's final copy is widened,
# to 0640 with group PORTAL_ROSTER_GID so its container can read it, and its
# owner, group and mode are checked before it replaces the live file.
replace_roster_files() {
    local new_file="$TMP_DIR/students_merged.csv"
    local local_state remote_state staged backup_dir
    local_state="$(local_roster_state)"
    remote_state="$(file_hash_portal)"

    if [[ "$local_state" != "$DESIRED_HASH" ]]; then
        if [[ -f "$LOCAL_MERGED" ]]; then
            backup_dir="$(mktemp -d "$LOCAL_BACKUP_ROOT/$STAMP.XXXXXXXXXX")" \
                || die "Could not create the local roster backup directory."
            cat -- "$LOCAL_MERGED" > "$backup_dir/students_merged.csv" \
                || die "The local roster backup failed."
            report_artifact present "$backup_dir/students_merged.csv" "$LOCAL_MERGED"
        else
            report_artifact absent "" "$LOCAL_MERGED"
        fi
        staged="$(mktemp "$LOCAL_STAGING/students_merged.XXXXXXXXXX")" \
            || die "Could not stage the local roster."
        CLEANUP_FILES+=("$staged")
        if ! { cat -- "$new_file" > "$staged" && mv -f -- "$staged" "$LOCAL_MERGED"; }; then
            rm -f -- "$staged"
            die "Replacing the local roster failed; the live file is unchanged."
        fi
    fi

    if [[ "$remote_state" != "$DESIRED_HASH" ]]; then
        local remote_live="$PORTAL_DIR/data/students_merged.csv" remote_backup
        remote_backup="$(ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "$PORTAL_FENCE
            set -e
            umask 077
            mkdir -p '$REMOTE_BACKUP_DIR'
            chmod 700 '$REMOTE_BACKUP_DIR'
            if test -f '$remote_live'; then
                backup=\$(mktemp --suffix=.csv '$REMOTE_BACKUP_DIR/students_merged-$STAMP.XXXXXXXXXX')
                cat -- '$remote_live' > \"\$backup\" || { rm -f -- \"\$backup\"; exit 1; }
                echo \"\$backup\"
            else
                echo absent
            fi")" || die "The portal roster backup failed."
        if [[ "$remote_backup" == absent ]]; then
            report_artifact absent "" "$PORTAL_HOST:$remote_live"
        else
            [[ "$remote_backup" == /* ]] || die "The portal roster backup did not report its file."
            report_artifact present "$PORTAL_HOST:$remote_backup" "$PORTAL_HOST:$remote_live"
        fi
        # The roster carries reusable VPN keys: readable by its owner and by the
        # app container's group (PORTAL_ROSTER_GID), not by other accounts on
        # the host. What chgrp and chmod produced is checked, not assumed.
        ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "$PORTAL_FENCE
            set -e
            umask 077
            test ! -L '$PORTAL_DIR/data/.changeover'
            mkdir -p '$PORTAL_DIR/data/.changeover'
            chmod 700 '$PORTAL_DIR/data/.changeover'
            staged=\$(mktemp '$PORTAL_DIR/data/.changeover/students_merged.XXXXXXXXXX')
            trap 'rm -f -- \"\$staged\"' EXIT
            cat > \"\$staged\"
            test \"\$(sha256sum \"\$staged\" | cut -d' ' -f1)\" = '$DESIRED_HASH'
            chgrp $PORTAL_ROSTER_GID \"\$staged\"
            chmod 640 \"\$staged\"
            got=\$(stat -c '%u %g %a' \"\$staged\")
            if test \"\$got\" != \"\$(id -u) $PORTAL_ROSTER_GID 640\"; then
                echo \"the staged roster has owner, group and mode \$got, not \$(id -u) $PORTAL_ROSTER_GID 640\" >&2
                exit 1
            fi
            $PORTAL_FENCE
            mv -f -- \"\$staged\" '$remote_live'
            trap - EXIT" < "$new_file" \
            || die "Delivering the portal roster failed; its live file is unchanged."
    fi
}

# The dump counts as a backup only once it ends with mysqldump's completion
# trailer: a truncated dump (a full disk, a cut stream) is refused before
# the purge. --no-tablespaces, as scripts/backup-database.sh: the
# application account has no PROCESS privilege.
backup_portal_database() {
    DB_BACKUP="$(ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "$PORTAL_FENCE
        set -e
        umask 077
        cd '$PORTAL_DIR'
        mkdir -p '$REMOTE_BACKUP_DIR'
        chmod 700 '$REMOTE_BACKUP_DIR'
        dump=\$(mktemp --suffix=.sql '$REMOTE_BACKUP_DIR/pre-term-changeover-$STAMP.XXXXXXXXXX')
        trap 'rm -f -- \"\$dump\"' EXIT
        docker compose -f '$PORTAL_COMPOSE' exec -T db sh -c \
          'export MYSQL_PWD=\"\$MYSQL_PASSWORD\"; exec mysqldump --single-transaction --no-tablespaces -u\"\$MYSQL_USER\" \"\$MYSQL_DATABASE\"' > \"\$dump\"
        tail -n 1 \"\$dump\" | grep -q '^-- Dump completed' \
            || { echo \"the dump does not end with mysqldump's '-- Dump completed' line, so it is incomplete\" >&2; exit 1; }
        trap - EXIT
        echo \"\$dump\"")" || die "The production database backup failed (above); nothing was purged."
    [[ "$DB_BACKUP" == /* ]] || die "The production database backup did not report its file."
    report_artifact present "$PORTAL_HOST:$DB_BACKUP" "MySQL"
}

# The running app container must read the mounted roster as its own user and
# see the bytes delivered, before the database is changed to depend on it: a
# group the container's processes lack (see "The roster's group") fails here.
check_container_reads_roster() {
    local seen
    seen="$(ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "cd '$PORTAL_DIR' &&
        docker compose -f '$PORTAL_COMPOSE' exec -T vm-automation sha256sum /app/data/students_merged.csv" \
        2>/dev/null)" || seen=""
    [[ "${seen%% *}" == "$DESIRED_HASH" ]] \
        || die "The portal's app container cannot read the delivered roster as its own user (check PORTAL_ROSTER_GID and the service's groups, docs/TERM_CHANGEOVER.md, \"The roster's group\"); the database was not changed."
}

# Same accounts, new keys: put each roster login's key from the key file
# into both portal key columns in one transaction (the image's
# scripts/update_headscale_keys.py, as key rotation does), with no purge.
update_portal_keys() {
    check_container_reads_roster
    backup_portal_database
    store_portal_keys
}

# The keys travel on SSH stdin only.
store_portal_keys() {
    local output
    output="$(ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "$PORTAL_FENCE
        cd '$PORTAL_DIR' && docker compose -f '$PORTAL_COMPOSE' exec -T vm-automation python scripts/update_headscale_keys.py" \
        < "$TMP_DIR/key-updates")" \
        || die "The portal key update failed (above); it rolls back as one transaction, so the database still holds the old keys, which still work."
    [[ "$(tail -n 1 <<< "$output")" == *'"unknown": []'* ]] \
        || die "The portal key update did not find every roster login; the old keys were not expired."
    read_db_summary
    [[ "$WHITELIST_EXACT" == 1 ]] \
        || die "The portal does not hold the new keys after the update; the old keys were not expired."
}

wait_for_portal() {
    local status
    for _ in $(seq 1 90); do
        status="$(ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" \
            "docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' '$PORTAL_APP_CONTAINER'" 2>/dev/null || true)"
        [[ "$status" == "healthy" ]] && return 0
        sleep 1
    done
    die "The portal container did not become healthy."
}

purge_and_seed_database() {
    local before_vms after_vms counts
    before_vms="$(portal_mysql "SELECT vm_records.id FROM vm_records JOIN users ON users.id=vm_records.created_by_user_id WHERE users.is_admin=1 AND vm_records.destroyed=0 ORDER BY vm_records.id;")"
    check_container_reads_roster
    backup_portal_database
    require_no_student_deployment_activity "Nothing was purged; earlier stages may already have run."
    portal_mysql_file "$PURGE_SQL"

    counts="$(portal_mysql "SELECT (SELECT COUNT(*) FROM student_whitelist),(SELECT COUNT(*) FROM users WHERE is_admin=0),(SELECT COUNT(*) FROM users WHERE is_admin=1),(SELECT COUNT(*) FROM student_groups),(SELECT COUNT(*) FROM student_group_members),(SELECT COUNT(*) FROM student_lab_assignments),(SELECT COUNT(*) FROM koth_games);")"
    local white students admins groups members assignments games
    IFS=$'\t' read -r white students admins groups members assignments games <<< "$counts"
    [[ "$white" == 0 && "$students" == 0 && "$groups" == 0 && "$members" == 0 && "$assignments" == 0 && "$games" == 0 ]] \
        || die "The purge left student or KOTH rows."
    ((admins > 0)) || die "The purge left no administrator."

    after_vms="$(portal_mysql "SELECT vm_records.id FROM vm_records JOIN users ON users.id=vm_records.created_by_user_id WHERE users.is_admin=1 AND vm_records.destroyed=0 ORDER BY vm_records.id;")"
    [[ "$after_vms" == "$before_vms" ]] || die "The purge changed an administrator VM."

    # Replace the mounted CSV before this restart. Otherwise init_db restores the old roster.
    [[ "$(file_hash_portal)" == "$DESIRED_HASH" ]] \
        || die "The production roster changed before the restart."
    ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "$PORTAL_FENCE
        cd '$PORTAL_DIR' && docker compose -f '$PORTAL_COMPOSE' restart vm-automation >/dev/null"
    wait_for_portal
    read_db_summary
    # The seed gives the new keys to the whitelist. An administrator on the
    # roster kept the account, and with it the key that is about to expire.
    if ((IDENTITIES_SAME == 1 && KEYS_STALE > 0)); then
        store_portal_keys
    fi
    [[ "$WHITELIST_EXACT" == 1 ]] \
        || die "The restarted portal did not seed the exact $ROSTER_COUNT-row whitelist."
}

# The keys of $TMP_DIR/pre-active-keys (live before this run) that are still
# live and not in the key file, per $TMP_DIR/active-keys, written to $1 as
# "<user id> <key id>" lines. Only for a user whose key-file key Headscale
# accepts now: a key is never retired before its replacement works.
keys_to_retire() {
    "$PYTHON" -c 'import sys
def rows(path):
    with open(path, encoding="utf-8") as handle:
        return [line.split("\t") for line in handle.read().splitlines() if line]
before = {(user, key) for user, key, _ in rows(sys.argv[1])}
now = rows(sys.argv[2])
replaced = {user for user, _, in_file in now if in_file == "1"}
with open(sys.argv[3], "w", encoding="utf-8") as out:
    for user, key, in_file in now:
        if in_file == "0" and user in replaced and (user, key) in before:
            out.write(user + " " + key + "\n")' \
        "$TMP_DIR/pre-active-keys" "$TMP_DIR/active-keys" "$1"
}

# Once the portal holds the new roster (stage 2's files and stage 3's
# whitelist both verified), expire every pre-auth key that was live before
# this run and is not the one the roster now carries: the keys stage 1
# replaced, and any other key a roster user still had. Only key IDs leave
# this workstation; the helper looks each one up on the Headscale host and
# never expires a key the live key file holds.
retire_old_keys() {
    local retire="$TMP_DIR/retire-keys" count output
    read_headscale_summary
    read_db_summary
    if headscale_changes_pending || [[ "$DESIRED_HASH" == unavailable || "$WHITELIST_EXACT" != 1 ]] \
       || [[ "$(file_hash_portal)" != "$DESIRED_HASH" ]]; then
        die "The new keys are not all live and delivered (Headscale: $KEYS_MISSING missing, $KEYS_DEAD not accepted, $KEYS_UNVERIFIED unverified; portal roster and whitelist must match), so no old key was expired. Re-run --apply."
    fi
    keys_to_retire "$retire"
    count="$(wc -l < "$retire" | tr -d ' ')"
    if ((count == 0)); then
        printf '  old keys: none of the keys live before this run is still live outside the roster.\n'
        return 0
    fi
    output="$(run_headscale_helper "$retire" "$(file_hash_local "$retire")" --retire)" \
        || { printf '%s\n' "$output"; die "Expiring the old keys failed (above). The portal and Headscale hold the new keys; the key IDs named above still work. Re-run --apply to expire them."; }
    printf '  %s\n' "$output"
    read_headscale_summary
    keys_to_retire "$retire"
    [[ ! -s "$retire" ]] \
        || die "$(wc -l < "$retire" | tr -d ' ') old key(s) still work after the expiry. Re-run --apply to expire them."
    printf '  verified: the %s old key(s) live before this run no longer work.\n' "$count"
}

# Every stage reads this private copy of the export, never the export
# itself: an export edited or replaced during the run cannot change what a
# later stage acts on. Stage 1's helper checks its SHA-256 on the Headscale
# host before it reads it.
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/term-changeover.XXXXXX")" \
    || die "Could not create a private temporary directory."
ROSTER="$TMP_DIR/roster.csv"
cat -- "$CANVAS" > "$ROSTER" || die "Could not read the Canvas export $CANVAS."
ROSTER_HASH="$(file_hash_local "$ROSTER")" || die "Could not hash the Canvas export."

printf 'Mode: %s\n' "$([[ "$APPLY" == 1 ]] && printf APPLY || printf 'DRY RUN (read-only)')"
printf 'Canvas export: %s\n' "$CANVAS"
printf 'roster snapshot: sha256 %s (every stage reads this copy)\n' "$ROSTER_HASH"
roster_students="$("$PYTHON" -c "$ROSTER_CHECK_PY" "$ROSTER" "$REPO_ROOT" "${VLAN_BANDS:-}" \
    "$HEADSCALE_KEEP_USER,$HEADSCALE_STAFF,tagged-devices" "$VERBOSE" "$TMP_DIR/logins")" \
    || die "The Canvas export cannot be used (above); nothing was changed."
printf 'students: %s\n\n' "$roster_students"
version="$(ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" \
    "cd '$HEADSCALE_DIR' && docker compose exec -T headscale headscale version")" \
    || die "Cannot read the Headscale version. Check the connection and ensure Headscale 0.29.8 or a later 0.29.x is installed first; nothing was changed."
if [[ ! "${version%%$'\n'*}" =~ ^headscale\ version\ v?0\.29\.([0-9]+)(\+[0-9A-Za-z.-]+)?$ ]] \
   || ((10#${BASH_REMATCH[1]} < 8)); then
    die "Unsupported Headscale version. Upgrade Headscale to 0.29.8 or a later 0.29.x first; 0.30 and later are not supported. Nothing was changed."
fi
# Stage 4 runs after stages 1-3 have replaced the roster, so whatever it needs
# (on a Proxmox site: JUMPBOX_SSH, SSH to the jumpbox and a Running Tailscale
# there) is checked before stage 1 can change anything.
if ((APPLY == 1)); then
    printf '[preflight] Headscale policy stage\n'
    preflight_output="$(SITE_ENV_FILE="$SITE_ENV_FILE" bash "$APPLY_POLICY" --preflight 2>&1)" \
        || { printf '%s\n' "$preflight_output"; die "The policy stage's preflight failed; nothing was changed."; }
    printf '%s\n\n' "$preflight_output"
fi
require_remote_access
if ((APPLY == 1)); then
    # Only an identity change calls for a purge. This check precedes even
    # staging-directory creation and must not depend on stage 1's keys.
    read_db_summary identities-only
    if ((IDENTITIES_SAME == 0)); then
        printf '[preflight] Live student machines and deployments in progress\n'
        require_no_student_deployment_activity "Nothing was changed."
    fi
    require_pairs_for_roster
    printf '[preflight] Paths the stages write\n'
    prepare_apply_paths
    printf '  ready: data/ and the backup directories exist and are writable.\n'
    # Held from here until the run ends, on both hosts: no key rotation or
    # other changeover can change the rosters in between.
    acquire_locks
    printf '  locked: %s on both hosts.\n' "$LOCK_NAME"
    sweep_and_tighten
    printf '\n'
fi

HELPER_HASH="$(file_hash_local "$HEADSCALE_HELPER")" \
    || die "Could not hash $HEADSCALE_HELPER; nothing was changed."
read_headscale_summary
# The keys live before this run, by ID: the ones retire_old_keys expires.
cp -- "$TMP_DIR/active-keys" "$TMP_DIR/pre-active-keys"
helper_output="$(run_headscale_helper "$ROSTER" "$ROSTER_HASH")" \
    || die "The Headscale helper dry run failed (above); nothing was changed."
verify_helper_plan "$helper_output"
((VERBOSE == 0)) || printf '%s\n\n' "$helper_output"

printf '[1/4] Headscale roster\n'
printf "  helper: this checkout's scripts/headscale_term_changeover.sh, sha256 %s (verified on the Headscale host)\n" "$HELPER_HASH"
printf '  users to remove: %s\n' "$USERS_REMOVE"
printf '  users to create: %s\n' "$USERS_CREATE"
printf '  roster rows: %s\n' "$ROSTER_COUNT"
((KEYS_DEAD == 0)) \
    || printf '  keys in the key file Headscale no longer accepts (expired or unknown): %s\n' "$KEYS_DEAD"
((KEYS_UNVERIFIED == 0)) \
    || printf '  legacy or unverified key rows to reissue: %s\n' "$KEYS_UNVERIFIED"
[[ "$KEY_FILE_STATE" != mode-* ]] \
    || printf '  key file mode %s: --apply sets it to 600.\n' "${KEY_FILE_STATE#mode-}"
if ! headscale_changes_pending; then
    printf '  nothing to do: users and the protected key file match, and Headscale accepts every key in it.\n'
else
    helper_options=(--apply)
    replace_count="$ROSTER_COUNT"
    if ((USERS_REMOVE + USERS_CREATE + KEYS_MISSING + KEYS_EXTRA + KEYS_DEAD == 0)); then
        helper_options+=(--keep-verified)
        replace_count="$KEYS_UNVERIFIED"
    fi
    if ((APPLY == 0)); then
        if ((replace_count == ROSTER_COUNT)); then
            printf '  would replace keys for all %s roster users.\n' "$ROSTER_COUNT"
        else
            printf '  would replace keys for %s of %s roster users.\n' "$replace_count" "$ROSTER_COUNT"
        fi
    else
        STAMP="$(date +%Y%m%d-%H%M%S)"
        backup_headscale
        run_headscale_helper "$ROSTER" "$ROSTER_HASH" "${helper_options[@]}" \
            || die "The Headscale helper failed (above)."
        read_headscale_summary
        ! headscale_changes_pending || die "Headscale did not reach the requested state."
        printf '  verified: users and keys match the %s-row roster.\n' "$ROSTER_COUNT"
    fi
fi

# A dry run of a changed roster reaches here before stage 1 has issued the
# new keys, so the portal roster cannot be built yet: stages 2-4 then report
# what they will do once the keys exist. After --apply's stage 1, or with no
# Headscale change pending, a missing key is an error.
PENDING_KEYS=0
if ((APPLY == 0)) && headscale_changes_pending; then
    PENDING_KEYS=1
elif [[ "$DESIRED_HASH" == "unavailable" ]]; then
    printf '\n'
    die "The Headscale key file cannot build a complete portal roster."
fi
WAITS="waits for stage 1's new keys"

local_hash=""
remote_hash=""
printf '\n[2/4] Mounted roster file\n'
if ((PENDING_KEYS == 1)); then
    printf '  %s: --apply builds the %s-row roster from them and replaces the local and production files (modes 600 and 640).\n' \
        "$WAITS" "$ROSTER_COUNT"
elif local_hash="$(local_roster_state)" && remote_hash="$(file_hash_portal)" \
     && [[ "$local_hash" == "$DESIRED_HASH" && "$remote_hash" == "$DESIRED_HASH" ]]; then
    printf '  nothing to do: local and production files match %s rows, modes 600 and 640.\n' "$ROSTER_COUNT"
else
    [[ "$local_hash" == "$DESIRED_HASH" ]] \
        || printf '  local file to replace: 1%s\n' "$(state_reason "$local_hash" 600)"
    [[ "$remote_hash" == "$DESIRED_HASH" ]] \
        || printf '  production file to replace: 1%s\n' "$(state_reason "$remote_hash" 640)"
    if ((APPLY == 1)); then
        [[ -n "$STAMP" ]] || STAMP="$(date +%Y%m%d-%H%M%S)"
        build_merged_file
        replace_roster_files
        [[ "$(local_roster_state)" == "$DESIRED_HASH" ]] \
            || die "The local roster verification failed."
        [[ "$(file_hash_portal)" == "$DESIRED_HASH" ]] \
            || die "The production roster verification failed."
        printf '  verified: both roster files match.\n'
    fi
fi

read_db_summary
printf '\n[3/4] Production database\n'
if ((APPLY == 0)); then
    report_student_deployment_activity "Nothing was changed."
    require_pairs_for_roster
fi
if ((PENDING_KEYS == 0 && IDENTITIES_SAME == 0)); then
    printf '  whitelist rows to delete: %s\n' "$WHITELIST_DELETE"
    printf '  whitelist rows to seed: %s\n' "$WHITELIST_SEED"
fi
if ((PENDING_KEYS == 1 && IDENTITIES_SAME == 1)); then
    printf '  %s: the students and SIS IDs are unchanged, so --apply backs up the database and puts the new keys into the existing accounts after stage 2, with no purge.\n' \
        "$WAITS"
elif ((PENDING_KEYS == 1)); then
    printf '  %s: --apply backs up, purges, seeds the %s-row roster, restarts and verifies the portal after stage 2.\n' \
        "$WAITS" "$ROSTER_COUNT"
elif [[ "$WHITELIST_EXACT" == 1 ]]; then
    printf '  nothing to do: the whitelist has the exact %s rows and every account holds its key.\n' "$ROSTER_COUNT"
elif ((IDENTITIES_SAME == 1 && APPLY == 0)); then
    printf '  keys to update in place: %s (the students and SIS IDs are unchanged; no purge)\n' "$KEYS_STALE"
    printf '  would back up the database and update the keys in one transaction.\n'
elif ((IDENTITIES_SAME == 1)); then
    [[ "$(file_hash_portal)" == "$DESIRED_HASH" ]] \
        || die "Refusing to change the database before the production roster file is replaced."
    [[ -n "$STAMP" ]] || STAMP="$(date +%Y%m%d-%H%M%S)"
    printf '  keys to update in place: %s (the students and SIS IDs are unchanged; no purge)\n' "$KEYS_STALE"
    update_portal_keys
    printf '  verified: the whitelist and every account hold the %s-row roster'"'"'s keys.\n' "$ROSTER_COUNT"
elif ((APPLY == 0)); then
    printf '  would back up, purge, restart, and verify the portal.\n'
else
    [[ "$(file_hash_portal)" == "$DESIRED_HASH" ]] \
        || die "Refusing to purge before the production roster file is replaced."
    [[ -n "$STAMP" ]] || STAMP="$(date +%Y%m%d-%H%M%S)"
    purge_and_seed_database
    printf '  verified: the whitelist has the exact %s rows.\n' "$ROSTER_COUNT"
fi
if ((APPLY == 1)); then
    retire_old_keys
elif ((PENDING_KEYS == 1 && replace_count == ROSTER_COUNT)); then
    printf '  old keys to expire once the portal holds the new roster: %s (every key live now for a roster user)\n' "$RETIRE_ALL"
else
    printf '  old keys to expire once the portal holds the new roster: %s\n' "$RETIRE_NOW"
fi

# Last: the policy is rendered from the portal's roster, which --apply has
# just purged and reseeded above.
printf '\n[4/4] Headscale policy\n'
if ((PENDING_KEYS == 1)); then
    printf '  %s: the preview below is rendered from the roster the portal holds now; --apply renders it again after the reseed.\n' "$WAITS"
elif ((WHITELIST_EXACT != 1 && APPLY == 0)); then
    printf '  rendered from the roster the portal holds now; --apply renders it again after the reseed.\n'
fi
policy_mode=""
((APPLY == 0)) || policy_mode="--apply"
# Under --apply the policy stage checks this run's lock before each change it
# makes on the Headscale and portal hosts.
policy_output="$(SITE_ENV_FILE="$SITE_ENV_FILE" ROSTER_LOCK_TOKEN="$LOCK_TOKEN" \
    ROSTER_LOCK_HS="${HEADSCALE_DIR%/}/$LOCK_NAME" ROSTER_LOCK_PORTAL="${PORTAL_DIR%/}/data/$LOCK_NAME" \
    bash "$APPLY_POLICY" $policy_mode)" \
    || { printf '%s\n' "$policy_output"; die "The Headscale policy stage failed."; }
printf '%s\n' "$policy_output"
POLICY_CURRENT=0
[[ "$policy_output" != *"nothing to do: the policy file Headscale serves matches the rendered one."* ]] \
    || POLICY_CURRENT=1
# With the proxmox backend the stage also derives the jumpbox's protection;
# then the jumpbox and the portal's recorded set must have nothing to do too
# (an unchecked jumpbox does not).
if [[ "$policy_output" == *$'\n  jumpbox protection: '* ]] \
   && [[ "$policy_output" != *$'\n  nothing to do on the jumpbox: '* \
         || "$policy_output" != *$'\n  nothing to do in the portal: '* ]]; then
    POLICY_CURRENT=0
fi

printf '\n'
if ((APPLY == 0 && IDENTITIES_SAME == 0 && (LIVE_STUDENT_COUNT > 0 || IN_PROGRESS > 0))); then
    printf 'No changes were made. Wait for any deployments in progress and destroy any live student machines before running --apply.\n'
elif ((APPLY == 0 && PENDING_KEYS == 1)); then
    printf "Changes pending; run --apply. No changes were made; stages 2-4 wait for stage 1's new keys.\n"
elif ((APPLY == 0)); then
    if ! headscale_changes_pending && ((POLICY_CURRENT == 1 && RETIRE_NOW == 0)) \
       && [[ "$KEY_FILE_STATE" == ok ]] \
       && [[ "$local_hash" == "$DESIRED_HASH" && "$remote_hash" == "$DESIRED_HASH" && "$WHITELIST_EXACT" == 1 ]]; then
        printf 'Changeover complete. Every stage has nothing to do.\n'
    else
        printf 'No changes were made. Review the counts, then re-run with --apply.\n'
    fi
else
    printf 'Automated changeover complete. No VM, template, or dojo was changed.\n'
    printf 'Human action: Review data/students_merged.csv.\n'
    printf 'Human action: It holds live VPN pre-auth keys. Keep it untracked: never commit, push or force-add it (.gitignore excludes it; docs/TERM_CHANGEOVER.md). The portal now holds the same copy; students read their key on their dashboard.\n'
fi
