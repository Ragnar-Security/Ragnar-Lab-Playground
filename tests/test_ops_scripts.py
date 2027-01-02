"""Operator scripts must reject incomplete site config before touching hosts."""

import base64
import csv
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts.headscale_policy import canonical, policy_inputs, render

ROOT = Path(__file__).resolve().parent.parent
TERM_CHANGEOVER = ROOT / "scripts" / "term_changeover.sh"
HEADSCALE_CHANGEOVER = ROOT / "scripts" / "headscale_term_changeover.sh"
APPLY_POLICY = ROOT / "scripts" / "apply_headscale_policy.sh"

TERM_REQUIRED = [
    "PORTAL_HOST",
    "PORTAL_DIR",
    "PORTAL_COMPOSE",
    "PORTAL_APP_CONTAINER",
    "HEADSCALE_HOST",
    "HEADSCALE_DIR",
    "HEADSCALE_KEEP_USER",
    "HEADSCALE_STAFF",
    "EMAIL_DOMAIN",
    "REMOTE_BACKUP_DIR",
    "KEY_DAYS",
]
HEADSCALE_REQUIRED = [
    "HEADSCALE_KEEP_USER",
    "HEADSCALE_STAFF",
    "EMAIL_DOMAIN",
    "KEY_DAYS",
]
POLICY_REQUIRED = [
    "PORTAL_HOST",
    "PORTAL_APP_CONTAINER",
    "HEADSCALE_HOST",
    "HEADSCALE_DIR",
]
POLICY_INPUTS = ["HEADSCALE_BASE_POLICY", "HEADSCALE_POLICY_FILE", "POLICY_VIEW", "CHECK_FAIL",
                 "RELOAD_FAIL", "JUMPBOX_SSH", "JUMPBOX_PEER_WAIT", "PEERS", "TS_BACKEND",
                 "HEADSCALE_WATCHDOG_STATE", "HEADSCALE_WATCHDOG_MIN_RESTART_INTERVAL"]
# term_changeover.sh reads this exact line from the policy stage's dry run.
POLICY_FILE_CURRENT = "  nothing to do: the policy file Headscale serves matches the rendered one."
# ...and, when its jumpbox stage ran, these lines of the same dry run.
JUMPBOX_PROTECTION = '  jumpbox protection: {"staff_ips": [], "vlans": [400]}'
JUMPBOX_CURRENT = ("  nothing to do on the jumpbox: its protection file, lab egress table and unit "
                   "match the rendered ones, and the loaded table holds the protection.")
PORTAL_CURRENT = "  nothing to do in the portal: it records protected VLAN(s) 400."
PORTAL_STALE = "  portal: it records protected VLAN(s) none; the protection is 400. --apply records it."
JUMPBOX_STALE = ("  jumpbox: jumpbox-lab-egress.service is not active\n"
                 "  would install the protection file and the lab egress table on the jumpbox, "
                 "then verify them.")


def _copy_changeover_tools(repo: Path) -> None:
    """The changeover scripts plus the band modules build_students_merged.py
    reads the roster cap through."""
    for name in ("term_changeover.sh", "headscale_term_changeover.sh", "site_env.sh",
                 "build_students_merged.py", "purge_roster.sql", "jumpbox_netgen.py"):
        shutil.copy(ROOT / "scripts" / name, repo / "scripts" / name)
    (repo / "app" / "backends").mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / "app" / "backends" / "network_slots.py",
                repo / "app" / "backends" / "network_slots.py")


def _plan_line(kind: str, names) -> str:
    """A `plan:` line as headscale_term_changeover.sh prints it."""
    names = sorted(names)
    digest = hashlib.sha256("".join(name + "\n" for name in names).encode()).hexdigest()
    return f"plan: {kind} {len(names)} {digest}"


def _inventory(users, keys=None, key_file="", mode="600") -> str:
    """The JSON line term_changeover.sh's Headscale inventory prints. users:
    (id, name) pairs; keys: {name: [(key id, key value, live)]}."""
    ids = {name: uid for uid, name in users}
    return json.dumps({
        "users": [{"id": uid, "name": name} for uid, name in users],
        "keys": {str(ids[name]): [{"id": kid, "live": live, "created_at": "1:0"} for kid, _, live in items]
                 for name, items in (keys or {}).items()},
        "key_index": {hashlib.sha256(value.encode()).hexdigest(): [ids[name], kid, "1:0"]
                      for name, items in (keys or {}).items() for kid, value, _ in items},
        "key_file_mode": None if key_file is None else mode,
        "key_file": None if key_file is None else base64.b64encode(key_file.encode()).decode(),
    })


def _clean_env(tmp_path: Path, **values: str) -> dict[str, str]:
    env = dict(os.environ)
    for name in set(TERM_REQUIRED + HEADSCALE_REQUIRED + POLICY_REQUIRED + POLICY_INPUTS):
        env.pop(name, None)
    env.update(values)
    env.setdefault("SITE_ENV_FILE", str(tmp_path / "missing-site.env"))
    return env


@pytest.mark.parametrize("missing_index", range(len(TERM_REQUIRED)))
def test_term_changeover_names_each_missing_site_variable(tmp_path, missing_index):
    supplied = {name: "configured" for name in TERM_REQUIRED[:missing_index]}
    result = subprocess.run(
        ["bash", str(TERM_CHANGEOVER)],
        env=_clean_env(tmp_path, **supplied),
        capture_output=True,
        text=True,
        timeout=10,
    )

    missing = TERM_REQUIRED[missing_index]
    assert result.returncode != 0
    assert missing in result.stderr


@pytest.mark.parametrize("missing_index", range(len(HEADSCALE_REQUIRED)))
def test_headscale_changeover_names_each_missing_site_variable(tmp_path, missing_index):
    supplied = {name: "configured" for name in HEADSCALE_REQUIRED[:missing_index]}
    result = subprocess.run(
        ["bash", str(HEADSCALE_CHANGEOVER)],
        env=_clean_env(tmp_path, **supplied),
        capture_output=True,
        text=True,
        timeout=10,
    )

    missing = HEADSCALE_REQUIRED[missing_index]
    assert result.returncode != 0
    assert missing in result.stderr


def test_term_changeover_forwards_headscale_config_to_remote_helper(tmp_path):
    config = tmp_path / "site.env"
    config.write_text(
        "\n".join(
            [
                "PORTAL_HOST=portal-host",
                "PORTAL_DIR=/opt/lab-playground",
                "PORTAL_COMPOSE=docker-compose.prod.yml",
                "PORTAL_APP_CONTAINER=lab-playground",
                "HEADSCALE_HOST=headscale-host",
                "HEADSCALE_DIR=/opt/headscale",
                "HEADSCALE_KEEP_USER=keep-user",
                "HEADSCALE_STAFF='staff-one, staff-two'",
                "EMAIL_DOMAIN=example.edu",
                "REMOTE_BACKUP_DIR=/var/backups/lab-playground",
                "KEY_DAYS=45d",
            ]
        )
        + "\n"
    )
    roster = tmp_path / "roster.csv"
    roster.write_text("SIS User ID,SIS Login ID\n1001,student1\n")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh_log = tmp_path / "ssh.log"
    inventory = _inventory([(1, "keep-user"), (2, "staff-two")],
                           key_file="student1,student1@example.edu,fake-key\n")
    keys = base64.b64encode(b"student1,student1@example.edu,fake-key\n").decode()
    ssh = bin_dir / "ssh"
    ssh.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$*\" >> \"$SSH_LOG\"\n"
        "case \"$*\" in\n"
        "  *'headscale version'*) printf 'headscale version v0.29.8\\n' ;;\n"
        f"  *headscale_inventory*) printf '%s\\n' '{inventory}' ;;\n"
        f"  *\"python3 -c\"*) printf '%s\\n%s\\n' '{_plan_line('remove', [])}' "
        f"'{_plan_line('create', ['student1'])}' ;;\n"
        f"  *\"base64 -w0 students_with_keys.csv\"*) printf '%s' '{keys}' ;;\n"
        "esac\n"
        "exit 0\n"
    )
    ssh.chmod(ssh.stat().st_mode | stat.S_IEXEC)

    env = _clean_env(
        tmp_path,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        SITE_ENV_FILE=str(config),
        SSH_LOG=str(ssh_log),
    )
    result = subprocess.run(
        ["bash", str(TERM_CHANGEOVER), str(roster)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert "Headscale plans disagree" not in result.stderr
    helper_call = next(
        line for line in ssh_log.read_text().splitlines()
        if "python3 -c" in line and "headscale_inventory" not in line
    )
    forwarded = helper_call.replace("\\,", ",").replace("\\ ", " ")
    assert "HEADSCALE_KEEP_USER=keep-user" in forwarded
    assert "HEADSCALE_STAFF=staff-one, staff-two" in forwarded
    assert "EMAIL_DOMAIN=example.edu" in forwarded
    assert "KEY_DAYS=45d" in forwarded


def test_term_changeover_delivers_roster_readable_only_by_owner_and_app_group(tmp_path):
    # The live roster holds reusable VPN keys. The app container runs as
    # uid/gid 1000 (Dockerfile.prod), so group 1000 + 0640 is enough for it
    # and keeps the file away from every other account on the portal host.
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "data").mkdir()
    _copy_changeover_tools(repo)
    # The policy stage (and its preflight) is not what this test is about.
    _executable(repo / "scripts" / "apply_headscale_policy.sh", "#!/usr/bin/env bash\necho 'Headscale policy: stub'\n")
    config = tmp_path / "site.env"
    config.write_text(
        "\n".join(
            [
                "PORTAL_HOST=portal-host",
                "PORTAL_DIR=/opt/lab-playground",
                "PORTAL_COMPOSE=docker-compose.prod.yml",
                "PORTAL_APP_CONTAINER=lab-playground",
                "HEADSCALE_HOST=headscale-host",
                "HEADSCALE_DIR=/opt/headscale",
                "HEADSCALE_KEEP_USER=keep-user",
                "HEADSCALE_STAFF=staff-one",
                "EMAIL_DOMAIN=example.edu",
                f"REMOTE_BACKUP_DIR={tmp_path / 'backups'}",
                "KEY_DAYS=45d",
            ]
        )
        + "\n"
    )
    roster = tmp_path / "roster.csv"
    roster.write_text("SIS User ID,SIS Login ID\n1001,student1\n")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh_log = tmp_path / "ssh.log"
    key_line = "student1,student1@example.edu,fake-key\n"
    inventory = _inventory([(1, "keep-user"), (2, "student1")],
                           {"student1": [(5, "fake-key", True)]}, key_file=key_line)
    keys = base64.b64encode(key_line.encode()).decode()
    ssh = bin_dir / "ssh"
    ssh.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n=====\\n' \"$*\" >> \"$SSH_LOG\"\n"
        "case \"$*\" in\n"
        "  *'headscale version'*) printf 'headscale version v0.29.8\\n' ;;\n"
        f"  *headscale_inventory*) printf '%s\\n' '{inventory}' ;;\n"
        "  *\"mkdir -m 700\"*) printf 'ACQUIRED\\n' ;;\n"
        f"  *\"python3 -c\"*) printf '%s\\n%s\\n' '{_plan_line('remove', [])}' "
        f"'{_plan_line('create', [])}' ;;\n"
        f"  *\"base64 -w0 students_with_keys.csv\"*) printf '%s' '{keys}' ;;\n"
        f"  *\"cat '\"*) printf '%s' '{key_line}' ;;\n"
        "  *\"echo absent\"*) printf 'absent\\n' ;;\n"
        "  *sha256sum*) printf 'missing' ;;\n"
        # No deployment in progress and no live student machine.
        "  *'exec mysql'*) if grep -q vmid_reservations; then printf '0\\t0\\n'; fi ;;\n"
        "esac\n"
        "exit 0\n"
    )
    ssh.chmod(ssh.stat().st_mode | stat.S_IEXEC)
    scp = bin_dir / "scp"
    scp.write_text("#!/bin/sh\nexit 0\n")
    scp.chmod(scp.stat().st_mode | stat.S_IEXEC)

    env = _clean_env(
        tmp_path,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        SITE_ENV_FILE=str(config),
        SSH_LOG=str(ssh_log),
    )
    subprocess.run(
        ["bash", str(repo / "scripts" / "term_changeover.sh"), "--apply", str(roster)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    delivery = next(
        call
        for call in ssh_log.read_text().split("\n=====\n")
        if "mv -f --" in call and "students_merged.csv" in call
    )
    # The roster is staged in a new mktemp file (0600), widened to 0640 with
    # group 1000 (PORTAL_ROSTER_GID's default) only just before it replaces
    # the live file, and only once its owner, group and mode are checked.
    assert "mktemp" in delivery
    assert 'chgrp 1000 "$staged"' in delivery
    assert 'chmod 640 "$staged"' in delivery
    assert not re.search(r"chmod\s+0?644\b", delivery), delivery
    assert (delivery.index("mktemp") < delivery.index("chmod 640") < delivery.index("stat -c")
            < delivery.index("mv -f --"))


def test_legacy_shared_student_password_is_gone_from_repo():
    pattern = "Change" + "Me2026"
    found = subprocess.run(
        ["git", "grep", "-l", "-i", pattern, "--", ".", ":!tests/test_ops_scripts.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert found.stdout == ""


# ---- scripts/apply_headscale_policy.sh --------------------------------------
#
# ssh runs the remote command locally, scp copies, and docker emulates the two
# containers against files under tmp_path, so every assertion is about the
# resulting files and the order of events, not about mock calls.

POLICY_SLOTS = {
    "config": {
        "enabled_backends": ["proxmox", "aws"],
        "aws_lab_cidr": "172.20.0.0/16",
        "gcp_lab_cidr": "172.21.0.0/16",
        "vlan_bands": "entry:100-199:0:0 internal:200-299:100:1 group-entry:300-399:200:2 group-internal:400-500:300:4",
    },
    "users": [
        {"login": "alice", "entry_vlan": 100, "internal_vlan": 200},
        {"login": "bob", "entry_vlan": 101, "internal_vlan": 201},
    ],
    "groups": [{"slug": "red-team", "members": ["alice", "bob"],
                "entry_vlan": 300, "internal_vlan": 400}],
    "koth": [],
}
EXAMPLE_POLICY = json.loads((ROOT / "config" / "headscale-acl.example.json").read_text())

SSH_STUB = """#!/bin/bash
while [ "$1" = "-o" ]; do shift 2; done
host="$1"; shift
printf 'ssh %s %s\\n=====\\n' "$host" "$*" >> "$SSH_LOG"
if [ "$host" = unreachable-host ]; then
    echo "ssh: connect to host $host port 22: No route to host" >&2; exit 255
fi
exec /bin/sh -c "$*"
"""
SCP_STUB = """#!/bin/bash
while [ "$1" = "-o" ]; do shift 2; done
printf 'scp %s\\n=====\\n' "$*" >> "$SSH_LOG"
cp "$1" "${2#*:}"
"""
DOCKER_STUB = """#!/usr/bin/env python3
import hashlib, json, os, shutil, sys
args = sys.argv[1:]
policy = os.environ["HOST_POLICY"]
loaded = os.environ["LOADED_POLICY"]
view = os.environ.get("POLICY_VIEW", "live")
record = os.environ["RECORD_FILE"]
state = record + ".state"
def protection_status():
    return open(state).read() if os.path.exists(state) else "verified"
def event(text):
    with open(os.environ["DOCKER_LOG"], "a") as log:
        log.write(text + "\\n")
def digest(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()
if args[:1] == ["exec"] and "grep" in args and "scripts/record_protected_vlans.py" in args:
    # The probe for --show: an older portal image's script has none, and
    # reads stdin even when given it.
    event("probe protected vlans --show")
    sys.exit(1 if os.environ.get("OLD_PORTAL") else 0)
elif args[:1] == ["exec"] and "scripts/record_protected_vlans.py" in args and "--show" in args:
    if os.environ.get("OLD_PORTAL"):
        sys.exit("ERROR: Expecting value: line 1 column 1 (char 0)")
    event("read protected vlans")
    recorded = json.load(open(record))["vlans"] if os.path.exists(record) else []
    problem = None if protection_status() == "verified" else "the portal has no verified jumpbox protection"
    print(json.dumps({"vlans": sorted(recorded), "verification_problem": problem}))
elif args[:1] == ["exec"] and "scripts/record_protected_vlans.py" in args:
    if adapter := os.environ.get("PROTECTION_PORTAL_ADAPTER"):
        flags = args[args.index("scripts/record_protected_vlans.py") + 1:]
        os.execv(sys.executable, [sys.executable, adapter, *flags])
    command = args[-1]
    if command == "--begin-apply":
        event("close protection admission")
        open(state, "w").write("applying")
        print(json.dumps({"revision": "a" * 32}))
    elif command == "--snapshot":
        print(json.dumps({"revision": "a" * 32, "status": protection_status(), "observed_at": 100,
                          "vlans": [], "problem": "the portal has no verified jumpbox protection"}))
    elif command == "--refresh":
        json.load(sys.stdin)
    elif command in {"--invalidate", "--cancel-apply"}:
        open(state, "w").write("unverified")
    else:
        event("record protected vlans")
        if os.environ.get("RECORD_FAIL"):
            sys.exit("cannot record")
        data = json.load(sys.stdin)
        if not data["live"]["file_sha256"]:
            sys.exit("cannot record without proof")
        open(state, "w").write("verified")
        open(record, "w").write(json.dumps({key: data[key] for key in ("vlans", "staff_ips")}))
        print("recorded")
elif args[:1] == ["exec"]:
    event("exec " + " ".join(args[1:]))
    sys.stdout.write(open(os.environ["SLOTS_FILE"]).read())
elif args == ["inspect", "--format", "{{json .Mounts}}", "headscale-cid"]:
    print(json.dumps([
        {"Type": "bind", "Source": os.environ["HOST_DATA"], "Destination": "/var/lib/headscale"},
        {"Type": "bind", "Source": os.path.dirname(policy) + "/", "Destination": "/etc/headscale"},
    ]))
elif args == ["compose", "ps", "-q", "headscale"]:
    print("headscale-cid")
elif args == ["compose", "exec", "-T", "headscale", "headscale", "policy", "get"]:
    event("policy get")
    sys.stdout.write(open(policy if view == "live" else loaded).read())
elif args == ["compose", "exec", "-T", "headscale", "headscale", "policy", "check", "--file", "/dev/stdin"]:
    data = sys.stdin.read()
    event("policy check while-installed=" + digest(policy))
    if os.environ.get("CHECK_FAIL"):
        sys.exit("policy check failed")
    json.loads(data)
elif args == ["compose", "kill", "-s", "HUP", "headscale"]:
    event("reload headscale")
    if os.environ.get("RELOAD_FAIL"):
        sys.exit("cannot kill container")
    # `policy get` reads the file; what Headscale enforces changes only here.
    # A single-file bind mount ("stale") still shows the replaced inode.
    if view == "live":
        shutil.copy(policy, loaded)
elif args == ["compose", "restart", "headscale"]:
    event("restart headscale")
    open(os.environ["RESTART_MARK"], "a").close()
    if view == "stale":
        shutil.copy(policy, loaded)
elif args == ["compose", "exec", "-T", "headscale", "headscale", "nodes", "list", "-o", "json"]:
    event("nodes list")
    sys.stdout.write(open(os.environ["NODES_FILE"]).read())
else:
    event("unexpected " + " ".join(args))
    sys.exit(97)
"""
# `tailscale status --json` on the jumpbox. PEERS: "present" lists every node,
# "after-restart" only once Headscale has restarted, "never" none of them.
# PEERS_HIDDEN: addresses left out until Headscale has restarted (for good
# with PEERS_HIDDEN_FOREVER).
TAILSCALE_STUB = """#!/usr/bin/env python3
import json, os, sys
assert sys.argv[1:] == ["status", "--json"], sys.argv
with open(os.environ["DOCKER_LOG"], "a") as log:
    log.write("jumpbox status\\n")
mode = os.environ.get("PEERS", "present")
shown = mode == "present" or (mode == "after-restart" and os.path.exists(os.environ["RESTART_MARK"]))
nodes = json.load(open(os.environ["NODES_FILE"])) if shown else []
if os.environ.get("PEERS_HIDDEN_FOREVER") or not os.path.exists(os.environ["RESTART_MARK"]):
    hidden = set(os.environ.get("PEERS_HIDDEN", "").split(","))
    nodes = [n for n in nodes if not hidden & set(n["ip_addresses"])]
print(json.dumps({"BackendState": os.environ.get("TS_BACKEND", "Running"),
                  "Peer": {f"nodekey:{n['id']}": {"TailscaleIPs": n["ip_addresses"]} for n in nodes}}))
"""
# The jumpbox side of the protection stage. sudo runs the command as is; the
# remote script writes under $JUMPBOX_SYSROOT; nft answers the staff-only SSH
# table (absent with NO_SSH_FILTER, holding SSH_STAFF) and reads the installed
# lab egress table back from its file (an empty set with EGRESS_LIE); ss lists
# the listeners in SS_OUT.
SUDO_STUB = """#!/bin/bash
[ "$1" = -n ] && shift
if [ "$1" = /usr/libexec/jumpbox-protection-state ]; then
    [ "$#" = 1 ] && [ -x "$JUMPBOX_SYSROOT$1" ] || exit 1
    exec python3 - < "$JUMPBOX_SYSROOT$1"
fi
exec "$@"
"""
# `unshare --net`: the dry run loads the rendered table into a scratch network
# namespace; NFT_SCRATCH tells the nft stub which ruleset it is in.
UNSHARE_STUB = """#!/bin/bash
[ "$1" = --net ] || { echo "unexpected unshare $*" >&2; exit 97; }
shift
[ -n "${UNSHARE_FAIL:-}" ] && { echo "unshare: Operation not permitted" >&2; exit 1; }
NFT_SCRATCH=1 exec "$@"
"""
JUMPBOX_NFT_STUB = """#!/usr/bin/env python3
import json, os, re, sys
args = sys.argv[1:]
def event(text):
    with open(os.environ["DOCKER_LOG"], "a") as log:
        log.write(text + "\\n")
if args[:2] == ["-c", "-f"]:
    event("jumpbox nft check")
    sys.exit(1 if os.environ.get("NFT_CHECK_FAIL") else 0)
if args == ["-j", "list", "table", "inet", "jumpbox_ssh"]:
    if os.environ.get("NO_SSH_FILTER"):
        sys.exit("Error: No such file or directory")
    staff = [s for s in os.environ.get("SSH_STAFF", "").split(",") if s]
    print(json.dumps({"nftables": [
        {"table": {"family": "inet", "name": "jumpbox_ssh"}},
        {"set": {"name": "staff_v4", "type": "ipv4_addr", "elem": staff}},
        {"rule": {"chain": "input", "expr": [{"match": {"right": 22}}, {"counter": {}}, {"drop": None}]}}]}))
    sys.exit(0)
scratch = os.environ.get("NFT_SCRATCH")
scratch_file = os.environ["JUMPBOX_SYSROOT"] + "/scratch-netns.nft"
if args == ["-f", "/dev/stdin"] and scratch:
    if os.environ.get("NFT_SCRATCH_FAIL"):
        sys.exit("Error: scratch load failed")
    open(scratch_file, "w").write(sys.stdin.read())
    sys.exit(0)
if args == ["-j", "list", "table", "inet", "jumpbox_lab_egress"]:
    # The loaded table: the installed file (or NFT_LIVE_FILE) on the host,
    # the file just loaded inside a scratch network namespace. Handles and
    # counter values differ between the two, as they do on a real host.
    if scratch:
        path = scratch_file
    else:
        event("jumpbox egress read-back")
        path = os.environ.get("NFT_LIVE_FILE") or (
            os.environ["JUMPBOX_SYSROOT"] + "/etc/nftables.d/jumpbox-lab-egress.nft")
    try:
        text = open(path).read()
    except FileNotFoundError:
        sys.exit("Error: No such file or directory")
    handle = iter(range(1 if scratch else 40, 1000))
    items = [{"metainfo": {"version": "1.0.9"}},
             {"table": {"family": "inet", "name": "jumpbox_lab_egress", "handle": next(handle)}}]
    for name, body in re.findall(r"set (\\w+) \\{(.*)\\}", text):
        m = re.search(r"elements = \\{(.*?)\\}", body)
        elem = [e.strip().strip('"') for e in m.group(1).split(",")] if m else []
        if os.environ.get("EGRESS_LIE") and not scratch:
            elem = []
        items.append({"set": {"family": "inet", "table": "jumpbox_lab_egress", "name": name,
                              "handle": next(handle), "elem": elem}})
    m = re.search(r"type (\\w+) hook (\\w+) priority (-?\\d+); policy (\\w+);", text)
    if m:
        items.append({"chain": {"family": "inet", "table": "jumpbox_lab_egress", "name": "forward",
                                "handle": next(handle), "type": m.group(1), "hook": m.group(2),
                                "prio": int(m.group(3)), "policy": m.group(4)}})
    in_chain = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("chain "):
            in_chain = True
            continue
        if not in_chain or line.startswith("type ") or line in ("}", ""):
            continue
        expr = [{"text": line.replace(" counter", "")}]
        if "@tailnet_internal" in line:
            expr.append({"match": {"right": "@tailnet_internal"}})
        if " counter" in line:
            expr.append({"counter": {"packets": 0 if scratch else 7, "bytes": 0 if scratch else 588}})
        if line.endswith("drop"):
            expr.append({"drop": None})
        items.append({"rule": {"family": "inet", "table": "jumpbox_lab_egress", "chain": "forward",
                               "handle": next(handle), "expr": expr}})
    print(json.dumps({"nftables": items}))
    sys.exit(0)
sys.exit("unexpected nft " + " ".join(args))
"""
SS_STUB = """#!/bin/bash
printf '%s\\n' "${SS_OUT:-tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:((\\"sshd\\",pid=1,fd=3))
udp UNCONN 0 0 10.100.0.1:53 0.0.0.0:* users:((\\"dnsmasq\\",pid=2,fd=4))
udp UNCONN 0 0 127.0.0.53%lo:53 0.0.0.0:* users:((\\"systemd-resolve\\",pid=3,fd=5))
tcp LISTEN 0 4096 100.64.0.3:41641 0.0.0.0:* users:((\\"tailscaled\\",pid=4,fd=6))}"
"""
JUMPBOX_SYSTEMCTL_STUB = """#!/bin/bash
if [ "$*" = "is-active --quiet jumpbox-ssh-filter.service" ]; then
    [ -z "${NO_SSH_FILTER:-}${SSH_FILTER_INACTIVE:-}" ] || exit 3
    exit 0
fi
printf 'jumpbox systemctl %s\\n' "$*" >> "$DOCKER_LOG"
case "$1" in
    is-active) [ -f "$JUMPBOX_SYSROOT/egress-active" ] || exit 3 ;;
    enable) touch "$JUMPBOX_SYSROOT/egress-active" ;;
esac
"""
POLICY_NODES = [
    {"id": 1, "given_name": "alice-laptop", "user": {"name": "alice"},
     "ip_addresses": ["100.64.0.1"], "expiry": {"seconds": -62135596800}},
    {"id": 2, "given_name": "bob-laptop", "user": {"name": "bob"},
     "ip_addresses": ["100.64.0.2"], "expiry": {"seconds": -62135596800}},
]


def _executable(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _policy_rig(tmp_path: Path, **extra: str):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _executable(bin_dir / "ssh", SSH_STUB)
    _executable(bin_dir / "scp", SCP_STUB)
    _executable(bin_dir / "docker", DOCKER_STUB)
    _executable(bin_dir / "tailscale", TAILSCALE_STUB)
    _executable(bin_dir / "sudo", SUDO_STUB)
    _executable(bin_dir / "nft", JUMPBOX_NFT_STUB)
    _executable(bin_dir / "unshare", UNSHARE_STUB)
    _executable(bin_dir / "ss", SS_STUB)
    _executable(bin_dir / "systemctl", JUMPBOX_SYSTEMCTL_STUB)
    (tmp_path / "jumpbox").mkdir()
    nodes = tmp_path / "nodes.json"
    nodes.write_text(json.dumps(POLICY_NODES))
    headscale_dir = tmp_path / "headscale"
    config_dir = headscale_dir / "config"
    config_dir.mkdir(parents=True)
    (headscale_dir / "data").mkdir()
    policy = config_dir / "acl.json"
    original = json.dumps(EXAMPLE_POLICY, indent=4)  # not canonical on purpose
    policy.write_text(original)
    policy.chmod(0o644)
    loaded = tmp_path / "loaded.json"
    loaded.write_text(original)
    base = tmp_path / "base.json"
    base.write_text(json.dumps(EXAMPLE_POLICY))
    slots = tmp_path / "slots.json"
    slots.write_text(json.dumps(POLICY_SLOTS, separators=(",", ":")) + "\n")
    env = _clean_env(
        tmp_path,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        PORTAL_HOST="portal-host",
        PORTAL_APP_CONTAINER="lab-playground",
        HEADSCALE_HOST="headscale-host",
        HEADSCALE_DIR=str(headscale_dir),
        HEADSCALE_BASE_POLICY=str(base),
        HEADSCALE_POLICY_FILE="/etc/headscale/acl.json",
        JUMPBOX_SSH="jumpbox-host",
        JUMPBOX_PEER_WAIT="0",
        NODES_FILE=str(nodes),
        RESTART_MARK=str(tmp_path / "restarted"),
        HOST_POLICY=str(policy),
        HOST_DATA=str(headscale_dir / "data"),
        LOADED_POLICY=str(loaded),
        SLOTS_FILE=str(slots),
        SSH_LOG=str(tmp_path / "ssh.log"),
        DOCKER_LOG=str(tmp_path / "docker.log"),
        JUMPBOX_SYSROOT=str(tmp_path / "jumpbox"),
        RECORD_FILE=str(tmp_path / "recorded.json"),
        **extra,
    )
    desired = canonical(render(EXAMPLE_POLICY, POLICY_SLOTS, *policy_inputs(POLICY_SLOTS)))
    return env, policy, original, desired


def _apply_policy(env, *args):
    return subprocess.run(["bash", str(APPLY_POLICY), *args], env=env,
                          capture_output=True, text=True, timeout=60)


def _log(env, name):
    path = Path(env[name])
    return path.read_text() if path.exists() else ""


def _backups(policy: Path):
    return sorted(p for p in policy.parent.iterdir()
                  if re.fullmatch(r"acl\.json\.\d{8}T\d{6}Z", p.name))


@pytest.mark.parametrize("missing", POLICY_REQUIRED)
def test_apply_policy_names_a_missing_site_variable_before_connecting(tmp_path, missing):
    env, _, _, _ = _policy_rig(tmp_path)
    env.pop(missing)
    result = _apply_policy(env)
    assert result.returncode != 0
    assert missing in result.stderr
    assert _log(env, "SSH_LOG") == ""


# Catches a dry run that writes, restarts, or hides the change it would make.
def test_apply_policy_dry_run_prints_the_diff_and_changes_nothing(tmp_path):
    env, policy, original, _ = _policy_rig(tmp_path)
    before = sorted(p.name for p in policy.parent.iterdir())
    result = _apply_policy(env, "--verbose")

    assert result.returncode == 0, result.stderr
    assert "--- current\n+++ desired\n" in result.stdout
    assert re.search(r'^-\s+"tag:jumpbox:\*",?$', result.stdout, re.M)
    assert re.search(r'^\+\s+"alice@"$', result.stdout, re.M)
    assert policy.read_text() == original
    assert sorted(p.name for p in policy.parent.iterdir()) == before
    docker = _log(env, "DOCKER_LOG")
    assert "exec lab-playground python scripts/export_network_slots.py" in docker
    assert "policy get" in docker
    assert "policy check" not in docker
    assert "restart" not in docker and "reload" not in docker
    assert "scp " not in _log(env, "SSH_LOG")


# Catches an unchecked, non-atomic or unbacked-up install, and a needless restart.
def test_apply_policy_checks_backs_up_and_installs_atomically(tmp_path):
    env, policy, original, desired = _policy_rig(tmp_path)
    original_digest = hashlib.sha256(original.encode()).hexdigest()
    original_inode = policy.stat().st_ino
    result = _apply_policy(env, "--apply")

    assert result.returncode == 0, result.stderr
    assert policy.read_text() == desired
    assert policy.stat().st_ino != original_inode  # renamed into place, not rewritten
    assert stat.S_IMODE(policy.stat().st_mode) == 0o644
    backups = _backups(policy)
    assert len(backups) == 1
    assert backups[0].read_text() == original
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    assert sorted(p.name for p in policy.parent.iterdir()) == ["acl.json", backups[0].name]
    docker = _log(env, "DOCKER_LOG").splitlines()
    check = docker.index(f"policy check while-installed={original_digest}")
    assert check < docker.index("reload headscale") < len(docker) - 1
    assert docker[-6:] == ["policy get", "nodes list", "jumpbox status",
                           "jumpbox systemctl is-active --quiet jumpbox-lab-egress.service",
                           "jumpbox egress read-back", "record protected vlans"]
    assert not any("restart" in line for line in docker)
    assert "verified: the policy file Headscale serves matches the rendered one." in result.stdout
    assert Path(env["LOADED_POLICY"]).read_text() == desired

    # A matching file is not proof of what Headscale loaded, so --apply still
    # checks and signals, and installs nothing.
    again = _apply_policy(env, "--apply")
    assert again.returncode == 0, again.stderr
    assert len(_backups(policy)) == 1
    docker = _log(env, "DOCKER_LOG").splitlines()
    assert docker.count("reload headscale") == 2
    rerun = docker[check + 1:]
    assert not any("restart" in line for line in rerun)
    rechecks = [i for i, line in enumerate(rerun) if line.startswith("policy check")]
    assert len(rechecks) == 1 and rechecks[0] < len(rerun) - 1
    assert rerun[-6:] == ["reload headscale", "nodes list", "jumpbox status",
                          "jumpbox systemctl is-active --quiet jumpbox-lab-egress.service",
                          "jumpbox egress read-back", "record protected vlans"]

    dry = _apply_policy(env)
    assert dry.returncode == 0, dry.stderr
    assert POLICY_FILE_CURRENT in dry.stdout.splitlines()
    assert _log(env, "DOCKER_LOG").splitlines().count("reload headscale") == 2


# Catches a re-run trusting `policy get` (the file) after the reload failed:
# the file matches, but Headscale still enforces the outgoing policy, which can
# hold the blanket member rule that lets every student into every lab.
def test_apply_policy_rerun_after_a_failed_reload_makes_headscale_load_the_policy(tmp_path):
    env, policy, original, desired = _policy_rig(tmp_path, RELOAD_FAIL="1")
    first = _apply_policy(env, "--apply")
    assert first.returncode != 0
    assert "reload" in first.stderr
    assert policy.read_text() == desired
    assert Path(env["LOADED_POLICY"]).read_text() == original

    del env["RELOAD_FAIL"]
    again = _apply_policy(env, "--apply")
    assert again.returncode == 0, again.stderr
    assert Path(env["LOADED_POLICY"]).read_text() == desired
    assert len(_backups(policy)) == 1
    assert "effective" not in again.stdout


# Catches a matching-file --apply signalling a reload of a policy Headscale
# rejects (an upgrade, or a hand-installed file), then reporting success.
def test_apply_policy_matching_file_is_checked_before_the_reload(tmp_path):
    env, policy, _, desired = _policy_rig(tmp_path)
    policy.write_text(desired)
    Path(env["LOADED_POLICY"]).write_text(desired)
    env["CHECK_FAIL"] = "1"
    result = _apply_policy(env, "--apply")

    assert result.returncode != 0
    assert "rejects" in result.stderr
    docker = _log(env, "DOCKER_LOG")
    assert "policy check" in docker
    assert "reload headscale" not in docker
    assert policy.read_text() == desired
    assert _backups(policy) == []


# Catches a stale read-back being accepted, or answered with more than one restart.
def test_apply_policy_restarts_headscale_once_when_the_read_back_is_stale(tmp_path):
    env, policy, _, desired = _policy_rig(tmp_path, POLICY_VIEW="stale")
    result = _apply_policy(env, "--apply")

    assert result.returncode == 0, result.stderr
    docker = _log(env, "DOCKER_LOG").splitlines()
    assert docker.count("reload headscale") == 1
    assert docker.count("restart headscale") == 1
    assert docker.index("reload headscale") < docker.index("restart headscale")
    assert docker[-6:] == ["policy get", "nodes list", "jumpbox status",
                           "jumpbox systemctl is-active --quiet jumpbox-lab-egress.service",
                           "jumpbox egress read-back", "record protected vlans"]
    assert Path(env["LOADED_POLICY"]).read_text() == desired
    assert policy.read_text() == desired


def test_apply_policy_fails_when_the_read_back_still_differs_after_one_restart(tmp_path):
    env, _, _, _ = _policy_rig(tmp_path, POLICY_VIEW="stuck")
    result = _apply_policy(env, "--apply")

    assert result.returncode != 0
    assert "still differs" in result.stderr
    assert _log(env, "DOCKER_LOG").splitlines().count("restart headscale") == 1


# Catches a policy Headscale rejects being installed anyway.
def test_apply_policy_failed_check_leaves_the_policy_and_backups_unchanged(tmp_path):
    env, policy, original, _ = _policy_rig(tmp_path, CHECK_FAIL="1")
    result = _apply_policy(env, "--apply")

    assert result.returncode != 0
    assert "rejected" in result.stderr
    assert policy.read_text() == original
    assert sorted(p.name for p in policy.parent.iterdir()) == ["acl.json"]
    assert "restart" not in _log(env, "DOCKER_LOG")


# Catches a reload that leaves the subnet router without the students it serves
# being reported as success: on staging, Headscale v0.27.1 did exactly that once,
# and every student lost every lab until Headscale was restarted.
def test_apply_policy_checks_the_jumpbox_peers_without_a_restart_when_present(tmp_path):
    env, _, _, _ = _policy_rig(tmp_path)
    result = _apply_policy(env, "--apply")
    assert result.returncode == 0, result.stderr
    assert "verified: the jumpbox lists every roster device as a peer." in result.stdout
    assert "restart headscale" not in _log(env, "DOCKER_LOG")
    assert "ssh jumpbox-host tailscale status --json" in _log(env, "SSH_LOG")


def test_apply_policy_restarts_headscale_once_when_the_jumpbox_lacks_peers(tmp_path):
    env, _, _, _ = _policy_rig(tmp_path, PEERS="after-restart")
    result = _apply_policy(env, "--apply", "--verbose")
    assert result.returncode == 0, result.stderr
    docker = _log(env, "DOCKER_LOG").splitlines()
    assert docker.count("restart headscale") == 1
    assert docker.index("reload headscale") < docker.index("jumpbox status") < docker.index("restart headscale")
    assert docker[-4:] == ["jumpbox status",
                           "jumpbox systemctl is-active --quiet jumpbox-lab-egress.service",
                           "jumpbox egress read-back", "record protected vlans"]
    assert "alice-laptop (alice)" in result.stdout
    assert "verified: the jumpbox lists every roster device as a peer." in result.stdout

    # The matching-file path signals a reload too, so it checks the same way.
    Path(env["RESTART_MARK"]).unlink()
    again = _apply_policy(env, "--apply")
    assert again.returncode == 0, again.stderr
    assert _log(env, "DOCKER_LOG").splitlines().count("restart headscale") == 2


PORTAL_NODE = {"id": 3, "given_name": "portal-host", "user": {"name": "portal"},
               "ip_addresses": ["100.64.0.9"], "expiry": {"seconds": -62135596800}}


def _with_portal_node(env):
    Path(env["NODES_FILE"]).write_text(json.dumps(POLICY_NODES + [PORTAL_NODE]))
    env["JUMPBOX_TAILNET_STAFF_IPS"] = "100.64.0.9"
    env["PEERS_HIDDEN"] = "100.64.0.9"


# Catches the portal host missing from the jumpbox's peers (Headscale v0.27.1
# stale map, measured on staging) passing the check: its KOTH probes reach no box.
def test_apply_policy_restarts_headscale_once_when_the_jumpbox_lacks_a_staff_device(tmp_path):
    env, _, _, _ = _policy_rig(tmp_path)
    _with_portal_node(env)
    result = _apply_policy(env, "--apply", "--verbose")
    assert result.returncode == 0, result.stderr
    assert "portal-host (portal)" in result.stdout
    assert _log(env, "DOCKER_LOG").splitlines().count("restart headscale") == 1
    assert "verified: the jumpbox lists every JUMPBOX_TAILNET_STAFF_IPS device as a peer." \
        in result.stdout


def test_apply_policy_fails_when_a_staff_device_stays_missing(tmp_path):
    env, _, _, _ = _policy_rig(tmp_path)
    _with_portal_node(env)
    env["PEERS_HIDDEN_FOREVER"] = "1"
    result = _apply_policy(env, "--apply", "--verbose")
    assert result.returncode != 0
    assert "portal-host (portal)" in result.stderr


def test_apply_policy_fails_closed_when_peers_are_still_missing_after_one_restart(tmp_path):
    env, _, _, _ = _policy_rig(tmp_path, PEERS="never")
    result = _apply_policy(env, "--apply", "--verbose")
    assert result.returncode != 0
    assert "alice-laptop (alice)" in result.stderr and "bob-laptop (bob)" in result.stderr
    assert "cannot reach their labs" in result.stderr
    assert "verified: the jumpbox" not in result.stdout
    assert _log(env, "DOCKER_LOG").splitlines().count("restart headscale") == 1


# Catches a fail-closed check that fails a tailnet with no student device yet
# (the start of a term), restarting Headscale for nothing.
def test_apply_policy_accepts_a_jumpbox_without_peers_when_no_student_has_a_device(tmp_path):
    env, _, _, _ = _policy_rig(tmp_path, PEERS="never")
    Path(env["NODES_FILE"]).write_text(json.dumps([
        {"id": 3, "given_name": "jumpbox", "user": {"name": "term-infrastructure"},
         "ip_addresses": ["100.64.0.3"], "expiry": {"seconds": -62135596800}}]))
    result = _apply_policy(env, "--apply")
    assert result.returncode == 0, result.stderr
    assert "restart headscale" not in _log(env, "DOCKER_LOG")


# Catches --apply reloading Headscale with nothing able to check the result.
def test_apply_policy_requires_the_jumpbox_ssh_target_to_apply_with_proxmox(tmp_path):
    env, policy, original, _ = _policy_rig(tmp_path)
    env.pop("JUMPBOX_SSH")
    result = _apply_policy(env, "--apply")
    assert result.returncode != 0
    assert "JUMPBOX_SSH" in result.stderr
    docker = _log(env, "DOCKER_LOG")
    assert "policy check" not in docker and "reload" not in docker and "restart" not in docker
    assert "scp " not in _log(env, "SSH_LOG")
    assert policy.read_text() == original and _backups(policy) == []
    dry = _apply_policy(env)
    assert dry.returncode == 0, dry.stderr


CLOUD_ONLY_SLOTS = {**POLICY_SLOTS, "config": {**POLICY_SLOTS["config"], "enabled_backends": ["aws"]}}
PEER_CHECK_SKIPPED = "  Proxmox jumpbox peer check skipped: proxmox backend not enabled."


# Catches a cloud-only portal, which has no Proxmox jumpbox, being unable to
# apply its policy at all.
def test_apply_policy_skips_the_jumpbox_peer_check_without_proxmox(tmp_path):
    env, policy, original, _ = _policy_rig(tmp_path, PEERS="never")
    env.pop("JUMPBOX_SSH")
    Path(env["SLOTS_FILE"]).write_text(json.dumps(CLOUD_ONLY_SLOTS) + "\n")
    result = _apply_policy(env, "--apply")
    assert result.returncode == 0, result.stderr
    assert PEER_CHECK_SKIPPED in result.stdout.splitlines()
    assert policy.read_text() == canonical(render(EXAMPLE_POLICY, CLOUD_ONLY_SLOTS,
                                                  *policy_inputs(CLOUD_ONLY_SLOTS)))
    docker = _log(env, "DOCKER_LOG")
    assert "nodes list" not in docker and "jumpbox status" not in docker and "restart" not in docker
    # The matching-file path signals a reload too, and skips the same way.
    again = _apply_policy(env, "--apply")
    assert again.returncode == 0, again.stderr
    assert PEER_CHECK_SKIPPED in again.stdout.splitlines()


# Catches an export with no backend at all taking the cloud-only skip path and
# reloading a policy nothing checks.
def test_apply_policy_refuses_an_export_with_no_enabled_backend(tmp_path):
    env, policy, original, _ = _policy_rig(tmp_path, PEERS="never")
    env.pop("JUMPBOX_SSH")
    Path(env["SLOTS_FILE"]).write_text(json.dumps(
        {**POLICY_SLOTS, "config": {**POLICY_SLOTS["config"], "enabled_backends": []}}) + "\n")
    result = _apply_policy(env, "--apply")
    assert result.returncode != 0
    assert "enabled_backends is empty" in result.stderr
    assert PEER_CHECK_SKIPPED not in result.stdout
    docker = _log(env, "DOCKER_LOG")
    assert "policy check" not in docker and "reload" not in docker and "restart" not in docker
    assert "scp " not in _log(env, "SSH_LOG")
    assert policy.read_text() == original and _backups(policy) == []


# ---- the jumpbox protection stage ------------------------------------------

def _jumpbox_file(env, path):
    target = Path(env["JUMPBOX_SYSROOT"] + path)
    return target.read_text() if target.exists() else None


# Catches the narrowed policy (or the portal's go-ahead) arriving before the
# jumpbox drops the tailnet to and from the protected VLANs, and the portal
# being told a set the jumpbox does not actually enforce.
def test_apply_installs_and_verifies_the_jumpbox_drop_first_and_records_it_last(tmp_path):
    env, policy, _, desired = _policy_rig(tmp_path)
    result = _apply_policy(env, "--apply")
    assert result.returncode == 0, result.stderr
    assert json.loads(_jumpbox_file(env, "/etc/jumpbox/tailnet-protection.json")) == \
        {"vlans": [400], "staff_ips": []}
    egress = _jumpbox_file(env, "/etc/nftables.d/jumpbox-lab-egress.nft")
    assert 'set tailnet_internal { type ifname; elements = { "vlan400" }; }' in egress
    assert "ExecStartPost=/usr/sbin/sysctl -w net.ipv4.ip_forward=1" in \
        _jumpbox_file(env, "/etc/systemd/system/jumpbox-lab-egress.service")
    docker = _log(env, "DOCKER_LOG").splitlines()
    readback = docker.index("jumpbox egress read-back")
    assert docker.index("close protection admission") < docker.index("jumpbox nft check")
    assert docker.index("jumpbox nft check") < docker.index(
        "jumpbox systemctl enable --now jumpbox-lab-egress.service") < readback
    assert readback < next(i for i, line in enumerate(docker) if line.startswith("policy check"))
    assert docker.index("jumpbox status") < len(docker) - 2
    assert docker[-2] == "jumpbox egress read-back"
    assert docker[-1] == "record protected vlans"
    assert json.loads(Path(env["RECORD_FILE"]).read_text()) == {"staff_ips": [], "vlans": [400]}
    assert "verified: the lab egress table drops the tailnet to and from VLAN(s) 400" in result.stdout
    assert policy.read_text() == desired

    # A second run reloads the live table instead of restarting it.
    again = _apply_policy(env, "--apply")
    assert again.returncode == 0, again.stderr
    assert "jumpbox systemctl reload jumpbox-lab-egress.service" in _log(env, "DOCKER_LOG")


def test_apply_dry_run_reports_the_protection_and_installs_nothing(tmp_path):
    env, policy, original, _ = _policy_rig(tmp_path)
    result = _apply_policy(env)
    assert result.returncode == 0, result.stderr
    assert 'jumpbox protection: {"staff_ips": [], "vlans": [400]}' in result.stdout
    assert "would install the protection file and the lab egress table" in result.stdout
    assert "/etc/jumpbox/tailnet-protection.json is not installed" in result.stdout
    assert "jumpbox-lab-egress.service is not active" in result.stdout
    assert _jumpbox_file(env, "/etc/jumpbox/tailnet-protection.json") is None
    assert not Path(env["RECORD_FILE"]).exists()
    systemctl = [line for line in _log(env, "DOCKER_LOG").splitlines()
                 if line.startswith("jumpbox systemctl")]
    assert all(line.startswith("jumpbox systemctl is-active") for line in systemctl), systemctl
    assert policy.read_text() == original


# Catches a dry run that cannot tell an up-to-date jumpbox from one that
# needs the install, so a repeat run never reads "nothing to do".
def test_apply_dry_run_reports_nothing_to_do_on_a_matching_jumpbox(tmp_path):
    env, _, _, _ = _policy_rig(tmp_path)
    assert _apply_policy(env, "--apply").returncode == 0
    result = _apply_policy(env)
    assert result.returncode == 0, result.stderr
    assert "nothing to do on the jumpbox" in result.stdout
    assert "would install" not in result.stdout
    assert "  nothing to do in the portal: it records protected VLAN(s) 400." in result.stdout


# Catches an apply that stopped after the jumpbox and the policy but before
# the portal recorded the set reading as finished: the portal still refuses
# the group and KOTH deployments.
@pytest.mark.parametrize("recorded, shown", [(None, "none"), ([400, 401], "400, 401")])
def test_apply_dry_run_names_a_portal_record_that_differs(tmp_path, recorded, shown):
    env, _, _, _ = _policy_rig(tmp_path)
    assert _apply_policy(env, "--apply").returncode == 0
    record = Path(env["RECORD_FILE"])
    if recorded is None:
        record.unlink()
    else:
        record.write_text(json.dumps({"vlans": recorded, "staff_ips": []}))
    result = _apply_policy(env)
    assert result.returncode == 0, result.stderr
    assert (f"  portal: it records protected VLAN(s) {shown}; the protection is 400. "
            "--apply records it.") in result.stdout
    assert "nothing to do in the portal" not in result.stdout
    assert "record protected vlans" not in _log(env, "DOCKER_LOG").splitlines()[-3:]


# Catches the dry run dying on a portal image whose record script has no
# --show (2.0.0-rc.1 and older), before the jumpbox comparison, or reading
# that portal as having nothing to do.
def test_apply_dry_run_against_an_older_portal_reports_the_record_unchecked(tmp_path):
    env, _, _, _ = _policy_rig(tmp_path)
    assert _apply_policy(env, "--apply").returncode == 0
    env["OLD_PORTAL"] = "1"
    result = _apply_policy(env)
    assert result.returncode == 0, result.stderr
    assert ("  not checked: the protected VLANs the portal records. Its "
            "scripts/record_protected_vlans.py has no --show, so the portal runs an older "
            "release: upgrade the portal first, then run this dry run again.") in result.stdout
    assert "nothing to do in the portal" not in result.stdout
    assert "nothing to do on the jumpbox" in result.stdout
    assert "Expecting value" not in result.stdout + result.stderr


def _live_table_with(env, old, new):
    """Make the loaded table differ from the installed file, which still matches."""
    installed = Path(env["JUMPBOX_SYSROOT"] + "/etc/nftables.d/jumpbox-lab-egress.nft")
    live = installed.with_name("live.nft")
    text = installed.read_text()
    assert old in text
    live.write_text(text.replace(old, new))
    env["NFT_LIVE_FILE"] = str(live)


# Catches the management-network block missing from the loaded table while
# the sets and the two tailnet drops still match.
def _live_table_without(env, rule):
    installed = Path(env["JUMPBOX_SYSROOT"] + "/etc/nftables.d/jumpbox-lab-egress.nft")
    kept = [line for line in installed.read_text().splitlines(keepends=True) if rule not in line]
    _live_table_with(env, "", "")
    Path(env["NFT_LIVE_FILE"]).write_text("".join(kept))


@pytest.mark.parametrize("change, message", [
    (lambda env: Path(env["JUMPBOX_SYSROOT"] + "/etc/nftables.d/jumpbox-lab-egress.nft")
     .write_text("table inet jumpbox_lab_egress {}\n"),
     "/etc/nftables.d/jumpbox-lab-egress.nft differs from the rendered one"),
    (lambda env: Path(env["JUMPBOX_SYSROOT"] + "/egress-active").unlink(),
     "jumpbox-lab-egress.service is not active"),
    (lambda env: env.update(EGRESS_LIE="1"), "the loaded lab egress table"),
    (lambda env: _live_table_without(env, "oifname != \"tailscale0\" counter drop"),
     "the loaded lab egress table differs from the rendered one"),
    (lambda env: _live_table_with(env, "priority -10;", "priority 0;"),
     "the loaded lab egress table differs from the rendered one"),
    (lambda env: env.update(UNSHARE_FAIL="1"),
     "could not load the rendered lab egress table into a scratch network namespace"),
    (lambda env: env.update(NFT_SCRATCH_FAIL="1"),
     "could not load the rendered lab egress table into a scratch network namespace"),
])
def test_apply_dry_run_names_what_differs_on_the_jumpbox(tmp_path, change, message):
    env, _, _, _ = _policy_rig(tmp_path)
    assert _apply_policy(env, "--apply").returncode == 0
    change(env)
    result = _apply_policy(env)
    assert result.returncode == 0, result.stderr
    assert message in result.stdout
    assert "would install the protection file and the lab egress table" in result.stdout
    assert "nothing to do on the jumpbox" not in result.stdout


# Catches protected group or KOTH access being enabled on a jumpbox a student
# can log in to or use as a proxy: there the student originates traffic from
# the jumpbox itself, outside its forward hook, with no entry host at all.
@pytest.mark.parametrize("extra, message", [
    ({"NO_SSH_FILTER": "1"}, "staff-only SSH"),
    ({"SSH_STAFF": "100.64.0.1"}, "100.64.0.1"),
    ({"SS_OUT": "tcp LISTEN 0 128 0.0.0.0:3128 0.0.0.0:* users:((\"squid\",pid=9,fd=3))"}, "squid"),
    ({"SS_OUT": "tcp LISTEN 0 4096 0.0.0.0:22 0.0.0.0:* users:((\"systemd\",pid=1,fd=58))"},
     "systemd listens on 0.0.0.0:22"),
    ({"SS_OUT": "tcp LISTEN 0 4096 0.0.0.0:8080 0.0.0.0:* users:((\"systemd\",pid=1,fd=60))"},
     "systemd listens on 0.0.0.0:8080"),
    ({"SS_OUT": "tcp LISTEN 0 4096 0.0.0.0:22 0.0.0.0:* "
                "users:((\"sshd\",pid=1040,fd=3),(\"systemd\",pid=1712,fd=7))"},
     "systemd listens on 0.0.0.0:22"),
    ({"SS_OUT": "udp UNCONN 0 0 0.0.0.0:22 0.0.0.0:* "
                "users:((\"sshd\",pid=1040,fd=3),(\"systemd\",pid=1,fd=58))"},
     "systemd listens on 0.0.0.0:22"),
    ({"SS_OUT": "tcp LISTEN 0 4096 0.0.0.0:22 0.0.0.0:* "
                "users:((\"sshd\",pid=1040,fd=3),(\"systemd\",pid=1,fd=58),(\"dnsmasq\",pid=911,fd=9))"},
     "dnsmasq listens on 0.0.0.0:22"),
    ({"JUMPBOX_TAILNET_STAFF_IPS": "100.64.0.2"}, "JUMPBOX_TAILNET_STAFF_IPS"),
    ({"EGRESS_LIE": "1"}, "does not match"),
    ({"NFT_CHECK_FAIL": "1"}, "lab egress"),
])
def test_apply_refuses_an_unprotected_jumpbox_before_the_policy_changes(tmp_path, extra, message):
    env, policy, original, _ = _policy_rig(tmp_path, **extra)
    result = _apply_policy(env, "--apply")
    assert result.returncode != 0
    assert message in result.stderr, result.stderr
    docker = _log(env, "DOCKER_LOG").splitlines()
    assert not any(line.startswith("policy check") for line in docker)
    assert "reload headscale" not in docker and "record protected vlans" not in docker
    assert policy.read_text() == original and _backups(policy) == []


# What `ss -Hlntup` prints on an Ubuntu 24.04 jumpbox: ssh.socket socket
# activation, where pid 1 holds each SSH socket it handed to sshd.
UBUNTU_2404_SS = "\n".join([
    'tcp   LISTEN 0      4096         0.0.0.0:22        0.0.0.0:*    '
    'users:(("sshd",pid=1040,fd=3),("systemd",pid=1,fd=58))',
    'tcp   LISTEN 0      4096            [::]:22           [::]:*    '
    'users:(("sshd",pid=1040,fd=4),("systemd",pid=1,fd=59))',
    'udp   UNCONN 0      0          10.100.0.1:53        0.0.0.0:*    '
    'users:(("dnsmasq",pid=911,fd=6))',
    'udp   UNCONN 0      0       127.0.0.54:53        0.0.0.0:*    '
    'users:(("systemd-resolve",pid=610,fd=19))',
    'tcp   LISTEN 0      4096      100.64.0.3:41641     0.0.0.0:*    '
    'users:(("tailscaled",pid=800,fd=21))',
])


# Catches the jumpbox check refusing the stock Ubuntu 24.04 sshd, which
# systemd socket-activates: pid 1 is co-listed with sshd on each SSH socket.
@pytest.mark.parametrize("args", [(), ("--apply",)])
def test_apply_accepts_a_socket_activated_sshd(tmp_path, args):
    env, _, _, _ = _policy_rig(tmp_path, SS_OUT=UBUNTU_2404_SS)
    result = _apply_policy(env, *args)
    assert result.returncode == 0, result.stderr
    assert "proxy" not in result.stderr


# Catches the jumpbox check refusing the host's own NTP client, whose UDP
# socket on an ephemeral port shows up while it waits for a server (the check
# then stayed failed until the next apply), and an allowance so broad that a
# TCP service with the same process name would pass.
@pytest.mark.parametrize("line,passes", [
    ('udp   UNCONN 0      0            0.0.0.0:56091     0.0.0.0:*    '
     'users:(("systemd-timesyn",pid=999,fd=7))', True),
    ('tcp   LISTEN 0      4096         0.0.0.0:8080      0.0.0.0:*    '
     'users:(("systemd-timesyn",pid=999,fd=8))', False),
])
def test_apply_accepts_only_the_ntp_clients_udp_socket(tmp_path, line, passes):
    env, _, _, _ = _policy_rig(tmp_path, SS_OUT=UBUNTU_2404_SS + "\n" + line)
    result = _apply_policy(env, "--apply")
    assert (result.returncode == 0) == passes, result.stderr
    assert ("systemd-timesyn listens on" in result.stderr) != passes


# Catches the staff-only requirement blocking a site with nothing protected
# (no group or KOTH game), which still gets an empty drop and an empty record.
def test_apply_with_nothing_protected_needs_no_staff_only_jumpbox(tmp_path):
    env, policy, _, _ = _policy_rig(tmp_path, NO_SSH_FILTER="1")
    slots = {**POLICY_SLOTS, "groups": []}
    Path(env["SLOTS_FILE"]).write_text(json.dumps(slots) + "\n")
    result = _apply_policy(env, "--apply")
    assert result.returncode == 0, result.stderr
    assert json.loads(Path(env["RECORD_FILE"]).read_text())["vlans"] == []
    assert json.loads(_jumpbox_file(env, "/etc/jumpbox/tailnet-protection.json"))["vlans"] == []


# Catches a portal told nothing after a fully verified apply (its deployments
# would stay refused), and a failed record being reported as success.
def test_apply_fails_when_the_portal_cannot_record_the_protection(tmp_path):
    env, _, _, _ = _policy_rig(tmp_path, RECORD_FAIL="1")
    result = _apply_policy(env, "--apply")
    assert result.returncode != 0
    assert "record" in result.stderr


# ---- apply_headscale_policy.sh --preflight -----------------------------------

# Catches a preflight that writes, reloads, or talks to Headscale, or passes a
# jumpbox the policy stage could not check.
@pytest.mark.parametrize("case,expect", [
    ("ready", "ready: the jumpbox (jumpbox-host) answers and its Tailscale is Running."),
    ("missing", "JUMPBOX_SSH"),
    ("unreachable", "Could not read tailscale status on the jumpbox (unreachable-host)"),
    ("stopped", "Stopped, not Running"),
    ("cloud-only", PEER_CHECK_SKIPPED.strip()),
])
def test_apply_policy_preflight_checks_only_what_apply_needs(tmp_path, case, expect):
    env, policy, original, _ = _policy_rig(tmp_path)
    if case == "missing":
        env.pop("JUMPBOX_SSH")
    elif case == "unreachable":
        env["JUMPBOX_SSH"] = "unreachable-host"
    elif case == "stopped":
        env["TS_BACKEND"] = "Stopped"
    elif case == "cloud-only":
        env.pop("JUMPBOX_SSH")
        Path(env["SLOTS_FILE"]).write_text(json.dumps(CLOUD_ONLY_SLOTS) + "\n")
    result = _apply_policy(env, "--preflight")
    passes = case in ("ready", "cloud-only")
    assert (result.returncode == 0) == passes, result.stdout + result.stderr
    assert expect in result.stdout + result.stderr
    assert ("preflight passed" in result.stdout) == passes
    # Read-only, and Headscale is not contacted at all.
    assert "headscale-host" not in _log(env, "SSH_LOG")
    assert "scp " not in _log(env, "SSH_LOG")
    assert policy.read_text() == original and _backups(policy) == []


def test_apply_policy_preflight_and_apply_are_separate_runs(tmp_path):
    env, _, _, _ = _policy_rig(tmp_path)
    result = _apply_policy(env, "--apply", "--preflight")
    assert result.returncode != 0 and "separate runs" in result.stderr
    assert _log(env, "SSH_LOG") == ""


# ---- scripts/headscale_peer_watchdog.sh --------------------------------------

WATCHDOG = ROOT / "scripts" / "headscale_peer_watchdog.sh"


def _watchdog(env):
    return subprocess.run(["bash", str(WATCHDOG)], env=env, capture_output=True, text=True, timeout=60)


def _watchdog_rig(tmp_path, **extra):
    env, policy, original, _ = _policy_rig(
        tmp_path, HEADSCALE_WATCHDOG_STATE=str(tmp_path / "watchdog" / "last-restart"), **extra)
    return env, policy, original


def _restarts(env):
    return _log(env, "DOCKER_LOG").splitlines().count("restart headscale")


def _real_protection_portal(app, tmp_path):
    env, _, _ = _watchdog_rig(tmp_path)
    adapter = tmp_path / "portal.py"
    adapter.write_text(f'''import sys
sys.path.insert(0, {str(ROOT)!r})
from app import create_app
from scripts import record_protected_vlans
record_protected_vlans.create_app = lambda **_: create_app(testing=True, test_config={{
    "SQLALCHEMY_DATABASE_URI": {app.config["SQLALCHEMY_DATABASE_URI"]!r},
}})
sys.exit(record_protected_vlans.main(sys.argv[1:]))
''')
    env["PROTECTION_PORTAL_ADAPTER"] = str(adapter)
    return env


@pytest.mark.parametrize("drift, refusal", [
    ("rollback", "tailnet_internal"), ("ssh-inactive", "staff-only SSH filter"),
    ("listener", "listening sockets"), ("reader-missing", "could not read"),
])
def test_watchdog_renews_then_rejects_jumpbox_drift(app, tmp_path, drift, refusal):
    from app import network_protection

    env = _real_protection_portal(app, tmp_path)
    result = _apply_policy(env, "--apply")
    assert result.returncode == 0, result.stderr
    with app.app_context():
        assert network_protection.deployment_refusal(300, 400) is None

    with app.app_context():
        previous_check = _db_protection_time()
    result = _watchdog(env)
    assert result.returncode == 0, result.stdout + result.stderr
    with app.app_context():
        assert _db_protection_time() > previous_check
    ssh = _log(env, "SSH_LOG").splitlines()
    assert "ssh jumpbox-host sudo -n /usr/libexec/jumpbox-protection-state" in ssh

    if drift == "rollback":
        protection = Path(env["JUMPBOX_SYSROOT"]) / "etc/jumpbox/tailnet-protection.json"
        protection.write_text('{"staff_ips": [], "vlans": []}\n')
        env["EGRESS_LIE"] = "1"
    elif drift == "ssh-inactive":
        env["SSH_FILTER_INACTIVE"] = "1"
    elif drift == "reader-missing":
        reader = Path(env["JUMPBOX_SYSROOT"]) / "usr/libexec/jumpbox-protection-state"
        backup = reader.rename(reader.with_suffix(".saved"))
    else:
        env["SS_OUT"] = 'tcp LISTEN 0 128 0.0.0.0:3128 0.0.0.0:* users:(("proxy",pid=15,fd=3))'

    result = _watchdog(env)
    assert result.returncode != 0
    with app.app_context():
        reason = network_protection.deployment_refusal(300, 400)
        assert reason and refusal in reason
        assert network_protection.protected_tags() == {400}

    if drift == "ssh-inactive":
        del env["SSH_FILTER_INACTIVE"]
        result = _watchdog(env)
        assert result.returncode != 0
        with app.app_context():
            assert refusal in network_protection.deployment_refusal(300, 400)
    elif drift == "reader-missing":
        backup.rename(reader)
        result = _watchdog(env)
        assert result.returncode == 0, result.stdout + result.stderr
        with app.app_context():
            assert network_protection.deployment_refusal(300, 400) is None


def _db_protection_time():
    from app.models import ProtectedVlanVerification

    return ProtectedVlanVerification.query.one().observed_at


def test_invalidate_and_failed_apply_leave_admission_closed(app, tmp_path):
    from app import network_protection

    env = _real_protection_portal(app, tmp_path)
    result = _apply_policy(env, "--apply")
    assert result.returncode == 0, result.stderr
    result = _apply_policy(env, "--invalidate-protection")
    assert result.returncode == 0, result.stderr
    result = _watchdog(env)
    assert result.returncode != 0 and "no verified jumpbox protection" in result.stderr
    with app.app_context():
        assert network_protection.deployment_refusal(300, 400)

    env["RELOAD_FAIL"] = "1"
    result = _apply_policy(env, "--apply")
    assert result.returncode != 0 and "signal Headscale" in result.stderr
    with app.app_context():
        assert network_protection.snapshot()["status"] == "unverified"
        assert network_protection.deployment_refusal(300, 400)
        assert network_protection.protected_tags() == {400}



# Catches a watchdog that writes the policy, signals Headscale, or restarts a
# healthy one.
def test_watchdog_does_nothing_while_the_jumpbox_lists_every_roster_device(tmp_path):
    env, policy, original = _watchdog_rig(tmp_path)
    result = _watchdog(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok: the jumpbox lists every roster device as a peer" in result.stdout
    docker = _log(env, "DOCKER_LOG")
    assert _restarts(env) == 0 and "reload" not in docker and "policy check" not in docker
    assert "scp " not in _log(env, "SSH_LOG")
    assert policy.read_text() == original


# Catches the peerless-jumpbox failure (Headscale v0.27.1 after a jumpbox
# reconnect) persisting until someone notices that no student reaches a lab.
def test_watchdog_restarts_headscale_once_and_recovers_the_peers(tmp_path):
    env, policy, original = _watchdog_rig(tmp_path, PEERS="after-restart", HEADSCALE_WATCHDOG_VERBOSE="1")
    result = _watchdog(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _restarts(env) == 1
    assert "alice-laptop (alice)" in result.stdout
    assert "recovered: the jumpbox lists every roster device as a peer after one Headscale restart" in result.stdout
    assert policy.read_text() == original


def test_watchdog_defers_restart_while_headscale_roster_is_locked(tmp_path):
    env, _, _ = _watchdog_rig(tmp_path, PEERS="after-restart")
    lock = Path(env["HEADSCALE_DIR"]) / ".rotate.lock"
    lock.mkdir()
    owner = lock / "owner"
    owner.write_text("token=fixture-token\nby=ops@workstation pid=123 term changeover\n")

    blocked = _watchdog(env)
    assert blocked.returncode != 0
    assert _restarts(env) == 0
    assert not Path(env["HEADSCALE_WATCHDOG_STATE"]).exists()
    assert lock.is_dir()
    assert "ops@workstation pid=123 term changeover" in blocked.stderr
    assert f"rm -r {lock}" in blocked.stderr
    assert "fixture-token" not in blocked.stderr

    owner.unlink()
    lock.rmdir()
    recovered = _watchdog(env)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert _restarts(env) == 1


def test_watchdog_fails_after_one_restart_for_a_staff_address_without_a_node(tmp_path):
    env, _, _ = _watchdog_rig(tmp_path, JUMPBOX_TAILNET_STAFF_IPS="100.64.0.9")
    result = _watchdog(env)
    assert result.returncode != 0
    assert _restarts(env) == 1
    assert "100.64.0.9 (no live node holds it)" in result.stdout + result.stderr
    assert "ok:" not in result.stdout


def test_watchdog_restarts_headscale_once_for_a_missing_staff_device(tmp_path):
    env, _, _ = _watchdog_rig(tmp_path, HEADSCALE_WATCHDOG_VERBOSE="1")
    _with_portal_node(env)
    result = _watchdog(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _restarts(env) == 1
    assert "portal-host (portal)" in result.stdout


# Catches a restart loop: a jumpbox Headscale cannot fix must page someone,
# not restart Headscale (and drop every student's session) every five minutes.
def test_watchdog_fails_loudly_and_restarts_at_most_once_per_interval(tmp_path):
    env, _, _ = _watchdog_rig(tmp_path, PEERS="never")
    first = _watchdog(env)
    assert first.returncode != 0
    assert "still does not list" in first.stdout + first.stderr
    assert _restarts(env) == 1
    again = _watchdog(env)
    assert again.returncode != 0
    assert "not restarting it again before" in again.stdout + again.stderr
    assert _restarts(env) == 1
    env["HEADSCALE_WATCHDOG_MIN_RESTART_INTERVAL"] = "0"
    later = _watchdog(env)
    assert later.returncode != 0 and _restarts(env) == 2


# Catches a fresh fault left unrepaired for half an hour because an earlier
# restart (which worked) is still inside the interval. Measured on staging: a
# jumpbox reboot 24 minutes after a successful recovery left every student
# without labs while the watchdog refused to restart. The limit is for faults
# a restart does not fix; a healthy run in between ends it.
def test_watchdog_healthy_run_ends_the_restart_interval(tmp_path):
    env, _, _ = _watchdog_rig(tmp_path)
    state = Path(env["HEADSCALE_WATCHDOG_STATE"])
    state.parent.mkdir(parents=True)
    state.write_text(f"{int(time.time()) - 60}\n")  # a restart one minute ago
    healthy = _watchdog(env)
    assert healthy.returncode == 0, healthy.stdout + healthy.stderr
    assert not state.exists()
    env["PEERS"] = "after-restart"
    fault = _watchdog(env)
    assert fault.returncode == 0, fault.stdout + fault.stderr
    assert _restarts(env) == 1


# Catches a restart for a jumpbox whose own Tailscale is down, which no
# Headscale restart can fix.
def test_watchdog_never_restarts_headscale_for_a_stopped_jumpbox(tmp_path):
    env, _, _ = _watchdog_rig(tmp_path, TS_BACKEND="Stopped")
    result = _watchdog(env)
    assert result.returncode != 0
    assert "Stopped" in result.stdout + result.stderr and "not restarting Headscale" in result.stdout + result.stderr
    assert _restarts(env) == 0


def test_watchdog_skips_a_portal_without_the_proxmox_backend(tmp_path):
    env, _, _ = _watchdog_rig(tmp_path, PEERS="never")
    env.pop("JUMPBOX_SSH")
    Path(env["SLOTS_FILE"]).write_text(json.dumps(CLOUD_ONLY_SLOTS) + "\n")
    result = _watchdog(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "skipped: proxmox backend not enabled" in result.stdout
    assert "jumpbox status" not in _log(env, "DOCKER_LOG") and _restarts(env) == 0


# ---- scripts/term_changeover.sh, fourth stage -------------------------------

TERM_SSH_STUB = """#!/usr/bin/env python3
import json, os, sqlite3, subprocess, sys
args = sys.argv[1:]
while args and args[0] == "-o":
    args = args[2:]
command = " ".join(args[1:])
state = os.environ["TERM_STATE"]
def event(text):
    with open(os.environ["EVENT_LOG"], "a") as log:
        log.write(text + "\\n")
def flag(name):
    return os.path.exists(os.path.join(state, name))
def set_flag(name):
    open(os.path.join(state, name), "w").close()
reads_sql = "exec mysql " in command
sql = sys.stdin.read() if reads_sql else ""
out = sys.stdout.write
if "headscale version" in command:
    out("headscale version v" + os.environ.get("HS_VERSION", "0.29.8") + "\\ncommit: example\\n")
elif "headscale_inventory" in command:
    out(os.environ["INVENTORY"] + "\\n")
elif "mkdir -m 700" in command:
    out("ACQUIRED\\n")
elif "python3 -c" in command:
    out(os.environ["PLAN"])
elif "base64 -w0 students_with_keys.csv" in command:
    out(os.environ["KEYS_B64"])
elif "sha256sum" in command:
    out(os.environ["DESIRED_HASH"])
elif "mysqldump" in command:
    event("DB BACKUP")
    out("/var/backups/lab-playground/pre-term-changeover-x\\n")
elif "restart vm-automation" in command:
    event("PORTAL RESTART")
    if flag("purged"):
        set_flag("seeded")
elif "docker inspect --format" in command:
    out("healthy")
elif "DELETE FROM" in sql:
    event("PURGE")
    set_flag("purged")
elif "COALESCE(headscale_key, ''), is_admin FROM users" in sql:
    out("")
elif "FROM users WHERE is_admin=1 ORDER BY" in sql:
    out(os.environ.get("ADMIN_ROWS", ""))
elif "COALESCE(internal_vlan_tag, '') FROM users" in sql:
    out(os.environ.get("ACCOUNT_ROWS", ""))
elif "SELECT login_id, sis_user_id" in sql:
    event("WHITELIST READ")
    out("student1\\t1001\\tfake-key\\n" if flag("seeded") else "olduser\\t999\\told-key\\n")
elif "SELECT (SELECT COUNT(*)" in sql:
    out("0\\t0\\t1\\t0\\t0\\t0\\t0\\n")
elif "FROM vm_records" in sql or "vmid_reservations" in sql:
    after_backup = "DB BACKUP" in open(os.environ["EVENT_LOG"]).read()
    phase = "late" if after_backup else "early"
    if "FROM vm_records AS vm" in sql and os.environ.get("VM_QUERY_FAIL") == phase:
        sys.exit("MySQL connection closed")
    conn = sqlite3.connect(":memory:")
    conn.create_function("SUBSTRING_INDEX", 3, lambda value, delim, count: value.split(delim, count)[0])
    conn.executescript('''
        CREATE TABLE users (id INT, is_admin BOOL);
        INSERT INTO users VALUES (1, 1), (2, 0);
        CREATE TABLE vm_records (id INT, template_name TEXT, vm_name TEXT, student_name TEXT,
                                 created_by_user_id INT, owner_group_id INT, koth_game_id INT,
                                 destroyed BOOL);
        CREATE TABLE koth_games (status TEXT);
        CREATE TABLE vmid_reservations (reservation_id TEXT, expires_at REAL);
        CREATE TABLE node_memory_reservations (reservation_id TEXT, expires_at REAL);
        CREATE TABLE launch_claims (deployment_id TEXT);
        CREATE TABLE lab_jobs (id TEXT, launch_key TEXT, state TEXT);
        INSERT INTO lab_jobs VALUES ('old', 'old-launch', 'failed'), ('older', NULL, 'done');
    ''')
    conn.create_function("NOW", 1, lambda precision: 1000.5)
    conn.create_function("UNIX_TIMESTAMP", 1, lambda now: now)
    conn.execute("INSERT INTO koth_games VALUES ('draft')")
    conn.execute("INSERT INTO vmid_reservations VALUES ('expired-vmid', 1000.4)")
    conn.execute("INSERT INTO node_memory_reservations VALUES ('expired-node', 1000.5)")
    if os.environ.get("IN_PROGRESS_PHASE") == phase:
        for kind in os.environ["IN_PROGRESS_KIND"].split(","):
            if kind == "game":
                conn.execute("INSERT INTO koth_games VALUES ('deploying')")
            elif kind == "job":
                # The launch that the claims are of counts once with them.
                conn.execute("INSERT INTO lab_jobs VALUES ('a', 'unconfirmed', 'unconfirmed')")
            elif kind == "launch":
                conn.executemany("INSERT INTO launch_claims VALUES (?)",
                                 [("unconfirmed",), ("unconfirmed",)])
            else:
                conn.execute(f"INSERT INTO {kind}_reservations VALUES ('live-reservation', 1000.6)")
    rows = json.loads(os.environ.get("VM_ROWS", "[]"))
    if os.environ.get("VM_AFTER_BACKUP") and after_backup:
        rows.append([9, "Late lab/router", "student-private-login-router", "private-name", 2, None, None, 0])
    conn.executemany("INSERT INTO vm_records VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    for row in conn.execute(sql):
        out("\\t".join(map(str, row)) + "\\n")
"""
POLICY_STAGE_STUB = f"""#!/usr/bin/env bash
printf 'STAGE INPUTS base=%s file=%s\\n' "${{HEADSCALE_BASE_POLICY-unset}}" \\
    "${{HEADSCALE_POLICY_FILE-unset}}" >> "$EVENT_LOG"
printf 'POLICY [%s] SITE_ENV_FILE=%s\\n' "$*" "$SITE_ENV_FILE" >> "$EVENT_LOG"
printf 'Headscale policy: stub\\n%s{POLICY_FILE_CURRENT}\\n' "${{JUMPBOX_STAGE_OUT:+$JUMPBOX_STAGE_OUT
}}"
"""


def _term_rig(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "data").mkdir()
    _copy_changeover_tools(repo)
    _executable(repo / "scripts" / "apply_headscale_policy.sh", POLICY_STAGE_STUB)
    config = tmp_path / "site.env"
    config.write_text("\n".join([
        "PORTAL_HOST=portal-host",
        "PORTAL_DIR=/opt/lab-playground",
        "PORTAL_COMPOSE=docker-compose.prod.yml",
        "PORTAL_APP_CONTAINER=lab-playground",
        "HEADSCALE_HOST=headscale-host",
        "HEADSCALE_DIR=/opt/headscale",
        "HEADSCALE_KEEP_USER=keep-user",
        "HEADSCALE_STAFF=staff-one",
        "EMAIL_DOMAIN=example.edu",
        "REMOTE_BACKUP_DIR=/var/backups/lab-playground",
        "KEY_DAYS=45d",
        "HEADSCALE_BASE_POLICY=config/site-acl.json",
        "HEADSCALE_POLICY_FILE=/etc/headscale/site-acl.json",
    ]) + "\n")
    roster = tmp_path / "roster.csv"
    roster.write_text("SIS User ID,SIS Login ID\n1001,student1\n")
    # The merged roster both hosts already hold, so stages 1-2 have nothing to do.
    merged = io.StringIO(newline="")
    writer = csv.writer(merged)
    writer.writerow(["SIS User ID", "SIS Login ID", "email", "headscale_key"])
    writer.writerow(["1001", "student1", "student1@example.edu", "fake-key"])
    (repo / "data" / "students_merged.csv").write_bytes(merged.getvalue().encode())
    (repo / "data" / "students_merged.csv").chmod(0o600)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _executable(bin_dir / "ssh", TERM_SSH_STUB)
    # GNU `base64 -w0` semantics (no trailing newline), which the script assumes
    # and the macOS base64 does not always honour.
    _executable(bin_dir / "base64", "#!/usr/bin/env python3\n"
                "import base64, sys\n"
                "assert sys.argv[1:] == ['-w0'], sys.argv\n"
                "sys.stdout.write(base64.b64encode(sys.stdin.buffer.read()).decode())\n")
    (tmp_path / "state").mkdir()
    env = _clean_env(
        tmp_path,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        SITE_ENV_FILE=str(config),
        TERM_STATE=str(tmp_path / "state"),
        EVENT_LOG=str(tmp_path / "events.log"),
        INVENTORY=_inventory([(1, "keep-user"), (2, "student1")],
                             {"student1": [(7, "fake-key", True)]},
                             key_file="student1,student1@example.edu,fake-key\n"),
        PLAN=f"{_plan_line('remove', [])}\n{_plan_line('create', [])}\n",
        KEYS_B64=base64.b64encode(b"student1,student1@example.edu,fake-key\n").decode(),
        DESIRED_HASH=hashlib.sha256(merged.getvalue().encode()).hexdigest(),
    )
    return repo, env, config, roster


def _events(env):
    return Path(env["EVENT_LOG"]).read_text().splitlines()


# Catches credential files written where POSIX modes do not hold: Git Bash
# and MSYS shells, and a checkout on a Windows drive under WSL (9p/drvfs).
@pytest.mark.parametrize("stub, value, message", [
    ("uname", "MINGW64_NT-10.0-26300", "Git Bash"),
    ("uname", "CYGWIN_NT-10.0", "Git Bash"),
    ("findmnt", "9p", "Windows-backed filesystem (9p)"),
    ("findmnt", "drvfs", "Windows-backed filesystem (drvfs)"),
    ("findmnt", "fuseblk", "Windows-backed filesystem (fuseblk)"),
])
@pytest.mark.parametrize("mode", [[], ["--apply"]])
def test_term_changeover_refuses_a_windows_shell_or_filesystem(tmp_path, stub, value, message, mode):
    repo, env, config, roster = _term_rig(tmp_path)
    _executable(Path(env["PATH"].split(":", 1)[0]) / stub, f"#!/bin/sh\necho '{value}'\n")
    result = subprocess.run(["bash", str(repo / "scripts" / "term_changeover.sh"), *mode, str(roster)],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Linux filesystem" in result.stderr
    assert not Path(env["EVENT_LOG"]).exists()


# Catches the policy stage running before the database stage it depends on.
@pytest.mark.parametrize("version", ["0.27.1", "0.29.7", "0.30.0"])
def test_term_changeover_refuses_unsupported_versions_before_preflight(tmp_path, version):
    repo, env, _, roster = _term_rig(tmp_path)
    result = _changeover(repo, dict(env, HS_VERSION=version), roster)
    assert result.returncode != 0
    assert "0.29.8" in result.stderr
    assert not Path(env["EVENT_LOG"]).exists()


@pytest.mark.parametrize("version", ["0.29.8+dirty", "0.29.10"])
def test_term_changeover_accepts_later_patch_with_version_details(tmp_path, version):
    repo, env, _, roster = _term_rig(tmp_path)
    result = subprocess.run(
        ["bash", str(repo / "scripts" / "term_changeover.sh"), str(roster)],
        env=dict(env, HS_VERSION=version), capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "[4/4] Headscale policy" in result.stdout


def test_term_changeover_dry_run_ends_with_the_policy_dry_run(tmp_path):
    repo, env, config, roster = _term_rig(tmp_path)
    result = subprocess.run(["bash", str(repo / "scripts" / "term_changeover.sh"), str(roster)],
                            env=env, capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    events = _events(env)
    assert events[-1] == f"POLICY [] SITE_ENV_FILE={config}"
    assert events.count(events[-1]) == 1
    assert "WHITELIST READ" in events[:-1]
    assert "PURGE" not in events
    stages = [line for line in result.stdout.splitlines() if re.match(r"\[\d/\d\]", line)]
    assert stages == ["[1/4] Headscale roster", "[2/4] Mounted roster file",
                      "[3/4] Production database", "[4/4] Headscale policy"]
    assert POLICY_FILE_CURRENT in result.stdout.splitlines()
    assert "No changes were made" in result.stdout


@pytest.mark.parametrize("creator, group, game", [
    (2, None, None), (1, 5, None), (1, None, 7),
], ids=["student", "group", "koth"])
def test_term_changeover_refuses_before_any_change_with_live_roster_machines(
        tmp_path, creator, group, game):
    repo, env, _, roster = _term_rig(tmp_path)
    env["VM_ROWS"] = json.dumps([
        [4, "Example lab/router", "student-private-login-router", "private-name", creator, group, game, 0],
        [5, "Example lab/client", "student-private-login-client", "private-name", creator, group, game, 0],
        [6, "Expired lab/router", "student-private-login-old", "private-name", 2, None, None, 1],
        [7, "Staff lab/router", "student-admin-router", "admin-name", 1, None, None, 0],
    ])
    dry = subprocess.run(["bash", str(repo / "scripts" / "term_changeover.sh"), str(roster)],
                         env=env, capture_output=True, text=True, timeout=30)
    assert dry.returncode == 0, dry.stderr
    assert "live student machines: 2" in dry.stdout
    assert dry.stdout.count("Example lab") == 1
    assert "Expired lab" not in dry.stdout and "Staff lab" not in dry.stdout
    assert "private-login" not in dry.stdout + dry.stderr
    assert "private-name" not in dry.stdout + dry.stderr

    result = _changeover(repo, env, roster)
    assert result.returncode != 0
    assert "[1/4]" not in result.stdout
    assert "private-login" not in result.stdout + result.stderr
    assert not (repo / "data" / ".changeover").exists()
    assert not {"DB BACKUP", "PURGE", "PORTAL RESTART"} & set(_events(env))


@pytest.mark.parametrize("rows", [
    [],
    [[7, "Staff lab/router", "student-admin-router", "admin-name", 1, None, None, 0]],
], ids=["none", "admin"])
def test_term_changeover_purges_when_no_live_roster_machines_remain(tmp_path, rows):
    repo, env, _, roster = _term_rig(tmp_path)
    env["VM_ROWS"] = json.dumps(rows)
    result = _changeover(repo, env, roster)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PURGE" in _events(env)


def test_term_changeover_rechecks_for_live_roster_machines_after_backup(tmp_path):
    repo, env, _, roster = _term_rig(tmp_path)
    env["VM_AFTER_BACKUP"] = "1"
    dry = subprocess.run(["bash", str(repo / "scripts" / "term_changeover.sh"), str(roster)],
                         env=env, capture_output=True, text=True, timeout=30)
    assert dry.returncode == 0, dry.stderr

    result = _changeover(repo, env, roster)
    assert result.returncode != 0
    assert "Late lab" in result.stdout + result.stderr
    events = _events(env)
    assert "DB BACKUP" in events
    assert "PURGE" not in events and "PORTAL RESTART" not in events
    assert "live student machines: 0" in dry.stdout


@pytest.mark.parametrize("phase", ["early", "late"])
@pytest.mark.parametrize("kind", ["game", "vmid", "node_memory", "vmid,node_memory", "launch",
                                  "job", "launch,job"])
def test_term_changeover_refuses_in_progress_deployments(tmp_path, phase, kind):
    repo, env, _, roster = _term_rig(tmp_path)
    result = _changeover(repo, dict(env, IN_PROGRESS_PHASE=phase, IN_PROGRESS_KIND=kind), roster)
    assert result.returncode != 0
    assert "deployments in progress: 1" in result.stdout, result.stdout + result.stderr
    assert "wait" in result.stderr.lower()
    assert "re-run" in result.stderr.lower()
    events = _events(env)
    assert ("DB BACKUP" in events) == (phase == "late")
    assert "PURGE" not in events and "PORTAL RESTART" not in events


@pytest.mark.parametrize("phase, message", [
    ("early", "Nothing was changed."),
    ("late", "Nothing was purged; earlier stages may already have run."),
])
def test_term_changeover_reports_state_if_live_machine_query_fails(tmp_path, phase, message):
    repo, env, _, roster = _term_rig(tmp_path)
    result = _changeover(repo, dict(env, VM_QUERY_FAIL=phase), roster)
    assert result.returncode != 0
    assert "MySQL connection closed" in result.stderr
    assert message in result.stderr
    events = _events(env)
    assert ("DB BACKUP" in events) == (phase == "late")
    assert "PURGE" not in events and "PORTAL RESTART" not in events


def test_term_changeover_dry_run_reports_deployments_in_progress(tmp_path):
    repo, env, _, roster = _term_rig(tmp_path)
    result = subprocess.run(["bash", str(repo / "scripts" / "term_changeover.sh"), str(roster)],
                            env=dict(env, IN_PROGRESS_PHASE="early", IN_PROGRESS_KIND="game"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "deployments in progress: 1" in result.stdout
    assert "Wait for any deployments in progress" in result.stdout
    assert "DB BACKUP" not in _events(env)


def test_term_changeover_can_resume_without_purging_a_completed_roster(tmp_path):
    repo, env, _, roster = _term_rig(tmp_path)
    (Path(env["TERM_STATE"]) / "seeded").touch()
    env["VM_ROWS"] = json.dumps([
        [4, "New lab/router", "student-private-login-router", "private-name", 2, None, None, 0],
    ])
    result = _changeover(repo, env, roster)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PURGE" not in _events(env)


# Catches the orchestrator no longer recognising the policy stage's
# "file already matches" line, so a finished changeover never reads as done.
def test_term_changeover_dry_run_of_a_finished_changeover_reports_complete(tmp_path):
    repo, env, config, roster = _term_rig(tmp_path)
    (Path(env["TERM_STATE"]) / "seeded").touch()
    result = subprocess.run(["bash", str(repo / "scripts" / "term_changeover.sh"), str(roster)],
                            env=env, capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    assert "Changeover complete. Every stage has nothing to do." in result.stdout


# Catches a finished-looking changeover while the jumpbox still lacks the
# protection the policy stage would install, or was never compared.
@pytest.mark.parametrize("jumpbox, complete", [
    (f"{JUMPBOX_PROTECTION}\n{JUMPBOX_CURRENT}\n{PORTAL_CURRENT}", True),
    (f"{JUMPBOX_PROTECTION}\n{JUMPBOX_CURRENT}", False),
    (f"{JUMPBOX_PROTECTION}\n{JUMPBOX_CURRENT}\n{PORTAL_STALE}", False),
    (f"{JUMPBOX_PROTECTION}\n{JUMPBOX_STALE}\n{PORTAL_CURRENT}", False),
    (f"{JUMPBOX_PROTECTION}\n  not checked: the jumpbox (JUMPBOX_SSH is unset).", False),
])
def test_term_changeover_is_complete_only_when_the_jumpbox_has_nothing_to_do(
        tmp_path, jumpbox, complete):
    repo, env, config, roster = _term_rig(tmp_path)
    (Path(env["TERM_STATE"]) / "seeded").touch()
    env["JUMPBOX_STAGE_OUT"] = jumpbox
    result = subprocess.run(["bash", str(repo / "scripts" / "term_changeover.sh"), str(roster)],
                            env=env, capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    assert POLICY_FILE_CURRENT in result.stdout.splitlines()
    assert ("Changeover complete. Every stage has nothing to do." in result.stdout) is complete
    assert ("No changes were made" in result.stdout) is not complete


# Catches the policy being applied from the outgoing roster, before the purge and reseed.
def test_term_changeover_applies_the_policy_after_the_new_roster_is_seeded(tmp_path):
    repo, env, config, roster = _term_rig(tmp_path)
    result = subprocess.run(
        ["bash", str(repo / "scripts" / "term_changeover.sh"), "--apply", str(roster)],
        env=env, capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    events = _events(env)
    policy = [i for i, line in enumerate(events) if line.startswith("POLICY")]
    assert [events[i] for i in policy] == [f"POLICY [--preflight] SITE_ENV_FILE={config}",
                                           f"POLICY [--apply] SITE_ENV_FILE={config}"]
    assert policy[0] < events.index("DB BACKUP")
    assert events.index("PURGE") < events.index("PORTAL RESTART") < policy[1]
    last_read = max(i for i, line in enumerate(events) if line == "WHITELIST READ")
    assert last_read < policy[1]
    assert "verified: the whitelist has the exact 1 rows." in result.stdout
    assert result.stdout.index("[3/4] Production database") < result.stdout.index("[4/4] Headscale policy")


# Catches a roster too large to number reaching the purge.
def test_term_changeover_refuses_a_roster_larger_than_the_vlan_pool(tmp_path):
    repo, env, config, roster = _term_rig(tmp_path)
    roster.write_text("SIS User ID,SIS Login ID\n"
                      + "".join(f"{1000 + i},student{i}\n" for i in range(101)))
    result = subprocess.run(
        ["bash", str(repo / "scripts" / "term_changeover.sh"), "--apply", str(roster)],
        env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert "101 students" in result.stderr and "at most 100" in result.stderr
    log = Path(env["EVENT_LOG"])
    events = log.read_text().splitlines() if log.exists() else []
    assert not {"DB BACKUP", "PURGE", "PORTAL RESTART"} & set(events)


# Catches a roster that fits only without the administrators who keep their
# networks reaching the purge: the restarted portal could not seed it.
@pytest.mark.parametrize("admins, problem", [
    ("staff-one\t150\t250\n", None),
    ("staff-one\t150\t250\nstaff-two\t151\t251\noperator\t\t\n",
     "99 students need a VLAN pair, but administrators hold 2 of the 100 pairs, so only 98 are free"),
    # An administrator on the roster keeps one pair, not two.
    ("staff-one\t150\t250\nstudent7\t151\t251\n", None),
    # Without a pair of its own, the account breaks the policy after the purge.
    ("student7\t\t\n", "without a VLAN pair of their own: student7. Give every such account a free "
     "pair (docker exec lab-playground python scripts/migrate_add_vlan.py)"),
    ("student7\t150\t\n", "without a VLAN pair of their own: student7"),
])
def test_term_changeover_counts_the_pairs_administrators_keep(tmp_path, admins, problem):
    repo, env, _, roster = _term_rig(tmp_path)
    logins = [f"student{i}" for i in range(99)]
    roster.write_text("SIS User ID,SIS Login ID\n"
                      + "".join(f"{1000 + i},{login}\n" for i, login in enumerate(logins)))
    env.update(ADMIN_ROWS=admins, INVENTORY=_inventory(
        [(1, "keep-user")] + [(i + 2, login) for i, login in enumerate(logins)],
        {login: [] for login in logins}))
    for mode in ([], ["--apply"]) if problem else ([],):
        result = subprocess.run(
            ["bash", str(repo / "scripts" / "term_changeover.sh"), *mode, str(roster)],
            env=env, capture_output=True, text=True, timeout=60)
        assert (result.returncode != 0) == (problem is not None), result.stdout + result.stderr
        if problem:
            assert problem in result.stderr and "Nothing was changed." in result.stderr
            assert not {"DB BACKUP", "PURGE", "PORTAL RESTART"} & set(_events(env))


# Catches a student's account with half a pair passing when the roster is
# unchanged: nothing is purged, so the account stays and the policy fails.
@pytest.mark.parametrize("account, refused", [
    ("student1\t100\t\n", True), ("student1\t\t200\n", True), ("student1\t100\t200\n", False),
    # Not on the roster, so the policy does not name it.
    ("operator\t\t\n", False)])
def test_term_changeover_checks_every_account_that_stays(tmp_path, account, refused):
    repo, env, _, roster = _term_rig(tmp_path)
    (tmp_path / "state" / "seeded").touch()
    env["ACCOUNT_ROWS"] = account
    for mode in ([], ["--apply"]):
        result = subprocess.run(
            ["bash", str(repo / "scripts" / "term_changeover.sh"), *mode, str(roster)],
            env=env, capture_output=True, text=True, timeout=60)
        assert (result.returncode != 0) == refused, result.stdout + result.stderr
        assert ("without a VLAN pair of their own: student1" in result.stderr) == refused
        assert not {"DB BACKUP", "PURGE", "PORTAL RESTART"} & set(_events(env))


# Catches site.env overwriting the operator's exported policy paths, so the
# changeover installs the policy somewhere the operator did not choose.
@pytest.mark.parametrize("exported", [True, False])
def test_term_changeover_policy_stage_keeps_exported_policy_paths(tmp_path, exported):
    repo, env, config, roster = _term_rig(tmp_path)
    if exported:
        env.update(HEADSCALE_BASE_POLICY="/operator/base.json",
                   HEADSCALE_POLICY_FILE="/etc/headscale/operator.json")
        expected = "STAGE INPUTS base=/operator/base.json file=/etc/headscale/operator.json"
    else:
        expected = "STAGE INPUTS base=config/site-acl.json file=/etc/headscale/site-acl.json"
    result = subprocess.run(
        ["bash", str(repo / "scripts" / "term_changeover.sh"), "--apply", str(roster)],
        env=env, capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    # The preflight and the apply both see the operator's paths.
    assert [line for line in _events(env) if line.startswith("STAGE INPUTS")] == [expected, expected]


# The policy stage's remote commands, which the combined rig runs against the
# policy rig's docker and tailscale stubs; everything else is a stage 1-3 command.
POLICY_STAGE_MARKERS = ("export_network_slots", "headscale policy", "ps -q headscale",
                        "kill -s HUP", "restart headscale", "nodes list -o json", "tailscale status",
                        "sudo -n python3 -", "sudo -n bash -s", "record_protected_vlans.py")


def _term_rig_with_the_real_policy_stage(tmp_path: Path, slots, **policy_extra: str):
    """term_changeover.sh with stages 1-3 against the term stubs and the real
    apply_headscale_policy.sh against the policy stubs. Every stage 1-3 command
    is logged as `TERM <command>` in EVENT_LOG."""
    (tmp_path / "policy").mkdir()
    (tmp_path / "term").mkdir()
    policy_env, policy, original, _ = _policy_rig(tmp_path / "policy", **policy_extra)
    Path(policy_env["SLOTS_FILE"]).write_text(json.dumps(slots) + "\n")
    repo, env, config, roster = _term_rig(tmp_path / "term")
    # The real policy stage, reached through the path term_changeover.sh runs.
    _executable(repo / "scripts" / "apply_headscale_policy.sh",
                f'#!/usr/bin/env bash\nexec bash "{APPLY_POLICY}" "$@"\n')
    term_bin = Path(env["PATH"].split(":", 1)[0])
    (term_bin / "term_ssh.py").write_text(TERM_SSH_STUB)
    _executable(term_bin / "ssh", f"""#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
while args and args[0] == "-o":
    args = args[2:]
command = " ".join(args[1:])
if any(marker in command for marker in {POLICY_STAGE_MARKERS!r}):
    with open(os.environ["SSH_LOG"], "a") as log:
        log.write("ssh " + args[0] + " " + command + "\\n=====\\n")
    if args[0] == "unreachable-host":
        sys.exit("ssh: connect to host unreachable-host port 22: No route to host")
    os.execv("/bin/sh", ["sh", "-c", command])
with open(os.environ["EVENT_LOG"], "a") as log:
    log.write("TERM " + " ".join(command.split()) + "\\n")
os.execv(sys.executable, [sys.executable, {str(term_bin / "term_ssh.py")!r}, *sys.argv[1:]])
""")
    policy_bin = policy_env["PATH"].split(":", 1)[0]
    stage_env = {name: policy_env[name] for name in (
        "HEADSCALE_DIR", "HEADSCALE_BASE_POLICY", "HEADSCALE_POLICY_FILE", "HOST_POLICY", "HOST_DATA",
        "LOADED_POLICY", "SLOTS_FILE", "SSH_LOG", "DOCKER_LOG", "NODES_FILE", "RESTART_MARK",
        "JUMPBOX_SYSROOT", "RECORD_FILE")}
    stage_env.update({name: policy_env[name] for name in ("PEERS", "JUMPBOX_SSH", "TS_BACKEND")
                      if name in policy_env})
    env.update(stage_env, PATH=f"{term_bin}:{policy_bin}:{os.environ['PATH']}")
    return repo, env, roster, policy, original


def _changeover(repo, env, roster):
    return subprocess.run(
        ["bash", str(repo / "scripts" / "term_changeover.sh"), "--apply", str(roster)],
        env=env, capture_output=True, text=True, timeout=120)


# Catches the changeover's last stage failing on a cloud-only site, which has
# no Proxmox jumpbox to check, after the roster has already been replaced.
def test_term_changeover_stage_4_applies_a_cloud_only_policy_without_a_jumpbox(tmp_path):
    repo, env, roster, policy, _ = _term_rig_with_the_real_policy_stage(
        tmp_path, CLOUD_ONLY_SLOTS, PEERS="never")
    env.pop("JUMPBOX_SSH", None)
    result = _changeover(repo, env, roster)

    assert result.returncode == 0, result.stdout + result.stderr
    # Once in the preflight, once in stage 4.
    assert result.stdout.count(PEER_CHECK_SKIPPED) == 2
    assert result.stdout.index("[preflight]") < result.stdout.index("[1/4] Headscale roster")
    assert result.stdout.index("[4/4] Headscale policy") < result.stdout.rindex(PEER_CHECK_SKIPPED)
    assert policy.read_text() == canonical(render(EXAMPLE_POLICY, CLOUD_ONLY_SLOTS,
                                                  *policy_inputs(CLOUD_ONLY_SLOTS)))
    assert "jumpbox status" not in _log(env, "DOCKER_LOG")


# Catches a Proxmox changeover that replaces the Headscale users, the roster
# files and the database, and only then finds the policy stage cannot run:
# the preflight must refuse before the first stage touches anything.
@pytest.mark.parametrize("jumpbox", [None, "unreachable-host", "stopped"],
                         ids=["missing", "unreachable", "tailscale-stopped"])
def test_term_changeover_refuses_before_stage_1_when_the_policy_stage_could_not_run(tmp_path, jumpbox):
    extra = {"TS_BACKEND": "Stopped"} if jumpbox == "stopped" else {}
    repo, env, roster, policy, original = _term_rig_with_the_real_policy_stage(tmp_path, POLICY_SLOTS, **extra)
    if jumpbox is None:
        env.pop("JUMPBOX_SSH")
    elif jumpbox == "unreachable-host":
        env["JUMPBOX_SSH"] = jumpbox
    merged = repo / "data" / "students_merged.csv"
    roster_before = merged.read_bytes()
    result = _changeover(repo, env, roster)

    assert result.returncode != 0
    assert "preflight failed; nothing was changed" in result.stderr
    assert {"missing": "JUMPBOX_SSH", "unreachable-host": "Could not read tailscale status",
            "stopped": "Stopped, not Running"}[jumpbox or "missing"] in result.stdout + result.stderr
    assert "[1/4]" not in result.stdout
    log = Path(env["EVENT_LOG"])
    events = log.read_text().splitlines() if log.exists() else []
    # Not one stage 1-3 command ran: no Headscale helper, roster copy, backup,
    # purge or portal restart, not even their read-only checks.
    assert not [e for e in events if e.startswith("TERM ") and "headscale version" not in e], events
    assert not {"DB BACKUP", "PURGE", "PORTAL RESTART"} & set(events)
    assert merged.read_bytes() == roster_before
    docker = _log(env, "DOCKER_LOG")
    assert "policy check" not in docker and "reload" not in docker and "restart" not in docker
    assert policy.read_text() == original


def test_term_changeover_runs_every_stage_after_a_passing_proxmox_preflight(tmp_path):
    repo, env, roster, policy, _ = _term_rig_with_the_real_policy_stage(tmp_path, POLICY_SLOTS)
    result = _changeover(repo, env, roster)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ready: the jumpbox (jumpbox-host) answers and its Tailscale is Running." in result.stdout
    assert result.stdout.index("[preflight]") < result.stdout.index("[1/4] Headscale roster")
    assert "verified: the jumpbox lists every roster device as a peer." in result.stdout
    assert policy.read_text() == canonical(render(EXAMPLE_POLICY, POLICY_SLOTS,
                                                  *policy_inputs(POLICY_SLOTS)))


# ---- scripts/term_changeover.sh, backup: and absent-before: lines ----------

# Runs every file-handling remote command for real against two local
# directories standing in for the Headscale and portal hosts; answers the
# Headscale helper and the MySQL calls like TERM_SSH_STUB.
LOCAL_HOSTS_SSH_STUB = """#!/usr/bin/env python3
import os, subprocess, sys
args = sys.argv[1:]
while args and args[0] == "-o":
    args = args[2:]
command = " ".join(args[1:])
state = os.environ["TERM_STATE"]
def flag(name):
    return os.path.exists(os.path.join(state, name))
def set_flag(name):
    open(os.path.join(state, name), "w").close()
if "memfd_create" in command:
    data = sys.stdin.buffer.read()
    if flag("tamper-helper"):
        header, _, rest = data.partition(b"\\n")
        data = header + b"\\n" + bytes([rest[0] ^ 1]) + rest[1:]
    if flag("tamper-roster"):
        data = data[:-2] + bytes([data[-2] ^ 1]) + data[-1:]
    env = dict(os.environ)
    if flag("no-memfd"):
        site = os.path.join(state, "no-memfd-site")
        os.makedirs(site, exist_ok=True)
        with open(os.path.join(site, "sitecustomize.py"), "w") as handle:
            handle.write("import os\\ndel os.memfd_create\\n")
        env["PYTHONPATH"] = site
    if flag("no-seals"):
        site = os.path.join(state, "no-seals-site")
        os.makedirs(site, exist_ok=True)
        with open(os.path.join(site, "sitecustomize.py"), "w") as handle:
            handle.write("import fcntl\\ndel fcntl.F_ADD_SEALS\\n")
        env["PYTHONPATH"] = site
    sys.exit(subprocess.run(["bash", "-c", command], input=data, env=env).returncode)
reads_sql = "exec mysql " in command
sql = sys.stdin.read() if reads_sql else ""
out = sys.stdout.write
if "mysqldump" in command:
    sys.exit(subprocess.run(["bash", "-c", command]).returncode)
elif "restart vm-automation" in command:
    if flag("purged"):
        set_flag("seeded")
elif "docker inspect --format" in command:
    out("healthy")
elif reads_sql:
    if "DELETE FROM" in sql:
        set_flag("purged")
    elif "COALESCE(headscale_key, ''), is_admin FROM users" in sql:
        accounts = os.path.join(state, "db-accounts")
        out(open(accounts).read() if os.path.exists(accounts) else "")
    elif "SELECT login_id, sis_user_id" in sql:
        key_path = os.path.join(state, "db-key")
        key = open(key_path).read().strip() if os.path.exists(key_path) else "new-key"
        out(f"student1\\t1001\\t{key}\\n" if flag("seeded") else "olduser\\t999\\told-key\\n")
    elif "SELECT (SELECT COUNT(*)" in sql:
        out("0\\t0\\t1\\t0\\t0\\t0\\t0\\n")
    elif "vmid_reservations" in sql:
        out("0\\t0\\n")
        if flag("late-machine"):
            out("1\\tLate lab\\n")
else:
    sys.exit(subprocess.run(["bash", "-c", command]).returncode)
"""
# Headscale's users: keep-user, olduser (student1 instead once the helper
# applied), plus TERM_STATE/extra-users before that. A user's pre-auth keys
# are the ones TERM_STATE/hs-keys.json lists for it ({name: [[id, key]]})
# plus the key the live key file gives it (ID 100 + its user ID for
# "new-key", 200 + it for any other); an ID in TERM_STATE/expired has
# expired. TERM_STATE/users-garbage replaces the users listing.
LOCAL_DOCKER_STUB = """#!/usr/bin/env python3
import json, os, sys, time
state = os.environ["TERM_STATE"]
args = " ".join(sys.argv[1:])
if args.endswith("headscale version"):
    print("headscale version v0.29.8")
elif "mysqldump" in args:
    print("-- dump of the outgoing database")
    if not os.path.exists(os.path.join(state, "dump-truncated")):
        print("-- Dump completed on 2026-12-13 10:00:00")
    if os.path.exists(os.path.join(state, "appear-at-backup")):
        os.rename(os.path.join(state, "appear-at-backup"), os.path.join(state, "late-machine"))
applied = os.path.exists(os.path.join(state, "hs-applied"))
names = ["keep-user", "student1" if applied else "olduser"]
extra = os.path.join(state, "extra-users")
if os.path.exists(extra) and not applied:
    names += open(extra).read().split()
fixed = {"keep-user": 1, "olduser": 2, "student1": 3}
ids = {name: fixed.get(name, 10 + number) for number, name in enumerate(names)}
if "update_headscale_keys" in args:
    # The image's key update: both key columns, one transaction.
    rows = [line.split(",") for line in sys.stdin.read().splitlines() if line]
    keys = dict(rows)
    open(os.path.join(state, "db-key"), "w").write(keys["student1"])
    accounts = os.path.join(state, "db-accounts")
    if os.path.exists(accounts):
        lines = [line.split("\\t") for line in open(accounts).read().splitlines() if line]
        open(accounts, "w").write("".join(f"{login}\\t{keys[login]}\\t{admin}\\n" for login, _, admin in lines))
    open(os.path.join(state, "keys-updated"), "a").write(",".join(sorted(keys)) + "\\n")
    print(json.dumps({"updated": sorted(keys), "unchanged": [], "unknown": []}))
elif "sha256sum /app/data/students_merged.csv" in args:
    if os.path.exists(os.path.join(state, "container-cannot-read")):
        sys.exit("sha256sum: /app/data/students_merged.csv: Permission denied")
    import hashlib
    data = open(os.path.join(os.environ["PORTAL_DATA"], "students_merged.csv"), "rb").read()
    print(hashlib.sha256(data).hexdigest() + "  /app/data/students_merged.csv")
elif "users list" in args and os.path.exists(os.path.join(state, "users-garbage")):
    print(open(os.path.join(state, "users-garbage")).read(), end="")
elif "users list" in args:
    print(json.dumps([{"id": ids[name], "name": name} for name in names]))
elif "preauthkeys list" in args:
    path = os.path.join(state, "hs-keys.json")
    keys = json.load(open(path)) if os.path.exists(path) else {}
    keyfile = os.path.join(os.environ["HS_DIR"], "students_with_keys.csv")
    if os.path.isfile(keyfile):
        for line in open(keyfile).read().splitlines():
            login, _, key = line.split(",")
            if login in ids and key not in [k for _, k in keys.get(login, [])]:
                keys.setdefault(login, []).append([(100 if key == "new-key" else 200) + ids[login], key])
    expired_path = os.path.join(state, "expired")
    expired = open(expired_path).read().split() if os.path.exists(expired_path) else []
    now = int(time.time())
    print(json.dumps([{"id": kid, "user": {"id": ids[name], "name": name},
                       "key": key[:4] + "-...", "reusable": True, "created_at": {"seconds": 1},
                       "expiration": {"seconds": now - 60 if str(kid) in expired else now + 86400}}
                      for name, values in keys.items() if name in ids for kid, key in values]))
"""


def _undo_file_function() -> str:
    doc = (ROOT / "docs" / "TERM_CHANGEOVER.md").read_text()
    section = doc[doc.index("### Undo one file"):]
    start = section.index("```bash\n") + len("```bash\n")
    return section[start:section.index("```", start)]


def _undo(line: str, live: Path, host: str = "") -> subprocess.CompletedProcess:
    script = _undo_file_function() + '\nundo_file check "$1" "$2" "$3" && undo_file apply "$1" "$2" "$3"\n'
    return subprocess.run(["bash", "-c", script, "undo", line, str(live), host],
                          capture_output=True, text=True, timeout=30)


# The outgoing term's files. The key file must parse: the script reads it.
OUTGOING = {"keys": "olduser,olduser@example.edu,old-key\n", "local": "outgoing local roster\n",
            "portal": "outgoing portal roster\n",
            "index": json.dumps({hashlib.sha256(b"old-key").hexdigest(): [2, 202, "1:0"]})}


def test_term_changeover_recovers_after_a_machine_blocks_the_final_check(tmp_path):
    state = tmp_path / "state"

    def setup(**_):
        (state / "appear-at-backup").touch()

    blocked, live, _ = _run_with_local_hosts(tmp_path, "present", setup=setup)
    assert blocked.returncode != 0
    assert "Late lab" in blocked.stdout
    assert (state / "hs-applied").exists() and not (state / "purged").exists()
    assert "new-key" in live["portal"].read_text()

    (state / "late-machine").unlink()
    recovered = blocked.rerun("--apply")
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert (state / "seeded").exists()
    assert (tmp_path / "events.log").read_text().count(" --apply\n") == 1


def _changeover_with_local_hosts(tmp_path: Path, prior: str):
    result, live, hs = _run_with_local_hosts(tmp_path, prior)
    assert result.returncode == 0, result.stdout + result.stderr
    lines = [line.strip() for line in result.stdout.splitlines()
             if line.strip().startswith(("backup: ", "absent-before: "))]
    return lines, live, hs


# This checkout's helper, as the rig ships it: it records where it ran from
# and the hashes of itself and its input, then acts like the real one. Its
# dry run plans from Headscale's users as the real one does (TERM_STATE/
# plan-skew swaps the user it would remove for another); --retire records
# and expires the key IDs it is given.
SHIPPED_HELPER = """#!/usr/bin/env bash
printf 'HELPER %s %s %s %s\\n' "$0" "$(sha256sum < "$0" | cut -d' ' -f1)" \\
    "$(sha256sum < "$1" | cut -d' ' -f1)" "${2:-dry-run}" >> "$EVENT_LOG"
[[ ! -e "$TERM_STATE/helper-killed" ]] || kill -KILL "$PPID"
if [[ "${2:-}" == --apply ]]; then
    [[ ! -e "$TERM_STATE/helper-fails" ]] || exit 1
    key=new-key
    [[ ! -e "$TERM_STATE/next-key" ]] || key="$(cat "$TERM_STATE/next-key")"
    (umask 077
     digest="$(printf '%s' "$key" | sha256sum | cut -d' ' -f1)"
     kid=203; [[ "$key" != new-key ]] || kid=103
     printf '{"%s":[3,%s,"1:0"]}' "$digest" "$kid" > "$HS_DIR/students_with_keys.ids.new"
     mv -f "$HS_DIR/students_with_keys.ids.new" "$HS_DIR/students_with_keys.ids"
     printf 'student1,student1@example.edu,%s\\n' "$key" > "$HS_DIR/students_with_keys.csv.new"
     mv -f "$HS_DIR/students_with_keys.csv.new" "$HS_DIR/students_with_keys.csv")
    : > "$TERM_STATE/hs-applied"
elif [[ "${2:-}" == --retire ]]; then
    cat -- "$1" >> "$TERM_STATE/retired"
    cut -d' ' -f2 < "$1" >> "$TERM_STATE/expired"
    echo "expired $(wc -l < "$1" | tr -d ' ') key(s)"
else
    users="$(docker compose exec -T headscale headscale users list -o json)"
    python3 -c 'import csv, hashlib, json, os, sys
roster = {r["SIS Login ID"].strip().lower() for r in csv.DictReader(sys.stdin)
          if r["SIS Login ID"].strip() and r["SIS User ID"].strip()}
names = {u["name"] for u in json.loads(sys.argv[1])}
remove = names - roster - {"keep-user", "staff-one"}
if os.path.exists(os.path.join(os.environ["TERM_STATE"], "plan-skew")) and remove:
    remove = {"someone-else"}
def plan(s):
    s = sorted(s)
    return "%d %s" % (len(s), hashlib.sha256("".join(x + "\\n" for x in s).encode()).hexdigest())
print("plan: remove " + plan(remove))
print("plan: create " + plan(roster - names))' "$users" < "$1"
fi
"""
# The copy an operator installed on the Headscale host long ago.
STALE_HELPER = "#!/usr/bin/env bash\necho STALE HELPER RAN >> \"$EVENT_LOG\"\nexit 1\n"


def _run_with_local_hosts(tmp_path: Path, prior: str, *, local_data=True, portal_data=True,
                          umask=None, stubs=None, setup=None, first=("--apply",)):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    if local_data:
        (repo / "data").mkdir()
    _copy_changeover_tools(repo)
    _executable(repo / "scripts" / "apply_headscale_policy.sh", POLICY_STAGE_STUB)
    hs, portal = tmp_path / "headscale-host", tmp_path / "portal-host"
    (hs / "headscale" / "data").mkdir(parents=True)
    (hs / "headscale" / "data" / "db.sqlite").write_text("outgoing-db\n")
    _executable(hs / "headscale_term_changeover.sh", STALE_HELPER)
    _executable(repo / "scripts" / "headscale_term_changeover.sh", SHIPPED_HELPER)
    portal.mkdir(parents=True)
    if portal_data:
        (portal / "data").mkdir()
    (portal / "docker-compose.prod.yml").write_text("services: {}\n")
    live = {"index": hs / "students_with_keys.ids", "keys": hs / "students_with_keys.csv",
            "local": repo / "data" / "students_merged.csv", "portal": portal / "data" / "students_merged.csv"}
    if prior == "present":
        for name, path in live.items():
            if path.parent.exists():
                path.write_text(OUTGOING[name])
                if name == "index":
                    path.chmod(0o600)
    config = tmp_path / "site.env"
    config.write_text("\n".join([
        "PORTAL_HOST=portal-host", f"PORTAL_DIR={portal}", "PORTAL_COMPOSE=docker-compose.prod.yml",
        "PORTAL_APP_CONTAINER=lab-playground", "HEADSCALE_HOST=headscale-host", f"HEADSCALE_DIR={hs}",
        "HEADSCALE_KEEP_USER=keep-user", "HEADSCALE_STAFF=staff-one", "EMAIL_DOMAIN=example.edu",
        f"REMOTE_BACKUP_DIR={tmp_path / 'backups'}", "KEY_DAYS=45d",
        # The group new files get here: the chgrp stub changes nothing.
        f"PORTAL_ROSTER_GID={os.getgid()}",
    ]) + "\n")
    roster = tmp_path / "roster.csv"
    roster.write_text("SIS User ID,SIS Login ID\n1001,student1\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _executable(bin_dir / "ssh", LOCAL_HOSTS_SSH_STUB)
    _executable(bin_dir / "docker", LOCAL_DOCKER_STUB)
    _executable(bin_dir / "chgrp", "#!/bin/sh\nexit 0\n")  # the app group need not exist here
    _executable(bin_dir / "scp", "#!/usr/bin/env python3\nimport shutil, sys\n"
                "src, dest = [a for a in sys.argv[1:] if a != '-o' and '=' not in a][-2:]\n"
                "shutil.copy(src, dest.split(':', 1)[1])\n")
    _executable(bin_dir / "base64", "#!/usr/bin/env python3\nimport base64, sys\n"
                "assert sys.argv[1] == '-w0', sys.argv\n"
                "data = open(sys.argv[2], 'rb').read() if len(sys.argv) > 2 else sys.stdin.buffer.read()\n"
                "sys.stdout.write(base64.b64encode(data).decode())\n")
    for name, body in (stubs or {}).items():
        _executable(bin_dir / name, body)
    (tmp_path / "state").mkdir()
    (tmp_path / "tmp").mkdir()
    env = _clean_env(tmp_path, PATH=f"{bin_dir}:{os.environ['PATH']}", SITE_ENV_FILE=str(config),
                     TERM_STATE=str(tmp_path / "state"), EVENT_LOG=str(tmp_path / "events.log"),
                     HS_DIR=str(hs), TMPDIR=str(tmp_path / "tmp"),
                     PORTAL_DATA=str(portal / "data"))
    result_roster = roster
    if setup is not None:
        setup(repo=repo, hs=hs, portal=portal, backups=tmp_path / "backups")

    def run(*args):
        command = ["bash", str(repo / "scripts" / "term_changeover.sh"), *args, str(roster)]
        if umask is not None:
            command = ["bash", "-c", f'umask {umask:04o} && exec "$@"', "umask", *command]
        return subprocess.run(command, env=env, capture_output=True, text=True, timeout=120)
    result = run(*first)
    result.rerun = run
    result.roster = result_roster
    return result, live, hs


def _helper_runs(tmp_path, *, retire=False):
    """The helper runs on the roster (with retire=True, the --retire runs)."""
    events = tmp_path / "events.log"
    lines = events.read_text().splitlines() if events.exists() else []
    return [line for line in lines if line.startswith(("HELPER ", "STALE HELPER"))
            and line.endswith(" --retire") == retire]


def _headscale_host_files(tmp_path):
    """Every file on the rig's Headscale host and in its temp directory."""
    return sorted(str(path.relative_to(tmp_path)) for root in ("headscale-host", "tmp")
                  for path in (tmp_path / root).rglob("*") if not path.is_dir())


HEADSCALE_HOST_FILES = ["headscale-host/headscale/data/db.sqlite",
                        "headscale-host/headscale_term_changeover.sh",
                        "headscale-host/students_with_keys.csv",
                        "headscale-host/students_with_keys.ids"]


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# Catches the changeover running a helper installed on the Headscale host,
# or a helper file on that host that could be swapped between its check and
# its run: bash must execute the verified bytes from memory, never a path.
def test_term_changeover_runs_the_verified_helper_from_memory(tmp_path):
    result, live, _ = _run_with_local_hosts(tmp_path, "present", umask=0o002)
    assert result.returncode == 0, result.stdout + result.stderr
    runs = _helper_runs(tmp_path)
    assert runs and all(line.startswith("HELPER ") for line in runs), runs
    shipped = _sha256(tmp_path / "repo" / "scripts" / "headscale_term_changeover.sh")
    for line in runs:
        _, path, executed, roster, _ = line.split()
        assert re.fullmatch(r"/proc/self/fd/\d+", path), path
        assert executed == shipped
        # The roster reached the helper intact.
        assert roster == _sha256(result.roster)
    assert f"sha256 {shipped}" in result.stdout
    assert live["keys"].read_text() == "student1,student1@example.edu,new-key\n"
    assert _headscale_host_files(tmp_path) == HEADSCALE_HOST_FILES


# Catches helper bytes altered in transit being run: the run must stop
# before stage 1 changes anything.
def test_term_changeover_refuses_helper_bytes_altered_in_transit(tmp_path):
    def tamper(repo, hs, portal, backups):
        (tmp_path / "state" / "tamper-helper").write_text("")
    result, live, _ = _run_with_local_hosts(tmp_path, "present", setup=tamper)
    assert result.returncode != 0
    assert "SHA-256" in result.stderr and "nothing was changed" in result.stderr, result.stderr
    assert "[1/4]" not in result.stdout
    assert _helper_runs(tmp_path) == []
    assert not (tmp_path / "state" / "hs-applied").exists()
    assert live["keys"].read_text() == OUTGOING["keys"]
    assert not (tmp_path / "backups").exists() or not [
        p for p in (tmp_path / "backups").iterdir() if not p.name.startswith(".probe")]


# Catches a hard kill of the run on the Headscale host leaving a copy of the
# helper or the roster on its disk.
def test_term_changeover_killed_on_the_headscale_host_leaves_nothing_there(tmp_path):
    def killed(repo, hs, portal, backups):
        (tmp_path / "state" / "helper-killed").write_text("")
    result, live, _ = _run_with_local_hosts(tmp_path, "present", setup=killed)
    assert result.returncode != 0
    assert _helper_runs(tmp_path)
    assert "[1/4]" not in result.stdout
    assert _headscale_host_files(tmp_path) == HEADSCALE_HOST_FILES
    assert live["keys"].read_text() == OUTGOING["keys"]


# Catches a Headscale host without memfd_create falling back to a file on
# disk, or failing only after stage 1 has started.
def test_term_changeover_refuses_a_headscale_host_without_memfd(tmp_path):
    def no_memfd(repo, hs, portal, backups):
        (tmp_path / "state" / "no-memfd").write_text("")
    result, live, _ = _run_with_local_hosts(tmp_path, "present", setup=no_memfd)
    assert result.returncode != 0
    assert "memfd_create" in result.stderr and "nothing was changed" in result.stderr, result.stderr
    assert "[1/4]" not in result.stdout
    assert _helper_runs(tmp_path) == []
    assert live["keys"].read_text() == OUTGOING["keys"]
    assert _headscale_host_files(tmp_path) == HEADSCALE_HOST_FILES


# Catches the documented dry run failing on every real term change: stage 2
# needs keys stage 1 has not issued yet, so it must wait, not fail.
@pytest.mark.parametrize("index_entry", [None, [3, 99, "1:0"], [3, 77, "2:0"]])
def test_term_changeover_does_not_use_list_values_or_a_different_owners_key_id(tmp_path, index_entry):
    def current(repo, hs, portal, backups):
        state = tmp_path / "state"
        (state / "extra-users").write_text("student1\n")
        (hs / "students_with_keys.csv").write_text(
            "student1,student1@example.edu,full-secret\nolduser,olduser@example.edu,other-secret\n")
        (state / "hs-keys.json").write_text(json.dumps(
            {"student1": [[77, "full-secret"]], "olduser": [[99, "other-secret"]]}))
        digest = lambda key: hashlib.sha256(key.encode()).hexdigest()
        index = {digest("other-secret"): [2, 99, "1:0"]}
        if index_entry is not None:
            index[digest("full-secret")] = index_entry
        (hs / "students_with_keys.ids").write_text(json.dumps(index))

    result, _, _ = _run_with_local_hosts(tmp_path, "present", first=(), setup=current)
    assert result.returncode == 0, result.stderr
    assert "legacy or unverified key rows to reissue: 1" in result.stdout
    assert not (tmp_path / "state" / "retired").exists()


def test_term_changeover_dry_run_previews_a_changed_roster(tmp_path):
    result, live, _ = _run_with_local_hosts(tmp_path, "present", first=())
    assert result.returncode == 0, result.stdout + result.stderr
    out = result.stdout
    assert "would replace keys for all 1 roster users." in out
    for stage in ("[2/4]", "[3/4]", "[4/4]"):
        section = out[out.index(stage):]
        assert "waits for stage 1's new keys" in section.split("\n[", 1)[0], stage
    assert "1-row roster" in out[out.index("[2/4]"):out.index("[3/4]")]
    assert out.rstrip().splitlines()[-1].startswith("Changes pending; run --apply.")
    assert "complete" not in out.lower()
    assert live["keys"].read_text() == OUTGOING["keys"]
    assert live["portal"].read_text() == OUTGOING["portal"]
    assert not (tmp_path / "state" / "hs-applied").exists()


# Catches the preview keyed to missing keys instead of to stage 1 changing
# Headscale: a departing user whose remaining users all have keys made stage
# 1 announce new keys for everyone while stages 2-3 said nothing to do and
# the run ended "No changes were made".
def test_term_changeover_dry_run_waits_for_stage_1_when_only_a_user_departs(tmp_path):
    merged = io.StringIO(newline="")
    writer = csv.writer(merged)
    writer.writerow(["SIS User ID", "SIS Login ID", "email", "headscale_key"])
    writer.writerow(["1001", "student1", "student1@example.edu", "new-key"])

    def departing_user(repo, hs, portal, backups):
        state = tmp_path / "state"
        # Headscale holds keep-user, the departing olduser and student1, and
        # the key file and both rosters already carry student1's key.
        (state / "extra-users").write_text("student1\n")
        (state / "seeded").write_text("")
        (hs / "students_with_keys.csv").write_text("student1,student1@example.edu,new-key\n")
        for path, mode in ((repo / "data" / "students_merged.csv", 0o600),
                           (portal / "data" / "students_merged.csv", 0o640)):
            path.write_bytes(merged.getvalue().encode())
            path.chmod(mode)

    result, _, _ = _run_with_local_hosts(tmp_path, "present", first=(), setup=departing_user)
    assert result.returncode == 0, result.stdout + result.stderr
    out = result.stdout
    assert "users to remove: 1" in out and "users to create: 0" in out
    assert "would replace keys for all 1 roster users." in out
    for stage in ("[2/4]", "[3/4]", "[4/4]"):
        section = out[out.index(stage):].split("\n[", 1)[0]
        assert "waits for stage 1's new keys" in section, stage
        assert "nothing to do" not in section.split("Headscale policy: stub")[0], stage
    assert out.rstrip().splitlines()[-1].startswith("Changes pending; run --apply.")
    assert "No changes were made. Review the counts" not in out


@pytest.mark.parametrize("make_bad", ["directory", "symlink", "unreadable"])
def test_term_changeover_dry_run_refuses_a_key_file_that_is_not_a_readable_file(tmp_path, make_bad):
    """Catches a directory, link or unreadable file at students_with_keys.csv
    read as an absent key file: the dry run said "Changes pending" while
    --apply's preflight refused the same path."""
    if make_bad == "unreadable" and os.geteuid() == 0:
        pytest.skip("root reads a mode-0 file")

    def bad_key_file(repo, hs, portal, backups):
        keys = hs / "students_with_keys.csv"
        if make_bad == "directory":
            keys.unlink()
            keys.mkdir()
        elif make_bad == "symlink":
            keys.rename(hs / "elsewhere.csv")
            keys.symlink_to(hs / "elsewhere.csv")
        else:
            keys.chmod(0)

    result, _, _ = _run_with_local_hosts(tmp_path, "present", first=(), setup=bad_key_file)
    assert result.returncode != 0
    assert "students_with_keys.csv" in result.stderr
    assert {"directory": "not a regular file", "symlink": "symbolic link",
            "unreadable": "cannot be read"}[make_bad] in result.stderr, result.stderr
    assert "Changes pending" not in result.stdout
    assert "[1/4]" not in result.stdout


# Catches the waiting preview hiding a real error: a failing policy stage
# still fails the dry run.
def test_term_changeover_dry_run_with_pending_keys_still_fails_on_an_error(tmp_path):
    def broken_policy(repo, hs, portal, backups):
        _executable(repo / "scripts" / "apply_headscale_policy.sh",
                    "#!/bin/sh\necho 'ERROR: the jumpbox did not answer' >&2\nexit 1\n")
    result, _, _ = _run_with_local_hosts(tmp_path, "present", first=(), setup=broken_policy)
    assert result.returncode != 0
    assert "Changes pending" not in result.stdout
    assert "The Headscale policy stage failed." in result.stderr


# A fixed STAMP, so a file planted at a name the changeover would derive from
# it is in place before the run.
FIXED_DATE_STUB = "#!/bin/sh\necho 20990101-000000\n"


# Catches a backup, transfer or staging file written through a name someone
# could create first: a symlink planted at each name the old code derived
# from the timestamp received the roster or the keys.
def test_term_changeover_never_writes_through_a_planted_name(tmp_path):
    leak = tmp_path / "leak"
    planted = []

    def plant(repo, hs, portal, backups):
        backups.mkdir(mode=0o700)
        (repo / "data" / ".changeover").mkdir(mode=0o700)
        (repo / ".git").mkdir()
        local_backups = repo / ".git" / "term-changeover-backups" / "20990101-000000"
        local_backups.mkdir(parents=True)
        for path in (backups / "headscale-db-20990101-000000.sqlite",
                     backups / "headscale-keys-20990101-000000.csv",
                     backups / "students_merged-20990101-000000.csv",
                     backups / "pre-term-changeover-20990101-000000.sql",
                     portal / "data" / ".students_merged-20990101-000000.tmp",
                     repo / "data" / "students_merged.csv.20990101-000000.tmp",
                     local_backups / "students_merged.csv"):
            path.symlink_to(leak)
            planted.append(path)
        leak.write_text("")
        leak.chmod(0o644)

    result, live, _ = _run_with_local_hosts(tmp_path, "present", stubs={"date": FIXED_DATE_STUB},
                                            setup=plant)
    assert result.returncode == 0, result.stdout + result.stderr
    assert leak.read_text() == ""
    assert all(path.is_symlink() for path in planted)
    assert live["portal"].read_text() == live["local"].read_text() != OUTGOING["local"]


# Catches a failed delivery leaving the incoming roster in a temporary file
# on the portal host.
def test_term_changeover_removes_its_staging_file_when_the_delivery_fails(tmp_path):
    failing_chgrp = ('#!/bin/sh\ncase "$*" in *students_merged*) exit 1 ;; esac\nexit 0\n')
    result, live, _ = _run_with_local_hosts(tmp_path, "present", stubs={"chgrp": failing_chgrp})
    assert result.returncode != 0
    assert live["portal"].read_text() == OUTGOING["portal"]
    leftovers = [p for p in live["portal"].parent.rglob("*") if p.is_file() and p != live["portal"]]
    assert leftovers == []


# Catches a roster with the right content and the wrong mode (a world-readable
# copy an older version left) being reported as done.
def test_term_changeover_replaces_a_matching_roster_with_the_wrong_mode(tmp_path):
    result, live, _ = _run_with_local_hosts(tmp_path, "absent")
    assert result.returncode == 0, result.stdout + result.stderr
    live["local"].chmod(0o664)
    live["portal"].chmod(0o644)
    dry = result.rerun()
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "local file to replace: 1 (mode 664, not 600)" in dry.stdout
    assert "production file to replace: 1 (mode 644, not 640)" in dry.stdout
    assert "Every stage has nothing to do" not in dry.stdout
    applied = result.rerun("--apply")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert stat.S_IMODE(live["local"].stat().st_mode) == 0o600
    assert stat.S_IMODE(live["portal"].stat().st_mode) == 0o640


# Catches stage 2 failing on a fresh checkout, which has no data/ directory
# (it is not in git), after stage 1 has already replaced the Headscale keys.
def test_term_changeover_creates_the_local_data_directory_before_stage_1(tmp_path):
    result, live, _ = _run_with_local_hosts(tmp_path, "absent", local_data=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert live["local"].read_text() == live["portal"].read_text()
    assert live["local"].parent.stat().st_mode & 0o777 == 0o755
    assert result.stdout.index("created") < result.stdout.index("[1/4]")


# Catches a roster or key file the changeover writes being readable by other
# accounts: under a permissive umask the local roster came out 0664.
@pytest.mark.parametrize("prior", ["absent", "present"])
def test_term_changeover_writes_credentials_owner_only_under_a_permissive_umask(tmp_path, prior):
    if prior == "present":
        # A roster left world-readable by an older run must not stay so.
        (tmp_path / "repo" / "data").mkdir(parents=True)
        old = tmp_path / "repo" / "data" / "students_merged.csv"
        old.write_text(OUTGOING["local"])
        old.chmod(0o664)
    result, live, hs = _run_with_local_hosts(tmp_path, prior, local_data=prior == "absent",
                                             umask=0o002)
    assert result.returncode == 0, result.stdout + result.stderr
    assert stat.S_IMODE(live["local"].stat().st_mode) == 0o600
    # The portal container reads its copy through group 1000.
    assert stat.S_IMODE(live["portal"].stat().st_mode) == 0o640
    written = [p for p in (tmp_path / "backups").rglob("*") if p.is_file()]
    written += [p for p in (tmp_path / "repo").rglob("term-changeover-backups/**/*") if p.is_file()]
    assert written
    assert {str(p): stat.S_IMODE(p.stat().st_mode) for p in written} == {str(p): 0o600 for p in written}


def _symlinked_local_data(repo, hs, portal, backups):
    elsewhere = repo.parent / "elsewhere"
    (repo / "data").rename(elsewhere)
    (repo / "data").symlink_to(elsewhere)


def _directory_as_local_roster(repo, hs, portal, backups):
    (repo / "data" / "students_merged.csv").unlink()
    (repo / "data" / "students_merged.csv").mkdir()


def _unreadable_local_roster(repo, hs, portal, backups):
    (repo / "data" / "students_merged.csv").chmod(0)


def _symlinked_portal_roster(repo, hs, portal, backups):
    live = portal / "data" / "students_merged.csv"
    live.rename(portal / "elsewhere.csv")
    live.symlink_to(portal / "elsewhere.csv")


def _symlinked_key_file(repo, hs, portal, backups):
    live = hs / "students_with_keys.csv"
    live.rename(hs / "elsewhere.csv")
    live.symlink_to(hs / "elsewhere.csv")


# Catches an operation that must succeed in a later stage failing only after
# stage 1 has replaced the Headscale keys: a symlinked data/ sending the
# roster outside the checkout, a live file that is not a regular readable
# file, or a portal account that cannot give the roster group 1000.
@pytest.mark.parametrize("setup, stubs, message", [
    (_symlinked_local_data, None, "is a symbolic link"),
    (_directory_as_local_roster, None, "not a regular file"),
    (_unreadable_local_roster, None, "cannot be read"),
    (_symlinked_portal_roster, None, "not a regular file"),
    (_symlinked_key_file, None, "not a regular file"),
    (None, {"chgrp": "#!/bin/sh\nexit 1\n"}, f"group {os.getgid()}"),
], ids=["local-data-symlink", "local-roster-directory", "local-roster-unreadable",
        "portal-roster-symlink", "key-file-symlink", "portal-chgrp"])
def test_term_changeover_probes_every_later_write_before_stage_1(tmp_path, setup, stubs, message):
    if os.geteuid() == 0 and setup is _unreadable_local_roster:
        pytest.skip("root reads a mode-0 file")
    result, live, hs = _run_with_local_hosts(tmp_path, "present", setup=setup, stubs=stubs)
    assert result.returncode != 0
    assert message in result.stderr, result.stderr
    assert "nothing was changed" in result.stderr
    assert "[1/4]" not in result.stdout
    assert not (tmp_path / "state" / "hs-applied").exists()
    assert not (tmp_path / "backups").exists() or not [
        p for p in (tmp_path / "backups").iterdir() if not p.name.startswith(".probe")]
    assert live["portal"].read_text() == OUTGOING["portal"]


# Catches a portal host whose data/ directory is missing being found only in
# stage 2, after the Headscale keys were replaced.
def test_term_changeover_refuses_a_portal_without_data_before_stage_1(tmp_path):
    result, live, _ = _run_with_local_hosts(tmp_path, "absent", portal_data=False)
    assert result.returncode != 0
    assert "nothing was changed" in result.stderr
    assert f"{live['portal'].parent}" in result.stderr
    assert "[1/4]" not in result.stdout
    assert not (tmp_path / "state" / "hs-applied").exists()
    assert not live["keys"].exists()


# Catches a rollback that cannot tell "there was no file" from "here is the
# old file": a backup path printed for a file that never existed fails the
# rollback's check, and a file created from nothing but not reported is left
# behind as the incoming roster's credentials.
def test_term_changeover_reports_absent_files_and_the_documented_rollback_deletes_them(tmp_path):
    lines, live, hs = _changeover_with_local_hosts(tmp_path, "absent")
    absent = {"index": f"absent-before: headscale-host:{live['index']}",
              "keys": f"absent-before: headscale-host:{live['keys']}",
              "local": f"absent-before: {live['local']}",
              "portal": f"absent-before: portal-host:{live['portal']}"}
    assert sorted(line for line in lines if line.startswith("absent-before: ")) == sorted(absent.values())
    backups = [line for line in lines if line.startswith("backup: ")]
    assert len(backups) == 2, lines  # the Headscale database and the MySQL dump, nothing else
    assert not any("students_" in line for line in backups), backups
    for name, host in (("index", "headscale-host"), ("keys", "headscale-host"),
                       ("local", ""), ("portal", "portal-host")):
        assert live[name].exists()
        undone = _undo(absent[name], live[name], host)
        assert undone.returncode == 0, undone.stderr
        assert not live[name].exists(), name
    database = next(line for line in backups if "headscale-db-" in line)
    (hs / "headscale" / "data" / "db.sqlite").write_text("incoming-db\n")
    assert _undo(database, hs / "headscale" / "data" / "db.sqlite", "headscale-host").returncode == 0
    assert (hs / "headscale" / "data" / "db.sqlite").read_text() == "outgoing-db\n"


# Catches the other half: a file that existed is backed up, reported as
# backup:, and the documented rollback puts its content back while the live
# roster keeps the mode the app container needs.
def test_term_changeover_backs_up_present_files_and_the_documented_rollback_restores_them(tmp_path):
    lines, live, _ = _changeover_with_local_hosts(tmp_path, "present")
    assert not [line for line in lines if line.startswith("absent-before: ")], lines
    hosts = {"index": "headscale-host", "keys": "headscale-host", "local": "", "portal": "portal-host"}
    patterns = {"index": ".ids", "keys": "headscale-keys-", "local": "term-changeover-backups",
                "portal": "students_merged-"}
    assert live["portal"].stat().st_mode & 0o777 == 0o640
    for name, path in live.items():
        line = next(line for line in lines if patterns[name] in line
                    and (name != "keys" or line.endswith(".csv")))
        assert path.read_text() != OUTGOING[name], name
        undone = _undo(line, path, hosts[name])
        assert undone.returncode == 0, undone.stderr
        assert path.read_text() == OUTGOING[name], name
    assert live["portal"].stat().st_mode & 0o777 == 0o640


# Catches the rollback acting on a line meant for another file.
def test_documented_undo_refuses_an_absent_before_line_for_another_file(tmp_path):
    live = tmp_path / "students_merged.csv"
    live.write_text("incoming\n")
    undone = _undo(f"absent-before: {tmp_path / 'other.csv'}", live)
    assert undone.returncode != 0 and live.exists()
    assert _undo(f"backup: {tmp_path / 'missing.csv'}", live).returncode != 0
    assert live.read_text() == "incoming\n"


def _tree(root: Path) -> dict[str, tuple[int, bytes]]:
    return {str(path.relative_to(root)): (path.stat().st_mode, path.read_bytes())
            for path in sorted(root.rglob("*")) if path.is_file()}


# Catches undo_file mutating on a line it should refuse. Each case runs one
# undo_file call straight (apply's own checks, not a check run before it).
# Measured before the fix: a local absent-before: line given with the portal
# host matched the portal's live path and deleted it, and so did the typo
# mode "aply"; a backup: line without a live file was restored with plain cp.
@pytest.mark.parametrize("mode,line,host,live_exists", [
    ("apply", "absent-before: portal-host:{live}", "other-host", True),     # wrong host
    ("apply", "absent-before: {live}", "portal-host", True),                # missing host prefix
    ("apply", "absent-before: portal-host:{live}", "", True),               # host carrier, no host
    ("aply", "absent-before: {live}", "", True),                            # typo mode
    ("Apply", "backup: {backup}", "", True),                                # wrong-case mode
    ("apply", "backup: {backup}", "", False),                               # no live target
    ("apply", "backup: portal-host:{backup}", "other-host", True),          # backup on another host
    ("apply", "backup: {backup}", "portal-host", True),                     # backup, missing prefix
], ids=["wrong-host", "missing-prefix", "carrier-without-host", "typo-mode", "wrong-case-mode",
        "backup-without-live", "backup-wrong-host", "backup-missing-prefix"])
def test_documented_undo_refuses_and_changes_nothing(tmp_path, mode, line, host, live_exists):
    live = tmp_path / "srv" / "data" / "students_merged.csv"
    backup = tmp_path / "backups" / "students_merged-20261118-000000.csv"
    live.parent.mkdir(parents=True)
    backup.parent.mkdir()
    backup.write_text("outgoing\n")
    if live_exists:
        live.write_text("incoming\n")
        live.chmod(0o640)
    before = _tree(tmp_path)
    script = _undo_file_function() + '\nundo_file "$@"\n'
    result = subprocess.run(
        ["bash", "-c", script, "undo", mode, line.format(live=live, backup=backup), str(live), host],
        capture_output=True, text=True, timeout=30)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "undo_file:" in result.stderr
    assert _tree(tmp_path) == before


# The positive cases the refusals must not break, one call each.
def test_documented_undo_accepts_exact_host_lines_and_keeps_owner_and_mode(tmp_path):
    live = tmp_path / "srv" / "students_merged.csv"
    backup = tmp_path / "backups" / "students_merged-20261118-000000.csv"
    live.parent.mkdir()
    backup.parent.mkdir()
    backup.write_text("outgoing\n")
    backup.chmod(0o600)
    live.write_text("incoming\n")
    live.chmod(0o640)
    assert _undo(f"backup: portal-host:{backup}", live, "portal-host").returncode == 0
    assert live.read_text() == "outgoing\n" and live.stat().st_mode & 0o777 == 0o640
    assert not (live.parent / "students_merged.csv.restoring").exists()
    assert _undo(f"absent-before: [2001:db8::1]:{live}", live, "[2001:db8::1]").returncode == 0
    assert not live.exists()
    assert _undo("", live, "portal-host").returncode == 0


# Catches the rollback writing the backup's content through a name someone
# could create first, or into a file with the live file's (possibly wider)
# mode before it is complete.
def test_documented_undo_never_writes_through_a_planted_name(tmp_path):
    live = tmp_path / "srv" / "students_merged.csv"
    backup = tmp_path / "backups" / "students_merged-20261118-000000.csv"
    leak = tmp_path / "leak"
    live.parent.mkdir()
    backup.parent.mkdir()
    backup.write_text("outgoing\n")
    live.write_text("incoming\n")
    live.chmod(0o640)
    leak.write_text("")
    (live.parent / "students_merged.csv.restoring").symlink_to(leak)
    assert _undo(f"backup: {backup}", live).returncode == 0
    assert leak.read_text() == ""
    assert live.read_text() == "outgoing\n" and stat.S_IMODE(live.stat().st_mode) == 0o640
    assert sorted(p.name for p in live.parent.iterdir()) == ["students_merged.csv",
                                                             "students_merged.csv.restoring"]


# Catches the removed HEADSCALE_SCRIPT setting surviving in a script, an
# example or a guide, where an operator would set it and expect an effect.
def test_no_script_or_guide_offers_the_removed_helper_setting():
    paths = [ROOT / "README.md", ROOT / "scripts" / "site.env.example",
             *sorted((ROOT / "docs").glob("*.md")), *sorted((ROOT / "scripts").glob("*.sh"))]
    assert [str(path.relative_to(ROOT)) for path in paths
            if "HEADSCALE_SCRIPT" in path.read_text(encoding="utf-8")] == []


# ---- scripts/term_changeover.sh: keys, roster binding and recovery ---------

def _flag(tmp_path, name):
    def setup(repo, hs, portal, backups):
        (tmp_path / "state" / name).write_text("")
    return setup


# Catches a changeover that issues new keys and leaves the ones they replace
# live: student1 stays on the roster with its key (50) and a spare (51); both
# must stop working once the portal holds the new roster, and only by ID.
def test_term_changeover_expires_the_keys_it_replaced_once_the_portal_holds_the_new_roster(tmp_path):
    def kept_student(repo, hs, portal, backups):
        state = tmp_path / "state"
        (state / "extra-users").write_text("student1\n")
        (state / "hs-keys.json").write_text(json.dumps({"student1": [[50, "old-s1-key"],
                                                                     [51, "spare-s1-key"]]}))
        (hs / "students_with_keys.csv").write_text("student1,student1@example.edu,old-s1-key\n")

    dry, _, _ = _run_with_local_hosts(tmp_path, "present", setup=kept_student, first=())
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert ("old keys to expire once the portal holds the new roster: 2 "
            "(every key live now for a roster user)") in dry.stdout
    result = dry.rerun("--apply")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "state" / "retired").read_text() == "3 50\n3 51\n"
    assert len(_helper_runs(tmp_path, retire=True)) == 1
    out = result.stdout
    assert (out.index("verified: the whitelist has the exact 1 rows.")
            < out.index("verified: the 2 old key(s) live before this run no longer work.")
            < out.index("[4/4]"))
    assert "old-s1-key" not in out + result.stderr
    again = dry.rerun()
    assert again.returncode == 0, again.stdout + again.stderr
    assert "old keys to expire once the portal holds the new roster: 0" in again.stdout
    assert "Changeover complete. Every stage has nothing to do." in again.stdout


# Catches the changeover trusting a key's presence in the key file: after a
# rotation (or expiry) Headscale no longer accepts it, yet the run read
# "complete" and would reseed the portal with it.
def test_term_changeover_reissues_a_key_headscale_no_longer_accepts(tmp_path):
    result, live, _ = _run_with_local_hosts(tmp_path, "absent")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Changeover complete." in result.rerun().stdout
    # student1 (user 3) holds the key file's key as ID 103.
    (tmp_path / "state" / "expired").write_text("103\n")
    dry = result.rerun()
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "keys in the key file Headscale no longer accepts (expired or unknown): 1" in dry.stdout
    assert "would replace keys for all 1 roster users." in dry.stdout
    assert dry.stdout.rstrip().splitlines()[-1].startswith("Changes pending; run --apply.")


# Catches a world-readable key file passing as done, and an otherwise no-op
# apply leaving it so.
def test_term_changeover_tightens_the_key_file_even_when_nothing_else_changes(tmp_path):
    result, live, _ = _run_with_local_hosts(tmp_path, "absent")
    assert result.returncode == 0, result.stdout + result.stderr
    live["keys"].chmod(0o644)
    dry = result.rerun()
    assert "key file mode 644: --apply sets it to 600." in dry.stdout
    assert "Changeover complete" not in dry.stdout
    applied = result.rerun("--apply")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert stat.S_IMODE(live["keys"].stat().st_mode) == 0o600
    assert "Changeover complete. Every stage has nothing to do." in result.rerun().stdout


# Catches a staff or infrastructure login on the incoming export being given
# a student key.
def test_term_changeover_refuses_a_protected_login_before_anything_changes(tmp_path):
    def staff_on_roster(repo, hs, portal, backups):
        with (tmp_path / "roster.csv").open("a") as roster:
            roster.write("1002,Staff-One\n")
    result, live, _ = _run_with_local_hosts(tmp_path, "present", setup=staff_on_roster)
    assert result.returncode != 0
    assert "protected login(s) staff-one" in result.stderr
    assert "nothing was changed" in result.stderr
    assert "[preflight]" not in result.stdout
    assert _helper_runs(tmp_path) == []
    assert live["keys"].read_text() == OUTGOING["keys"]


# Catches a stage reading the export afresh: an export changed during the
# run (here by the policy preflight, before stage 1) reached the helper and
# the merge, unreviewed.
def test_term_changeover_reads_one_snapshot_of_the_export_in_every_stage(tmp_path):
    roster = tmp_path / "roster.csv"

    def edits_the_export(repo, hs, portal, backups):
        _executable(repo / "scripts" / "apply_headscale_policy.sh", f"""#!/usr/bin/env bash
[[ "${{1:-}}" != --preflight ]] || printf '1002,student2\\n' >> '{roster}'
printf 'Headscale policy: stub\\n{POLICY_FILE_CURRENT}\\n'
""")

    original = hashlib.sha256(b"SIS User ID,SIS Login ID\n1001,student1\n").hexdigest()
    result, live, _ = _run_with_local_hosts(tmp_path, "present", setup=edits_the_export)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"roster snapshot: sha256 {original}" in result.stdout
    runs = _helper_runs(tmp_path)
    assert runs and {line.split()[3] for line in runs} == {original}
    assert "student2" in roster.read_text()
    assert [row["SIS Login ID"] for row in csv.DictReader(io.StringIO(live["local"].read_text()))] \
        == ["student1"]


# Catches roster bytes altered on the way to the Headscale host being acted on.
def test_term_changeover_refuses_roster_bytes_altered_in_transit(tmp_path):
    result, live, _ = _run_with_local_hosts(tmp_path, "present", setup=_flag(tmp_path, "tamper-roster"))
    assert result.returncode != 0
    assert "the roster received has SHA-256" in result.stderr
    assert "nothing was changed" in result.stderr
    assert _helper_runs(tmp_path) == []
    assert "[1/4]" not in result.stdout
    assert live["keys"].read_text() == OUTGOING["keys"]


# Catches the dry-run check comparing only how many users the helper would
# remove: the same count of different users passed.
def test_term_changeover_refuses_a_helper_plan_for_different_users(tmp_path):
    result, live, _ = _run_with_local_hosts(tmp_path, "present", setup=_flag(tmp_path, "plan-skew"))
    assert result.returncode != 0
    assert "Headscale plans disagree" in result.stderr
    assert "[1/4]" not in result.stdout
    assert not (tmp_path / "state" / "hs-applied").exists()
    assert live["keys"].read_text() == OUTGOING["keys"]


# Catches a truncated database dump (no completion trailer) passing as the
# rollback copy and the purge going ahead.
def test_term_changeover_refuses_to_purge_after_an_incomplete_dump(tmp_path):
    result, _, _ = _run_with_local_hosts(tmp_path, "present", setup=_flag(tmp_path, "dump-truncated"))
    assert result.returncode != 0
    assert "-- Dump completed" in result.stderr
    assert "nothing was purged" in result.stderr
    assert not (tmp_path / "state" / "purged").exists()


# Catches the portal roster's group being whatever chgrp left: a group the
# file does not end up with is refused before stage 1.
def test_term_changeover_refuses_a_roster_group_the_portal_host_does_not_give(tmp_path):
    other = os.getgid() + 4242

    def other_group(repo, hs, portal, backups):
        config = tmp_path / "site.env"
        config.write_text(config.read_text().replace(f"PORTAL_ROSTER_GID={os.getgid()}",
                                                     f"PORTAL_ROSTER_GID={other}"))
    result, live, _ = _run_with_local_hosts(tmp_path, "present", setup=other_group)
    assert result.returncode != 0
    assert f"cannot give a file group {other}" in result.stderr
    assert "nothing was changed" in result.stderr
    assert "[1/4]" not in result.stdout
    assert live["portal"].read_text() == OUTGOING["portal"]


# Catches a changeover running while a key rotation holds the shared lock.
def test_term_changeover_waits_for_a_rotation_that_holds_the_roster_lock(tmp_path):
    def rotation_running(repo, hs, portal, backups):
        lock = hs / ".rotate.lock"
        lock.mkdir()
        (lock / "owner").write_text("token=someone-else\nby=other-operator@elsewhere pid=4242\n")
    result, live, hs = _run_with_local_hosts(tmp_path, "present", setup=rotation_running)
    assert result.returncode != 0
    assert "other-operator@elsewhere" in result.stderr and "nothing was changed" in result.stderr
    assert "[1/4]" not in result.stdout
    assert (hs / ".rotate.lock" / "owner").read_text().startswith("token=someone-else")
    assert not (tmp_path / "portal-host" / "data" / ".rotate.lock").exists()
    assert live["keys"].read_text() == OUTGOING["keys"]


# Catches key-bearing staging files an interrupted run left surviving the
# next run, on the workstation and on both hosts.
def test_term_changeover_removes_staging_files_an_interrupted_run_left(tmp_path):
    stale = []

    def plant(repo, hs, portal, backups):
        for directory in (repo / "data" / ".changeover", portal / "data" / ".changeover"):
            directory.mkdir(mode=0o700)
            stale.append(directory / "students_merged.Ab3dE5gH7j")
        stale.append(hs / ".students_with_keys.Ab3dE5gH7j")
        for path in stale:
            path.write_text("stale copy with keys\n")
    result, _, _ = _run_with_local_hosts(tmp_path, "present", setup=plant)
    assert result.returncode == 0, result.stdout + result.stderr
    assert [path for path in stale if path.exists()] == []
    assert "removed 3 staging file(s) an interrupted run left." in result.stdout


# Catches a backup of live credentials reported without saying it stays a
# live credential until the keys expire.
def test_term_changeover_reminds_that_every_backup_holds_live_keys(tmp_path):
    result, _, _ = _run_with_local_hosts(tmp_path, "present")
    assert result.returncode == 0, result.stdout + result.stderr
    lines = [line.strip() for line in result.stdout.splitlines()]
    backups = [number for number, line in enumerate(lines) if line.startswith("backup: ")]
    assert len(backups) == 6
    for number in backups:
        if not lines[number].endswith(".ids"):
            assert lines[number + 1].startswith(
                "retention: holds live VPN pre-auth keys until they expire (KEY_DAYS=45d)")


# ---- scripts/build_students_merged.py --------------------------------------

def _merge(tmp_path, canvas, keys, *extra):
    (tmp_path / "canvas.csv").write_text(canvas)
    (tmp_path / "keys.csv").write_text(keys)
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "build_students_merged.py"),
                           "--bands", "", *extra, str(tmp_path / "canvas.csv"),
                           str(tmp_path / "keys.csv"), str(tmp_path / "out.csv")],
                          capture_output=True, text=True, timeout=30)


# Catches the merge tool printing students' logins into logs by default.
def test_merge_tool_names_logins_only_with_verbose(tmp_path):
    canvas = "SIS User ID,SIS Login ID\n1001,alice\n1002,bob\n,ghost\n"
    keys = "alice,alice@example.edu,key-a\n"
    quiet = _merge(tmp_path, canvas, keys)
    assert quiet.returncode != 0
    assert "Dropped 1 row(s) with no SIS User ID." in quiet.stdout
    assert "1 student(s) have no headscale key" in quiet.stderr
    assert "ghost" not in quiet.stdout + quiet.stderr and "bob" not in quiet.stdout + quiet.stderr
    loud = _merge(tmp_path, canvas, keys, "--verbose")
    assert "ghost" in loud.stdout and "bob" in loud.stderr


# Catches a repeated login being accepted by one parser and refused by the
# other.
def test_merge_tool_refuses_a_repeated_login(tmp_path):
    result = _merge(tmp_path, "SIS User ID,SIS Login ID\n1001,alice\n1002,Alice\n",
                    "alice,alice@example.edu,key-a\n")
    assert result.returncode != 0
    assert "repeats a SIS Login ID" in result.stderr
    assert not (tmp_path / "out.csv").exists()


# Catches a key-only change wiping the portal: one key Headscale no longer
# accepted made stage 1 reissue every key, and stage 3 then purged the
# accounts, VM records, assignments and KoTH history of an unchanged roster.
# With the same students and SIS IDs the new keys go into the existing
# accounts, and the old keys are expired only after that is verified.
def test_term_changeover_updates_keys_in_place_when_only_keys_change(tmp_path):
    def registered(repo, hs, portal, backups):
        (tmp_path / "state" / "db-accounts").write_text("student1\tnew-key\t0\n")
    result, live, _ = _run_with_local_hosts(tmp_path, "absent", setup=registered)
    assert result.returncode == 0, result.stdout + result.stderr
    state = tmp_path / "state"
    (state / "purged").unlink()
    (state / "expired").write_text("103\n")  # student1's key: Headscale stopped accepting it
    (state / "hs-keys.json").write_text(json.dumps({"student1": [[60, "spare-key"]]}))
    (state / "next-key").write_text("newer-key")
    dumps = len(list((tmp_path / "backups").glob("pre-term-changeover-*")))

    dry = result.rerun()
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "with no purge" in dry.stdout and "would back up, purge" not in dry.stdout

    applied = result.rerun("--apply")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert not (state / "purged").exists()
    assert (state / "db-key").read_text() == "newer-key"
    assert (state / "db-accounts").read_text() == "student1\tnewer-key\t0\n"
    assert len(list((tmp_path / "backups").glob("pre-term-changeover-*"))) == dumps + 1
    out = applied.stdout
    assert "keys to update in place: 2 (the students and SIS IDs are unchanged; no purge)" in out
    assert (out.index("verified: the whitelist and every account hold the 1-row roster's keys.")
            < out.index("verified: the 1 old key(s) live before this run no longer work."))
    assert (state / "retired").read_text() == "3 60\n"
    assert "Changeover complete. Every stage has nothing to do." in result.rerun().stdout


# Catches an administrator on the new roster keeping the account's old key:
# the seed gives the new one to the whitelist only, and the page went on
# showing a key that the run had just expired.
def test_term_changeover_gives_a_kept_account_its_new_key_before_the_old_one_expires(tmp_path):
    state = tmp_path / "state"

    def kept(repo, hs, portal, backups):
        (state / "db-accounts").write_text("student1\told-admin-key\t1\n")
        (state / "extra-users").write_text("student1")
        (state / "hs-keys.json").write_text(json.dumps({"student1": [[60, "old-admin-key"]]}))
    result, _, _ = _run_with_local_hosts(tmp_path, "present", setup=kept)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (state / "purged").exists()
    assert (state / "db-accounts").read_text() == "student1\tnew-key\t1\n"
    assert "3 60\n" in (state / "retired").read_text()

    # A later run sees an account that fell behind, without calling for a purge.
    (state / "db-accounts").write_text("student1\told-admin-key\t1\n")
    (state / "purged").unlink()
    dry = result.rerun()
    assert "keys to update in place: 1 " in dry.stdout, dry.stdout + dry.stderr
    assert result.rerun("--apply").returncode == 0
    assert (state / "db-accounts").read_text() == "student1\tnew-key\t1\n"
    assert not (state / "purged").exists()


# Catches a purge against a roster the app container cannot read: it would
# reseed from nothing.
def test_term_changeover_refuses_to_purge_when_the_container_cannot_read_the_roster(tmp_path):
    result, _, _ = _run_with_local_hosts(tmp_path, "present",
                                         setup=_flag(tmp_path, "container-cannot-read"))
    assert result.returncode != 0
    assert "cannot read the delivered roster as its own user" in result.stderr
    assert not (tmp_path / "state" / "purged").exists()
    assert not list((tmp_path / "backups").glob("pre-term-changeover-*"))


# Catches an unexpected or missing Headscale listing being read as "no users"
# (every roster user then looks new) or echoed into the output.
@pytest.mark.parametrize("listing", ['{"users": "hskey-auth-LEAKED"}\n', "", '[{"id": "1"}]\n'],
                         ids=["object", "missing", "entry-without-name"])
def test_term_changeover_stops_on_a_headscale_listing_of_another_shape(tmp_path, listing):
    def garbage(repo, hs, portal, backups):
        (tmp_path / "state" / "users-garbage").write_text(listing)
    result, live, _ = _run_with_local_hosts(tmp_path, "present", first=(), setup=garbage)
    assert result.returncode != 0
    assert "headscale users list" in result.stderr
    assert "LEAKED" not in result.stdout + result.stderr
    assert "[1/4]" not in result.stdout


# Catches a helper run from a memory file that could not be sealed, which
# could still be changed after its hash was checked.
def test_term_changeover_refuses_a_helper_memory_file_it_cannot_seal(tmp_path):
    result, live, _ = _run_with_local_hosts(tmp_path, "present", setup=_flag(tmp_path, "no-seals"))
    assert result.returncode != 0
    assert "could not be sealed" in result.stderr and "nothing was changed" in result.stderr
    assert _helper_runs(tmp_path) == []
    assert live["keys"].read_text() == OUTGOING["keys"]


# Catches a login no Headscale user or policy identity can carry (here a line
# break inside a quoted field, which split into two logins on the Headscale
# host) reaching either planner.
def test_term_changeover_refuses_an_unsupported_login_before_either_planner(tmp_path):
    def multiline(repo, hs, portal, backups):
        (tmp_path / "roster.csv").write_text('SIS User ID,SIS Login ID\n1001,student1\n1002,"bob\nalice"\n')
    result, live, _ = _run_with_local_hosts(tmp_path, "present", setup=multiline)
    assert result.returncode != 0
    assert "a character a login cannot have" in result.stderr
    assert "nothing was changed" in result.stderr
    assert _helper_runs(tmp_path) == []
    assert live["keys"].read_text() == OUTGOING["keys"]


# Catches the policy stage changing Headscale or the portal after the term
# changeover lost its lock to another run.
def test_apply_policy_stops_before_installing_when_the_changeover_lost_its_lock(tmp_path):
    env, policy, original, _ = _policy_rig(tmp_path)
    locks = {name: tmp_path / name / ".rotate.lock" for name in ("hs-lock", "portal-lock")}
    for lock in locks.values():
        lock.mkdir(parents=True)
        (lock / "owner").write_text("token=someone-else\n")
    env.update(ROSTER_LOCK_TOKEN="this-run", ROSTER_LOCK_HS=str(locks["hs-lock"]),
               ROSTER_LOCK_PORTAL=str(locks["portal-lock"]))
    result = _apply_policy(env, "--apply")
    assert result.returncode != 0
    assert "is no longer held by the term changeover" in result.stderr
    assert policy.read_text() == original
    docker = _log(env, "DOCKER_LOG")
    assert "reload headscale" not in docker and "record protected vlans" not in docker
    for lock in locks.values():
        (lock / "owner").write_text("token=this-run\n")
    assert _apply_policy(env, "--apply").returncode == 0
