#!/usr/bin/env bash
# The jumpbox peer check, shared by apply_headscale_policy.sh (after every
# policy reload, and its --preflight) and headscale_peer_watchdog.sh.
#
# Headscale v0.27.1 has left the jumpbox, the subnet router for every Proxmox
# lab, with no peers: once after a policy reload and once after the jumpbox's
# Tailscale reconnected. Its packet filter still held every student's rules,
# yet no student reached any lab until Headscale was restarted.
#
# Source it; it defines functions and makes every file the caller writes
# owner-only (umask 077). The caller sets SSH_OPTIONS, PYTHON,
# POLICY_TOOL (scripts/headscale_policy.py), TMP_DIR, PORTAL_HOST,
# PORTAL_APP_CONTAINER, HEADSCALE_HOST, HEADSCALE_DIR, JUMPBOX_PEER_WAIT and,
# on a Proxmox site, JUMPBOX_SSH and optionally JUMPBOX_TAILNET_STAFF_IPS,
# PEERS_VERBOSE (1 names missing devices, 0 counts them), PEERS_VERBOSE_HINT
# (how to name them), and defines die().

# The node list, the roster export and the jumpbox's status name every
# student and device.
umask 077

fetch_slots() {
    ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" \
        "docker exec '$PORTAL_APP_CONTAINER' python scripts/export_network_slots.py"
}

# Prints 1 when the export enables the proxmox backend, else 0. Validates the
# export's config the same way the render does (an empty list is refused).
proxmox_enabled() {
    "$PYTHON" -c 'import json, sys
sys.path.insert(0, sys.argv[2])
import headscale_policy
slots = json.load(open(sys.argv[1]))
print(int(headscale_policy.policy_inputs(slots)[0].proxmox_enabled))' "$1" "$(dirname "$POLICY_TOOL")"
}

# Only the node fields the checks read (scripts/headscale_policy.py) survive
# the pipe: a node object can carry its pre-auth key and machine keys, and
# none of that is ever written to a file.
NODE_FIELDS_PY='import json, sys
nodes = json.load(sys.stdin)
if not isinstance(nodes, list) or not all(isinstance(n, dict) for n in nodes):
    sys.exit("the Headscale node list is not a JSON list of nodes")
keep = ("name", "given_name", "ip_addresses", "expiry")
json.dump([dict({k: n[k] for k in keep if k in n},
                user={"name": (n.get("user") or {}).get("name")}) for n in nodes], sys.stdout)
print()'

# Prints Headscale's nodes, reduced to the fields the checks use.
fetch_nodes() {
    ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" \
        "cd '$HEADSCALE_DIR' && docker compose exec -T headscale headscale nodes list -o json" \
        | "$PYTHON" -c "$NODE_FIELDS_PY"
}

restart_headscale() {
    ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" "cd '$HEADSCALE_DIR' &&
        docker compose restart headscale >/dev/null &&
        for attempt in \$(seq 1 30); do
            docker compose exec -T headscale headscale policy get >/dev/null 2>&1 && exit 0
            sleep 1
        done
        exit 1" || die "Headscale did not come back after the restart."
}

# Writes the jumpbox's `tailscale status --json` to $TMP_DIR/jumpbox-status.json.
read_jumpbox_status() {
    ssh "${SSH_OPTIONS[@]}" "$JUMPBOX_SSH" "tailscale status --json" > "$TMP_DIR/jumpbox-status.json" \
        || die "Could not read tailscale status on the jumpbox ($JUMPBOX_SSH). Check that SSH to it works (BatchMode, host key, key) and that this account can run 'tailscale status --json' there."
}

# Prints the BackendState of the last status read_jumpbox_status wrote.
jumpbox_backend_state() {
    "$PYTHON" -c 'import json, sys
print(json.load(open(sys.argv[1])).get("BackendState") or "unknown")' "$TMP_DIR/jumpbox-status.json" \
        || die "The jumpbox's tailscale status is not JSON."
}

# Prints the roster devices, and the JUMPBOX_TAILNET_STAFF_IPS nodes (the
# portal host's KOTH probes), the jumpbox does not list as peers, one per line.
# Needs $TMP_DIR/nodes.json (fetch_nodes) and $TMP_DIR/slots.json (fetch_slots).
missing_peers() {
    read_jumpbox_status
    "$PYTHON" "$POLICY_TOOL" missing-peers "$TMP_DIR/nodes.json" "$TMP_DIR/slots.json" \
        "$TMP_DIR/jumpbox-status.json" --staff-ips "${JUMPBOX_TAILNET_STAFF_IPS:-}" \
        || die "Could not compare the jumpbox's peers with Headscale's nodes."
}

# Whether the peer check also covers JUMPBOX_TAILNET_STAFF_IPS nodes.
has_staff_peers() {
    local staff="${JUMPBOX_TAILNET_STAFF_IPS:-}"
    [[ -n "${staff//[[:space:],]/}" ]]
}

# Prints the devices of the last wait_for_peers, one per line, for a log:
# with PEERS_VERBOSE=1 each device and its login, else only how many there
# are (each device names a roster login or a staff member). Every
# JUMPBOX_TAILNET_STAFF_IPS address no node holds is printed either way: it
# is the site's own setting and names no one.
describe_missing() {
    local line devices=0
    while IFS= read -r line; do
        case "$line" in
            "") ;;
            "JUMPBOX_TAILNET_STAFF_IPS "*) printf '%s\n' "$line" ;;
            *) devices=$((devices + 1))
               if ((PEERS_VERBOSE)); then printf '%s\n' "$line"; fi ;;
        esac
    done <<< "$missing"
    if ((devices && !PEERS_VERBOSE)); then
        printf '%s device(s) (%s to name them)\n' "$devices" "$PEERS_VERBOSE_HINT"
    fi
}

# describe_missing on one line, for an error message.
missing_line() {
    local text
    text="$(describe_missing)"
    printf '%s' "${text//$'\n'/; }"
}

# The operator already reaches both hosts over SSH. The portal itself never
# opens a connection to the jumpbox or receives credentials for it.
portal_protection() {
    ssh "${SSH_OPTIONS[@]}" -o ServerAliveInterval=5 -o ServerAliveCountMax=2 "$PORTAL_HOST" \
        "docker exec -i '$PORTAL_APP_CONTAINER' python scripts/record_protected_vlans.py${1:+ $1}"
}

JUMPBOX_PROTECTION_READER=/usr/libexec/jumpbox-protection-state

jumpbox_access_check() {
    "$PYTHON" "$POLICY_TOOL" jumpbox-check "$1" "$TMP_DIR/nodes.json" \
        "$TMP_DIR/slots.json" "$2"
}

# Keep the observation and its original revision/time together. A failed
# transport is represented by null, not by a successful empty table.
protection_observation() {
    "$PYTHON" -c 'import json, sys
def read(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)
data = read(sys.argv[1])
try:
    data["live"] = read(sys.argv[2])
except (OSError, ValueError):
    data["live"] = None
if len(sys.argv) == 5:
    if data["revision"] != sys.argv[4] or data["status"] != "applying":
        sys.exit("protection apply was interrupted or superseded")
    data.update(read(sys.argv[3]))
elif len(sys.argv) == 4 and isinstance(data["live"], dict):
    if isinstance(data["live"].get("listeners"), str):
        data["jumpbox_check_passed"] = sys.argv[3] == "0"
print(json.dumps(data))' "$@"
}

# Polls for up to JUMPBOX_PEER_WAIT seconds; leaves the last result in $missing.
wait_for_peers() {
    local deadline=$((SECONDS + JUMPBOX_PEER_WAIT))
    while :; do
        missing="$(missing_peers)" || exit 1
        [[ -z "$missing" ]] && return 0
        ((SECONDS < deadline)) || return 1
        sleep 3
    done
}
