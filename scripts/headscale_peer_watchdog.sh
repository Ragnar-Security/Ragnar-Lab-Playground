#!/usr/bin/env bash
# Keep the jumpbox from staying peerless: Headscale v0.27.1 can leave the
# jumpbox, the subnet router for every Proxmox lab, with no peers after a
# policy reload or after the jumpbox's Tailscale reconnects, and then no student
# reaches any lab until Headscale restarts.
#
# Usage: scripts/headscale_peer_watchdog.sh
#
# Checks the jumpbox protection read-back to renew the portal's deploy gate,
# runs the peer check from apply_headscale_policy.sh, and never writes or
# reloads the policy:
#   - every roster device, and every node holding a JUMPBOX_TAILNET_STAFF_IPS
#     address (the portal host's KOTH probes), is a jumpbox peer: log "ok",
#     exit 0;
#   - the jumpbox's Tailscale is not Running: log it, exit 1, no restart (a
#     Headscale restart cannot fix the jumpbox);
#   - devices are missing: restart Headscale once, check again, exit 0 if they
#     are back. At most one restart per HEADSCALE_WATCHDOG_MIN_RESTART_INTERVAL
#     seconds (default 1800): within it, a still-missing device only logs and
#     exits 1, so a fault Headscale cannot fix never becomes a restart loop. A
#     healthy run ends the interval, so a new fault after a recovery is repaired
#     at once.
# A portal without the proxmox backend has no jumpbox: the check is skipped.
#
# Settings come from scripts/site.env, as for apply_headscale_policy.sh:
# PORTAL_HOST, PORTAL_APP_CONTAINER, HEADSCALE_HOST, HEADSCALE_DIR, JUMPBOX_SSH,
# JUMPBOX_PEER_WAIT (default 60), JUMPBOX_TAILNET_STAFF_IPS, and optionally
# HEADSCALE_WATCHDOG_STATE (the
# file holding the last restart time, default
# ${XDG_STATE_HOME:-~/.local/state}/headscale-peer-watchdog/last-restart) and
# HEADSCALE_WATCHDOG_VERBOSE (default 0: a missing device is counted; 1 names
# each device and its login in the journal).
# Run it from a systemd timer every 5 minutes (docs/JUMPBOX.md, "Headscale peer
# watchdog"); every line it prints goes to the journal.
set -euo pipefail
# The roster export, node list and jumpbox status name every student: owner-only.
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
source "$SCRIPT_DIR/site_env.sh"
source "$SCRIPT_DIR/headscale_peers.sh"

SITE_ENV_FILE="${SITE_ENV_FILE:-$SCRIPT_DIR/site.env}"
load_site_env "$SITE_ENV_FILE" \
    PORTAL_HOST PORTAL_APP_CONTAINER HEADSCALE_HOST HEADSCALE_DIR JUMPBOX_SSH JUMPBOX_PEER_WAIT \
    JUMPBOX_TAILNET_STAFF_IPS HEADSCALE_WATCHDOG_STATE HEADSCALE_WATCHDOG_MIN_RESTART_INTERVAL \
    HEADSCALE_WATCHDOG_VERBOSE
for name in PORTAL_HOST PORTAL_APP_CONTAINER HEADSCALE_HOST HEADSCALE_DIR; do
    require_site_var "$name"
done
JUMPBOX_PEER_WAIT="${JUMPBOX_PEER_WAIT:-60}"
MIN_INTERVAL="${HEADSCALE_WATCHDOG_MIN_RESTART_INTERVAL:-1800}"
STATE_FILE="${HEADSCALE_WATCHDOG_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/headscale-peer-watchdog/last-restart}"
for name in JUMPBOX_PEER_WAIT MIN_INTERVAL; do
    [[ "${!name}" =~ ^[0-9]+$ ]] || { printf 'ERROR: %s must be a number of seconds\n' "$name" >&2; exit 1; }
done
PEERS_VERBOSE="${HEADSCALE_WATCHDOG_VERBOSE:-0}"
[[ "$PEERS_VERBOSE" =~ ^[01]$ ]] \
    || { printf 'ERROR: HEADSCALE_WATCHDOG_VERBOSE must be 0 or 1\n' >&2; exit 1; }
PEERS_VERBOSE_HINT="HEADSCALE_WATCHDOG_VERBOSE=1 in scripts/site.env"
for name in PORTAL_APP_CONTAINER HEADSCALE_DIR; do
    [[ "${!name}" != *"'"* ]] || { printf "ERROR: %s must not contain an apostrophe\n" "$name" >&2; exit 1; }
done
SSH_OPTIONS=(-o BatchMode=yes -o ConnectTimeout=10)
if command -v python3 >/dev/null 2>&1; then
    PYTHON="$(command -v python3)"
elif [[ -x "$REPO_ROOT/.venv/Scripts/python.exe" ]]; then
    PYTHON="$REPO_ROOT/.venv/Scripts/python.exe"
else
    PYTHON="$(command -v python || true)"
fi
POLICY_TOOL="$SCRIPT_DIR/headscale_policy.py"
TMP_DIR=""

log() { printf 'headscale-peer-watchdog: %s\n' "$*"; }
die() {
    printf 'headscale-peer-watchdog: ERROR: %s\n' "$*" >&2
    exit 1
}
cleanup() {
    if [[ -n "$TMP_DIR" && -d "$TMP_DIR" ]]; then
        rm -rf -- "$TMP_DIR"
    fi
}
trap cleanup EXIT

[[ -x "$PYTHON" ]] || die "Python not found: $PYTHON"
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/headscale-peer-watchdog.XXXXXX")"
chmod 700 "$TMP_DIR"

fetch_slots > "$TMP_DIR/slots.json" || die "Could not export network slots from the portal."
proxmox="$(proxmox_enabled "$TMP_DIR/slots.json")" || die "Could not read the enabled backends from the portal's export."
if ((proxmox == 0)); then
    log "skipped: proxmox backend not enabled, so there is no jumpbox to check."
    exit 0
fi
check_protection() {
    local status check=1 snapshot="$TMP_DIR/protection-snapshot.json" live="$TMP_DIR/jumpbox-installed.json"
    portal_protection --snapshot </dev/null > "$snapshot" || return 1
    status="$("$PYTHON" -c 'import json, sys
data = json.load(sys.stdin)
print("overdue" if data.get("apply_overdue") else data["status"])' < "$snapshot")" || return 1
    case "$status" in
        applying) log "protection apply in progress; group and KOTH deployments are closed."; return 0 ;;
        verified|unreachable) ;;
        *)
            "$PYTHON" -c 'import json, sys
print("ERROR: " + json.load(sys.stdin)["problem"] + "; run scripts/apply_headscale_policy.sh --apply.")' \
                < "$snapshot" >&2
            return 1 ;;
    esac
    if ((nodes_ok)) && [[ -n "${JUMPBOX_SSH:-}" ]] && \
        ssh "${SSH_OPTIONS[@]}" -o ServerAliveInterval=5 -o ServerAliveCountMax=2 "$JUMPBOX_SSH" \
            "sudo -n $JUMPBOX_PROTECTION_READER" </dev/null > "$live"; then
        jumpbox_access_check "$live" "$snapshot" && check=0
    else
        : > "$live"
    fi
    protection_observation "$snapshot" "$live" "$check" | portal_protection --refresh
}

nodes_ok=0
fetch_nodes > "$TMP_DIR/nodes.json" && nodes_ok=1
protection_status=0
check_protection || protection_status=1
require_site_var JUMPBOX_SSH
((nodes_ok)) || die "Could not list Headscale's nodes."

missing=""
if wait_for_peers; then
    rm -f -- "$STATE_FILE"
    ((protection_status == 0)) || die "Jumpbox protection check failed; see the protection error above."
    log "ok: the jumpbox lists every roster device as a peer."
    ! has_staff_peers || log "ok: the jumpbox lists every JUMPBOX_TAILNET_STAFF_IPS device as a peer."
    exit 0
fi
state="$(jumpbox_backend_state)"
[[ "$state" == Running ]] \
    || die "the jumpbox's Tailscale ($JUMPBOX_SSH) is $state; not restarting Headscale, which cannot fix that. No student can reach a lab until it is Running."
log "the jumpbox does not list these devices as peers:"
describe_missing | sed 's/^/    /'

now="$(date +%s)"
last="$(cat "$STATE_FILE" 2>/dev/null || true)"
[[ "$last" =~ ^[0-9]+$ ]] || last=0
if ((now - last < MIN_INTERVAL)); then
    die "Headscale was restarted at $(date -u -d "@$last" +%FT%TZ) and the devices are still missing; not restarting it again before $(date -u -d "@$((last + MIN_INTERVAL))" +%FT%TZ). Students cannot reach their labs. Check 'headscale nodes list-routes' and 'tailscale debug netmap' on the jumpbox."
fi
# A restart can interrupt a key creation while a roster operation holds the lock.
lock_path="${HEADSCALE_DIR%/}/.rotate.lock"
roster_lock="$(ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" "cd '$HEADSCALE_DIR' &&
    if test -e .rotate.lock || test -L .rotate.lock; then
        echo locked
        if test -f .rotate.lock/owner && ! test -L .rotate.lock/owner; then
            sed -n 's/^by=//p' .rotate.lock/owner 2>/dev/null || true
        fi
    else
        echo clear
    fi")" || die "Could not check the Headscale roster lock; not restarting Headscale."
case "$roster_lock" in
    clear) ;;
    locked|locked$'\n'*)
        holder="${roster_lock#locked}"
        holder="${holder#$'\n'}"
        printf -v quoted_lock '%q' "$lock_path"
        die "Headscale roster lock $HEADSCALE_HOST:$lock_path (held by ${holder:-an unknown run}); deferring the restart. Wait for it to finish. If that run died, confirm that no rotation or changeover is running, then remove the lock on $HEADSCALE_HOST: rm -r $quoted_lock"
        ;;
    *) die "Could not determine whether the Headscale roster lock is held; not restarting Headscale." ;;
esac
mkdir -p "$(dirname "$STATE_FILE")"
printf '%s\n' "$now" > "$STATE_FILE"
log "restarting Headscale once."
restart_headscale
if wait_for_peers; then
    log "recovered: the jumpbox lists every roster device as a peer after one Headscale restart."
    ! has_staff_peers || log "recovered: the jumpbox lists every JUMPBOX_TAILNET_STAFF_IPS device as a peer."
    ((protection_status == 0)) || die "Jumpbox protection check failed; see the protection error above."
    exit 0
fi
die "after one Headscale restart the jumpbox ($JUMPBOX_SSH) still does not list these devices as peers: $(missing_line). They cannot reach their labs. Check 'headscale nodes list-routes' and 'tailscale debug netmap' on the jumpbox."
