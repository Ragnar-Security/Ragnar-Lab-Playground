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
#   The user named in HEADSCALE_KEEP_USER owns persistent infrastructure.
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
# Headscale 0.27's `preauthkeys expire` takes the key itself as an argument
# (expiry by ID arrived in 0.28), so the key being expired is on that one
# command line, inside the container, for the length of the call. The key
# is already superseded by then. It never appears in this script's output.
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
VERBOSE=0
for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=1 ;;
    --retire) RETIRE=1 ;;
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
OUT="students_with_keys.csv"
JOURNAL=".changeover-key-journal"
LOCK=".rotate.lock"
STAGED=""
OWN_LOCK=0

# Every call reads nothing from this script's stdin: `docker compose exec`
# would otherwise consume a loop's input.
H() { docker compose exec -T headscale headscale "$@" </dev/null; }

command -v jq >/dev/null || { echo "jq is required" >&2; exit 1; }
[ -f "$ROSTER" ] || { echo "no roster at $ROSTER" >&2; exit 1; }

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
# One reader for `preauthkeys list -o json` on stdin. A key counts as live
# while Headscale still accepts it: not expired, and reusable or unused.
#   ids               the IDs of every key, comma-separated, or "-"
#   new <ids>         "<id> <key>" of each live key whose ID is not in <ids>
#   live              each live key's value
#   value <id>        "<live|expired> <key>" of the key with that ID
# Anything but a JSON list of keys (or null) fails.
KEYS_PY='import json, sys, time
from datetime import datetime
def epoch(value):
    if value is None:
        return None
    if isinstance(value, dict):
        return int(value.get("seconds", 0))
    text = str(value).replace("Z", "+00:00")
    if "." in text:
        head, _, tail = text.partition(".")
        digits = "".join(c for c in tail if c.isdigit())
        text = head + "." + digits[:6] + tail[len(digits):]
    return int(datetime.fromisoformat(text).timestamp())
try:
    keys = json.load(sys.stdin)
    keys = [] if keys is None else keys
    if not isinstance(keys, list) or not all(isinstance(k, dict) and isinstance(k.get("id"), int)
                                             and isinstance(k.get("key"), str) and k["key"]
                                             for k in keys):
        raise ValueError
    now = time.time()
    def live(k):
        expiry = epoch(k.get("expiration"))
        return (k.get("reusable") or not k.get("used")) and (expiry is None or expiry > now)
    mode = sys.argv[1]
    if mode == "ids":
        print(",".join(str(k["id"]) for k in keys) or "-")
    elif mode == "new":
        known = set(sys.argv[2].split(","))
        for k in keys:
            if str(k["id"]) not in known and live(k):
                print("%d %s" % (k["id"], k["key"]))
    elif mode == "live":
        for k in keys:
            if live(k):
                print(k["key"])
    elif mode == "value":
        for k in keys:
            if str(k["id"]) == sys.argv[2]:
                print(("live " if live(k) else "expired ") + k["key"])
except (ValueError, TypeError, AttributeError, KeyError):
    sys.exit(1)'

keys_of() { H preauthkeys list -u "$1" -o json 2>/dev/null | python3 -c "$KEYS_PY" "${@:2}"; }

# keys_of into the array named $1 (no empty lines); fails when keys_of does.
# Values go through a pipe, never a here-string (older bash writes those to
# a temporary file).
keys_into() {
  local -n into="$1"
  local listed
  listed="$(keys_of "${@:2}")" || return 1
  into=()
  [ -z "$listed" ] || mapfile -t into < <(printf '%s\n' "$listed")
}

# The live key file, read strictly: absent means no keys; a link, a
# directory, an unreadable file or a line that is not login,email,key
# stops the caller.
LIVE_FILE_PY='import os, stat, sys
path = sys.argv[1]
try:
    info = os.lstat(path)
except FileNotFoundError:
    sys.exit(0)
if not stat.S_ISREG(info.st_mode):
    sys.exit(1)
try:
    lines = open(path, encoding="utf-8", newline="").read().splitlines()
except (OSError, UnicodeDecodeError):
    sys.exit(1)
for line in lines:
    if not line.strip():
        continue
    parts = line.split(",")
    if len(parts) != 3 or not parts[0].strip() or not parts[2].strip():
        sys.exit(1)
    print(parts[2].strip())'

declare -A LIVE_KEYS=()
load_live_keys() {
  local values key
  values="$(python3 -c "$LIVE_FILE_PY" "$OUT")" || {
    echo "cannot read $(pwd)/$OUT as a key file (login,email,key lines); stopping" >&2
    return 1
  }
  LIVE_KEYS=()
  while IFS= read -r key; do
    [ -z "$key" ] || LIVE_KEYS["$key"]=1
  done < <(printf '%s\n' "$values")
}

# Expire the key with server ID $2 of user ID $1, only once that user's key in
# the live key file is one Headscale accepts, and never a key the live file
# holds. Prints expired, gone or kept; fails otherwise.
retire_key_id() {
  local uid="$1" kid="$2" found state key value replaced=0
  local -a live=()
  keys_into live "$uid" live || return 1
  for value in "${live[@]}"; do
    [ -z "${LIVE_KEYS[$value]:-}" ] || replaced=1
  done
  [ "$replaced" -eq 1 ] || { echo "no live replacement" >&2; return 1; }
  found="$(keys_of "$uid" value "$kid")" || return 1
  if [ -z "$found" ]; then
    echo gone
    return 0
  fi
  state="${found%% *}"
  key="${found#* }"
  if [ -n "${LIVE_KEYS[$key]:-}" ]; then
    echo kept
  elif [ "$state" = expired ]; then
    echo gone
  else
    HM preauthkeys expire -u "$uid" "$key" >/dev/null 2>&1 || return 1
    echo expired
  fi
}

# Expire the keys listed as "<user id> <key id>" lines in file $1. Counts go
# to stdout; a key that could not be expired is named by ID and fails.
retire_listed() {
  local file="$1" line uid kid outcome expired=0 gone=0 kept=0
  local -a lines failed=()
  mapfile -t lines < "$file"
  load_live_keys || return 1
  for line in "${lines[@]}"; do
    [ -n "$line" ] || continue
    fence
    read -r uid kid <<< "$line"
    if [[ ! "$uid" =~ ^[0-9]+$ || ! "$kid" =~ ^[0-9]+$ ]]; then
      echo "invalid key ID line" >&2
      return 1
    fi
    if outcome="$(retire_key_id "$uid" "$kid")"; then
      case "$outcome" in
        expired) expired=$((expired+1)) ;;
        gone) gone=$((gone+1)) ;;
        kept) kept=$((kept+1)) ;;
      esac
    else
      failed+=("$kid")
    fi
  done
  echo "expired $expired key(s); $gone no longer live; $kept left active because the live key file holds them"
  if [ "${#failed[@]}" -gt 0 ]; then
    echo "FAILED to expire key ID(s): ${failed[*]} (an expiry failed, or the user's key in the live key file is not one Headscale accepts)" >&2
    return 1
  fi
}

# Expire every key the journal shows a run created: each live key of a
# journaled user whose ID is not among that user's keys before the run,
# unless the live key file holds it (it was delivered).
reconcile_journal() {
  local line uid baseline id key expired=0 kept=0
  local -a lines made failed=()
  mapfile -t lines < "$JOURNAL"
  load_live_keys || return 1
  for line in "${lines[@]}"; do
    [ -n "$line" ] || continue
    read -r uid baseline <<< "$line"
    if [[ ! "$uid" =~ ^[0-9]+$ || ! "$baseline" =~ ^(-|[0-9]+(,[0-9]+)*)$ ]]; then
      echo "invalid journal line in $(pwd)/$JOURNAL" >&2
      return 1
    fi
    if ! keys_into made "$uid" new "$baseline"; then
      failed+=("user $uid")
      continue
    fi
    for entry in "${made[@]}"; do
      [ -n "$entry" ] || continue
      id="${entry%% *}"
      key="${entry#* }"
      if [ -n "${LIVE_KEYS[$key]:-}" ]; then
        kept=$((kept+1))
      elif HM preauthkeys expire -u "$uid" "$key" >/dev/null 2>&1; then
        expired=$((expired+1))
      else
        failed+=("key ID $id")
      fi
    done
  done
  echo "expired $expired undelivered key(s); $kept kept because the live key file holds them"
  if [ "${#failed[@]}" -gt 0 ]; then
    echo "FAILED to expire: ${failed[*]}" >&2
    return 1
  fi
}

if [ "$RETIRE" -eq 1 ]; then
  [ "$APPLY" -eq 0 ] || { echo "$USAGE" >&2; exit 2; }
  hold_lock
  retire_listed "$ROSTER" || exit 1
  exit 0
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
USERS_JSON="$(H users list -o json 2>/dev/null)"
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
# A new 0600 file (mktemp creates it exclusively, whatever the umask) in this
# directory, made before anything is removed: if it cannot be made, nobody
# is removed. It replaces the live file by a rename only once every key is
# in it, so the live file is never truncated or written in place.
STAGED="$(mktemp "./.students_with_keys.XXXXXXXXXX")" \
  || { STAGED=""; echo "REFUSING: cannot create a private key file in $(pwd); nothing was changed." >&2; exit 1; }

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
( umask 077 && set -C && : > "$JOURNAL" ) 2>/dev/null \
  || { echo "REFUSING: cannot create $(pwd)/$JOURNAL; nothing was changed." >&2; exit 1; }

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
# headscale refuses to destroy a user that still owns nodes:
#   Cannot destroy user: user not empty: node(s) found
# So the nodes go first. This is wanted anyway: last term's laptops should
# not linger in the tailnet. Without this step only the
# users that already have no nodes are removed and everyone else survives.
removed=0
for entry in "${DOOMED[@]}"; do
  id="${entry%%|*}"; name="${entry##*|}"
  label="user id $id"
  [ "$VERBOSE" -eq 0 ] || label="$name (id $id)"
  fence

  mapfile -t NODE_IDS < <(H nodes list -o json 2>/dev/null \
                          | jq -r --arg u "$name" '.[] | select(.user.name==$u) | .id')
  for nid in "${NODE_IDS[@]}"; do
    [ -n "$nid" ] || continue
    HM nodes delete --identifier "$nid" --force >/dev/null 2>&1 \
      || echo "    could not delete node $nid of $label"
  done

  if HM users destroy --identifier "$id" --force >/dev/null 2>&1; then
    removed=$((removed+1))
    [ "$VERBOSE" -eq 0 ] || echo "  removed $label (${#NODE_IDS[@]} node(s))"
  else
    # The user stays, so its keys would stay valid: expire them, except one
    # the live key file holds.
    echo "  FAILED to remove $label; expiring its pre-auth keys"
    load_live_keys || fail "the live key file cannot be read"
    OLD_KEYS=()
    keys_into OLD_KEYS "$id" new - || echo "    could not list the pre-auth keys of $label"
    for old in "${OLD_KEYS[@]}"; do
      key="${old#* }"
      [ -z "${LIVE_KEYS[$key]:-}" ] || continue
      HM preauthkeys expire -u "$id" "$key" >/dev/null 2>&1 \
        || echo "    could not expire pre-auth key ID ${old%% *} of $label"
    done
  fi
done
echo "removed $removed of ${#DOOMED[@]} users"

# --- create the new term ---------------------------------------------------
created=0
entry=0
for login in "${LOGINS[@]}"; do
  entry=$((entry+1))
  fence
  uid="$(HM users create "$login" --email "${login}@${EMAIL_DOMAIN}" -o json 2>/dev/null | jq -r '.id')"
  if [ -z "$uid" ] || [ "$uid" = "null" ]; then
    uid="$(H users list -o json 2>/dev/null | jq -r --arg n "$login" '.[] | select(.name==$n) | .id')"
  fi
  if [ -z "$uid" ] || [ "$uid" = "null" ] || [[ ! "$uid" =~ ^[0-9]+$ ]]; then
    fail "could not create the user for $(who "$login" "$entry")"
  fi
  # The keys this user has now; any other key it has later was made here.
  baseline="$(keys_of "$uid" ids)" \
    || fail "could not list the pre-auth keys of $(who "$login" "$entry")"
  printf '%s %s\n' "$uid" "$baseline" >> "$JOURNAL" \
    || fail "could not record the user in $JOURNAL"
  # The output can hold the new key: parse it, never print it.
  created_json="$(HM preauthkeys create --user "$uid" --reusable --expiration "$KEY_DAYS" -o json 2>/dev/null)" \
    || fail "could not create a pre-auth key for $(who "$login" "$entry")"
  key="$(printf '%s' "$created_json" | python3 -c 'import json, sys
try:
    value = json.load(sys.stdin)["key"]
except (ValueError, KeyError, TypeError):
    sys.exit(1)
if not isinstance(value, str) or not value or any(c in value for c in ",\r\n"):
    sys.exit(1)
print(value)')" \
    || fail "could not read the new pre-auth key for $(who "$login" "$entry")"
  printf '%s,%s@%s,%s\n' "$login" "$login" "$EMAIL_DOMAIN" "$key" >> "$STAGED" \
    || fail "could not write the key for $(who "$login" "$entry")"
  created=$((created+1))
done
fence
mv -f -- "$STAGED" "$OUT" || fail "could not move the new key file into place"
STAGED=""
# Every key is in the live file now, so none is undelivered.
rm -f -- "$JOURNAL"

echo
echo "created $created of ${#LOGINS[@]} students; keys in $(pwd)/$OUT"
echo "final user count: $(H users list -o json 2>/dev/null | jq 'length')"
echo "nodes remaining:  $(H nodes list -o json 2>/dev/null | jq 'length')"
