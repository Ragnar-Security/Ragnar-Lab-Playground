#!/usr/bin/env bash
#
# Configure the lab jumpbox: the gateway, DHCP server and Tailscale subnet
# router for every lab VLAN. Runs ON the jumpbox, as root.
#
# Usage: sudo scripts/jumpbox_configure.sh [--apply] [--no-try]
#             [--tailscale [--authkey-stdin]] [--ssh-keys-only] [--ssh-staff-only [--i-have-console]]
#             [--isolate-vlans [--allow-vlans LIST]] [--monitoring]
#
# Dry run by default: prints a diff of every file it would write and every
# command it would run, and changes nothing. --apply makes the changes; a
# second --apply on a converged jumpbox changes nothing.
#
# Always handled:
#   - an LVM root that does not fill its volume group is grown into it
#   - netplan: management NIC on DHCP, one vlan<N> gateway per lab VLAN
#   - dnsmasq: DHCP and DNS forwarding on the lab VLANs only
#   - sysctl: loose reverse-path filtering (forwarding is the lab egress unit's)
#   - lab egress: an nftables table (its own unit) that lets traffic routed
#     from a lab VLAN leave only to tailscale0 or another VLAN, and drops
#     traffic between tailscale0 and the protected internal VLANs except for
#     the staff exemptions, both from the protection file that
#     apply_headscale_policy.sh installs (JUMPBOX_TAILNET_PROTECTION_FILE).
#     Its unit switches IP forwarding on only once the table has loaded.
#     Needs nft and the protection file; refuses without either
# Options:
#   --tailscale       join Headscale as the subnet router for every lab VLAN,
#                     advertising one /24 per VLAN in VLAN_BANDS. The
#                     auth key is one line on stdin (--authkey-stdin); it
#                     never appears on a command line or in the environment.
#   --ssh-keys-only   PasswordAuthentication no. Refuses unless
#                     JUMPBOX_ADMIN_USER has a usable authorized key.
#   --ssh-staff-only  nftables table that drops inbound tcp/22 except on lo, the
#                     management NIC and tailscale0 from JUMPBOX_SSH_STAFF_IPS.
#                     Forwarded student traffic is untouched. Refuses when
#                     that list is empty and the management NIC is unknown, when
#                     nft is missing, and (over SSH) when this session is not
#                     provably covered by the rules, unless --i-have-console.
#                     Filters every port sshd/ssh.socket listen on; re-run after
#                     changing the SSH port.
#   --isolate-vlans   nftables table that drops forwarded traffic between lab
#                     VLANs (vlan* to vlan*), so lab VMs cannot route to each
#                     other through the jumpbox. tailscale0 <-> VLAN traffic is
#                     untouched. Refuses when nft is missing.
#   --allow-vlans LIST  with --isolate-vlans: exempt these VLAN tags (comma
#                     separated tags and first-last ranges, e.g. 300-310) from
#                     the VLAN-to-VLAN drop, for KOTH ranges whose team VLANs
#                     must reach the KOTH VLAN.
#   --monitoring      Zeek on the trunk plus an hourly RITA import. Refuses
#                     below JUMPBOX_MONITORING_MIN_GB of root disk.
#   --no-try          use `netplan apply` instead of `netplan try`, which
#                     needs a terminal to confirm and reverts on its own.
#
# Settings come from scripts/site.env (see site.env.example); docs/JUMPBOX.md
# has the procedure. JUMPBOX_SYSROOT is a test hook that prefixes the system
# paths this script reads and writes.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=site_env.sh
source "$SCRIPT_DIR/site_env.sh"
SITE_ENV_FILE="${SITE_ENV_FILE:-$SCRIPT_DIR/site.env}"
load_site_env "$SITE_ENV_FILE" HEADSCALE_URL JUMPBOX_ADMIN_USER JUMPBOX_MGMT_IF \
    JUMPBOX_TRUNK_IF VLAN_BANDS JUMPBOX_DHCP_START JUMPBOX_DHCP_END \
    JUMPBOX_DHCP_LEASE JUMPBOX_DNS_UPSTREAM JUMPBOX_DHCP_RESERVATIONS \
    JUMPBOX_NETPLAN_FILE JUMPBOX_DNSMASQ_FILE JUMPBOX_NETPLAN_TRY_TIMEOUT \
    JUMPBOX_TS_TAG JUMPBOX_TS_HOSTNAME JUMPBOX_TS_KEY_DIR \
    JUMPBOX_SSH_STAFF_IPS JUMPBOX_TAILNET_PROTECTION_FILE \
    JUMPBOX_MONITORING_MIN_GB JUMPBOX_RITA_VERSION JUMPBOX_RITA_DATABASE

# The auth key comes only from stdin. A key in the environment has passed
# through a command line (sudo's argv and log, the shell's history).
TS_KEY=""
if [ -n "${JUMPBOX_TS_AUTHKEY:-}" ]; then
    unset JUMPBOX_TS_AUTHKEY
    printf 'ERROR: JUMPBOX_TS_AUTHKEY is no longer read: pipe the key to --authkey-stdin (docs/JUMPBOX.md, section 3)\n' >&2
    exit 2
fi
unset JUMPBOX_TS_AUTHKEY

NETGEN="$SCRIPT_DIR/jumpbox_netgen.py"
R="${JUMPBOX_SYSROOT:-}"
NETPLAN_FILE="${JUMPBOX_NETPLAN_FILE:-/etc/netplan/60-jumpbox-vlans.yaml}"
DNSMASQ_FILE="${JUMPBOX_DNSMASQ_FILE:-/etc/dnsmasq.d/jumpbox.conf}"
DNSMASQ_LIMITS_FILE=/etc/systemd/system/dnsmasq.service.d/60-jumpbox-limits.conf
SYSCTL_FILE=/etc/sysctl.d/90-jumpbox-router.conf
SSHD_DROPIN=/etc/ssh/sshd_config.d/10-jumpbox-keys-only.conf
SSH_NFT_FILE=/etc/nftables.d/jumpbox-ssh.nft
SSH_UNIT_NAME=jumpbox-ssh-filter.service
SSH_UNIT_FILE=/etc/systemd/system/jumpbox-ssh-filter.service
VLAN_NFT_FILE=/etc/nftables.d/jumpbox-vlan-isolation.nft
VLAN_UNIT_NAME=jumpbox-vlan-isolation.service
VLAN_UNIT_FILE=/etc/systemd/system/jumpbox-vlan-isolation.service
EGRESS_NFT_FILE=/etc/nftables.d/jumpbox-lab-egress.nft
EGRESS_UNIT_NAME=jumpbox-lab-egress.service
EGRESS_UNIT_FILE=/etc/systemd/system/jumpbox-lab-egress.service
TRY_TIMEOUT="${JUMPBOX_NETPLAN_TRY_TIMEOUT:-120}"
TS_TAG="${JUMPBOX_TS_TAG:-tag:jumpbox}"
MIN_GB="${JUMPBOX_MONITORING_MIN_GB:-64}"
RITA_VERSION="${JUMPBOX_RITA_VERSION:-v5.1.1}"
RITA_DATABASE="${JUMPBOX_RITA_DATABASE:-jumpbox}"
ZEEK_ETC=/opt/zeek/etc

APPLY=0 NO_TRY=0 DO_TS=0 KEY_STDIN=0 DO_SSH=0 DO_SSHF=0 DO_ISO=0 ALLOW_VLANS= HAVE_ALLOW=0 DO_MON=0 I_HAVE_CONSOLE=0
usage() { sed -n '3,51p' "$0" | sed 's/^# \{0,1\}//'; }
while [ $# -gt 0 ]; do
    case "$1" in
        --apply) APPLY=1 ;;
        --dry-run) APPLY=0 ;;
        --no-try) NO_TRY=1 ;;
        --tailscale) DO_TS=1 ;;
        --authkey-stdin) KEY_STDIN=1 ;;
        --ssh-keys-only) DO_SSH=1 ;;
        --ssh-staff-only) DO_SSHF=1 ;;
        --isolate-vlans) DO_ISO=1 ;;
        --allow-vlans)
            [ $# -ge 2 ] || { printf 'ERROR: --allow-vlans needs a list\n' >&2; exit 2; }
            ALLOW_VLANS="$2"; HAVE_ALLOW=1; shift ;;
        --i-have-console) I_HAVE_CONSOLE=1 ;;
        --monitoring) DO_MON=1 ;;
        -h|--help) usage; exit 0 ;;
        *) printf 'ERROR: unknown option %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
BLOCKERS=0
block() { printf 'ERROR: %s\n' "$*" >&2; BLOCKERS=$((BLOCKERS + 1)); }
# Every state-changing command goes through run: shown in a dry run, executed with --apply.
run() {
    if [ "$APPLY" -eq 1 ]; then say "+ $*"; "$@"; else say "would run: $*"; fi
}

[ "$(id -u)" -eq 0 ] || die "run as root (sudo); the netplan files are readable only by root"
command -v python3 >/dev/null || die "python3 is required"
# A layout left under the old name would silently fall back to the default
# bands and renumber every lab network.
[ -z "${JUMPBOX_VLAN_BANDS:-}" ] \
    || die "JUMPBOX_VLAN_BANDS was renamed VLAN_BANDS, which needs an internal band its old value lacks; delete it from $SITE_ENV_FILE and leave VLAN_BANDS unset for the default or set a layout with an internal band, the same as in the portal's .env"
# A covering route such as 10.0.0.0/8 would land whole in every client's
# route table and shadow a student's own route through a pivot host.
[ -z "${JUMPBOX_TS_ROUTES:-}" ] \
    || die "JUMPBOX_TS_ROUTES is no longer read: the jumpbox advertises one /24 per VLAN in VLAN_BANDS, so a client gets only the networks the Headscale policy grants it. Remove it from $SITE_ENV_FILE"
TS_ROUTES="$(python3 "$NETGEN" routes --bands "${VLAN_BANDS:-}")" \
    || die "VLAN_BANDS is not a valid band layout"
# The protected internal VLANs and staff exemptions come only from the file
# apply_headscale_policy.sh derives from the portal's assignments and installs.
PROTECTION_FILE="${JUMPBOX_TAILNET_PROTECTION_FILE:-/etc/jumpbox/tailnet-protection.json}"
[ -f "$R$PROTECTION_FILE" ] \
    || die "$PROTECTION_FILE is missing: run scripts/apply_headscale_policy.sh --apply (docs/JUMPBOX.md, \"Lab egress\"), or on a new jumpbox with no group or KOTH labs write {\"vlans\": [], \"staff_ips\": []} there"
EGRESS_ARGS=(--protection "$R$PROTECTION_FILE")
python3 "$NETGEN" lab-egress "${EGRESS_ARGS[@]}" > /dev/null \
    || die "$PROTECTION_FILE is not a valid protection file (exactly vlans and staff_ips; tags 2-4094; single node addresses)"
if [ "$HAVE_ALLOW" -eq 1 ] && [ "$DO_ISO" -eq 0 ]; then
    die "--allow-vlans only applies with --isolate-vlans"
fi
if [ "$DO_ISO" -eq 1 ]; then
    python3 "$NETGEN" isolate-vlans --allow-vlans "$ALLOW_VLANS" > /dev/null \
        || die "--allow-vlans: invalid VLAN list '$ALLOW_VLANS' (use tags and first-last ranges, 2-4094)"
fi

if [ "$KEY_STDIN" -eq 1 ]; then
    if [ -t 0 ]; then
        IFS= read -r -s -p "Headscale auth key: " TS_KEY || true
        echo >&2
    else
        IFS= read -r TS_KEY || true
    fi
    [ -n "$TS_KEY" ] || die "--authkey-stdin given but no key was read"
fi

TMP_BASE="${TMPDIR:-/tmp}"
TMP="$(mktemp -d "${TMP_BASE%/}/jumpbox.XXXXXX")"
# KEYFILE is the auth key's file while it exists: an interrupted or failed
# `tailscale up` must not leave a live pre-auth key on disk.
KEYFILE=""
cleanup() {
    if [ -n "$KEYFILE" ]; then
        rm -f -- "$KEYFILE"
    fi
    rm -rf -- "$TMP"
}
trap cleanup EXIT
# A dropped SSH session (HUP), Ctrl-C or a kill exits through cleanup too.
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# --- staging ------------------------------------------------------------------

CHANGED=""   # space-separated targets whose content or mode differs
# The files whose change a dry run shows as a diff: generated configuration
# that holds no secret. Any other file (the netplan file can carry Wi-Fi
# passwords) is reported only as new, changed or changed in mode, so a dry
# run's terminal or log never holds its content.
PUBLIC_FILES=" $SYSCTL_FILE $DNSMASQ_FILE $DNSMASQ_LIMITS_FILE $SSHD_DROPIN $SSH_NFT_FILE $SSH_UNIT_FILE $VLAN_NFT_FILE $VLAN_UNIT_FILE $EGRESS_NFT_FILE $EGRESS_UNIT_FILE $ZEEK_ETC/node.cfg $ZEEK_ETC/networks.cfg /etc/cron.d/zeekctl /etc/cron.d/rita-import "
# public_file <target> <mode> <live-file>: on the list, written world-readable,
# and, if it exists, world-readable now (a private copy may hold more).
public_file() {
    case "$PUBLIC_FILES" in *" $1 "*) ;; *) return 1 ;; esac
    case "$2" in *[4567]) ;; *) return 1 ;; esac
    [ ! -e "$3" ] || [ -n "$(find "$3" -prune -perm -o=r)" ]
}
# stage <target> <mode> <staged-file>: compare with the live file and record a change.
stage() {
    local target="$1" mode="$2" staged="$3" live="$R$1"
    if [ -f "$live" ] && cmp -s "$live" "$staged" && [ -n "$(find "$live" -prune -perm "$mode")" ]; then
        say "unchanged: $target"
        return 0
    fi
    CHANGED="$CHANGED $target"
    say "changes:   $target (mode $mode)"
    if public_file "$target" "$mode" "$live"; then
        python3 "$NETGEN" diff --label "$target" "$live" "$staged"
    elif [ ! -e "$live" ]; then
        say "  $target: new file; content not shown (it may hold secrets)"
    elif cmp -s "$live" "$staged"; then
        say "  $target: only the mode changes; content not shown (it may hold secrets)"
    else
        say "  $target: content changes; content not shown (it may hold secrets)"
    fi
}
changed() { case " $CHANGED " in *" $1 "*) return 0 ;; esac; return 1; }
# install_file <target> <mode> <staged-file>: atomic replace.
install_file() {
    local live="$R$1"
    mkdir -p "$(dirname "$live")"
    cp "$3" "$live.jumpbox-new"
    chmod "$2" "$live.jumpbox-new"
    mv -f "$live.jumpbox-new" "$live"
    say "wrote:     $1"
}

# --- disk ----------------------------------------------------------------------

# The Ubuntu server installer gives the root LV half of its volume group. A
# full root once stopped dnsmasq from writing its lease file.
GROW_ROOT=""
plan_root_growth() {
    local src vg free
    src="$(findmnt -n -o SOURCE / 2>/dev/null || true)"
    case "$src" in
        /dev/mapper/*|/dev/dm-*) ;;
        *) say "disk:      root ($src) is not on LVM; cloud images grow it at first boot"; return 0 ;;
    esac
    vg="$(lvs --noheadings -o vg_name "$src" 2>/dev/null | tr -d '[:space:]')"
    free="$(vgs --noheadings -o vg_free_count "$vg" 2>/dev/null | tr -d '[:space:]')"
    if [ -n "$free" ] && [ "$free" -gt 0 ]; then
        GROW_ROOT="$src"
        say "disk:      $vg has $free free extents; root will grow into them"
    else
        say "unchanged: root LV fills ${vg:-its volume group}"
    fi
}

# --- network -------------------------------------------------------------------

MGMT_IF="${JUMPBOX_MGMT_IF:-}"
TRUNK_IF="${JUMPBOX_TRUNK_IF:-}"
detect_interfaces() {
    local dev name candidates="" count=0
    if [ -z "$MGMT_IF" ] && command -v ip >/dev/null; then
        MGMT_IF="$(ip -o -4 route show default 2>/dev/null | awk '{print $5; exit}')"
    fi
    if [ -z "$TRUNK_IF" ]; then
        for dev in "$R"/sys/class/net/*; do
            name="$(basename "$dev")"
            [ -e "$dev/device" ] && [ "$name" != "$MGMT_IF" ] || continue
            candidates="$candidates $name"
            count=$((count + 1))
        done
        [ "$count" -eq 1 ] && TRUNK_IF="${candidates# }"
    fi
    if [ "$DO_SSHF" -eq 1 ] && [ -z "$MGMT_IF" ] && [ -z "${JUMPBOX_SSH_STAFF_IPS:-}" ]; then
        die "--ssh-staff-only would lock everyone out of SSH: JUMPBOX_SSH_STAFF_IPS is empty and the management interface cannot be determined. Set one of them (JUMPBOX_MGMT_IF)."
    fi
    [ -n "$MGMT_IF" ] || die "cannot detect the management interface; set JUMPBOX_MGMT_IF"
    [ -n "$TRUNK_IF" ] || die "cannot pick the trunk interface (candidates:${candidates:- none}); set JUMPBOX_TRUNK_IF"
    [ -e "$R/sys/class/net/$MGMT_IF" ] || die "management interface $MGMT_IF does not exist"
    [ -e "$R/sys/class/net/$TRUNK_IF" ] || die "trunk interface $TRUNK_IF does not exist"
    say "network:   management $MGMT_IF (DHCP), trunk $TRUNK_IF (lab VLANs)"
}

render_network() {
    local bands=(--bands "${VLAN_BANDS:-}")
    python3 "$NETGEN" vlans "${bands[@]}" > "$TMP/vlans"
    python3 "$NETGEN" netplan "${bands[@]}" --mgmt-if "$MGMT_IF" --trunk-if "$TRUNK_IF" > "$TMP/netplan"
    python3 "$NETGEN" dnsmasq "${bands[@]}" --mgmt-if "$MGMT_IF" \
        --upstream "${JUMPBOX_DNS_UPSTREAM:-8.8.8.8}" \
        --reservations "${JUMPBOX_DHCP_RESERVATIONS:-}" \
        --dhcp-start "${JUMPBOX_DHCP_START:-50}" --dhcp-end "${JUMPBOX_DHCP_END:-254}" \
        --lease "${JUMPBOX_DHCP_LEASE:-12h}" > "$TMP/dnsmasq"
    python3 "$NETGEN" sysctl > "$TMP/sysctl"
    python3 "$NETGEN" dnsmasq-limits > "$TMP/dnsmasq-limits"
}

# A second definition of the same VLANs (the hand-built 01-vlans.yaml or
# /etc/dnsmasq.conf) would collide with ours; the operator retires it first.
check_foreign_config() {
    local f names
    for f in "$R"/etc/netplan/*.yaml; do
        [ -f "$f" ] && [ "$f" != "$R$NETPLAN_FILE" ] || continue
        # Captured first: under pipefail, grep -q closing a pipe early reads as "no match".
        names="$(grep -oE '^[[:space:]]+vlan[0-9]+:' "$f" | tr -d ' :\t' || true)"
        if grep -qFxf "$TMP/vlans" <<<"$names" \
            || grep -qE "^[[:space:]]+link:[[:space:]]*${TRUNK_IF}[[:space:]]*$" "$f"; then
            block "${f#"$R"} already defines VLANs on $TRUNK_IF. Move it aside, or set JUMPBOX_NETPLAN_FILE=${f#"$R"} so this script owns it."
        fi
    done
    for f in "$R"/etc/dnsmasq.conf "$R"/etc/dnsmasq.d/*; do
        [ -f "$f" ] && [ "$f" != "$R$DNSMASQ_FILE" ] || continue
        if grep -qE '^[[:space:]]*(dhcp-range|dhcp-host|interface|listen-address|bind-interfaces|except-interface)([[:space:]]*=|[[:space:]]*$)' "$f"; then
            block "${f#"$R"} already configures dnsmasq DHCP or listening. Move it aside (keep a copy), or set JUMPBOX_DNSMASQ_FILE=${f#"$R"} so this script owns it."
        fi
    done
}

# --- tailscale -----------------------------------------------------------------

TS_STATE=""
plan_tailscale() {
    [ -n "${HEADSCALE_URL:-}" ] || block "HEADSCALE_URL is unset; set it in scripts/site.env"
    if command -v tailscale >/dev/null; then
        TS_STATE="$(tailscale status --json 2>/dev/null | python3 -c 'import json, sys
try:
    print(json.load(sys.stdin).get("BackendState", ""))
except ValueError:
    print("")' || true)"
    fi
    say "tailscale: state ${TS_STATE:-not installed}"
    if [ "$TS_STATE" != "Running" ] && [ -z "$TS_KEY" ]; then
        if [ "$APPLY" -eq 1 ]; then
            block "joining Headscale needs a pre-auth key: pipe it to --authkey-stdin (docs/JUMPBOX.md, section 3)"
        else
            say "tailscale: --apply will need a pre-auth key on stdin (--authkey-stdin)"
        fi
    fi
}

tailscale_prefs_match() {
    tailscale debug prefs 2>/dev/null | ROUTES="$TS_ROUTES" python3 -c 'import json, os, sys
try:
    p = json.load(sys.stdin)
except ValueError:
    sys.exit(1)
want = sorted(r for r in os.environ["ROUTES"].replace(",", " ").split())
ok = sorted(p.get("AdvertiseRoutes") or []) == want and p.get("NoSNAT") and p.get("NoStatefulFiltering")
sys.exit(0 if ok else 1)'
}

ts_route_count() { printf '%s\n' "$TS_ROUTES" | tr ',' '\n' | grep -c .; }

ts_approve_hint() {
    printf 'Approve the routes in Headscale unless autoApprovers covers %s with 10.0.0.0/8 or the bands (docs/JUMPBOX.md, step 3).' "$TS_TAG"
}

# trusted_dirs <dir>: / (the sysroot) and every directory down to <dir> are
# real directories owned by root that no one else can write, so no other
# account can swap or redirect any part of the path.
trusted_dirs() {
    local current="$R" part parts=()
    IFS=/ read -r -a parts <<< "${1#/}"
    trusted_dir "${R:-/}"
    for part in "${parts[@]}"; do
        [ -n "$part" ] || continue
        current="$current/$part"
        trusted_dir "$current"
    done
}
trusted_dir() {
    local owner
    [ -d "$1" ] && [ ! -L "$1" ] || die "$1 is not a directory"
    owner="$(stat -c %u -- "$1")"
    [ "$owner" -eq 0 ] || [ "$owner" -eq "$EUID" ] || die "$1 is not owned by root"
    [ -z "$(find "$1" -prune -perm /022)" ] || die "$1 is writable by a user other than root"
}

# KEYDIR, the one directory the auth key's file is ever written to:
# jumpbox-ts-authkey/ in JUMPBOX_TS_KEY_DIR, else in the snap's common
# directory (the snap's CLI cannot read the host's /tmp or /run), else in
# /run (a tmpfs, so a reboot empties it).
set_key_dir() {
    local base="${JUMPBOX_TS_KEY_DIR:-}"
    if [ -z "$base" ]; then
        case "$(command -v tailscale || true)" in
            /snap/*) base=/var/snap/tailscale/common ;;
            *) base=/run ;;
        esac
    fi
    case "$base" in /*) ;; *) die "JUMPBOX_TS_KEY_DIR must be an absolute path" ;; esac
    case "$base/" in *"/../"*|*"/./"*) die "JUMPBOX_TS_KEY_DIR must not contain . or .. components" ;; esac
    KEYDIR="${base%/}/jumpbox-ts-authkey"
}

# With --apply: creates KEYDIR (mode 0700) under directories only root can
# write, holds its lock for the rest of the run, and removes key files an
# interrupted run left behind. The lock keeps a second run from removing the
# key file of a join in progress; the removal takes only regular files with
# the name mktemp gives a key file.
prepare_key_dir() {
    local dir="$R$KEYDIR" owner stale
    command -v flock >/dev/null || die "flock (util-linux) is required to join Headscale"
    trusted_dirs "${KEYDIR%/*}"
    [ -e "$dir" ] || [ -L "$dir" ] || mkdir -m 700 -- "$dir"
    [ -d "$dir" ] && [ ! -L "$dir" ] || die "$KEYDIR is not a directory"
    owner="$(stat -c %u -- "$dir")"
    { [ "$owner" -eq 0 ] || [ "$owner" -eq "$EUID" ]; } && [ -z "$(find "$dir" -prune -perm /077)" ] \
        || die "$KEYDIR must be a directory owned by root with mode 0700"
    exec {KEY_LOCK}>>"$dir/lock"
    flock -n "$KEY_LOCK" || die "another jumpbox_configure.sh run is joining Headscale (it holds $KEYDIR/lock)"
    stale="$(find "$dir" -mindepth 1 -maxdepth 1 -type f -regextype posix-extended \
        -regex '.*/ts-authkey\.[A-Za-z0-9]{6}' -print -delete | wc -l)"
    [ "$stale" -eq 0 ] || say "tailscale: removed $stale auth key file(s) an interrupted run left in $KEYDIR" >&2
}

apply_tailscale() {
    local cmd
    if ! command -v tailscale >/dev/null; then
        run snap install tailscale
        hash -r
    fi
    set_key_dir
    [ "$APPLY" -ne 1 ] || prepare_key_dir
    if [ "$TS_STATE" = "Running" ]; then
        if tailscale_prefs_match; then
            say "unchanged: tailscale advertises the $(ts_route_count) lab VLAN routes without SNAT"
        else
            run tailscale set --advertise-routes="$TS_ROUTES" --snat-subnet-routes=false \
                --stateful-filtering=false
            say "tailscale: now advertising $(ts_route_count) lab VLAN routes. $(ts_approve_hint)"
        fi
        return 0
    fi
    cmd=(tailscale up --login-server="$HEADSCALE_URL" --advertise-routes="$TS_ROUTES"
         --advertise-tags="$TS_TAG" --snat-subnet-routes=false --stateful-filtering=false)
    [ -n "${JUMPBOX_TS_HOSTNAME:-}" ] && cmd+=(--hostname="$JUMPBOX_TS_HOSTNAME")
    if [ "$APPLY" -ne 1 ]; then
        run "${cmd[@]}" --auth-key=file:"$KEYDIR/<auth-key-file>"
        return 0
    fi
    KEYFILE="$(umask 077; mktemp "$R$KEYDIR/ts-authkey.XXXXXX")"
    # printf is a builtin: the key is in no process's argv.
    printf '%s' "$TS_KEY" > "$KEYFILE"
    TS_KEY=""
    if ! run "${cmd[@]}" --auth-key=file:"$KEYFILE"; then
        die "tailscale up failed"
    fi
    rm -f -- "$KEYFILE"
    KEYFILE=""
    say "tailscale: joined, advertising $(ts_route_count) lab VLAN routes. $(ts_approve_hint)"
}

# --- ssh -----------------------------------------------------------------------

plan_ssh_keys_only() {
    local admin="${JUMPBOX_ADMIN_USER:-${SUDO_USER:-}}" home keys
    if [ -z "$admin" ]; then
        block "--ssh-keys-only: set JUMPBOX_ADMIN_USER to the account you log in with"
        return 0
    fi
    home="$(getent passwd "$admin" | cut -d: -f6 || true)"
    keys="$home/.ssh/authorized_keys"
    if [ -z "$home" ]; then
        block "--ssh-keys-only: no such user $admin"
    elif ! grep -qE '^([^#]*[[:space:]])?(ssh-(ed25519|rsa|dss)|ecdsa-sha2-nistp(256|384|521)|sk-(ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com)[[:space:]]+AAAA[0-9A-Za-z+/]+=*' "$keys" 2>/dev/null; then
        block "--ssh-keys-only would lock $admin out: $keys has no authorized key. Add one and test a key login first."
    elif [ -n "$(find "$keys" "$home/.ssh" "$home" -prune -perm -022 2>/dev/null)" ]; then
        block "--ssh-keys-only would lock $admin out: sshd ignores $keys while it, $home/.ssh or $home is group- or world-writable"
    fi
    {
        say "# Generated by scripts/jumpbox_configure.sh --ssh-keys-only."
        say "# sshd keeps the first value it reads and includes this directory before"
        say "# its own settings, so this file must sort before 50-cloud-init.conf."
        say "PasswordAuthentication no"
        say "KbdInteractiveAuthentication no"
    } > "$TMP/sshd"
    stage "$SSHD_DROPIN" 644 "$TMP/sshd"
}

apply_ssh_keys_only() {
    changed "$SSHD_DROPIN" || return 0
    local previous="$TMP/sshd.previous"
    [ -f "$R$SSHD_DROPIN" ] && cp "$R$SSHD_DROPIN" "$previous"
    install_file "$SSHD_DROPIN" 644 "$TMP/sshd"
    if ! run sshd -t; then
        if [ -f "$previous" ]; then cp "$previous" "$R$SSHD_DROPIN"; else rm -f "$R$SSHD_DROPIN"; fi
        die "sshd -t rejected the configuration; restored the previous state"
    fi
    run systemctl try-reload-or-restart ssh
    if ! grep -qx 'passwordauthentication no' <<<"$(sshd -T 2>/dev/null || true)"; then
        printf 'WARNING: sshd -T still reports password authentication; another sshd_config line sorts first\n' >&2
    fi
}

# Ports sshd listens on: `port` and `listenaddress host:port` lines of sshd -T,
# plus ssh.socket's stream listeners (socket activation ignores sshd_config's
# Port). A port left out stays open to everyone, so this fails closed: an
# sshd or ssh.socket that cannot be read sets SSH_PORT_PROBLEM instead of
# guessing 22. A bare ListenAddress means the `port` values apply.
SSH_PORTS="" SSH_PORT_PROBLEM=""
collect_ssh_ports() {
    local out sock ports=""
    if command -v sshd >/dev/null; then
        if ! out="$(sshd -T 2>/dev/null)"; then SSH_PORT_PROBLEM="sshd -T failed"; return 0; fi
        ports="$(awk '
            $1 == "port" { print $2 }
            $1 == "listenaddress" {
                a = $2
                if (substr(a, 1, 1) == "[") { n = index(a, "]:"); if (n) print substr(a, n + 2) }
                else if (split(a, p, ":") == 2) print p[2]
            }' <<<"$out")"
        [ -n "$(printf '%s' "$ports" | tr -d '[:space:]')" ] || { SSH_PORT_PROBLEM="sshd -T reported no port"; return 0; }
    fi
    if command -v systemctl >/dev/null; then
        if ! sock="$(systemctl show -p Listen ssh.socket 2>/dev/null)"; then
            SSH_PORT_PROBLEM="systemctl show ssh.socket failed"; return 0
        fi
        ports="$ports
$(awk '/^Listen=/ && /\(Stream\)/ { sub(/ .*/, ""); n = split($0, a, ":"); print a[n] }' <<<"$sock")"
    fi
    SSH_PORTS="$(printf '%s\n' "$ports" | grep -E '^[0-9]+$' | sort -un | tr '\n' ' ' || true)"
}

# Refuse to apply from an SSH session the new rules could cut off. The session
# survives when the route back to its source leaves through loopback, the
# management NIC, or tailscale0 with a listed staff source. Anything that
# cannot be determined counts as "not provable".
ssh_session_survives() {
    local src dev fam=""
    src="$(python3 "$NETGEN" ssh-source -- "$SSH_CONNECTION" 2>/dev/null)" || return 1
    case "$src" in *:*) fam="-6" ;; esac
    command -v ip >/dev/null || return 1
    # shellcheck disable=SC2086 -- $fam is empty or one option
    dev="$(ip $fam -o route get "$src" 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "dev") {print $(i + 1); exit}}')" || return 1
    [ -n "$dev" ] || return 1
    case "$dev" in
        lo) return 0 ;;
        "$MGMT_IF") return 0 ;;
        tailscale0) python3 "$NETGEN" staff-has --staff-ips "${JUMPBOX_SSH_STAFF_IPS:-}" -- "$src" ;;
        *) return 1 ;;
    esac
}

# nft drops every SSH packet that no rule accepts, including the session
# running this script, so the plan says who stays reachable.
plan_ssh_filter() {
    collect_ssh_ports
    if [ -n "$SSH_PORT_PROBLEM" ]; then
        if [ "$APPLY" -eq 1 ]; then
            block "--ssh-staff-only: cannot determine the SSH port(s) ($SSH_PORT_PROBLEM). Guessing 22 would leave any other SSH listener unfiltered; fix sshd/ssh.socket and re-run."
            return 0
        fi
        say "WARNING: cannot determine the SSH port(s) ($SSH_PORT_PROBLEM); --apply will refuse. Showing port 22." >&2
    elif [ -z "$SSH_PORTS" ]; then
        say "ssh:       no sshd or ssh.socket found; assuming port 22"
    else
        say "ssh:       filtering tcp port(s) $SSH_PORTS"
    fi
    python3 "$NETGEN" ssh-filter --mgmt-if "$MGMT_IF" --staff-ips "${JUMPBOX_SSH_STAFF_IPS:-}" --ports "$SSH_PORTS" > "$TMP/ssh-filter.nft" \
        || { block "--ssh-staff-only: could not render the ruleset (check JUMPBOX_SSH_STAFF_IPS, JUMPBOX_MGMT_IF and the SSH ports: ${SSH_PORTS:-22})"; return 0; }
    python3 "$NETGEN" ssh-filter-unit --nft-file "$SSH_NFT_FILE" > "$TMP/ssh-filter.service"
    if ! command -v nft >/dev/null; then
        if [ "$APPLY" -eq 1 ]; then
            block "--ssh-staff-only: nft is not installed, so the ruleset cannot be validated or loaded. Install the nftables package first."
            return 0
        fi
        say "note: nft not installed; the ruleset below is unvalidated. Install the nftables package before --apply."
    elif ! nft -c -f "$TMP/ssh-filter.nft"; then
        block "--ssh-staff-only: nft -c -f rejected the generated ruleset"
        return 0
    fi
    [ -n "${JUMPBOX_SSH_STAFF_IPS:-}" ] || say "WARNING: JUMPBOX_SSH_STAFF_IPS is empty; SSH will work only on loopback and $MGMT_IF" >&2
    if [ -n "${SSH_CONNECTION:-}" ]; then
        say "WARNING: running over SSH; this session survives only if it arrives on $MGMT_IF or from a listed staff address" >&2
        if [ "$APPLY" -eq 1 ] && [ "$I_HAVE_CONSOLE" -eq 0 ] && ! ssh_session_survives; then
            block "--ssh-staff-only: this SSH session is not provably covered by the new rules and would be cut off. Run from the console or a listed staff address, or pass --i-have-console if you can recover without SSH."
        fi
    fi
    stage "$SSH_NFT_FILE" 644 "$TMP/ssh-filter.nft"
    stage "$SSH_UNIT_FILE" 644 "$TMP/ssh-filter.service"
}

# Never restart an active unit: ExecStop deletes the table, leaving SSH open
# until ExecStart reloads it. reload-or-restart runs ExecReload, an atomic swap.
ssh_filter_activate() {
    if changed "$SSH_NFT_FILE" || changed "$SSH_UNIT_FILE"; then
        run systemctl daemon-reload
        run systemctl enable "$SSH_UNIT_NAME"
        if systemctl is-active --quiet "$SSH_UNIT_NAME"; then
            run systemctl reload-or-restart "$SSH_UNIT_NAME"
        else
            run systemctl start "$SSH_UNIT_NAME"
        fi
    fi
}

apply_ssh_filter() {
    changed "$SSH_NFT_FILE" && install_file "$SSH_NFT_FILE" 644 "$TMP/ssh-filter.nft"
    changed "$SSH_UNIT_FILE" && install_file "$SSH_UNIT_FILE" 644 "$TMP/ssh-filter.service"
    ssh_filter_activate
}

# --- nftables tables loaded by their own oneshot unit --------------------------

# plan_nft_table LABEL NFT_FILE UNIT_FILE STAGED_NFT STAGED_UNIT
plan_nft_table() {
    local label="$1"
    if ! command -v nft >/dev/null; then
        if [ "$APPLY" -eq 1 ]; then
            block "$label: nft is not installed, so the ruleset cannot be validated or loaded. Install the nftables package first."
            return 0
        fi
        say "note: nft not installed; the $label ruleset below is unvalidated. Install the nftables package before --apply."
    elif ! nft -c -f "$4"; then
        block "$label: nft -c -f rejected the generated ruleset"
        return 0
    fi
    stage "$2" 644 "$4"
    stage "$3" 644 "$5"
}

# nft_table_activate NFT_FILE UNIT_FILE UNIT_NAME
# Same rule as the SSH filter: never restart an active unit, reload swaps atomically.
nft_table_activate() {
    if changed "$1" || changed "$2"; then
        run systemctl daemon-reload
    fi
    if [ "$(systemctl is-enabled "$3" 2>/dev/null)" != "enabled" ]; then
        run systemctl enable "$3"
    fi
    if ! systemctl is-active --quiet "$3"; then
        run systemctl start "$3"
    elif changed "$1" || changed "$2"; then
        run systemctl reload-or-restart "$3"
    fi
}

# install_nft_table NFT_FILE UNIT_FILE UNIT_NAME STAGED_NFT STAGED_UNIT
install_nft_table() {
    changed "$1" && install_file "$1" 644 "$4"
    changed "$2" && install_file "$2" 644 "$5"
    nft_table_activate "$1" "$2" "$3"
}

# --- lab egress (every run) ----------------------------------------------------

# Routed lab traffic may leave only to the tailnet: the jumpbox does no NAT and
# would otherwise forward a lab VM's packets into the management LAN, the
# Proxmox API and the internet. VLAN to VLAN is --isolate-vlans' business. The
# tailnet may not reach the internal VLANs, which are reached by pivoting.
plan_lab_egress() {
    python3 "$NETGEN" lab-egress "${EGRESS_ARGS[@]}" > "$TMP/lab-egress.nft"
    python3 "$NETGEN" lab-egress-unit --nft-file "$EGRESS_NFT_FILE" > "$TMP/lab-egress.service"
    plan_nft_table "lab egress" "$EGRESS_NFT_FILE" "$EGRESS_UNIT_FILE" \
        "$TMP/lab-egress.nft" "$TMP/lab-egress.service"
}

# --- VLAN isolation ------------------------------------------------------------

plan_vlan_isolation() {
    python3 "$NETGEN" isolate-vlans --allow-vlans "$ALLOW_VLANS" > "$TMP/vlan-isolation.nft" \
        || { block "--isolate-vlans: could not render the ruleset"; return 0; }
    python3 "$NETGEN" isolate-vlans-unit --nft-file "$VLAN_NFT_FILE" > "$TMP/vlan-isolation.service"
    [ -z "$ALLOW_VLANS" ] || say "vlans:     inter-VLAN forwarding stays allowed for tags $ALLOW_VLANS"
    plan_nft_table "--isolate-vlans" "$VLAN_NFT_FILE" "$VLAN_UNIT_FILE" \
        "$TMP/vlan-isolation.nft" "$TMP/vlan-isolation.service"
}

# --- monitoring ----------------------------------------------------------------

plan_monitoring() {
    local kb gb
    kb="$(df -Pk / | awk 'NR == 2 {print $2}')"
    gb=$((kb / 1024 / 1024))
    if [ "$gb" -lt "$MIN_GB" ]; then
        block "--monitoring: / is ${gb} GB; Zeek logs and RITA's ClickHouse need at least ${MIN_GB} GB (JUMPBOX_MONITORING_MIN_GB). Grow the disk first: a full root disk stops DHCP."
    fi
    python3 "$NETGEN" zeek-node --trunk-if "$TRUNK_IF" > "$TMP/zeek-node"
    python3 "$NETGEN" zeek-networks --routes "$TS_ROUTES" > "$TMP/zeek-networks"
    say "*/5 * * * * root /opt/zeek/bin/zeekctl cron" > "$TMP/zeek-cron"
    # Minute 20 lets Zeek finish its hourly log rotation; flock stops overlap.
    say "20 * * * * root flock -n /run/rita-import.lock /usr/local/bin/rita import --rolling --database=$RITA_DATABASE --logs=/opt/zeek/logs/ >> /var/log/rita-import.log 2>&1" > "$TMP/rita-cron"
    [ -x "$R/opt/zeek/bin/zeekctl" ] || say "monitoring: Zeek is not installed; --apply installs it from the openSUSE security:zeek repository"
    command -v rita >/dev/null || say "monitoring: RITA is not installed; --apply installs RITA $RITA_VERSION (Docker + ClickHouse)"
    stage "$ZEEK_ETC/node.cfg" 644 "$TMP/zeek-node"
    stage "$ZEEK_ETC/networks.cfg" 644 "$TMP/zeek-networks"
    stage /etc/cron.d/zeekctl 644 "$TMP/zeek-cron"
    stage /etc/cron.d/rita-import 644 "$TMP/rita-cron"
}

install_zeek() {
    local version_id repo
    # shellcheck disable=SC1091,SC2153 # VERSION_ID comes from os-release
    version_id="$(. /etc/os-release && echo "$VERSION_ID")"
    repo="download.opensuse.org/repositories/security:/zeek/xUbuntu_$version_id"
    install -d -m 0755 /etc/apt/keyrings
    curl -fsSL "https://$repo/Release.key" | gpg --dearmor --yes -o /etc/apt/keyrings/zeek.gpg
    printf 'deb [signed-by=/etc/apt/keyrings/zeek.gpg] https://%s/ /\n' "$repo" > /etc/apt/sources.list.d/zeek.list
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y zeek
}

install_rita() {
    local tarball="$TMP/rita-$RITA_VERSION.tar.gz"
    curl -fsSL -o "$tarball" "https://github.com/activecm/rita/releases/download/$RITA_VERSION/rita-$RITA_VERSION.tar.gz"
    tar -xzf "$tarball" -C "$TMP"
    (cd "$TMP/rita-$RITA_VERSION-installer" && ./install_rita.sh localhost)
}

apply_monitoring() {
    [ -x "$R/opt/zeek/bin/zeekctl" ] || run install_zeek
    command -v rita >/dev/null || run install_rita
    local target redeploy=0
    for target in "$ZEEK_ETC/node.cfg" "$ZEEK_ETC/networks.cfg"; do
        if changed "$target"; then redeploy=1; fi
    done
    changed "$ZEEK_ETC/node.cfg" && install_file "$ZEEK_ETC/node.cfg" 644 "$TMP/zeek-node"
    changed "$ZEEK_ETC/networks.cfg" && install_file "$ZEEK_ETC/networks.cfg" 644 "$TMP/zeek-networks"
    changed /etc/cron.d/zeekctl && install_file /etc/cron.d/zeekctl 644 "$TMP/zeek-cron"
    changed /etc/cron.d/rita-import && install_file /etc/cron.d/rita-import 644 "$TMP/rita-cron"
    # Zeek keeps logs forever by default; a week bounds the disk it uses.
    if ! grep -qx 'LogExpireInterval = 7day' "$R$ZEEK_ETC/zeekctl.cfg"; then
        run sed -i -E 's/^#?[[:space:]]*LogExpireInterval[[:space:]]*=.*/LogExpireInterval = 7day/' "$R$ZEEK_ETC/zeekctl.cfg"
        redeploy=1
    fi
    [ "$redeploy" -eq 0 ] || run "$R/opt/zeek/bin/zeekctl" deploy
}

# --- plan ----------------------------------------------------------------------

if [ "$APPLY" -eq 1 ]; then
    say "== jumpbox configure: APPLY =="
else
    say "== jumpbox configure: dry run (nothing will change) =="
fi
plan_root_growth
detect_interfaces
render_network
check_foreign_config
plan_lab_egress
stage "$SYSCTL_FILE" 644 "$TMP/sysctl"
stage "$DNSMASQ_FILE" 644 "$TMP/dnsmasq"
stage "$DNSMASQ_LIMITS_FILE" 644 "$TMP/dnsmasq-limits"
stage "$NETPLAN_FILE" 600 "$TMP/netplan"
if changed "$NETPLAN_FILE" && [ "$NO_TRY" -eq 0 ] && [ "$APPLY" -eq 1 ] && [ ! -t 0 ]; then
    block "netplan try needs a terminal to confirm the new network config (it reverts on its own if you lose access). Run from an interactive shell, or pass --no-try to apply without the safety net."
fi
[ "$DO_TS" -eq 1 ] && plan_tailscale
[ "$DO_SSH" -eq 1 ] && plan_ssh_keys_only
[ "$DO_SSHF" -eq 1 ] && plan_ssh_filter
[ "$DO_ISO" -eq 1 ] && plan_vlan_isolation
[ "$DO_MON" -eq 1 ] && plan_monitoring

if [ "$BLOCKERS" -gt 0 ]; then
    die "$BLOCKERS problem(s) above; nothing was changed"
fi

if [ "$APPLY" -ne 1 ]; then
    [ -n "$GROW_ROOT" ] && run lvextend -r -l +100%FREE "$GROW_ROOT"
    nft_table_activate "$EGRESS_NFT_FILE" "$EGRESS_UNIT_FILE" "$EGRESS_UNIT_NAME"
    changed "$SYSCTL_FILE" && run sysctl -p "$SYSCTL_FILE"
    if changed "$NETPLAN_FILE"; then
        if [ "$NO_TRY" -eq 1 ]; then run netplan apply; else run netplan try --timeout "$TRY_TIMEOUT"; fi
    fi
    changed "$DNSMASQ_LIMITS_FILE" && run systemctl daemon-reload
    if changed "$DNSMASQ_FILE" || changed "$DNSMASQ_LIMITS_FILE" || changed "$NETPLAN_FILE"; then
        run systemctl restart dnsmasq
    fi
    [ "$DO_TS" -eq 1 ] && apply_tailscale
    if [ "$DO_SSH" -eq 1 ] && changed "$SSHD_DROPIN"; then run systemctl try-reload-or-restart ssh; fi
    [ "$DO_SSHF" -eq 1 ] && ssh_filter_activate
    [ "$DO_ISO" -eq 1 ] && nft_table_activate "$VLAN_NFT_FILE" "$VLAN_UNIT_FILE" "$VLAN_UNIT_NAME"
    say ""
    say "Dry run only. Re-run with --apply to make these changes."
    exit 0
fi

# --- apply ---------------------------------------------------------------------

[ -n "$GROW_ROOT" ] && run lvextend -r -l +100%FREE "$GROW_ROOT"

# Before forwarding is switched on, so no lab VLAN ever routes off the jumpbox.
install_nft_table "$EGRESS_NFT_FILE" "$EGRESS_UNIT_FILE" "$EGRESS_UNIT_NAME" \
    "$TMP/lab-egress.nft" "$TMP/lab-egress.service"

if changed "$SYSCTL_FILE"; then
    install_file "$SYSCTL_FILE" 644 "$TMP/sysctl"
    run sysctl -p "$R$SYSCTL_FILE"
fi

# The config goes in before the package: a stock dnsmasq first start listens
# on every interface and can fail on port 53 next to systemd-resolved.
if changed "$DNSMASQ_FILE"; then
    if command -v dnsmasq >/dev/null; then
        dnsmasq --test --conf-file="$TMP/dnsmasq" || die "dnsmasq rejected the generated configuration"
    fi
    install_file "$DNSMASQ_FILE" 644 "$TMP/dnsmasq"
fi
# Before the package too: its first start may already see every VLAN.
if changed "$DNSMASQ_LIMITS_FILE"; then
    install_file "$DNSMASQ_LIMITS_FILE" 644 "$TMP/dnsmasq-limits"
    run systemctl daemon-reload
fi

missing=""
command -v dnsmasq >/dev/null || missing="$missing dnsmasq"
command -v qemu-ga >/dev/null || missing="$missing qemu-guest-agent"
if [ -n "$missing" ]; then
    run apt-get update
    # shellcheck disable=SC2086 # the package list is meant to word-split
    run env DEBIAN_FRONTEND=noninteractive apt-get install -y $missing
    dnsmasq --test --conf-file="$R$DNSMASQ_FILE" || die "dnsmasq rejected $DNSMASQ_FILE"
fi

if changed "$NETPLAN_FILE"; then
    # Validate against a copy of the live tree before touching it.
    mkdir -p "$TMP/np/etc/netplan"
    cp "$R"/etc/netplan/*.yaml "$TMP/np/etc/netplan/" 2>/dev/null || true
    cp "$TMP/netplan" "$TMP/np$NETPLAN_FILE"
    netplan generate --root-dir "$TMP/np" || die "netplan rejected the generated configuration"
    previous="$TMP/netplan.previous"
    [ -f "$R$NETPLAN_FILE" ] && cp -p "$R$NETPLAN_FILE" "$previous"
    install_file "$NETPLAN_FILE" 600 "$TMP/netplan"
    if [ "$NO_TRY" -eq 1 ]; then
        applied=0; run netplan apply && applied=1
    else
        say "netplan try: press ENTER within ${TRY_TIMEOUT}s once you have confirmed access, or it reverts."
        applied=0; run netplan try --timeout "$TRY_TIMEOUT" && applied=1
    fi
    if [ "$applied" -ne 1 ]; then
        if [ -f "$previous" ]; then cp -p "$previous" "$R$NETPLAN_FILE"; else rm -f "$R$NETPLAN_FILE"; fi
        die "the network change was not confirmed; restored ${NETPLAN_FILE}"
    fi
fi

if changed "$DNSMASQ_FILE" || changed "$DNSMASQ_LIMITS_FILE" || changed "$NETPLAN_FILE"; then
    run systemctl enable dnsmasq
    run systemctl restart dnsmasq
fi

[ "$DO_TS" -eq 1 ] && apply_tailscale
[ "$DO_SSH" -eq 1 ] && apply_ssh_keys_only
[ "$DO_SSHF" -eq 1 ] && apply_ssh_filter
[ "$DO_ISO" -eq 1 ] && install_nft_table "$VLAN_NFT_FILE" "$VLAN_UNIT_FILE" "$VLAN_UNIT_NAME" \
    "$TMP/vlan-isolation.nft" "$TMP/vlan-isolation.service"
[ "$DO_MON" -eq 1 ] && apply_monitoring

say ""
say "Done. Re-running with --apply should now report every file unchanged."
