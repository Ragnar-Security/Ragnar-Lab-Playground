#!/bin/bash
# Swap the headscale roster from one term to the next. Run ON the headscale
# droplet, from /opt/headscale.
#
#   headscale_term_changeover.sh <roster.csv> [--apply] [--verbose]
#   headscale_term_changeover.sh <key-ids> --retire [--verbose]
#
# Without --apply it only reports. Nothing is deleted or created.
#
# The roster is a Canvas gradebook export. A student is a row with both a
# "SIS User ID" and a "SIS Login ID"; every other row (Canvas's "Test Student"
# and "Points Possible" rows have no SIS User ID) is dropped. A login must
# match LOGIN_PATTERN (letters, digits, ".", "_" and "-") and may appear
# once; anything else is refused. The merge tool, build_students_merged.py,
# applies the same rules, so both read the same students from the same file.
#
# Output names counts, not logins. --verbose adds the logins.
#
# THE LOCK
#   --apply and --retire change Headscale only while holding the roster lock
#   .rotate.lock in this directory, the one key rotation and the term
#   changeover take. Given ROSTER_LOCK_TOKEN (the changeover passes its
#   own), the lock must hold that token; without it, the script takes the
#   lock itself and removes it when it ends. Every change checks the token
#   first, so a run whose lock was taken over stops.
#
# WHAT IT PROTECTS
#   The user named in HEADSCALE_KEEP_USER and tagged infrastructure nodes
#   are kept. Tagged devices have their own owner in Headscale.
#   HEADSCALE_STAFF lists staff accounts that survive a term change.
#   The script never removes these users and never issues them a key: a
#   roster that lists one of them is refused before anything changes.
#   The script refuses to run if it cannot find HEADSCALE_KEEP_USER.
#
# WHAT IT REMOVES
#   It removes every other user who is not in the incoming roster.
#   A user's nodes go when the user goes.
#   Thus, a stale laptop from last term does not remain.
#
# WHAT IT CREATES
#   One user per student in the roster, plus one REUSABLE pre-auth key each.
#   Reusable matters: a student reinstalls, or joins from a laptop and a VM,
#   and the same key has to work again.
#
# Before it asks Headscale for each key, it records in the owner-only journal
# .changeover-key-journal the user's ID and the IDs of the keys that user
# already has (never a key value). Every key a user has beyond those was
# made by this run, whether or not the reply reached it. A run that fails
# expires them; a run that died leaves the journal, and the next --apply
# expires them before it creates any. A key the live key file holds was
# delivered and is kept.
#
# --retire reads "<user id> <key id>" lines instead of a roster and expires
# those keys: the orchestrator retires the keys that were active before a
# changeover once the portal holds the new ones. A key is expired only when
# the user's key in the live key file is one Headscale still accepts, and a
# key the live key file holds is never expired. The live key file is read
# by one strict parser everywhere; a file it cannot read stops the run.
#
# Headscale 0.29.8 and later 0.29.x list shortened keys. Use only server IDs
# and verify the owner ID before expiring a key. The ID index relates each
# full value written to the CSV to the ID returned when it was created.
#
# It writes students_with_keys.csv as login,email,preauth_key. That file holds
# live credentials. Keep it out of git.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SITE_ENV_FILE="${SITE_ENV_FILE:-$SCRIPT_DIR/site.env}"

# The orchestrator exports these values over SSH; preserve those explicit
# values if a site.env also exists on the Headscale host.
KEEP_OVERRIDE_SET="${HEADSCALE_KEEP_USER+x}"
KEEP_OVERRIDE="${HEADSCALE_KEEP_USER-}"
STAFF_OVERRIDE_SET="${HEADSCALE_STAFF+x}"
STAFF_OVERRIDE="${HEADSCALE_STAFF-}"
DOMAIN_OVERRIDE_SET="${EMAIL_DOMAIN+x}"
DOMAIN_OVERRIDE="${EMAIL_DOMAIN-}"
DAYS_OVERRIDE_SET="${KEY_DAYS+x}"
DAYS_OVERRIDE="${KEY_DAYS-}"
if [[ -f "$SITE_ENV_FILE" ]]; then
    set -a
    # shellcheck disable=SC1090 -- the operator chooses this untracked path.
    source "$SITE_ENV_FILE" || exit 1
    set +a
fi
[[ -n "$KEEP_OVERRIDE_SET" ]] && HEADSCALE_KEEP_USER="$KEEP_OVERRIDE"
[[ -n "$STAFF_OVERRIDE_SET" ]] && HEADSCALE_STAFF="$STAFF_OVERRIDE"
[[ -n "$DOMAIN_OVERRIDE_SET" ]] && EMAIL_DOMAIN="$DOMAIN_OVERRIDE"
[[ -n "$DAYS_OVERRIDE_SET" ]] && KEY_DAYS="$DAYS_OVERRIDE"

require_var() {
    local name="$1"
    if [[ -z "${!name:-}" ]]; then
        printf 'ERROR: required configuration variable %s is unset; set it in the environment or scripts/site.env\n' "$name" >&2
        exit 1
    fi
}
for name in HEADSCALE_KEEP_USER HEADSCALE_STAFF EMAIL_DOMAIN KEY_DAYS; do
    require_var "$name"
done

USAGE="usage: headscale_term_changeover.sh <roster.csv> [--apply] [--verbose] | <key-ids> --retire [--verbose]"
ROSTER="${1:?$USAGE}"
shift
APPLY=0
RETIRE=0
KEEP_VERIFIED=0
VERBOSE=0
for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=1 ;;
    --retire) RETIRE=1 ;;
    --keep-verified) KEEP_VERIFIED=1 ;;
    --verbose) VERBOSE=1 ;;
    *) echo "$USAGE" >&2; exit 2 ;;
  esac
done

trim() {
  local value="$1"
  value="${value#"${value%%[![:space:]]*}"}"
  printf '%s' "${value%"${value##*[![:space:]]}"}"
}

KEEP_USER="$(trim "$HEADSCALE_KEEP_USER")"
IFS=',' read -r -a PROTECTED_STAFF <<< "$HEADSCALE_STAFF"
for index in "${!PROTECTED_STAFF[@]}"; do
  staff="$(trim "${PROTECTED_STAFF[index]}")"
  [ -n "$staff" ] || { echo "HEADSCALE_STAFF contains an empty login" >&2; exit 1; }
  PROTECTED_STAFF[index]="$staff"
done
PROTECTED_STAFF+=("tagged-devices")
OUT="students_with_keys.csv"
INDEX="students_with_keys.ids"
JOURNAL=".changeover-key-journal"
LOCK=".rotate.lock"
STAGED="" STAGED_INDEX=""
OWN_LOCK=0

# Every call reads nothing from this script's stdin: `docker compose exec`
# would otherwise consume a loop's input.
H() { docker compose exec -T headscale headscale "$@" </dev/null; }

command -v jq >/dev/null || { echo "jq is required" >&2; exit 1; }
[ -f "$ROSTER" ] || { echo "no roster at $ROSTER" >&2; exit 1; }
version="$(H version)" || version=""
if [[ ! "${version%%$'\n'*}" =~ ^headscale\ version\ v?0\.29\.([0-9]+)(\+[0-9A-Za-z.-]+)?$ ]] \
   || ((10#${BASH_REMATCH[1]} < 8)); then
  echo "Unsupported or unavailable Headscale version. Upgrade Headscale to 0.29.8 or a later 0.29.x first; 0.30 and later are not supported. Nothing was changed." >&2
  exit 1
fi

# --- the lock ----------------------------------------------------------------
lock_token() { sed -n 's/^token=//p' "$LOCK/owner" 2>/dev/null; }

# Stop unless this run still holds the lock. Runs before every change.
fence() {
  if [ "$(lock_token)" != "$ROSTER_LOCK_TOKEN" ]; then
    echo "the roster lock $(pwd)/$LOCK is no longer held by this run; stopping" >&2
    exit 75
  fi
}

# A Headscale call that changes something.
HM() { fence; H "$@"; }

on_exit() {
  [ -z "$STAGED" ] || rm -f -- "$STAGED"
  [ -z "$STAGED_INDEX" ] || rm -f -- "$STAGED_INDEX"
  if [ "$OWN_LOCK" -eq 1 ] && [ "$(lock_token)" = "$ROSTER_LOCK_TOKEN" ]; then
    rm -rf -- "$LOCK"
  fi
}
trap on_exit EXIT

hold_lock() {
  if [ -n "${ROSTER_LOCK_TOKEN:-}" ]; then
    if [ "$(lock_token)" != "$ROSTER_LOCK_TOKEN" ]; then
      echo "REFUSING: $(pwd)/$LOCK does not hold this run's token; nothing was changed." >&2
      exit 1
    fi
    return 0
  fi
  ROSTER_LOCK_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
  if ! mkdir -m 700 "$LOCK" 2>/dev/null; then
    echo "REFUSING: another roster change (a key rotation or a term changeover) holds $(pwd)/$LOCK; nothing was changed." >&2
    exit 1
  fi
  OWN_LOCK=1
  printf 'token=%s\nby=%s@%s pid=%s headscale_term_changeover.sh\n' "$ROSTER_LOCK_TOKEN" \
    "$(id -un 2>/dev/null || echo unknown)" "$(hostname 2>/dev/null || echo unknown)" "$$" > "$LOCK/owner" \
    || { echo "REFUSING: cannot write $(pwd)/$LOCK/owner; nothing was changed." >&2; exit 1; }
}

# --- reading keys -------------------------------------------------------------
# Take one inventory per phase. Only IDs, creation times and liveness enter the shell.
KEYS_PY='import json, sys, time
from datetime import datetime
def epoch(value):
    if isinstance(value, dict):
        return int(value["seconds"]) + int(value.get("nanos", 0)) / 1e9
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
try:
    keys = json.load(sys.stdin)
    seen = set()
    now = time.time()
    if keys is not None and not isinstance(keys, list):
        raise ValueError
    for key in keys or []:
        kid = key["id"]
        if type(kid) is not int or kid < 1 or kid in seen:
            raise ValueError
        seen.add(kid)
        owner = key.get("user")
        if owner is None:
            print(0, kid, 0, "-")
            continue
        uid = owner["id"]
        if type(uid) is not int or uid < 1:
            raise ValueError
        expiry = key.get("expiration")
        live = (key.get("reusable") or not key.get("used")) and (expiry is None or epoch(expiry) > now)
        stamp = key["created_at"]
        sec, nanos = stamp["seconds"], stamp.get("nanos", 0)
        if type(sec) is not int or type(nanos) is not int or not 0 <= nanos < 10**9:
            raise ValueError
        print(uid, kid, int(live), "%d:%d" % (sec, nanos))
except (ValueError, TypeError, AttributeError, KeyError):
    sys.exit("invalid pre-auth key inventory")'

declare -A KEY_IDS=() KEY_LIVE=() KEY_OWNER=() KEY_TIME=() FILE_ID=()
refresh_keys() {
  local rows uid kid live stamp
  rows="$(H preauthkeys list -o json 2>/dev/null | python3 -c "$KEYS_PY")" || return 1
  KEY_IDS=() KEY_LIVE=() KEY_OWNER=() KEY_TIME=()
  while read -r uid kid live stamp; do
    [ -n "$uid" ] || continue
    KEY_OWNER[$kid]="$uid"
    [ "$uid" != 0 ] || continue
    KEY_IDS[$uid]+="$kid "
    KEY_LIVE["$uid:$kid"]="$live"
    KEY_TIME["$uid:$kid"]="$stamp"
  done < <(printf '%s\n' "$rows")
}

USER_ROWS_PY='import json, sys
try:
    rows = json.load(sys.stdin)
    if not isinstance(rows, list):
        raise ValueError
    ids, names = set(), set()
    for user in rows:
        uid, name = user["id"], user["name"]
        if type(uid) is not int or uid < 1 or uid in ids or not isinstance(name, str) or not name or name in names:
            raise ValueError
        ids.add(uid)
        names.add(name)
    print(json.dumps(rows))
except (ValueError, TypeError, KeyError):
    sys.exit("invalid Headscale user inventory")'

read_users() { H users list -o json 2>/dev/null | python3 -c "$USER_ROWS_PY"; }

# An index entry binds a full create value's SHA-256 digest to the owner ID,
# key ID and creation time. Keep old CSV entries while staging its replacement
# so an interruption between the two renames cannot invalidate the old CSV.
INDEX_PY='import hashlib, json, os, re, stat, sys
mode, csv_path, index_path = sys.argv[1:4]
def regular(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError
    if path == index_path and stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError
    return True
def load(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)
try:
    index = load(index_path) if regular(index_path) else {}
    if not isinstance(index, dict) or any(
            not re.fullmatch("[0-9a-f]{64}", digest) or not isinstance(pair, list)
            or len(pair) != 3 or any(type(i) is not int or i < 1 for i in pair[:2])
            or not isinstance(pair[2], str) or not re.fullmatch("-?[0-9]+:[0-9]{1,9}", pair[2])
            for digest, pair in index.items()):
        raise ValueError
    csv, lines = {}, {}
    if regular(csv_path):
        with open(csv_path, encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                login, email, key = (part.strip() for part in line.split(","))
                login = login.lower()
                if not login or not key or login in csv:
                    raise ValueError
                csv[login] = hashlib.sha256(key.encode()).hexdigest()
                lines[login] = line
    if mode == "read":
        owners = {u["name"]: u["id"] for u in json.load(sys.stdin)}
        for login, digest in csv.items():
            if login in owners:
                uid = owners[login]
                pair = index.get(digest)
                if pair and pair[0] == uid:
                    print(uid, pair[1], pair[2])
                else:
                    print(uid, "-", "-")
    elif mode == "keep":
        for login in sys.stdin.read().splitlines():
            print(lines[login].rstrip("\r\n"))
    else:
        kept = {digest: index[digest] for digest in csv.values() if digest in index}
        for line in sys.stdin:
            uid, kid, stamp, digest = line.split()
            kept[digest] = [int(uid), int(kid), stamp]
        with open(sys.argv[4], "w", encoding="utf-8") as handle:
            json.dump(kept, handle)
            handle.flush()
            os.fsync(handle.fileno())
except (ValueError, OSError, TypeError):
    sys.exit("cannot read or stage " + csv_path + " and " + index_path + "; check their format, ownership and permissions")'

load_live_keys() {
  local rows uid kid stamp
  rows="$(printf '%s' "$USERS_JSON" | python3 -c "$INDEX_PY" read "$OUT" "$INDEX")" || return 1
  FILE_ID=()
  while read -r uid kid stamp; do
    [ -n "$uid" ] || continue
    if [ "${KEY_TIME["$uid:$kid"]:-}" != "$stamp" ]; then
      kid="-"
    fi
    FILE_ID[$uid]="$kid"
  done < <(printf '%s\n' "$rows")
}

# Expire only an ID verified to belong to this user, when that same user's
# delivered replacement is still live. Unknown IDs are not acted on.
retire_key_id() {
  local uid="$1" kid="$2" replacement="${FILE_ID[$1]:--}"
  if [ "${KEY_OWNER[$kid]:-$uid}" != "$uid" ]; then
    echo "key ID does not belong to the listed user" >&2
    return 1
  elif [ "${KEY_LIVE["$uid:$kid"]:-0}" -eq 0 ]; then
    echo gone
  elif [ "${KEY_LIVE["$uid:$replacement"]:-0}" -ne 1 ]; then
    echo "no verified live replacement" >&2
    return 1
  elif [ "$kid" = "$replacement" ]; then
    echo kept
  else
    HM preauthkeys expire --id "$kid" >/dev/null 2>&1 || return 1
    echo expired
  fi
}

# Read back once after a batch. A successful CLI exit is not proof that
# Headscale stopped accepting the key. Missing IDs are no longer usable.
unconfirmed_expiries() {
  local pair uid kid can_read=1
  [ "$#" -gt 0 ] || return 0
  refresh_keys || can_read=0
  for pair; do
    uid="${pair%%:*}"
    kid="${pair#*:}"
    if [ "$can_read" -eq 0 ] || [ "${KEY_OWNER[$kid]:-$uid}" != "$uid" ] \
       || [ "${KEY_LIVE[$pair]:-0}" -eq 1 ]; then
      printf '%s\n' "$kid"
    fi
  done
}

retire_listed() {
  local file="$1" line uid kid extra outcome expired=0 gone=0 kept=0 unconfirmed status
  local -a lines failed=() attempted=()
  mapfile -t lines < "$file"
  refresh_keys && load_live_keys || return 1
  for line in "${lines[@]}"; do
    [ -n "$line" ] || continue
    read -r uid kid extra <<< "$line"
    if [[ ! "$uid" =~ ^[1-9][0-9]*$ || ! "$kid" =~ ^[1-9][0-9]*$ || -n "$extra" ]]; then
      echo "invalid key ID line" >&2
      return 1
    fi
    outcome="$(retire_key_id "$uid" "$kid")"
    status=$?
    [ "$status" -ne 75 ] || exit 75
    case "$outcome" in
      expired) attempted+=("$uid:$kid"); KEY_LIVE["$uid:$kid"]=0 ;;
      gone) gone=$((gone+1)) ;;
      kept) kept=$((kept+1)) ;;
      *) failed+=("$kid") ;;
    esac
  done
  expired="${#attempted[@]}"
  unconfirmed="$(unconfirmed_expiries "${attempted[@]}")"
  for kid in $unconfirmed; do
    expired=$((expired-1))
    failed+=("$kid")
  done
  echo "expired $expired key(s); $gone no longer live; $kept left active because the live key file holds them"
  if [ "${#failed[@]}" -gt 0 ]; then
    echo "FAILED to expire key ID(s): ${failed[*]} (expiry failed or no verified live replacement)" >&2
    return 1
  fi
}

fsync_path() {
  python3 -c 'import os, sys
fd = os.open(sys.argv[1], os.O_RDONLY)
try:
    os.fsync(fd)
finally:
    os.close(fd)' "$1"
}

live_file_digest() {
  python3 -c 'import hashlib, sys
try:
    with open(sys.argv[1], "rb") as handle:
        print(hashlib.sha256(handle.read()).hexdigest())
except FileNotFoundError:
    print("-")' "$OUT"
}

# Keys not in the recorded baseline were made during that run, including
# one whose create reply was lost. Never touch a delivered key.
reconcile_journal() {
  local line uid baseline id unchanged=0 modern=0 expired=0 kept=0 digest unconfirmed
  local record marker kid stamp extra known_baseline
  local time_pattern='-?[0-9]+:[0-9]{1,9}'
  local -a lines failed=() attempted=() baselines=()
  local -A issued_time=()
  mapfile -t lines < "$JOURNAL"
  refresh_keys && load_live_keys || return 1
  if [[ "${lines[0]:-}" =~ ^version=2\ (-|[0-9a-f]{64})$ ]]; then
    digest="$(live_file_digest)" || return 1
    [ "$digest" != "${BASH_REMATCH[1]}" ] || unchanged=1
    modern=1
    lines=("${lines[@]:1}")
  fi
  for line in "${lines[@]}"; do
    [ -n "$line" ] || continue
    if [ "$modern" -eq 1 ] && [[ "$line" == issued\ * ]]; then
      read -r marker uid kid stamp extra <<< "$line"
      if [[ ! "$uid" =~ ^[1-9][0-9]*$ || ! "$kid" =~ ^[1-9][0-9]*$ \
            || ! "$stamp" =~ ^${time_pattern}$ || -n "$extra" ]]; then
        echo "invalid issued key in $(pwd)/$JOURNAL" >&2
        return 1
      fi
      issued_time["$uid:$kid"]="$stamp"
      continue
    fi
    read -r uid baseline extra <<< "$line"
    record='[1-9][0-9]*'
    [ "$modern" -eq 0 ] || record+="@$time_pattern"
    if [[ ! "$uid" =~ ^[1-9][0-9]*$ || ! "$baseline" =~ ^(-|${record}(,${record})*)$ || -n "$extra" ]]; then
      echo "invalid journal line in $(pwd)/$JOURNAL" >&2
      return 1
    fi
    baselines+=("$line")
  done
  for line in "${baselines[@]}"; do
    read -r uid baseline <<< "$line"
    for id in ${KEY_IDS[$uid]:-}; do
      [ "${KEY_LIVE["$uid:$id"]}" -eq 1 ] || continue
      stamp="${KEY_TIME["$uid:$id"]}"
      if [ "$modern" -eq 0 ]; then
        [[ ",$baseline," != *",$id,"* ]] || continue
      else
        [[ ",$baseline," != *",$id@$stamp,"* ]] || continue
        known_baseline="${issued_time["$uid:$id"]:-$stamp}"
        if [[ ",$baseline," == *",$id@"* || "$known_baseline" != "$stamp" ]]; then
          failed+=("key ID $id: creation time changed")
          continue
        fi
      fi
      if [ "${FILE_ID[$uid]:-}" = "$id" ]; then
        kept=$((kept+1))
      elif [ "$unchanged" -eq 0 ] && [ "${FILE_ID[$uid]:-}" = "-" ]; then
        failed+=("key ID $id: cannot verify whether the key was delivered")
      elif HM preauthkeys expire --id "$id" >/dev/null 2>&1; then
        KEY_LIVE["$uid:$id"]=0
        attempted+=("$uid:$id")
      else
        failed+=("key ID $id")
      fi
    done
  done
  expired="${#attempted[@]}"
  unconfirmed="$(unconfirmed_expiries "${attempted[@]}")"
  for id in $unconfirmed; do
    expired=$((expired-1))
    failed+=("key ID $id")
  done
  echo "expired $expired undelivered key(s); $kept kept because the live key file holds them"
  if [ "${#failed[@]}" -gt 0 ]; then
    echo "FAILED to expire: ${failed[*]}" >&2
    return 1
  fi
}

if [ "$RETIRE" -eq 1 ]; then
  [ "$APPLY" -eq 0 ] && [ "$KEEP_VERIFIED" -eq 0 ] || { echo "$USAGE" >&2; exit 2; }
  hold_lock
  USERS_JSON="$(read_users)" || exit 1
  retire_listed "$ROSTER"
  exit "$?"
fi

# --- read the roster -------------------------------------------------------
# The same rules as read_canvas() in scripts/build_students_merged.py,
# LOGIN_PATTERN included.
ROSTER_LINES="$(python3 - "$ROSTER" <<'PY'
import csv, re, sys
LOGIN_PATTERN = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}')
with open(sys.argv[1], encoding='utf-8-sig', newline='') as handle:
    reader = csv.DictReader(handle)
    need = {'SIS User ID', 'SIS Login ID'}
    if not need <= set(reader.fieldnames or []):
        sys.exit(f"the roster has no {sorted(need - set(reader.fieldnames or []))} column")
    logins, dropped = [], 0
    for row in reader:
        uid = (row.get('SIS User ID') or '').strip()
        login = (row.get('SIS Login ID') or '').strip().lower()
        if not uid or not login:
            dropped += int(bool(uid or login))
            continue
        if not LOGIN_PATTERN.fullmatch(login):
            sys.exit(f"roster line {reader.line_num}: the SIS Login ID has a character a login cannot have")
        logins.append(login)
if len(logins) != len(set(logins)):
    sys.exit("the roster repeats a SIS Login ID")
print(dropped)
print('\n'.join(logins))
PY
)" || { echo "REFUSING: the roster cannot be read (above); nothing was changed." >&2; exit 1; }
DROPPED="${ROSTER_LINES%%$'\n'*}"
LOGINS=()
[ "$ROSTER_LINES" = "$DROPPED" ] || mapfile -t LOGINS <<< "${ROSTER_LINES#*$'\n'}"
echo "roster: ${#LOGINS[@]} students ($DROPPED row(s) without a SIS User ID dropped)"
[ "${#LOGINS[@]}" -gt 0 ] || { echo "roster produced no logins" >&2; exit 1; }

# A protected login on the roster would be issued a student key.
for protected in "$KEEP_USER" "${PROTECTED_STAFF[@]}"; do
  for login in "${LOGINS[@]}"; do
    if [ "$login" = "${protected,,}" ]; then
      echo "REFUSING: the roster lists the protected login '$protected' (HEADSCALE_KEEP_USER or HEADSCALE_STAFF); nothing was changed." >&2
      exit 1
    fi
  done
done

# Under the lock from here on when changing anything, so the users read below
# are the ones the changes act on.
[ "$APPLY" -eq 0 ] || hold_lock

# --- inspect what is there now --------------------------------------------
USERS_JSON="$(read_users)" || exit 1
KEEP_ID="$(echo "$USERS_JSON" | jq -r --arg n "$KEEP_USER" '.[] | select(.name==$n) | .id')"
if [ -z "$KEEP_ID" ] || [ "$KEEP_ID" = "null" ]; then
  echo "REFUSING: no user named '$KEEP_USER'. It owns persistent infrastructure." >&2
  echo "Check the name before running this, or the lab network goes down." >&2
  exit 1
fi
echo "protected: $KEEP_USER (id $KEEP_ID)"
printf 'protected staff: %s\n' "${PROTECTED_STAFF[*]}"

# Doomed = every user who is not protected and is not in the incoming roster.
#
# Excluding the roster makes this script safe to run twice.
# A partial first run can leave new students in Headscale.
# This filter keeps the second run from deleting those students and their keys.
ROSTER_JSON="$(printf '%s\n' "${LOGINS[@]}" | jq -R . | jq -s .)"
STAFF_JSON="$(printf '%s\n' "${PROTECTED_STAFF[@]}" | jq -R . | jq -s .)"
mapfile -t DOOMED < <(echo "$USERS_JSON" | jq -r \
  --arg n "$KEEP_USER" --argjson keep "$ROSTER_JSON" --argjson staff "$STAFF_JSON" \
  '.[] | select(.name != $n) | select([.name] | inside($keep) | not) | select([.name] | inside($staff) | not) | "\(.id)|\(.name)"')
echo "to remove: ${#DOOMED[@]} users (roster, $KEEP_USER, and staff are excluded)"

# Headscale 0.29 represents tagged nodes independently of user-owned nodes.
# Keep every tagged device by node ID, regardless of its registration owner.
NODE_ROWS="$(H nodes list -o json 2>/dev/null | python3 -c 'import json, sys
try:
    nodes = json.load(sys.stdin)
    if nodes is not None and not isinstance(nodes, list):
        raise ValueError
    seen = set()
    for node in nodes or []:
        nid, tags = node["id"], node.get("tags", [])
        if (type(nid) is not int or nid < 1 or nid in seen or not isinstance(tags, list)
                or any(not isinstance(tag, str) or not tag.startswith("tag:") for tag in tags)):
            raise ValueError
        seen.add(nid)
        if tags:
            print("tagged", nid)
        else:
            uid = node["user"]["id"]
            if type(uid) is not int or uid < 1:
                raise ValueError
            print(uid, nid)
except (ValueError, TypeError, AttributeError, KeyError):
    sys.exit("invalid Headscale node inventory")')" || exit 1
declare -A NODES_OF=()
TAGGED=()
while read -r owner nid; do
  case "$owner" in
    "") ;;
    tagged) TAGGED+=("$nid") ;;
    *) NODES_OF[$owner]+="$nid " ;;
  esac
done < <(printf '%s\n' "$NODE_ROWS")
printf 'tagged infrastructure nodes kept: %s\n' "${#TAGGED[@]}"
if [ "$VERBOSE" -eq 1 ] && [ "${#TAGGED[@]}" -gt 0 ]; then
  printf 'tagged infrastructure node IDs: %s\n' "${TAGGED[*]}"
fi

# The full plan, as a count and a SHA-256 of the sorted logins for each of
# removals and creations: the orchestrator compares both sets, not only their
# sizes, without either side printing a login.
{ printf '%s\n' "${LOGINS[@]}"; printf '\0'; printf '%s\n' "${DOOMED[@]#*|}"; printf '\0'; printf '%s' "$USERS_JSON"; } \
  | python3 -c 'import hashlib, json, sys
roster, doomed, users = sys.stdin.buffer.read().split(b"\0")
names = {user["name"] for user in json.loads(users or b"[]") or []}
def plan(logins):
    logins = sorted(logins)
    return "%d %s" % (len(logins), hashlib.sha256("".join(l + "\n" for l in logins).encode()).hexdigest())
roster = {line for line in roster.decode().split("\n") if line}
print("plan: remove " + plan({line for line in doomed.decode().split("\n") if line}))
print("plan: create " + plan(roster - names))' \
  || { echo "could not compute the plan" >&2; exit 1; }

if [ "$APPLY" -eq 0 ]; then
  echo
  echo "DRY RUN. Re-run with --apply to make these changes."
  if [ "$VERBOSE" -eq 1 ]; then
    [ "${#DOOMED[@]}" -eq 0 ] || printf '  remove user %s\n' "${DOOMED[@]#*|}"
    printf '  create or keep user %s\n' "${LOGINS[@]}"
  fi
  exit 0
fi

# --- stage the new key file ------------------------------------------------
refresh_keys && load_live_keys || exit 1
# A new 0600 file (mktemp creates it exclusively, whatever the umask) in this
# directory, made before anything is removed: if it cannot be made, nobody
# is removed. It replaces the live file by a rename only once every key is
# in it, so the live file is never truncated or written in place.
STAGED="$(mktemp "./.students_with_keys.XXXXXXXXXX")" \
  || { STAGED=""; echo "REFUSING: cannot create a private key file in $(pwd); nothing was changed." >&2; exit 1; }
STAGED_INDEX="$(mktemp "./.students_with_keys.XXXXXXXXXX")" \
  || { echo "REFUSING: cannot stage the key ID index; nothing was changed." >&2; exit 1; }

# --- the issuance journal --------------------------------------------------
# Keys an earlier run created and never delivered are expired before this
# run creates any: a rerun never leaves two undelivered keys live.
if [ -L "$JOURNAL" ] || { [ -e "$JOURNAL" ] && [ ! -f "$JOURNAL" ]; }; then
  echo "REFUSING: $(pwd)/$JOURNAL is not a regular file; nothing was changed." >&2
  exit 1
fi
if [ -s "$JOURNAL" ]; then
  echo "expiring the keys an earlier run created and never delivered:"
  if ! reconcile_journal; then
    echo "REFUSING: keys an earlier run created may still be live (above); nothing was changed. Fix the cause and re-run --apply." >&2
    exit 1
  fi
fi
fence
rm -f -- "$JOURNAL"
baseline_file="$(live_file_digest)" || exit 1
( umask 077 && set -C && printf 'version=2 %s\n' "$baseline_file" > "$JOURNAL" ) 2>/dev/null \
  || { echo "REFUSING: cannot create $(pwd)/$JOURNAL; nothing was changed." >&2; exit 1; }
fsync_path . || { echo "REFUSING: cannot sync the journal directory; no keys changed." >&2; exit 1; }

fail() {
  echo "FAILED: $*. The live $OUT is unchanged." >&2
  if [ -s "$JOURNAL" ]; then
    if reconcile_journal >&2; then
      rm -f -- "$JOURNAL"
      echo "The keys this run created were expired. Fix this and re-run --apply, which is safe to repeat." >&2
    else
      echo "Some keys this run created may still be live; $(pwd)/$JOURNAL lists their users and the next --apply expires them first." >&2
    fi
  else
    rm -f -- "$JOURNAL"
    echo "Fix this and re-run --apply, which is safe to repeat." >&2
  fi
  exit 1
}

who() {
  if [ "$VERBOSE" -eq 1 ]; then printf '%s' "$1"; else printf 'roster entry %s' "$2"; fi
}

# --- remove the previous term ---------------------------------------------
# Departing users must not enroll new devices, even if user deletion fails.
# Verify all their live keys have expired before removing any user or node.
departure_ids=()
for entry in "${DOOMED[@]}"; do
  id="${entry%%|*}"
  for kid in ${KEY_IDS[$id]:-}; do
    [ "${KEY_LIVE["$id:$kid"]}" -eq 1 ] || continue
    HM preauthkeys expire --id "$kid" >/dev/null 2>&1 \
      || echo "    could not expire pre-auth key ID $kid of user id $id" >&2
    departure_ids+=("$id:$kid")
  done
done
unconfirmed="$(unconfirmed_expiries "${departure_ids[@]}")"
if [ -n "$unconfirmed" ]; then
  echo "FAILED: could not verify expiry of departing key ID(s): ${unconfirmed//$'\n'/ }. No users removed; re-run --apply." >&2
  exit 1
fi

removed=0
for entry in "${DOOMED[@]}"; do
  id="${entry%%|*}"; name="${entry##*|}"
  label="user id $id"
  [ "$VERBOSE" -eq 0 ] || label="$name (id $id)"
  fence

  # Headscale refuses to destroy a user that still owns untagged nodes.
  read -r -a NODE_IDS <<< "${NODES_OF[$id]:-}"
  for nid in "${NODE_IDS[@]}"; do
    HM nodes delete --identifier "$nid" --force >/dev/null 2>&1 \
      || echo "    could not delete node $nid of $label" >&2
  done
  if HM users destroy --identifier "$id" --force >/dev/null 2>&1; then
    removed=$((removed+1))
    [ "$VERBOSE" -eq 0 ] || echo "  removed $label (${#NODE_IDS[@]} node(s))"
  else
    echo "FAILED to remove $label; the user's pre-auth keys are expired" >&2
  fi
done
echo "removed $removed of ${#DOOMED[@]} users"
if [ "$removed" -ne "${#DOOMED[@]}" ]; then
  echo "No new keys were issued and the key file is unchanged. Fix removal and re-run --apply." >&2
  exit 1
fi

# --- create the new term ---------------------------------------------------
created=0
entry=0
new_ids=()
declare -A EXISTING_USERS=()
keep_rows=()
if [ "$KEEP_VERIFIED" -eq 1 ]; then
  user_pairs="$(printf '%s' "$USERS_JSON" | python3 -c 'import json, sys
for user in json.load(sys.stdin):
    print(user["id"], user["name"])')" || fail "could not identify existing users"
  while read -r uid login; do
    EXISTING_USERS[$login]="$uid"
  done < <(printf '%s\n' "$user_pairs")
fi
for login in "${LOGINS[@]}"; do
  entry=$((entry+1))
  uid="${EXISTING_USERS[$login]:-}"
  if [ -n "$uid" ] && [ "${KEY_LIVE["$uid:${FILE_ID[$uid]:--}"]:-0}" -eq 1 ]; then
    keep_rows+=("$login")
    continue
  fi
  fence
  uid="$(HM users create "$login" --email "${login}@${EMAIL_DOMAIN}" -o json 2>/dev/null \
    | python3 -c 'import json, sys
try:
    row = json.load(sys.stdin)
    if row["name"] == sys.argv[1] and type(row["id"]) is int:
        print(row["id"])
except (ValueError, KeyError, TypeError):
    sys.exit(1)' "$login")"
  if [ -z "$uid" ] || [ "$uid" = "null" ]; then
    uid="$(read_users | jq -r --arg n "$login" '.[] | select(.name==$n) | .id')"
  fi
  if [[ ! "$uid" =~ ^[1-9][0-9]*$ ]]; then
    fail "could not create the user for $(who "$login" "$entry")"
  fi
  # The keys this user has now; any other key it has later was made here.
  baseline=""
  for kid in ${KEY_IDS[$uid]:-}; do
    baseline+="${baseline:+,}$kid@${KEY_TIME["$uid:$kid"]}"
  done
  printf '%s %s\n' "$uid" "${baseline:--}" >> "$JOURNAL" \
    || fail "could not record the user in $JOURNAL"
  fsync_path "$JOURNAL" || fail "could not sync the issuance journal"
  # The output can hold the new key: parse it, never print it.
  created_json="$(HM preauthkeys create --user "$uid" --reusable --expiration "$KEY_DAYS" -o json 2>/dev/null)" \
    || fail "could not create a pre-auth key for $(who "$login" "$entry")"
  issued="$(printf '%s' "$created_json" | python3 -c 'import hashlib, json, sys
try:
    row = json.load(sys.stdin)
    uid, kid, key = row["user"]["id"], row["id"], row["key"]
    if (type(uid) is not int or uid != int(sys.argv[1]) or type(kid) is not int or kid < 1
            or not isinstance(key, str) or not key or any(c.isspace() or c == "," for c in key)):
        raise ValueError
    stamp = row["created_at"]
    sec, nanos = stamp["seconds"], stamp.get("nanos", 0)
    if type(sec) is not int or type(nanos) is not int or not 0 <= nanos < 10**9:
        raise ValueError
    print(kid, "%d:%d" % (sec, nanos), hashlib.sha256(key.encode()).hexdigest(), key)
except (ValueError, KeyError, TypeError):
    sys.exit(1)' "$uid")" \
    || fail "could not read the new pre-auth key for $(who "$login" "$entry")"
  kid="${issued%% *}"
  issued="${issued#* }"
  key_time="${issued%% *}"
  issued="${issued#* }"
  digest="${issued%% *}"
  key="${issued#* }"
  printf 'issued %s %s %s\n' "$uid" "$kid" "$key_time" >> "$JOURNAL" \
    || fail "could not record the issued key in $JOURNAL"
  new_ids+=("$uid $kid $key_time $digest")
  printf '%s,%s@%s,%s\n' "$login" "$login" "$EMAIL_DOMAIN" "$key" >> "$STAGED" \
    || fail "could not write the key for $(who "$login" "$entry")"
  created=$((created+1))
done
if [ "${#keep_rows[@]}" -gt 0 ]; then
  printf '%s\n' "${keep_rows[@]}" | python3 -c "$INDEX_PY" keep "$OUT" "$INDEX" >> "$STAGED" \
    || fail "could not carry over the verified key rows"
fi
fsync_path "$STAGED" && fsync_path "$JOURNAL" || fail "could not sync the staged key file and journal"
printf '%s' "${new_ids[@]/%/$'\n'}" | python3 -c "$INDEX_PY" stage "$OUT" "$INDEX" "$STAGED_INDEX" \
  || fail "could not stage the key ID index"
fence
mv -f -- "$STAGED_INDEX" "$INDEX" || fail "could not move the key ID index into place"
STAGED_INDEX=""
fsync_path . || fail "could not sync the key ID index directory"
fence
mv -f -- "$STAGED" "$OUT" || fail "could not move the new key file into place"
STAGED=""
fsync_path . || { echo "Could not sync the key file directory; the issuance journal was kept." >&2; exit 1; }
# Every key is in the live file now, so none is undelivered.
rm -f -- "$JOURNAL"

echo
echo "created $created of ${#LOGINS[@]} students; keys in $(pwd)/$OUT"
echo "final user count: $(H users list -o json 2>/dev/null | jq 'length')"
echo "nodes remaining:  $(H nodes list -o json 2>/dev/null | jq 'length')"
