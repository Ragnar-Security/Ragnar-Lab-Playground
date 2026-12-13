#!/usr/bin/env bash
#
# OPTIONAL student SSH accounts on the jumpbox. Runs ON the jumpbox, as root.
#
# Students do not need jumpbox accounts: Tailscale routes them straight to
# their lab VMs through the jumpbox. Create accounts only for a course that
# logs in to the jumpbox itself, and lock them when that course ends.
#
# Usage:
#   jumpbox_accounts.sh create <students.csv>
#       One account per value of the one "SIS Login ID" column of a CSV with a
#       header row (a Canvas export), each with its own random password that
#       must be changed at first login. Every login must match
#       ^[a-z_][a-z0-9_-]{0,31}$ or nothing is created. Passwords go to a new
#       file (mode 0600) in JUMPBOX_CREDENTIALS_DIR (default
#       /root/jumpbox-credentials, mode 0700), or to JUMPBOX_CREDENTIALS_FILE,
#       which must not exist yet. That directory and every directory above it
#       must be owned by root and writable by no one else. Passwords are never
#       printed or passed on a command line. Each account is created locked
#       and is unlocked only once its password is set; its row is written to
#       the file only then. A failed account stays locked: run create again.
#   jumpbox_accounts.sh lock-stale [--apply] [--keep user,user]
#       Lock (passwd -l) and expire (chage -E 0) every login account that has
#       never logged in. Expiry also blocks SSH key logins. Accounts that are
#       already locked are left alone. With --apply the affected names are
#       written to JUMPBOX_LOCK_LIST_DIR/locked-stale-accounts-<timestamp>.txt
#       (mode 0600, default dir /root), the input for unlock.
#   jumpbox_accounts.sh unlock <list-file> [--apply]
#       Undo lock-stale for every name in the list.
#
# lock-stale and unlock are dry runs unless --apply is given. JUMPBOX_SYSROOT
# is a test hook that prefixes the directories create checks and writes.

set -euo pipefail

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
usage() { sed -n '3,33p' "$0" | sed 's/^# \{0,1\}//'; }

[ $# -ge 1 ] || { usage >&2; exit 2; }
MODE="$1"
shift
case "$MODE" in -h|--help) usage; exit 0 ;; esac
[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"

APPLY=0 KEEP="" ARG=""
while [ $# -gt 0 ]; do
    case "$1" in
        --apply) APPLY=1 ;;
        --dry-run) APPLY=0 ;;
        --keep) [ $# -ge 2 ] || die "--keep needs a comma-separated list"; KEEP="$2"; shift ;;
        -h|--help) usage; exit 0 ;;
        -*) die "unknown option $1" ;;
        *) [ -z "$ARG" ] || die "unexpected argument $1"; ARG="$1" ;;
    esac
    shift
done

run() {
    if [ "$APPLY" -eq 1 ]; then "$@"; else say "would run: $*"; fi
}

# create, as one Python process so that each file is opened once, exclusively
# and without following a symbolic link, and every row is on disk (fsync)
# before the step it records. Per account:
#   1. useradd with the pending mark (its GECOS comment), then lock it: the
#      password (usermod -L) and the account itself (chage -E 0, which also
#      blocks SSH keys);
#   2. record the new password in the pending journal, the run's private
#      record of every password it sets;
#   3. set the password and force its change at first login, while locked;
#   4. unlock (chage -E -1), then write the row to the credentials file, the
#      one to deliver, and clear the pending mark.
# An account that still carries the mark never got a delivered password: the
# next run locks it again and starts over at step 2, instead of skipping it.
# One run at a time, by a lock file in the credentials directory.
CREATE_PY='import base64, csv, fcntl, os, re, secrets, stat, subprocess, sys, time

VALID = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
PENDING = "jumpbox-accounts password pending"
ROOT = os.environ.get("JUMPBOX_SYSROOT", "")
EUID = os.geteuid()


def fail(message):
    sys.exit("ERROR: " + message)


def say(message):
    print(message, flush=True)


def read_logins(path):
    """(line, login) for each row, from the one SIS Login ID column."""
    try:
        with open(path, encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle)
            header = next(reader, None) or []
            columns = [index for index, name in enumerate(header)
                       if name.strip().casefold() == "sis login id"]
            if len(columns) != 1:
                fail("the header row must have exactly one \"SIS Login ID\" column; "
                     f"it has {len(columns)}")
            rows, bad, seen = [], [], set()
            for row in reader:
                login = row[columns[0]].strip().lower() if columns[0] < len(row) else ""
                if not login:
                    continue
                if not VALID.fullmatch(login):
                    bad.append(reader.line_num)
                elif login not in seen:
                    seen.add(login)
                    rows.append((reader.line_num, login))
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        fail(f"cannot read the CSV: {type(exc).__name__}")
    if bad:
        fail("not a valid login name (^[a-z_][a-z0-9_-]{0,31}$) on line(s) "
             + ", ".join(map(str, bad)) + "; nothing was created")
    return rows


def check_dir(path, private):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        fail(f"{path} does not exist")
    if not stat.S_ISDIR(info.st_mode):
        fail(f"{path} is not a directory")
    if info.st_uid not in (0, EUID):
        fail(f"{path} is not owned by root")
    if private and info.st_mode & 0o077:
        fail(f"{path} must have mode 0700")
    if info.st_mode & 0o022:
        fail(f"{path} is writable by a user other than root")


def private_dir(logical):
    """The directory, created mode 0700 if absent. It and every directory above
    it must be owned by root and writable by no one else, so no other account
    can replace or redirect any part of the path."""
    parts = [part for part in logical.split("/") if part]
    if not logical.startswith("/") or not parts or "." in parts or ".." in parts:
        fail(f"{logical!r} is not an absolute directory path")
    current = ROOT or "/"
    check_dir(current, private=False)
    for part in parts[:-1]:
        current = os.path.join(current, part)
        check_dir(current, private=False)
    final = os.path.join(current, parts[-1])
    try:
        os.mkdir(final, 0o700)
    except FileExistsError:
        pass
    check_dir(final, private=True)
    return final


def create_private(path):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600)
    except FileExistsError:
        fail(f"{path} already exists; choose a new file (each run writes its own)")
    os.fchmod(fd, 0o600)
    return fd


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def append(fd, text):
    data = text.encode()
    while data:
        data = data[os.write(fd, data):]
    os.fsync(fd)


def run(*args, stdin=None):
    try:
        done = subprocess.run(args, input=stdin, text=True, stdout=subprocess.DEVNULL)
    except OSError:
        return False
    return done.returncode == 0


def passwd_entry(login):
    try:
        found = subprocess.run(["getent", "passwd", login], capture_output=True, text=True)
    except OSError:
        fail("getent is not installed")
    if found.returncode not in (0, 2):
        fail("getent passwd failed")
    return found.stdout.strip() if found.returncode == 0 else ""


def lock_account(login):
    return run("usermod", "-L", login) and run("chage", "-E", "0", login)


def provision(login, journal, creds):
    """Steps 2-4 for an account created and locked; True when it is usable and
    its password is in the credentials file."""
    password = base64.b64encode(secrets.token_bytes(12)).decode()
    try:
        append(journal, f"{login},{password}\n")
    except OSError as exc:
        say(f"ERROR: {login} stays locked: the pending journal could not be written "
            f"({exc.strerror}).")
        return False
    if not run("chpasswd", stdin=f"{login}:{password}\n") or not run("chage", "-d", "0", login):
        say(f"ERROR: {login} stays locked: its password could not be set. Run create again.")
        return False
    password_row = f"{login},{password}\n"
    password = ""
    if not run("chage", "-E", "-1", login):
        say(f"ERROR: {login} stays locked: it could not be unlocked. Run create again.")
        return False
    try:
        append(creds, password_row)
    except OSError as exc:
        if lock_account(login):
            say(f"ERROR: {login} is locked again: its row could not be written to the "
                f"credentials file ({exc.strerror}). Run create again.")
        else:
            say(f"ERROR: {login} is usable but could not be locked again, and its password "
                "is only in the pending journal. Lock it by hand (usermod -L; chage -E 0).")
        return False
    if not run("usermod", "-c", "", login):
        say(f"ERROR: {login} is usable and its password is in the credentials file, but its "
            "pending mark could not be cleared: a later create run would give it a new password.")
        return False
    return True


def main(csv_path):
    rows = read_logins(csv_path)
    named = os.environ.get("JUMPBOX_CREDENTIALS_FILE", "")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    if named:
        directory, name = os.path.split(named)
        if not named.startswith("/") or not name:
            fail("JUMPBOX_CREDENTIALS_FILE must be an absolute file path")
        directory = private_dir(directory or "/")
    else:
        directory = private_dir(os.environ.get("JUMPBOX_CREDENTIALS_DIR")
                                or "/root/jumpbox-credentials")
        name = f"jumpbox-credentials-{stamp}-{secrets.token_hex(4)}.csv"
    lock_path = os.path.join(directory, ".jumpbox-accounts.lock")
    lock = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fail(f"another create run is in progress: it holds {lock_path}")
    creds_path = os.path.join(directory, name)
    journal_path = creds_path + ".pending"
    creds = create_private(creds_path)
    journal = create_private(journal_path)
    sync_dir(directory)

    say(f"Creating accounts from {csv_path} (password change forced at first login)")
    created = skipped = failed = 0
    for line, login in rows:
        entry = passwd_entry(login)
        if entry and entry.split(":")[4:5] != [PENDING]:
            say(f"SKIP: {login} already exists")
            skipped += 1
            continue
        if entry:
            say(f"RESUME: {login} has no delivered password yet")
        elif not run("useradd", "-m", "-s", "/bin/bash", "-c", PENDING, login):
            say(f"ERROR: could not create the account on line {line}")
            failed += 1
            continue
        if not lock_account(login):
            say(f"ERROR: {login} could not be locked, so no password was set. Lock it by hand "
                "(usermod -L; chage -E 0), then run create again.")
            failed += 1
            continue
        if provision(login, journal, creds):
            say(f"CREATED: {login}")
            created += 1
        else:
            failed += 1
    os.close(creds)
    os.close(journal)
    say(f"Created: {created}  Skipped: {skipped}  Failed: {failed}")
    say(f"Initial passwords: {creds_path} (mode 0600). Deliver each one privately.")
    if failed:
        say(f"Every password this run set is also in {journal_path}; delete it once each "
            "failed account has been completed by another create run.")
        sys.exit(1)
    os.unlink(journal_path)
    sync_dir(directory)


main(sys.argv[1])'

create_accounts() {
    local csv="$1"
    [ -f "$csv" ] || die "file not found: $csv"
    command -v python3 >/dev/null || die "python3 is required to read the CSV"
    python3 -c "$CREATE_PY" "$csv"
}

# Login accounts (UID 1000-59999 with a real shell) that never logged in and
# are not already locked.
stale_accounts() {
    local name uid shell status
    getent passwd | while IFS=: read -r name _ uid _ _ _ shell; do
        [ "$uid" -ge 1000 ] && [ "$uid" -lt 60000 ] || continue
        case "$shell" in */nologin|*/false|"") continue ;; esac
        # The operator's own account is never a candidate, even if lastlog
        # lost its records.
        case ",$KEEP,${SUDO_USER:-},${JUMPBOX_ADMIN_USER:-}," in *",$name,"*) continue ;; esac
        status="$(lastlog -u "$name" 2>/dev/null || true)"
        case "$status" in *"Never logged in"*) ;; *) continue ;; esac
        status="$(passwd -S "$name" 2>/dev/null || true)"
        case "$status" in "$name L "*) continue ;; esac
        printf '%s\n' "$name"
    done
}

lock_stale() {
    command -v lastlog >/dev/null || die "lastlog is not installed; cannot tell which accounts never logged in"
    local names list name count
    names="$(stale_accounts)"
    if [ -z "$names" ]; then
        say "No unlocked account has never logged in. Nothing to do."
        return 0
    fi
    count="$(printf '%s\n' "$names" | wc -l | tr -d ' ')"
    say "$count account(s) have never logged in:"
    # shellcheck disable=SC2086 # one name per line
    printf '  %s\n' $names
    if [ "$APPLY" -ne 1 ]; then
        say "Dry run only. Re-run with --apply to lock and expire them."
        return 0
    fi
    list="${JUMPBOX_LOCK_LIST_DIR:-/root}/locked-stale-accounts-$(date +%Y%m%d-%H%M%S).txt"
    (umask 077; : > "$list")
    for name in $names; do
        passwd -l "$name" >/dev/null
        chage -E 0 "$name"
        # Written per account, so a failure part-way still leaves an exact undo list.
        printf '%s\n' "$name" >> "$list"
    done
    say "Locked and expired $count account(s). Undo list: $list"
    say "Undo: $0 unlock $list --apply"
}

unlock() {
    local list="$1" name count=0
    [ -f "$list" ] || die "list file not found: $list"
    while IFS= read -r name || [ -n "$name" ]; do
        case "$name" in ""|\#*) continue ;; esac
        getent passwd "$name" >/dev/null || { say "SKIP: no such user $name"; continue; }
        run passwd -u "$name"
        run chage -E -1 "$name"
        count=$((count + 1))
    done < "$list"
    if [ "$APPLY" -eq 1 ]; then
        say "Unlocked $count account(s)."
    else
        say "Dry run only. Re-run with --apply to unlock $count account(s)."
    fi
}

case "$MODE" in
    create) [ -n "$ARG" ] || die "usage: $0 create <students.csv>"; create_accounts "$ARG" ;;
    lock-stale) [ -z "$ARG" ] || die "lock-stale takes no file argument"; lock_stale ;;
    unlock) [ -n "$ARG" ] || die "usage: $0 unlock <list-file> [--apply]"; unlock "$ARG" ;;
    -h|--help) usage ;;
    *) usage >&2; exit 2 ;;
esac
