#!/usr/bin/env bash
# Render the per-student Headscale policy from the running portal and apply it.
# Dry-run mode reads both hosts and makes no changes.
set -euo pipefail
# The roster export, node list and policies name every student: owner-only.
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
source "$SCRIPT_DIR/site_env.sh"
source "$SCRIPT_DIR/headscale_peers.sh"

SITE_ENV_FILE="${SITE_ENV_FILE:-$SCRIPT_DIR/site.env}"
load_site_env "$SITE_ENV_FILE" \
    PORTAL_HOST PORTAL_APP_CONTAINER HEADSCALE_HOST HEADSCALE_DIR \
    HEADSCALE_BASE_POLICY HEADSCALE_POLICY_FILE JUMPBOX_SSH JUMPBOX_PEER_WAIT VLAN_BANDS \
    JUMPBOX_TAILNET_STAFF_IPS
for name in PORTAL_HOST PORTAL_APP_CONTAINER HEADSCALE_HOST HEADSCALE_DIR; do
    require_site_var "$name"
done

HEADSCALE_BASE_POLICY="${HEADSCALE_BASE_POLICY:-config/headscale-acl.json}"
HEADSCALE_POLICY_FILE="${HEADSCALE_POLICY_FILE:-/etc/headscale/acl.json}"
# Seconds to wait for the jumpbox to list every roster and staff device after a reload.
JUMPBOX_PEER_WAIT="${JUMPBOX_PEER_WAIT:-60}"
[[ "$JUMPBOX_PEER_WAIT" =~ ^[0-9]+$ ]] \
    || { printf 'ERROR: JUMPBOX_PEER_WAIT must be a number of seconds\n' >&2; exit 1; }
[[ "$HEADSCALE_BASE_POLICY" == /* ]] || HEADSCALE_BASE_POLICY="$REPO_ROOT/$HEADSCALE_BASE_POLICY"
for name in HEADSCALE_DIR HEADSCALE_POLICY_FILE; do
    [[ "${!name}" == /* ]] \
        || { printf 'ERROR: %s must be an absolute path\n' "$name" >&2; exit 1; }
done
for name in PORTAL_APP_CONTAINER HEADSCALE_DIR HEADSCALE_POLICY_FILE; do
    [[ "${!name}" != *"'"* ]] \
        || { printf "ERROR: %s must not contain an apostrophe\n" "$name" >&2; exit 1; }
done
SSH_OPTIONS=(-o BatchMode=yes -o ConnectTimeout=10)

# Run as term_changeover.sh's stage 4, this script gets the changeover's
# roster lock: ROSTER_LOCK_TOKEN and the lock directories ROSTER_LOCK_HS (on
# the Headscale host) and ROSTER_LOCK_PORTAL (on the portal host). Before
# each change on one of those hosts it checks that the changeover still
# holds that lock, and stops if not. With any of the three unset (a run of
# its own) it checks nothing. The jumpbox is a third host the lock does not
# cover, so the jumpbox protection install is not checked.
roster_fence_check() {
    [[ -n "${ROSTER_LOCK_TOKEN:-}" && -n "${ROSTER_LOCK_HS:-}" && -n "${ROSTER_LOCK_PORTAL:-}" ]] || return 0
    local host="$HEADSCALE_HOST" lock="$ROSTER_LOCK_HS"
    [[ "$1" == headscale ]] || { host="$PORTAL_HOST"; lock="$ROSTER_LOCK_PORTAL"; }
    ssh "${SSH_OPTIONS[@]}" "$host" \
        "[ \"\$(sed -n 's/^token=//p' '$lock/owner' 2>/dev/null)\" = '$ROSTER_LOCK_TOKEN' ]" \
        || die "The roster lock $host:$lock is no longer held by the term changeover; stopping before changing $host."
}
# The renderer uses the standard library only; see term_changeover.sh for why
# a POSIX python3 is preferred over the repository venv.
if command -v python3 >/dev/null 2>&1; then
    PYTHON="$(command -v python3)"
elif [[ -x "$REPO_ROOT/.venv/Scripts/python.exe" ]]; then
    PYTHON="$REPO_ROOT/.venv/Scripts/python.exe"
else
    PYTHON="$(command -v python || true)"
fi
POLICY_TOOL="$SCRIPT_DIR/headscale_policy.py"
NETGEN="$SCRIPT_DIR/jumpbox_netgen.py"
# The jumpbox routes the bands scripts/site.env gives jumpbox_configure.sh;
# the policy grants the bands the portal exports. Both must be one layout,
# or students are granted networks the jumpbox does not route.
SITE_BANDS_PY='import importlib.util,json,sys
spec = importlib.util.spec_from_file_location("jumpbox_netgen", sys.argv[2])
netgen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(netgen)
site = " ".join((sys.argv[3] or netgen.DEFAULT_BANDS).split())
with open(sys.argv[1], encoding="utf-8") as handle:
    portal = (json.load(handle).get("config") or {}).get("vlan_bands")
if not isinstance(portal, str):
    raise SystemExit("the portal export has no config.vlan_bands")
portal = " ".join(portal.split())
if portal != site:
    raise SystemExit("the portal exports VLAN_BANDS \"" + portal + "\" but the jumpbox layout "
                     "(VLAN_BANDS in scripts/site.env, else the default) is \"" + site + "\"")'
APPLY=0
PREFLIGHT=0
VERBOSE=0
INVALIDATE=0
APPLY_REVISION=""
TMP_DIR=""

usage() {
    cat <<'EOF'
Usage: scripts/apply_headscale_policy.sh [--apply | --preflight | --invalidate-protection] [--verbose]

Render the Headscale policy that lets each roster student reach only their
own lab networks, their group's networks and the running KOTH arena.

The roster, VLANs, enabled backends, lab CIDRs and VLAN bands are exported
from the running portal. With the proxmox backend, the exported VLAN_BANDS
must equal the jumpbox's (VLAN_BANDS in scripts/site.env, else the default)
or the run refuses before contacting Headscale.
The operator's base policy (HEADSCALE_BASE_POLICY)
supplies every other section and rule; its blanket "autogroup:member" rule
is cut down to its autogroup:self part, and any other rule whose src
includes autogroup:member or "*" must grant only autogroup:self or the
render refuses.

The default dry run reads both hosts, prints the change, and writes nothing.
The change is a summary: how many ACL rules are added, removed or changed,
their positions (acls[N]) and the other sections that differ. It names no
roster login, so it is safe in a shared log, and the peer check below counts
missing devices instead of naming them. --verbose prints the full diff and
names the devices, which names roster logins: use it in a private terminal.
Use --apply to check the policy inside the Headscale container, back up the
current file, install the new one atomically, signal Headscale to reload it,
and verify the read-back (restarting the headscale service once if it differs).
With the proxmox backend enabled, --apply then checks over SSH (JUMPBOX_SSH,
required) that the jumpbox lists every roster device as a peer, waiting up to
JUMPBOX_PEER_WAIT seconds; if any is missing it restarts Headscale once and
checks again, and fails if one still is. A portal without the proxmox backend
has no jumpbox, and the check is skipped.

With the proxmox backend, every run also derives the jumpbox's protection
from the export and Headscale's nodes: every group's and non-ended KOTH
game's internal VLAN, which the tailnet may not reach directly, and the
JUMPBOX_TAILNET_STAFF_IPS exemptions, each verified as a live non-roster
node (a staff device, the portal host). While any VLAN is protected, the
jumpbox must have the staff-only SSH filter and no listener a student could
use as a proxy. --apply then installs the protection file and the lab egress
table on the jumpbox and verifies the loaded table BEFORE it changes the
policy, and after the policy and peer checks it records the protected VLANs
in the portal (scripts/record_protected_vlans.py), which lets Proxmox group
and KOTH deployments on them start. The Headscale watchdog renews that
verification by checking the live jumpbox. Before a planned rollback, run
--invalidate-protection to close those deploys without changing any host's
network configuration. A failed apply does not reopen them.
A dry run compares the jumpbox's installed protection file, lab
egress table and unit, and its loaded table, with the rendered ones: it
reports nothing to do when they match, and names each difference otherwise.

--preflight reads the portal export and checks only what --apply will need:
with the proxmox backend, that JUMPBOX_SSH is set, answers over SSH, and
reports a Running Tailscale. It changes nothing and does not contact
Headscale. term_changeover.sh --apply runs it before its first stage.
EOF
}

die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

cleanup() {
    if [[ -n "$APPLY_REVISION" ]]; then
        portal_protection --cancel-apply <<< "$APPLY_REVISION" >&2 \
            || printf 'ERROR: Could not clear the interrupted apply. See --invalidate-protection.\n' >&2
    fi
    if [[ -n "$TMP_DIR" && -d "$TMP_DIR" ]]; then
        rm -rf -- "$TMP_DIR"
    fi
}
trap cleanup EXIT

while (($#)); do
    case "$1" in
        --apply) APPLY=1 ;;
        --preflight) PREFLIGHT=1 ;;
        --invalidate-protection) INVALIDATE=1 ;;
        --verbose) VERBOSE=1 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "Unknown argument: $1" ;;
    esac
    shift
done
((APPLY + PREFLIGHT + INVALIDATE <= 1)) || die "--apply, --preflight and --invalidate-protection are separate runs."
if ((INVALIDATE)); then
    portal_protection --invalidate || die "Could not close protection admission; do not change the jumpbox."
    exit 0
fi
PEERS_VERBOSE=$VERBOSE
PEERS_VERBOSE_HINT="--verbose"

[[ -x "$PYTHON" ]] || die "Python not found: $PYTHON"
[[ -f "$POLICY_TOOL" ]] || die "Policy renderer not found: $POLICY_TOOL"
[[ -f "$HEADSCALE_BASE_POLICY" ]] || die "Base policy not found: $HEADSCALE_BASE_POLICY"

# Maps the container policy path onto the host file behind the headscale
# container's mount, so the new file can be renamed into place atomically.
HOST_PATH_PY='import json,re,sys
target = sys.argv[1]
best = None
for mount in json.load(sys.stdin) or []:
    dest = (mount.get("Destination") or "").rstrip("/")
    if dest and (target == dest or target.startswith(dest + "/")):
        if best is None or len(dest) > len(best[0]):
            best = (dest, mount.get("Source") or "")
if best is None:
    raise SystemExit(f"{target} is not on a host mount of the headscale container")
host = best[1].rstrip("/") + target[len(best[0]):]
# The path is spliced into remote shell code: plain characters only.
if not re.fullmatch(r"/[A-Za-z0-9._/@+-]+", host):
    raise SystemExit("the host path of the policy file has unsupported characters")
print(host)'

fetch_policy() {
    ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" \
        "cd '$HEADSCALE_DIR' && docker compose exec -T headscale headscale policy get"
}

# Prints nothing when the policy file Headscale serves equals the desired one.
# In file mode `policy get` returns that file, not the policy Headscale has
# loaded, so a match never proves what is enforced.
policy_changes() {
    local current="$TMP_DIR/current.json" detail=()
    ((VERBOSE == 0)) || detail=(--verbose)
    fetch_policy > "$current" || die "Could not read the policy file Headscale serves."
    "$PYTHON" "$POLICY_TOOL" diff "${detail[@]}" "$current" "$TMP_DIR/desired.json" \
        || die "Could not compare the policy file Headscale serves."
}

# Reads only the container's mounts: the full inspect output also holds its
# environment, which can carry secrets.
resolve_host_policy_file() {
    local inspect
    inspect="$(ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" \
        "cd '$HEADSCALE_DIR' && docker inspect --format '{{json .Mounts}}' \"\$(docker compose ps -q headscale)\"")" \
        || die "Could not inspect the headscale container."
    "$PYTHON" -c "$HOST_PATH_PY" "$HEADSCALE_POLICY_FILE" <<< "$inspect" \
        || die "Could not find the host file behind $HEADSCALE_POLICY_FILE."
}

# One SSH session on the Headscale host:
#   - removes upload files older than an hour that an interrupted run left
#     (only names this script gives them);
#   - streams the rendered policy on stdin into an exclusive mktemp file (mode
#     0600) beside the live one, whose removal on exit, hangup, interrupt or
#     termination is registered before the first byte arrives, and checks its
#     SHA-256, so a cut connection installs nothing and leaves nothing;
#   - creates the backup exclusively (set -C: never over an existing file),
#     sets mode 0600 before copying anything into it (a default ACL on the
#     directory can widen a new file's mode), then copies the live file;
#   - gives the new file the live file's owner and mode, and mv within the
#     same directory makes it the live one atomically.
install_policy() {
    local host_file="$1" stamp="$2"
    local backup="$host_file.$stamp" dir="${host_file%/*}" base="${host_file##*/}"
    local digest status=0
    digest="$("$PYTHON" -c 'import hashlib, sys
print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$TMP_DIR/desired.json")" \
        || die "Could not hash the rendered policy."
    roster_fence_check headscale
    ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" "set -e
        umask 077
        staged=''
        trap '[ -z \"\$staged\" ] || rm -f -- \"\$staged\"' EXIT
        trap 'exit 129' HUP
        trap 'exit 130' INT
        trap 'exit 143' TERM
        find '$dir' -maxdepth 1 -type f -mmin +60 \\( -name '.$base.upload-??????' \
            -o -name '$base.????????T??????Z.upload' -o -name '$base.????????T??????Z.tmp' \\) \
            -exec rm -f -- {} +
        staged=\$(mktemp '$dir/.$base.upload-XXXXXX')
        cat > \"\$staged\"
        [ \"\$(sha256sum < \"\$staged\")\" = '$digest  -' ] || exit 4
        cd '$HEADSCALE_DIR'
        test -f '$host_file'
        docker compose exec -T headscale headscale policy check --file /dev/stdin < \"\$staged\" >&2 || exit 3
        test ! -e '$backup'
        (set -C; : > '$backup')
        chmod 600 '$backup'
        cat '$host_file' >> '$backup'
        chown --reference='$host_file' \"\$staged\"
        chmod --reference='$host_file' \"\$staged\"
        mv -f \"\$staged\" '$host_file'
        staged=''" < "$TMP_DIR/desired.json" || status=$?
    case "$status" in
        0) printf '  backup: %s:%s\n' "$HEADSCALE_HOST" "$backup" ;;
        3) die "Headscale rejected the rendered policy; nothing was installed." ;;
        4) die "The rendered policy did not reach $HEADSCALE_HOST intact; nothing was installed." ;;
        *) die "Installing the policy failed; check $HEADSCALE_HOST:$host_file." ;;
    esac
}

# The check install_policy runs, for a policy that is already in place: a
# Headscale upgrade or a hand-installed file can hold a policy it now rejects.
check_policy() {
    ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" \
        "cd '$HEADSCALE_DIR' && docker compose exec -T headscale headscale policy check --file /dev/stdin >&2" \
        < "$TMP_DIR/desired.json" \
        || die "Headscale rejects the rendered policy; not signalling a reload."
}

# Headscale (file policy mode) reloads its policy on SIGHUP; without it the
# server keeps enforcing the old rules although the file already matches.
reload_headscale() {
    roster_fence_check headscale
    ssh "${SSH_OPTIONS[@]}" "$HEADSCALE_HOST" \
        "cd '$HEADSCALE_DIR' && docker compose kill -s HUP headscale >/dev/null" \
        || die "Could not signal Headscale to reload its policy."
}

# The privileged operator may also render an expected table in a scratch
# namespace. The watchdog uses the separately installed, argumentless reader.
read_jumpbox_protection() {
    ssh "${SSH_OPTIONS[@]}" "$JUMPBOX_SSH" "sudo -n python3 -${1:+ $1}" \
        < "$SCRIPT_DIR/jumpbox_protection_state.py"
}

# The files the protection stage installs on the jumpbox: rendered name, path.
JUMPBOX_PROTECTION_FILES=("protection.json:/etc/jumpbox/tailnet-protection.json"
                          "egress.nft:/etc/nftables.d/jumpbox-lab-egress.nft"
                          "egress.service:/etc/systemd/system/jumpbox-lab-egress.service")

# One root shell script on the jumpbox: install the read-only watchdog
# command, stage the three firewall files, check the
# ruleset, move them into place, then start (forwarding goes on only after the
# table loads) or reload the unit, and print the loaded table. The files
# travel base64-encoded inside the script and are decoded by python3, which
# the jumpbox has; base64 flags differ between platforms.
B64_PY='import base64, sys; print(base64.b64encode(open(sys.argv[1], "rb").read()).decode())'
install_jumpbox_protection() {
    local script=$'set -euo pipefail\nR="${JUMPBOX_SYSROOT:-}"\n'
    script+=$'install -d -m 755 "$R/etc/jumpbox" "$R/etc/nftables.d" "$R/etc/systemd/system"\n'
    local src dest encoded
    encoded="$("$PYTHON" -c "$B64_PY" "$SCRIPT_DIR/jumpbox_protection_state.py")" || return 1
    script+=$'check_reader_dir() {\n'
    script+=$'    [ -d "$1" ] && [ ! -L "$1" ] && [ "$(stat -c %u -- "$1")" = 0 ] \\\n'
    script+=$'        && (( (8#$(stat -c %a -- "$1") & 022) == 0 ))\n'
    script+=$'}\n'
    script+=$'if [[ -z "$R" ]]; then\n'
    script+=$'    check_reader_dir /usr || { echo "/usr must be root-owned and not writable by other users" >&2; exit 1; }\n'
    script+=$'    if [[ ! -e /usr/libexec && ! -L /usr/libexec ]]; then mkdir -m 0755 /usr/libexec; fi\n'
    script+=$'    check_reader_dir /usr/libexec || { echo "/usr/libexec must be root-owned and not writable by other users" >&2; exit 1; }\n'
    script+=$'else\n    install -d -m 0755 "$R/usr/libexec"\nfi\n'
    script+=$'reader=""\ntrap \'[ -z "$reader" ] || rm -f -- "$reader"\' EXIT\n'
    script+="reader=\$(mktemp \"\$R$JUMPBOX_PROTECTION_READER.XXXXXX\")"$'\n'
    script+="python3 -c 'import base64, sys; sys.stdout.buffer.write(base64.b64decode(sys.argv[1]))'"
    script+=" '$encoded' > \"\$reader\""$'\n'
    script+=$'chmod 0755 "$reader"\n'
    script+="mv -fT -- \"\$reader\" \"\$R$JUMPBOX_PROTECTION_READER\""$'\n'
    script+=$'reader=""\n'
    for pair in "${JUMPBOX_PROTECTION_FILES[@]}"; do
        src="${pair%%:*}" dest="${pair#*:}"
        encoded="$("$PYTHON" -c "$B64_PY" "$TMP_DIR/$src")" || return 1
        script+="python3 -c 'import base64, sys; sys.stdout.buffer.write(base64.b64decode(sys.argv[1]))'"
        script+=" '$encoded' > \"\$R$dest.new\""$'\n'
        script+="chmod 644 \"\$R$dest.new\""$'\n'
    done
    script+=$'nft -c -f "$R/etc/nftables.d/jumpbox-lab-egress.nft.new"\n'
    for pair in "${JUMPBOX_PROTECTION_FILES[@]}"; do
        dest="${pair#*:}"
        script+="mv -f \"\$R$dest.new\" \"\$R$dest\""$'\n'
    done
    script+=$'systemctl daemon-reload\n'
    script+=$'if systemctl is-active --quiet jumpbox-lab-egress.service; then\n'
    script+=$'    systemctl reload jumpbox-lab-egress.service\n'
    script+=$'else\n    systemctl enable --now jumpbox-lab-egress.service\nfi\n'
    script+=$'nft -j list table inet jumpbox_lab_egress\n'
    ssh "${SSH_OPTIONS[@]}" "$JUMPBOX_SSH" "sudo -n bash -s" <<< "$script" > "$TMP_DIR/egress-live.json"
}

# Compare the installed files and the loaded table with a fresh render.
# Leave the checked read-back for the final record on apply.
jumpbox_differences() {
    local pair paths=() files=() rendered
    for pair in "${JUMPBOX_PROTECTION_FILES[@]}"; do
        paths+=("${pair#*:}")
        files+=("${pair#*:}=$TMP_DIR/${pair%%:*}")
    done
    rendered="$("$PYTHON" -c "$B64_PY" "$TMP_DIR/egress.nft")" || die "Could not encode the rendered lab egress table."
    read_jumpbox_protection "$rendered ${paths[*]}" > "$TMP_DIR/jumpbox-installed.json" \
        || die "Could not read the jumpbox's installed protection as root ($JUMPBOX_SSH needs passwordless sudo)."
    "$PYTHON" "$POLICY_TOOL" jumpbox-diff "$TMP_DIR/jumpbox-installed.json" \
        "$TMP_DIR/protection.json" "${files[@]}" \
        || die "Could not compare the jumpbox's installed protection with the rendered one (above)."
}

jumpbox_dry_run() {
    local differences
    differences="$(jumpbox_differences)"
    if [[ -z "$differences" ]]; then
        printf '  nothing to do on the jumpbox: its protection file, lab egress table and unit match the rendered ones, and the loaded table holds the protection.\n'
        return 0
    fi
    sed 's/^/  jumpbox: /' <<< "$differences"
    printf '  would install the protection file and the lab egress table on the jumpbox, then verify them.\n'
}

# The dry run's portal report: nothing to do when the portal already records
# exactly the protected VLANs (read without changing them), so its group and
# KOTH deployments start; otherwise both sets. The script runs from the
# portal's image: one from an older release has no --show (it would read
# empty stdin as the set to record and fail), so that portal is reported
# unchecked, never as having nothing to do.
portal_record_dry_run() {
    if ! ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" \
        "docker exec '$PORTAL_APP_CONTAINER' grep -q -e --show scripts/record_protected_vlans.py"; then
        printf '  not checked: the protected VLANs the portal records. Its scripts/record_protected_vlans.py has no --show, so the portal runs an older release: upgrade the portal first, then run this dry run again.\n'
        return 0
    fi
    ssh "${SSH_OPTIONS[@]}" "$PORTAL_HOST" \
        "docker exec '$PORTAL_APP_CONTAINER' python scripts/record_protected_vlans.py --show" \
        > "$TMP_DIR/recorded.json" \
        || die "Could not read the protected VLANs the portal records."
    "$PYTHON" -c 'import json, sys
fmt = lambda tags: ", ".join(map(str, sorted(set(tags)))) or "none"
observed = json.load(open(sys.argv[1]))
recorded = observed["vlans"]
wanted = json.load(open(sys.argv[2]))["vlans"]
problem = observed.get("verification_problem")
if sorted(set(recorded)) != sorted(set(wanted)):
    print(f"  portal: it records protected VLAN(s) {fmt(recorded)}; the protection is {fmt(wanted)}. --apply records it.")
elif "verification_problem" not in observed:
    print("  not checked: the portal image does not report live protection verification. Upgrade the portal.")
elif problem:
    print(f"  portal: {problem}; run --apply.")
else:
    print(f"  nothing to do in the portal: it records protected VLAN(s) {fmt(wanted)}.")' \
        "$TMP_DIR/recorded.json" "$TMP_DIR/protection.json" \
        || die "Could not compare the portal's protected VLANs with the protection."
}

# The jumpbox stage: what it must enforce, whether it may, and (with --apply)
# installing and verifying it. Runs before the policy changes.
protection_stage() {
    fetch_nodes > "$TMP_DIR/nodes.json" || die "Could not list Headscale's nodes."
    "$PYTHON" "$POLICY_TOOL" protection "$HEADSCALE_BASE_POLICY" "$TMP_DIR/slots.json" \
        "$TMP_DIR/nodes.json" --staff-ips "${JUMPBOX_TAILNET_STAFF_IPS:-}" > "$TMP_DIR/protection.json" \
        || die "Could not derive the jumpbox's protection (above)."
    printf '  jumpbox protection: %s\n' "$(cat "$TMP_DIR/protection.json")"
    ((APPLY)) || portal_record_dry_run
    if [[ -z "${JUMPBOX_SSH:-}" ]]; then
        printf '  not checked: the jumpbox (JUMPBOX_SSH is unset).\n'
        return 0
    fi
    read_jumpbox_protection --access-only > "$TMP_DIR/jumpbox-facts.json" \
        || die "Could not read the jumpbox's SSH filter and listeners as root ($JUMPBOX_SSH needs passwordless sudo)."
    jumpbox_access_check "$TMP_DIR/jumpbox-facts.json" "$TMP_DIR/protection.json" \
        || die "The jumpbox may not carry protected group or KOTH networks yet (above): require staff-only SSH (docs/JUMPBOX.md) before enabling them."
    "$PYTHON" "$NETGEN" lab-egress --protection "$TMP_DIR/protection.json" > "$TMP_DIR/egress.nft" \
        || die "Could not render the lab egress table."
    "$PYTHON" "$NETGEN" lab-egress-unit > "$TMP_DIR/egress.service" \
        || die "Could not render the lab egress unit."
    if ((APPLY == 0)); then
        jumpbox_dry_run
        return 0
    fi
    roster_fence_check portal
    APPLY_REVISION="$(portal_protection --begin-apply </dev/null | "$PYTHON" -c \
        'import json, sys; print(json.load(sys.stdin)["revision"])')" \
        || die "Could not close protection admission; no network configuration was changed."
    install_jumpbox_protection \
        || die "Installing the lab egress table on the jumpbox failed (above); the policy is unchanged."
    "$PYTHON" "$POLICY_TOOL" verify-egress "$TMP_DIR/egress-live.json" "$TMP_DIR/protection.json" \
        || die "The jumpbox's loaded lab egress table does not match the protection; the policy is unchanged."
    printf '  verified: the lab egress table drops the tailnet to and from VLAN(s) %s.\n' \
        "$("$PYTHON" -c 'import json,sys; print(", ".join(map(str, json.load(open(sys.argv[1]))["vlans"])) or "none")' "$TMP_DIR/protection.json")"
}

# Last: the portal lets deployments on the protected VLANs start.
record_protection() {
    local differences
    portal_protection --snapshot </dev/null > "$TMP_DIR/protection-snapshot.json" \
        || die "Could not read the portal's protection state; re-run --apply."
    differences="$(jumpbox_differences)"
    if [[ -n "$differences" ]]; then
        sed 's/^/  jumpbox: /' <<< "$differences" >&2
        die "The jumpbox no longer matches the rendered protection; re-run --apply."
    fi
    jumpbox_access_check "$TMP_DIR/jumpbox-installed.json" "$TMP_DIR/protection.json" \
        || die "The jumpbox no longer passes the SSH filter and listener check; re-run --apply."
    roster_fence_check portal
    protection_observation "$TMP_DIR/protection-snapshot.json" "$TMP_DIR/jumpbox-installed.json" \
        "$TMP_DIR/protection.json" "$APPLY_REVISION" | portal_protection \
        || die "The portal did not record the checked protection; re-run --apply."
    APPLY_REVISION=""
    printf '  recorded the protected VLANs in the portal.\n'
}

verify_jumpbox_peers() {
    local missing=""
    if ((PROXMOX_ENABLED == 0)); then
        printf '  Proxmox jumpbox peer check skipped: proxmox backend not enabled.\n'
        return 0
    fi
    fetch_nodes > "$TMP_DIR/nodes.json" || die "Could not list Headscale's nodes."
    if ! wait_for_peers; then
        printf '  the jumpbox does not list these devices as peers; restarting Headscale once:\n'
        describe_missing | sed 's/^/    /'
        roster_fence_check headscale
        restart_headscale
        wait_for_peers || die "After one Headscale restart the jumpbox ($JUMPBOX_SSH) still does not list" \
            "these devices as peers, so they cannot reach their labs:" \
            "$(missing_line)." \
            "Check 'headscale nodes list-routes' and 'tailscale debug netmap' on the jumpbox."
    fi
    printf '  verified: the jumpbox lists every roster device as a peer.\n'
    ! has_staff_peers || printf '  verified: the jumpbox lists every JUMPBOX_TAILNET_STAFF_IPS device as a peer.\n'
}

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/headscale-policy.XXXXXX")"
chmod 700 "$TMP_DIR"

mode="DRY RUN (read-only)"
((APPLY == 0)) || mode=APPLY
((PREFLIGHT == 0)) || mode="PREFLIGHT (read-only)"
printf 'Headscale policy: %s\n' "$mode"
fetch_slots > "$TMP_DIR/slots.json" || die "Could not export network slots from the portal."
"$PYTHON" "$POLICY_TOOL" render "$HEADSCALE_BASE_POLICY" "$TMP_DIR/slots.json" > "$TMP_DIR/desired.json" \
    || die "Could not render the Headscale policy."
# The jumpbox serves only the Proxmox labs; a cloud-only portal has none to check.
PROXMOX_ENABLED="$(proxmox_enabled "$TMP_DIR/slots.json")" \
    || die "Could not read the enabled backends from the portal's export."
if ((PROXMOX_ENABLED)); then
    "$PYTHON" -c "$SITE_BANDS_PY" "$TMP_DIR/slots.json" "$NETGEN" "${VLAN_BANDS:-}" \
        || die "Set the same VLAN_BANDS in the portal's .env and scripts/site.env (then re-run jumpbox_configure.sh) before applying the policy."
fi

# What --apply needs before it may change anything, checked on its own so that
# term_changeover.sh can run it before its first destructive stage.
if ((PREFLIGHT)); then
    if ((PROXMOX_ENABLED == 0)); then
        printf '  Proxmox jumpbox peer check skipped: proxmox backend not enabled.\n'
    else
        require_site_var JUMPBOX_SSH
        read_jumpbox_status
        state="$(jumpbox_backend_state)"
        [[ "$state" == Running ]] \
            || die "The jumpbox's Tailscale ($JUMPBOX_SSH) is $state, not Running: no student can reach a lab, and the policy stage's peer check would fail. Bring it up first."
        printf '  ready: the jumpbox (%s) answers and its Tailscale is Running.\n' "$JUMPBOX_SSH"
    fi
    printf '  preflight passed: --apply can apply and check the policy.\n'
    exit 0
fi
# Before any change: with Proxmox, a reload nothing can check is never applied.
((APPLY == 0 || PROXMOX_ENABLED == 0)) || require_site_var JUMPBOX_SSH

((PROXMOX_ENABLED == 0)) || protection_stage

policy_stage() {
    local changes readback host_file
    changes="$(policy_changes)"
    if [[ -z "$changes" ]]; then
        if ((APPLY == 0)); then
            printf '  nothing to do: the policy file Headscale serves matches the rendered one.\n'
            printf '  not checked: which policy Headscale has loaded; --apply signals a reload.\n'
            return 0
        fi
        # An earlier --apply can have installed this file and then failed to
        # signal, leaving Headscale on the old rules; SIGHUP is safe to repeat.
        printf '  nothing to install: the policy file Headscale serves matches the rendered one.\n'
        check_policy
        reload_headscale
        printf '  signalled Headscale to reload that file.\n'
        verify_jumpbox_peers
        return 0
    fi
    printf '%s\n' "$changes"
    if ((APPLY == 0)); then
        printf '  would check, back up, install, reload, and verify the rendered policy.\n'
        return 0
    fi

    host_file="$(resolve_host_policy_file)"
    install_policy "$host_file" "$(date -u +%Y%m%dT%H%M%SZ)"
    reload_headscale
    readback="$(policy_changes)"
    if [[ -n "$readback" ]]; then
        # A single-file bind mount keeps showing the replaced file until restart.
        printf '  read-back differs; restarting the headscale service once.\n'
        roster_fence_check headscale
        restart_headscale
        readback="$(policy_changes)"
        [[ -z "$readback" ]] || die "The policy file Headscale serves still differs after one restart."
    fi
    printf '  verified: the policy file Headscale serves matches the rendered one.\n'
    verify_jumpbox_peers
}

policy_stage
((APPLY == 0 || PROXMOX_ENABLED == 0)) || record_protection
