#!/usr/bin/env bash
# Run one roster changeover across Headscale and the production portal.
# Dry-run mode reads both hosts and makes no changes.
set -euo pipefail
# Every file this script writes holds keys, the roster or a database dump:
# created owner-only, whatever the caller's umask. The portal's copy is
# widened to its documented 0640 (group 1000, the app container) on delivery.
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
source "$SCRIPT_DIR/site_env.sh"

SITE_ENV_FILE="${SITE_ENV_FILE:-$SCRIPT_DIR/site.env}"
load_site_env "$SITE_ENV_FILE" \
    PORTAL_HOST PORTAL_DIR PORTAL_COMPOSE PORTAL_APP_CONTAINER \
    HEADSCALE_HOST HEADSCALE_DIR HEADSCALE_KEEP_USER HEADSCALE_STAFF \
    EMAIL_DOMAIN REMOTE_BACKUP_DIR KEY_DAYS HEADSCALE_DB \
    HEADSCALE_BASE_POLICY HEADSCALE_POLICY_FILE VLAN_BANDS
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
# The app container runs as uid/gid 1000 (Dockerfile.prod pins both); the
# mounted roster is delivered as mode 0640 with this group so it can read it.
APP_GID=1000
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
CANVAS=""
TMP_DIR=""
STAMP=""

usage() {
    cat <<'EOF'
Usage: scripts/term_changeover.sh [--apply] CANVAS_EXPORT.csv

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
before changing anything if the policy stage could not complete. The script
never changes a Proxmox VM, a template, or a dojo repository.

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

cleanup() {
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
# bytes on a line, the helper, then the roster. It checks the helper's
# SHA-256 (argv[1]) in memory, puts helper and roster into sealed Linux
# memory files and runs `bash /proc/self/fd/<helper> /proc/self/fd/<roster>
# [--apply]`. Nothing touches the host's disk, so no file can be swapped
# between the check and the run, and a killed run leaves nothing behind.
# The helper takes its roster as a path it reads more than once, hence a
# memory file for the roster too. Exit 3: wrong helper; exit 4: no memfd.
HEADSCALE_MEMFD_RUNNER='import hashlib, os, subprocess, sys
def refuse(code, text):
    sys.stderr.write("ERROR: on the Headscale host, " + text + "; nothing was changed.\n")
    sys.exit(code)
if not hasattr(os, "memfd_create"):
    refuse(4, "Python has no os.memfd_create (it needs Linux and Python 3.8 or later)")
expected, mode = sys.argv[1], sys.argv[2:]
stream = sys.stdin.buffer
size = int(stream.readline())
helper = stream.read(size)
roster = stream.read()
digest = hashlib.sha256(helper).hexdigest()
if len(helper) != size or digest != expected:
    refuse(3, "the helper received has SHA-256 %s, not %s" % (digest, expected))
def sealed(name, content):
    fd = os.memfd_create(name, os.MFD_CLOEXEC | getattr(os, "MFD_ALLOW_SEALING", 0))
    view = memoryview(content)
    while view:
        view = view[os.write(fd, view):]
    try:
        import fcntl
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK
                    | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE)
    except (AttributeError, OSError):
        pass
    return fd
helper_fd = sealed("headscale_term_changeover.sh", helper)
roster_fd = sealed("incoming-roster.csv", roster)
if hashlib.sha256(os.pread(helper_fd, size + 1, 0)).hexdigest() != expected:
    refuse(3, "the helper changed in memory")
child = subprocess.run(["bash", "/proc/self/fd/%d" % helper_fd, "/proc/self/fd/%d" % roster_fd] + mode,
                       pass_fds=(helper_fd, roster_fd), stdin=subprocess.DEVNULL)
sys.exit(child.returncode if child.returncode >= 0 else 128 - child.returncode)'

HEADSCALE_SUMMARY_PY='import base64,contextlib,csv,hashlib,io,json,sys
sys.path.insert(0, sys.argv[2])
from scripts.build_students_merged import read_canvas
with contextlib.redirect_stdout(sys.stderr):
    students = read_canvas(sys.argv[1], sys.argv[4])
if not students:
    raise SystemExit("Canvas export has no real students")
logins = [login for _, login in students]
if len(logins) != len(set(logins)):
    raise SystemExit("Canvas export has duplicate SIS Login IDs")
lines = sys.stdin.buffer.read().splitlines()
if len(lines) != 2:
    raise SystemExit("Headscale inventory returned an invalid payload")
users = json.loads(base64.b64decode(lines[0]))
key_text = base64.b64decode(lines[1]).decode("utf-8") if lines[1] else ""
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
names = {item["name"] for item in users}
remove = names - roster - protected
create = roster - names
missing_keys = roster - set(keys)
extra_keys = set(keys) - roster
out = io.StringIO(newline="")
writer = csv.writer(out)
writer.writerow(["SIS User ID", "SIS Login ID", "email", "headscale_key"])
if not missing_keys:
    for uid, login in students:
        email, key = keys[login]
        writer.writerow([uid, login, email, key])
digest = hashlib.sha256(out.getvalue().encode("utf-8")).hexdigest() if not missing_keys else "unavailable"
print("\t".join(map(str, [len(students), len(remove), len(create), len(missing_keys), len(extra_keys), digest])))'

DB_SUMMARY_PY='import base64,contextlib,csv,io,sys
sys.path.insert(0, sys.argv[2])
from scripts.build_students_merged import read_canvas
with contextlib.redirect_stdout(io.StringIO()):
    students = read_canvas(sys.argv[1], sys.argv[3])
lines = sys.stdin.buffer.read().splitlines()
if len(lines) != 2:
    raise SystemExit("Portal inventory returned an invalid payload")
keys = {}
for row in csv.reader(io.StringIO(base64.b64decode(lines[0]).decode("utf-8"))):
    if row:
        keys[row[0].strip().lower()] = (row[1].strip(), row[2].strip())
expected = sorted((login, uid, keys.get(login, ("", ""))[1]) for uid, login in students)
db_text = base64.b64decode(lines[1]).decode("utf-8") if lines[1] else ""
actual = sorted(tuple(row.split("\t")) for row in db_text.splitlines() if row)
exact = actual == expected
print("\t".join(map(str, [len(actual), 0 if exact else len(actual), 0 if exact else len(expected), int(exact)])))'

# A missing host key is the usual first failure on a new machine. BatchMode
# turns it into "Host key verification failed", which does not say what to do.
# Name the host and give the exact command that fixes it.
check_host() {
    local host="$1" label="$2" probe="$3"
    if ! ssh "${SSH_OPTIONS[@]}" "$host" "$probe" >/dev/null 2>&1; then
        if ! ssh "${SSH_OPTIONS[@]}" "$host" true >/dev/null 2>&1; then
            die "Cannot reach $label on $host.
  Check the host key first. This shell may not have it yet:
      ssh-keyscan -H ${host#*@} >> ~/.ssh/known_hosts
  Then check that your key is loaded:
      ssh $host true"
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
#   APP_GID, as the delivery does.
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
        if ! { chgrp $APP_GID \"\$probe\" && chmod 640 \"\$probe\"; }; then
            rm -f -- \"\$probe\"
            fail \"cannot give a file group $APP_GID (the app container's) in \$d\"
        fi
        rm -f -- \"\$probe\"
        backup_dir '$REMOTE_BACKUP_DIR'" \
        || die "On $PORTAL_HOST, $PORTAL_DIR/data must be a writable directory (the portal's bind mount), its roster a regular readable file, and staging, group $APP_GID and $REMOTE_BACKUP_DIR must work (above); nothing was changed."

    ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" "$PROBE_SH
        cd '$HEADSCALE_DIR' || fail 'cannot enter $HEADSCALE_DIR'
        test -e '$HEADSCALE_DB' || fail '$HEADSCALE_DIR/$HEADSCALE_DB is missing'
        live_file '$HEADSCALE_DB'
        live_file students_with_keys.csv
        probe_dir .
        backup_dir '$REMOTE_BACKUP_DIR'" \
        || die "On $HEADSCALE_HOST, the Headscale database and key file must be regular readable files, and $HEADSCALE_DIR and $REMOTE_BACKUP_DIR must accept new owner-only files (above); nothing was changed."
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

fetch_headscale_payload() {
    ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" "cd '$HEADSCALE_DIR' &&
        set -o pipefail &&
        docker compose exec -T headscale headscale users list -o json | base64 -w0 && printf '\n' &&
        { $KEY_FILE_B64_SH
        } && printf '\n'"
}

fetch_headscale_keys_b64() {
    local payload
    payload="$(ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" "cd '$HEADSCALE_DIR' &&
        { $KEY_FILE_B64_SH
        }")" \
        || return 1
    printf '%s\n' "$payload"
}

read_headscale_summary() {
    local summary
    summary="$(fetch_headscale_payload | "$PYTHON" -c "$HEADSCALE_SUMMARY_PY" \
        "$CANVAS" "$REPO_ROOT" "$HEADSCALE_KEEP_USER,$HEADSCALE_STAFF" "${VLAN_BANDS:-}")" \
        || die "Could not compare the Canvas and Headscale rosters (above); nothing was changed by this step."
    IFS=$'\t' read -r ROSTER_COUNT USERS_REMOVE USERS_CREATE KEYS_MISSING KEYS_EXTRA DESIRED_HASH <<< "$summary"
}

run_headscale_helper() {
    local mode=""
    local runner_q keep_user_q staff_q domain_q key_days_q
    [[ "${1:-}" == "--apply" ]] && mode="--apply"
    printf -v runner_q '%q' "$HEADSCALE_MEMFD_RUNNER"
    printf -v keep_user_q '%q' "$HEADSCALE_KEEP_USER"
    printf -v staff_q '%q' "$HEADSCALE_STAFF"
    printf -v domain_q '%q' "$EMAIL_DOMAIN"
    printf -v key_days_q '%q' "$KEY_DAYS"
    ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" \
        "cd '$HEADSCALE_DIR' &&
        HEADSCALE_KEEP_USER=$keep_user_q HEADSCALE_STAFF=$staff_q \
        EMAIL_DOMAIN=$domain_q KEY_DAYS=$key_days_q \
        python3 -c $runner_q $HELPER_HASH $mode" \
        < <(wc -c < "$HEADSCALE_HELPER" | tr -d ' '; cat -- "$HEADSCALE_HELPER" "$CANVAS")
}

# Stage 1 changes Headscale (and so issues new keys for every roster user)
# when any user or key differs. The apply and the dry-run preview both ask
# this, so the preview never says stages 2-4 are done while stage 1 is not.
headscale_changes_pending() {
    ((USERS_REMOVE + USERS_CREATE + KEYS_MISSING + KEYS_EXTRA > 0))
}

verify_helper_count() {
    local output="$1"
    local helper_remove
    if [[ "$output" =~ to\ remove:\ ([0-9]+)\ users ]]; then
        helper_remove="${BASH_REMATCH[1]}"
    else
        die "The Headscale helper did not report its removal count."
    fi
    [[ "$helper_remove" == "$USERS_REMOVE" ]] \
        || die "Headscale counts disagree: helper=$helper_remove orchestrator=$USERS_REMOVE."
}

# Every artifact a stage replaces is reported in exactly one of two forms:
#   backup: <host>:<backup file>          a copy of the old file was written
#   absent-before: <host>:<original>      there was no old file; a rollback deletes it
# so a rollback restores by copy or by delete, never by guessing.
report_artifact() {
    local state="$1" location="$2" original="$3"
    case "$state" in
        present) printf '  backup: %s\n' "$location" ;;
        absent) printf '  absent-before: %s\n' "$original" ;;
        *) die "Could not tell whether $original existed before the change." ;;
    esac
}

# A backup is a new file mktemp creates (exclusively, 0600) under a name
# nobody can predict, never a timestamped name someone could create first.
# The remote side prints `db=<file>` and `keys=<file>` or `keys=absent`.
backup_headscale() {
    local result db_backup keys_backup
    result="$(ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" "set -e
        umask 077
        mkdir -p '$REMOTE_BACKUP_DIR'
        chmod 700 '$REMOTE_BACKUP_DIR'
        cd '$HEADSCALE_DIR'
        db=\$(mktemp --suffix=.sqlite '$REMOTE_BACKUP_DIR/headscale-db-$STAMP.XXXXXXXXXX')
        keys=''
        trap 'rm -f -- \"\$db\" \"\$keys\"' EXIT
        docker compose stop headscale >/dev/null
        trap 'docker compose start headscale >/dev/null 2>&1 || true; rm -f -- \"\$db\" \"\$keys\"' EXIT
        test -s '$HEADSCALE_DB'
        cat -- '$HEADSCALE_DB' > \"\$db\"
        if test -f students_with_keys.csv; then
            keys=\$(mktemp --suffix=.csv '$REMOTE_BACKUP_DIR/headscale-keys-$STAMP.XXXXXXXXXX')
            cat -- students_with_keys.csv > \"\$keys\"
        fi
        docker compose start headscale >/dev/null
        test -s \"\$db\"
        trap - EXIT
        echo \"db=\$db\"
        if test -n \"\$keys\"; then echo \"keys=\$keys\"; else echo keys=absent; fi
        for attempt in \$(seq 1 30); do
            docker compose exec -T headscale headscale users list -o json >/dev/null 2>&1 && exit 0
            sleep 1
        done
        exit 1")" || die "The Headscale backup or restart failed."
    db_backup="$(sed -n 's/^db=//p' <<< "$result")"
    keys_backup="$(sed -n 's/^keys=//p' <<< "$result")"
    [[ "$db_backup" == /* ]] || die "The Headscale backup did not report its file."
    report_artifact present "$HEADSCALE_HOST:$db_backup" "$HEADSCALE_HOST:$HEADSCALE_DIR/$HEADSCALE_DB"
    if [[ "$keys_backup" == absent ]]; then
        report_artifact absent "" "$HEADSCALE_HOST:$HEADSCALE_DIR/students_with_keys.csv"
    else
        [[ "$keys_backup" == /* ]] || die "The Headscale backup did not report its key file."
        report_artifact present "$HEADSCALE_HOST:$keys_backup" "$HEADSCALE_HOST:$HEADSCALE_DIR/students_with_keys.csv"
    fi
}

portal_mysql() {
    local sql="$1"
    ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "cd '$PORTAL_DIR' &&
        docker compose -f '$PORTAL_COMPOSE' exec -T db sh -c \
        'export MYSQL_PWD=\"\$MYSQL_PASSWORD\"; exec mysql --batch --skip-column-names -u\"\$MYSQL_USER\" \"\$MYSQL_DATABASE\"'" <<< "$sql"
}

portal_mysql_file() {
    local file="$1"
    ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "cd '$PORTAL_DIR' &&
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

read_db_summary() {
    local summary
    summary="$({ fetch_headscale_keys_b64; fetch_portal_whitelist_b64; } \
        | "$PYTHON" -c "$DB_SUMMARY_PY" "$CANVAS" "$REPO_ROOT" "${VLAN_BANDS:-}")" \
        || die "Could not compare the portal whitelist with the roster."
    IFS=$'\t' read -r WHITELIST_CURRENT WHITELIST_DELETE WHITELIST_SEED WHITELIST_EXACT <<< "$summary"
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

file_hash_portal() {
    ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "f='$PORTAL_DIR/data/students_merged.csv'
        if test -L \"\$f\" || { test -e \"\$f\" && ! test -f \"\$f\"; }; then printf not-a-regular-file
        elif ! test -e \"\$f\"; then printf missing
        elif test \"\$(stat -c %a \"\$f\")\" != 640; then printf 'mode-%s' \"\$(stat -c %a \"\$f\")\"
        else sha256sum \"\$f\" | cut -d' ' -f1; fi"
}

# Why a roster state is not the desired one, for the dry-run report.
state_reason() {
    case "$1" in
        mode-*) printf ' (mode %s, not %s)' "${1#mode-}" "$2" ;;
        missing|not-a-regular-file) printf ' (%s)' "${1//-/ }" ;;
    esac
}

build_merged_file() {
    TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/term-changeover.XXXXXX")"
    ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" "cat '$HEADSCALE_DIR/students_with_keys.csv'" > "$TMP_DIR/students_with_keys.csv"
    # VLAN_BANDS as load_site_env resolved it (environment, else site.env);
    # empty means the default bands, as jumpbox_configure.sh reads it.
    "$PYTHON" "$BUILD_MERGED" --bands "${VLAN_BANDS:-}" "$CANVAS" "$TMP_DIR/students_with_keys.csv" "$TMP_DIR/students_merged.csv"
    local count
    count="$("$PYTHON" -c 'import csv,sys; print(sum(1 for _ in csv.DictReader(open(sys.argv[1], encoding="utf-8"))))' "$TMP_DIR/students_merged.csv")"
    [[ "$count" == "$ROSTER_COUNT" ]] || die "The merged file has $count rows, not $ROSTER_COUNT."
    [[ "$(file_hash_local "$TMP_DIR/students_merged.csv")" == "$DESIRED_HASH" ]] \
        || die "The merged file does not match the inspected roster."
}

# Every file written here is new: a backup or staging file mktemp creates
# (exclusively, 0600), renamed over the live file only once complete, and
# removed if anything fails first. Only the portal's final copy is widened,
# to 0640 with group APP_GID so its container can read it.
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
        if ! { cat -- "$new_file" > "$staged" && mv -f -- "$staged" "$LOCAL_MERGED"; }; then
            rm -f -- "$staged"
            die "Replacing the local roster failed; the live file is unchanged."
        fi
    fi

    if [[ "$remote_state" != "$DESIRED_HASH" ]]; then
        local remote_live="$PORTAL_DIR/data/students_merged.csv" remote_backup
        remote_backup="$(ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "set -e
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
        # app container's group (APP_GID), not by other accounts on the host.
        ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "set -e
            umask 077
            test ! -L '$PORTAL_DIR/data/.changeover'
            mkdir -p '$PORTAL_DIR/data/.changeover'
            chmod 700 '$PORTAL_DIR/data/.changeover'
            staged=\$(mktemp '$PORTAL_DIR/data/.changeover/students_merged.XXXXXXXXXX')
            trap 'rm -f -- \"\$staged\"' EXIT
            cat > \"\$staged\"
            test \"\$(sha256sum \"\$staged\" | cut -d' ' -f1)\" = '$DESIRED_HASH'
            chgrp $APP_GID \"\$staged\"
            chmod 640 \"\$staged\"
            mv -f -- \"\$staged\" '$remote_live'
            trap - EXIT" < "$new_file" \
            || die "Delivering the portal roster failed; its live file is unchanged."
    fi
}

backup_portal_database() {
    DB_BACKUP="$(ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "set -e
        umask 077
        cd '$PORTAL_DIR'
        mkdir -p '$REMOTE_BACKUP_DIR'
        chmod 700 '$REMOTE_BACKUP_DIR'
        dump=\$(mktemp --suffix=.sql '$REMOTE_BACKUP_DIR/pre-term-changeover-$STAMP.XXXXXXXXXX')
        trap 'rm -f -- \"\$dump\"' EXIT
        docker compose -f '$PORTAL_COMPOSE' exec -T db sh -c \
          'export MYSQL_PWD=\"\$MYSQL_PASSWORD\"; exec mysqldump --single-transaction -u\"\$MYSQL_USER\" \"\$MYSQL_DATABASE\"' > \"\$dump\"
        test -s \"\$dump\"
        trap - EXIT
        echo \"\$dump\"")" || die "The production database backup failed."
    [[ "$DB_BACKUP" == /* ]] || die "The production database backup did not report its file."
    report_artifact present "$PORTAL_HOST:$DB_BACKUP" "MySQL"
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
    backup_portal_database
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
    ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" "cd '$PORTAL_DIR' && docker compose -f '$PORTAL_COMPOSE' restart vm-automation >/dev/null"
    wait_for_portal
    read_db_summary
    [[ "$WHITELIST_EXACT" == 1 ]] \
        || die "The restarted portal did not seed the exact $ROSTER_COUNT-row whitelist."
}

printf 'Mode: %s\n' "$([[ "$APPLY" == 1 ]] && printf APPLY || printf 'DRY RUN (read-only)')"
printf 'Canvas export: %s\n\n' "$CANVAS"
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
    printf '[preflight] Paths the stages write\n'
    prepare_apply_paths
    printf '  ready: data/ and the backup directories exist and are writable.\n\n'
fi

HELPER_HASH="$(file_hash_local "$HEADSCALE_HELPER")" \
    || die "Could not hash $HEADSCALE_HELPER; nothing was changed."
read_headscale_summary
helper_output="$(run_headscale_helper)" \
    || die "The Headscale helper dry run failed (above); nothing was changed."
verify_helper_count "$helper_output"

printf '[1/4] Headscale roster\n'
printf "  helper: this checkout's scripts/headscale_term_changeover.sh, sha256 %s (verified on the Headscale host)\n" "$HELPER_HASH"
printf '  users to remove: %s\n' "$USERS_REMOVE"
printf '  users to create: %s\n' "$USERS_CREATE"
printf '  roster rows: %s\n' "$ROSTER_COUNT"
if ! headscale_changes_pending; then
    printf '  nothing to do: users and the protected key file match.\n'
elif ((APPLY == 0)); then
    printf '  would replace keys for all %s roster users.\n' "$ROSTER_COUNT"
else
    STAMP="$(date +%Y%m%d-%H%M%S)"
    backup_headscale
    run_headscale_helper --apply || die "The Headscale helper failed (above)."
    read_headscale_summary
    ! headscale_changes_pending || die "Headscale did not reach the requested state."
    printf '  verified: users and keys match the %s-row roster.\n' "$ROSTER_COUNT"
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
if ((PENDING_KEYS == 0)); then
    printf '  whitelist rows to delete: %s\n' "$WHITELIST_DELETE"
    printf '  whitelist rows to seed: %s\n' "$WHITELIST_SEED"
fi
if ((PENDING_KEYS == 1)); then
    printf '  %s: --apply backs up, purges, seeds the %s-row roster, restarts and verifies the portal after stage 2.\n' \
        "$WAITS" "$ROSTER_COUNT"
elif [[ "$WHITELIST_EXACT" == 1 ]]; then
    printf '  nothing to do: the whitelist has the exact %s rows.\n' "$ROSTER_COUNT"
elif ((APPLY == 0)); then
    printf '  would back up, purge, restart, and verify the portal.\n'
else
    [[ "$(file_hash_portal)" == "$DESIRED_HASH" ]] \
        || die "Refusing to purge before the production roster file is replaced."
    [[ -n "$STAMP" ]] || STAMP="$(date +%Y%m%d-%H%M%S)"
    purge_and_seed_database
    printf '  verified: the whitelist has the exact %s rows.\n' "$ROSTER_COUNT"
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
policy_output="$(SITE_ENV_FILE="$SITE_ENV_FILE" bash "$APPLY_POLICY" $policy_mode)" \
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
if ((APPLY == 0 && PENDING_KEYS == 1)); then
    printf "Changes pending; run --apply. No changes were made; stages 2-4 wait for stage 1's new keys.\n"
elif ((APPLY == 0)); then
    if ! headscale_changes_pending && ((POLICY_CURRENT == 1)) \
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
