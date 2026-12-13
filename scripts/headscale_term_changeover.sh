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
# and "Points Possible" rows have no SIS User ID) is dropped. These are the
# rules scripts/build_students_merged.py applies, so both read the same
# students from the same file. A login that appears twice is refused.
#
# Output names counts, not logins. --verbose adds the logins.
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
# Every key it creates is first recorded by its server-side ID (never its
# value) in the owner-only journal .changeover-key-journal. A run that fails
# expires the keys it created; a run that died without doing so leaves them
# in the journal, and the next --apply expires them before it creates any.
#
# --retire reads "<user id> <key id>" lines instead of a roster and expires
# those keys: the orchestrator retires the keys that were active before a
# changeover once the portal holds the new ones. A key still in the live
# key file is never expired.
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

# Every call reads nothing from this script's stdin: `docker compose exec`
# would otherwise consume a loop's input.
H() { docker compose exec -T headscale headscale "$@" </dev/null; }

command -v jq >/dev/null || { echo "jq is required" >&2; exit 1; }
[ -f "$ROSTER" ] || { echo "no roster at $ROSTER" >&2; exit 1; }

# The value of the key with ID $1 in a `preauthkeys list -o json` on stdin,
# or nothing when that ID is not listed. Values travel on pipes only.
key_for_id() {
  python3 -c 'import json, sys
for key in json.load(sys.stdin) or []:
    if str(key.get("id")) == sys.argv[1]:
        print(key.get("key") or "")
        break' "$1"
}

# Every key value of a `preauthkeys list -o json` on stdin, one per line.
key_values() {
  python3 -c 'import json, sys
for key in json.load(sys.stdin) or []:
    if key.get("key"):
        print(key["key"])'
}

# The keys in the live key file, so that no step expires one of them.
declare -A LIVE_KEYS=()
load_live_keys() {
  local _login _email key
  LIVE_KEYS=()
  [ -f "$OUT" ] || return 0
  while IFS=, read -r _login _email key; do
    key="${key%$'\r'}"
    [ -z "$key" ] || LIVE_KEYS["$key"]=1
  done < "$OUT"
}

# Expire the key with server ID $2 of user ID $1, unless it is in the live
# key file. Prints expired, gone or kept; fails when the expiry fails.
expire_key_id() {
  local uid="$1" kid="$2" listing key
  listing="$(H preauthkeys list -u "$uid" -o json 2>/dev/null)" || return 1
  key="$(printf '%s' "$listing" | key_for_id "$kid")" || return 1
  if [ -z "$key" ]; then
    echo gone
  elif [ -n "${LIVE_KEYS[$key]:-}" ]; then
    echo kept
  else
    H preauthkeys expire -u "$uid" "$key" >/dev/null 2>&1 || return 1
    echo expired
  fi
}

# Expire every key listed in "<user id> <key id>" lines of file $1. Counts
# go to stdout; a key that could not be expired is named by ID and fails.
expire_listed() {
  local file="$1" line uid kid outcome expired=0 gone=0 kept=0
  local -a lines failed=()
  mapfile -t lines < "$file"
  load_live_keys
  for line in "${lines[@]}"; do
    [ -n "$line" ] || continue
    read -r uid kid <<< "$line"
    if [[ ! "$uid" =~ ^[0-9]+$ || ! "$kid" =~ ^[0-9]+$ ]]; then
      echo "invalid key ID line: $line" >&2
      return 1
    fi
    if outcome="$(expire_key_id "$uid" "$kid")"; then
      case "$outcome" in
        expired) expired=$((expired+1)) ;;
        gone) gone=$((gone+1)) ;;
        kept) kept=$((kept+1)) ;;
      esac
    else
      failed+=("$kid")
    fi
  done
  echo "expired $expired key(s); $gone no longer listed; $kept left active because the live key file holds them"
  if [ "${#failed[@]}" -gt 0 ]; then
    echo "FAILED to expire key ID(s): ${failed[*]}" >&2
    return 1
  fi
}

if [ "$RETIRE" -eq 1 ]; then
  [ "$APPLY" -eq 0 ] || { echo "$USAGE" >&2; exit 2; }
  expire_listed "$ROSTER" || exit 1
  exit 0
fi

# --- read the roster -------------------------------------------------------
# The same rules as read_canvas() in scripts/build_students_merged.py.
ROSTER_LINES="$(python3 - "$ROSTER" <<'PY'
import csv, sys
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
[ "${#LOGINS[@]}" -eq 1 ] && [ -z "${LOGINS[0]}" ] && LOGINS=()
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
  || { echo "REFUSING: cannot create a private key file in $(pwd); nothing was changed." >&2; exit 1; }
trap 'rm -f -- "$STAGED"' EXIT

# --- the issuance journal --------------------------------------------------
# Keys an earlier run created and never delivered are expired before this
# run creates any: a rerun never leaves two undelivered keys live.
if [ -L "$JOURNAL" ] || { [ -e "$JOURNAL" ] && [ ! -f "$JOURNAL" ]; }; then
  echo "REFUSING: $(pwd)/$JOURNAL is not a regular file; nothing was changed." >&2
  exit 1
fi
if [ -s "$JOURNAL" ]; then
  echo "expiring the keys an earlier run created and never delivered:"
  if ! expire_listed "$JOURNAL"; then
    echo "REFUSING: keys an earlier run created are still live (IDs above); nothing was changed. Fix the cause and re-run --apply." >&2
    exit 1
  fi
fi
rm -f -- "$JOURNAL"
( umask 077 && set -C && : > "$JOURNAL" ) 2>/dev/null \
  || { echo "REFUSING: cannot create $(pwd)/$JOURNAL; nothing was changed." >&2; exit 1; }

fail() {
  echo "FAILED: $*. The live $OUT is unchanged." >&2
  if [ -s "$JOURNAL" ]; then
    if expire_listed "$JOURNAL" >&2; then
      rm -f -- "$JOURNAL"
      echo "The keys this run created were expired. Fix this and re-run --apply, which is safe to repeat." >&2
    else
      echo "Some keys this run created are still live; $(pwd)/$JOURNAL lists them by ID and the next --apply expires them first." >&2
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

  mapfile -t NODE_IDS < <(H nodes list -o json 2>/dev/null \
                          | jq -r --arg u "$name" '.[] | select(.user.name==$u) | .id')
  for nid in "${NODE_IDS[@]}"; do
    [ -n "$nid" ] || continue
    H nodes delete --identifier "$nid" --force >/dev/null 2>&1 \
      || echo "    could not delete node $nid of $label"
  done

  if H users destroy --identifier "$id" --force >/dev/null 2>&1; then
    removed=$((removed+1))
    [ "$VERBOSE" -eq 0 ] || echo "  removed $label (${#NODE_IDS[@]} node(s))"
  else
    # The user stays, so its keys would stay valid: expire them.
    echo "  FAILED to remove $label; expiring its pre-auth keys"
    mapfile -t OLD_KEYS < <(H preauthkeys list -u "$id" -o json 2>/dev/null | key_values)
    for key in "${OLD_KEYS[@]}"; do
      H preauthkeys expire -u "$id" "$key" >/dev/null 2>&1 \
        || echo "    could not expire a pre-auth key of $label"
    done
  fi
done
echo "removed $removed of ${#DOOMED[@]} users"

# --- create the new term ---------------------------------------------------
created=0
entry=0
for login in "${LOGINS[@]}"; do
  entry=$((entry+1))
  uid="$(H users create "$login" --email "${login}@${EMAIL_DOMAIN}" -o json 2>/dev/null | jq -r '.id')"
  if [ -z "$uid" ] || [ "$uid" = "null" ]; then
    uid="$(H users list -o json 2>/dev/null | jq -r --arg n "$login" '.[] | select(.name==$n) | .id')"
  fi
  if [ -z "$uid" ] || [ "$uid" = "null" ]; then
    fail "could not create the user for $(who "$login" "$entry")"
  fi
  # The output can hold the new key: parse it, never print it.
  created_json="$(H preauthkeys create --user "$uid" --reusable --expiration "$KEY_DAYS" -o json 2>/dev/null)" \
    || fail "could not create a pre-auth key for $(who "$login" "$entry")"
  parsed="$(printf '%s' "$created_json" | python3 -c 'import json, sys
try:
    key = json.load(sys.stdin)
    key_id, value = str(key["id"]), key["key"]
except (ValueError, KeyError, TypeError):
    sys.exit(1)
if not key_id.isdigit() or not value or any(c in value for c in ",\r\n"):
    sys.exit(1)
print(key_id)
print(value)')" \
    || fail "could not read the new pre-auth key for $(who "$login" "$entry")"
  key_id="${parsed%%$'\n'*}"
  key="${parsed#*$'\n'}"
  printf '%s %s\n' "$uid" "$key_id" >> "$JOURNAL" \
    || fail "could not record a new key ID in $JOURNAL"
  printf '%s,%s@%s,%s\n' "$login" "$login" "$EMAIL_DOMAIN" "$key" >> "$STAGED" \
    || fail "could not write the key for $(who "$login" "$entry")"
  created=$((created+1))
done
mv -f -- "$STAGED" "$OUT" || fail "could not move the new key file into place"
trap - EXIT
# Every key is in the live file now, so none is undelivered.
rm -f -- "$JOURNAL"

echo
echo "created $created of ${#LOGINS[@]} students; keys in $(pwd)/$OUT"
echo "final user count: $(H users list -o json 2>/dev/null | jq 'length')"
echo "nodes remaining:  $(H nodes list -o json 2>/dev/null | jq 'length')"
