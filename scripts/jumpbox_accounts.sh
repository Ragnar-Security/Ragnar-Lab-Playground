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
#       One account per "SIS Login ID" column value in a CSV with a header row
#       (a Canvas export), each with its own random password that must be
#       changed at first login. Every login must match
#       ^[a-z_][a-z0-9_-]{0,31}$ or nothing is created. Passwords go to a new
#       file (mode 0600) in JUMPBOX_CREDENTIALS_DIR (root-owned, mode 0700,
#       default /root/jumpbox-credentials), or to JUMPBOX_CREDENTIALS_FILE,
#       which must not exist yet. They are never printed or passed on a
#       command line. An account whose password could not be set is locked;
#       run create again to give it one.
#   jumpbox_accounts.sh lock-stale [--apply] [--keep user,user]
#       Lock (passwd -l) and expire (chage -E 0) every login account that has
#       never logged in. Expiry also blocks SSH key logins. Accounts that are
#       already locked are left alone. With --apply the affected names are
#       written to JUMPBOX_LOCK_LIST_DIR/locked-stale-accounts-<timestamp>.txt
#       (mode 0600, default dir /root), the input for unlock.
#   jumpbox_accounts.sh unlock <list-file> [--apply]
#       Undo lock-stale for every name in the list.
#
# lock-stale and unlock are dry runs unless --apply is given.

set -euo pipefail

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
usage() { sed -n '3,30p' "$0" | sed 's/^# \{0,1\}//'; }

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

# The GECOS comment an account carries from its creation until its password
# is recorded and set. A later create run gives such an account a password
# instead of skipping it as already existing.
PENDING_COMMENT="jumpbox-accounts password pending"

# Prints "<line>\t<login>" for each row of the CSV, by its "SIS Login ID"
# column. A row whose login is not a valid account name is reported by line
# number only (the row may hold a key, a name or an ID) and fails the parse,
# so a bad file creates no account at all.
PARSE_LOGINS_PY='import csv, re, sys
valid = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
try:
    with open(sys.argv[1], encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if "SIS Login ID" not in (reader.fieldnames or []):
            sys.exit("the CSV has no \"SIS Login ID\" column in its header row")
        seen, rows, bad = set(), [], []
        for row in reader:
            login = (row.get("SIS Login ID") or "").strip().lower()
            if not login:
                continue
            if not valid.fullmatch(login):
                bad.append(reader.line_num)
            elif login not in seen:
                seen.add(login)
                rows.append(f"{reader.line_num}\t{login}")
except (OSError, UnicodeDecodeError, csv.Error) as exc:
    sys.exit(f"cannot read the CSV: {type(exc).__name__}")
if bad:
    sys.exit("not a valid login name (^[a-z_][a-z0-9_-]{0,31}$) on line(s) "
             + ", ".join(map(str, bad)) + "; nothing was created")
print("\n".join(rows))'

# private_dir <dir>: creates <dir> with mode 0700 if absent, then refuses it
# unless it is a real directory owned by this (root) user that no one else
# can enter, so no other account can read, replace or pre-create the
# credentials file.
private_dir() {
    local dir="$1"
    if [ ! -e "$dir" ] && [ ! -L "$dir" ]; then
        mkdir -m 700 -- "$dir"
    fi
    [ -d "$dir" ] && [ ! -L "$dir" ] || die "$dir is not a directory"
    [ "$(stat -c %u -- "$dir")" = "$EUID" ] || die "$dir is not owned by root"
    [ -z "$(find "$dir" -prune -perm /077)" ] || die "$dir must have mode 0700"
}

# set_password <login> <creds>: records a new random password in the open
# credentials file (fd 3) and flushes it to disk before setting it, so no
# account ever has a password that was not recorded.
set_password() {
    local login="$1" creds="$2" password
    password="$(openssl rand -base64 12)" || return 1
    [ -n "$password" ] || return 1
    # printf is a builtin, so the password is in no process listing.
    if ! printf '%s,%s\n' "$login" "$password" >&3 || ! sync -- "$creds"; then
        password=""
        return 1
    fi
    if ! printf '%s:%s\n' "$login" "$password" | chpasswd; then
        password=""
        return 1
    fi
    password=""
    chage -d 0 "$login" || return 1
    usermod -c "" "$login" || return 1
}

create_accounts() {
    local csv="$1" dir creds logins line login entry
    local created=0 skipped=0 failed=0
    [ -f "$csv" ] || die "file not found: $csv"
    command -v python3 >/dev/null || die "python3 is required to read the CSV"
    logins="$(python3 -c "$PARSE_LOGINS_PY" "$csv")" || die "$csv was not used"
    if [ -n "${JUMPBOX_CREDENTIALS_FILE:-}" ]; then
        creds="$JUMPBOX_CREDENTIALS_FILE"
        dir="$(dirname -- "$creds")"
        private_dir "$dir"
        # Created exclusively: an existing file or symlink at that path is refused.
        (set -o noclobber; umask 077; : > "$creds") 2>/dev/null \
            || die "$creds already exists; choose a new file (each run writes its own)"
    else
        dir="${JUMPBOX_CREDENTIALS_DIR:-/root/jumpbox-credentials}"
        private_dir "$dir"
        # mktemp creates a new file, mode 0600, under a name no one can predict.
        creds="$(mktemp --suffix=.csv "$dir/jumpbox-credentials-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")"
    fi
    exec 3>> "$creds"
    sync -- "$dir"
    say "Creating accounts from $csv (password change forced at first login)"
    while IFS=$'\t' read -r line login; do
        [ -n "$login" ] || continue
        entry="$(getent passwd "$login" || true)"
        if [ -n "$entry" ]; then
            if [ "$(printf '%s\n' "$entry" | cut -d: -f5)" != "$PENDING_COMMENT" ]; then
                say "SKIP: $login already exists"
                skipped=$((skipped + 1))
                continue
            fi
            say "RESUME: $login has no recorded password yet"
        elif ! useradd -m -s /bin/bash -c "$PENDING_COMMENT" "$login"; then
            say "ERROR: could not create the account on line $line"
            failed=$((failed + 1))
            continue
        fi
        if set_password "$login" "$creds"; then
            say "CREATED: $login"
            created=$((created + 1))
        else
            # Locked until a later create run records and sets a password.
            passwd -l "$login" >/dev/null 2>&1 || true
            say "ERROR: $login is locked: its password was not set; any row for it in $creds is not valid. Run create again."
            failed=$((failed + 1))
        fi
    done <<< "$logins"
    exec 3>&-
    say "Created: $created  Skipped: $skipped  Failed: $failed"
    say "Initial passwords: $creds (mode 0600). Deliver each one privately."
    [ "$failed" -eq 0 ] || exit 1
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
