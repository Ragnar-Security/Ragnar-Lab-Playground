"""The per-student Headscale policy renderer (pure) and its CLI."""

import copy
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

# The script loads network_slots by path (it runs without Flask), so build
# bands with its own parser: dataclass equality is per class object.
from scripts.headscale_policy import (
    PolicyBands,
    canonical,
    missing_peers,
    normalize_login,
    parse_vlan_bands,
    policy_diff,
    policy_inputs,
    protection,
    render,
)

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "scripts" / "headscale_policy.py"
DEFAULT_BANDS = "entry:100-199:0:0 internal:200-299:100:1 group-entry:300-399:200:2 group-internal:400-500:300:4"
BASE = json.loads((ROOT / "config" / "headscale-acl.example.json").read_text())
CLOUDS = {"aws": "172.20.0.0/16", "gcp": "172.21.0.0/16"}
SLOTS = {
    "config": {
        "enabled_backends": ["proxmox", "aws", "gcp"],
        "aws_lab_cidr": "172.20.0.0/16",
        "gcp_lab_cidr": "172.21.0.0/16",
        "vlan_bands": DEFAULT_BANDS,
    },
    "users": [
        {"login": "alice", "entry_vlan": 100, "internal_vlan": 200},
        {"login": "bob", "entry_vlan": 101, "internal_vlan": 201},
    ],
    "groups": [{"slug": "red-team", "members": ["alice", "bob"],
                "entry_vlan": 300, "internal_vlan": 400}],
    "koth": [],
}
DEFAULT_POLICY_BANDS = PolicyBands(tuple(parse_vlan_bands(DEFAULT_BANDS)), proxmox_enabled=True)
# Own entry 100 and internal 200 plus the group's entry 300; never the
# group's internal 400 on Proxmox, which members reach only by pivoting. The
# cloud slots are the previous release's: the group's 300 and 400 alike.
EXPECTED_ALICE_CIDRS = [
    "10.100.0.0/24", "10.100.1.0/24", "10.100.2.0/24",
    "172.20.25.0/26", "172.20.50.0/26", "172.20.75.0/26", "172.20.100.0/26",
    "172.21.25.0/26", "172.21.50.0/26", "172.21.75.0/26", "172.21.100.0/26",
]
SELF_RULE = {"action": "accept", "src": ["autogroup:member"], "dst": ["autogroup:self:*"]}


def _forward(policy, login):
    return next(r for r in policy["acls"] if r["src"] == [login])


# Catches a student reaching another student's networks, or losing the operator's base sections.
def test_alice_reaches_exactly_her_entry_and_group_blocks_on_every_backend():
    base = copy.deepcopy(BASE)
    policy = render(base, SLOTS, DEFAULT_POLICY_BANDS, CLOUDS)
    assert base == BASE
    assert policy["groups"] == base["groups"]
    assert policy["tagOwners"] == base["tagOwners"]
    assert policy["hosts"] == base["hosts"]
    assert policy["acls"][0] == {"action": "accept", "src": ["group:staff"], "dst": ["*:*"]}
    alice_forward = _forward(policy, "alice@")
    assert alice_forward == {"action": "accept", "src": ["alice@"],
                             "dst": [f"{cidr}:*" for cidr in EXPECTED_ALICE_CIDRS]}
    alice_reverse = next(r for r in policy["acls"] if r["dst"] == ["alice@:*"])
    assert alice_reverse == {"action": "accept", "src": EXPECTED_ALICE_CIDRS,
                             "dst": ["alice@:*"]}
    # The blanket rule survives only as its autogroup:self part.
    assert [r for r in policy["acls"] if "autogroup:member" in r["src"]] == [SELF_RULE]
    assert not {"10.101.0.0/24:*", "10.101.1.0/24:*"} & set(alice_forward["dst"])
    assert "10.200.0.0/24" not in json.dumps(policy)


# Catches an uppercase/whitespace/trailing-@ roster login yielding an identity Headscale never matches.
def test_login_is_normalized_exactly_once():
    assert normalize_login(" Alice@ ") == "alice@"
    assert normalize_login("j.doe-1_x") == "j.doe-1_x@"
    slots = {**SLOTS, "users": [{"login": " Alice@ ", "entry_vlan": 100, "internal_vlan": 200}],
             "groups": []}
    policy = render(BASE, slots, DEFAULT_POLICY_BANDS, {})
    # After the preserved staff rule and the blanket rule's self part.
    assert policy["acls"][2]["src"] == ["alice@"]
    assert "Alice" not in json.dumps(policy)


# Catches an empty login becoming the identity "@" that matches nobody or everybody.
@pytest.mark.parametrize("raw", ["", "   ", "@", " @ ", "a@b", "al ice", "alice@@", "*", "a:b"])
def test_empty_or_malformed_login_is_rejected(raw):
    with pytest.raises(ValueError):
        normalize_login(raw)
    with pytest.raises(ValueError):
        render(BASE, {**SLOTS, "users": [{"login": raw, "entry_vlan": 100,
                                          "internal_vlan": 200}], "groups": []},
               DEFAULT_POLICY_BANDS, {})


# Catches KOTH players losing reachability to the arena once the blanket rule
# is gone, a KOTH box any player has rooted reaching every player's devices
# through the reverse rule, and a player reaching the arena's internal network
# without pivoting through a box they hold.
def test_every_roster_login_gets_the_non_ended_koth_entry_block_on_proxmox_only():
    slots = {**SLOTS, "koth": [{"game_id": 1, "entry_vlan": 350, "internal_vlan": 450}]}
    policy = render(BASE, slots, DEFAULT_POLICY_BANDS, {"aws": "172.20.0.0/16"})
    koth_entry, koth_internal = "10.150.2.0/24", "10.150.4.0/24"
    for login in ("alice@", "bob@"):
        forward = _forward(policy, login)
        assert f"{koth_entry}:*" in forward["dst"]
        assert not {"172.20.87.128/26:*", "172.20.112.128/26:*"} & set(forward["dst"])
        reverse = next(r for r in policy["acls"] if r["dst"] == [f"{login}:*"])
        assert koth_entry not in reverse["src"]
        # The login's own and group blocks still reach back to its devices.
        assert set(reverse["src"]) == {d[:-2] for d in forward["dst"]} - {koth_entry}
    assert not any(koth_entry in r["src"] for r in policy["acls"])
    assert koth_internal not in json.dumps(policy)
    cloud_only = render(BASE, slots, replace(DEFAULT_POLICY_BANDS, proxmox_enabled=False),
                        {"aws": "172.20.0.0/16"})
    assert "10.150." not in json.dumps(cloud_only)


# A login whose only routed blocks are KOTH's gets the forward rule and no
# reverse rule (an empty src would be an invalid policy).
def test_a_login_with_only_koth_blocks_gets_no_reverse_rule():
    slots = {**SLOTS, "users": [{"login": "carol", "entry_vlan": 600, "internal_vlan": 601}],
             "groups": [], "koth": [{"game_id": 1, "entry_vlan": 350, "internal_vlan": 450}]}
    policy = render(BASE, slots, DEFAULT_POLICY_BANDS, {})
    assert _forward(policy, "carol@")["dst"] == ["10.150.2.0/24:*"]
    assert not [r for r in policy["acls"] if r["dst"] == ["carol@:*"]]


# Catches the operator's infrastructure rules (e.g. the portal host probing KOTH) being dropped.
def test_base_acls_are_preserved_and_the_blanket_rule_keeps_only_self():
    infra = {"action": "accept", "src": ["node1-v4"], "dst": ["10.150.4.0/24:*"]}
    staff_to_jumpbox = {"action": "accept", "src": ["group:staff"], "dst": ["tag:jumpbox:22"]}
    base = {**BASE, "acls": [BASE["acls"][0], BASE["acls"][1], infra, staff_to_jumpbox]}
    policy = render(base, SLOTS, DEFAULT_POLICY_BANDS, {})
    assert policy["acls"][:4] == [BASE["acls"][0], SELF_RULE, infra, staff_to_jumpbox]
    assert base["acls"][1] == BASE["acls"][1]  # the input is not modified


# D-plan F3: catches a broad member rule that is not the exact blanket form
# silently keeping blanket access next to the per-student rules.
@pytest.mark.parametrize("src", [
    ["autogroup:member", "group:staff"],
    ["group:staff", "autogroup:member"],
    ["*"],
    ["autogroup:member", "*"],
])
@pytest.mark.parametrize("dst", [
    ["tag:jumpbox:22"],
    ["autogroup:self:*", "10.0.0.0/8:*"],
    ["*:*"],
])
def test_any_other_broad_member_rule_fails_the_render(src, dst):
    rule = {"action": "accept", "src": src, "dst": dst}
    base = {**BASE, "acls": [BASE["acls"][0], BASE["acls"][1], rule]}
    with pytest.raises(ValueError, match=r"acls\[2\].*autogroup:self"):
        render(base, SLOTS, DEFAULT_POLICY_BANDS, {})


# Catches the stricter check refusing the access-preserving self-only rule.
@pytest.mark.parametrize("src", [["autogroup:member"], ["autogroup:member", "group:staff"],
                                 ["*"]])
def test_a_self_only_member_rule_is_kept_verbatim(src):
    rule = {"action": "accept", "src": src, "dst": ["autogroup:self:*"]}
    base = {**BASE, "acls": [BASE["acls"][0], rule]}
    policy = render(base, SLOTS, DEFAULT_POLICY_BANDS, {})
    assert policy["acls"][:2] == [BASE["acls"][0], rule]


# The live base after narrowing (D-plan P1): the blanket rule becomes self-only.
def test_the_narrowed_live_blanket_rule_keeps_self_and_drops_the_range():
    blanket = {"action": "accept", "src": ["autogroup:member"],
               "dst": ["autogroup:self:*", "10.0.0.0/8:*"]}
    policy = render({**BASE, "acls": [BASE["acls"][0], blanket]}, SLOTS,
                    DEFAULT_POLICY_BANDS, {})
    assert policy["acls"][1] == SELF_RULE
    assert "10.0.0.0/8:*" not in json.dumps(policy)


# A blanket rule without autogroup:self is removed outright: the render never
# grants device-to-device access the base did not.
def test_a_blanket_rule_without_self_is_removed():
    blanket = {"action": "accept", "src": ["autogroup:member"], "dst": ["10.0.0.0/8:*"]}
    policy = render({**BASE, "acls": [BASE["acls"][0], blanket]}, SLOTS,
                    DEFAULT_POLICY_BANDS, {})
    assert not [r for r in policy["acls"] if "autogroup:member" in r["src"]]


# Catches operator sections outside groups/tagOwners/hosts (autoApprovers) being lost.
def test_other_base_sections_are_kept_verbatim():
    approvers = {"routes": {"10.0.0.0/8": ["tag:jumpbox"]}}
    policy = render({**BASE, "autoApprovers": approvers}, SLOTS, DEFAULT_POLICY_BANDS, {})
    assert policy["autoApprovers"] == approvers


# Catches the CLI granting blocks from workstation settings instead of the portal's.
def test_policy_inputs_come_from_the_portal_export():
    bands, cidrs = policy_inputs({**SLOTS, "config": {
        "enabled_backends": ["aws"], "aws_lab_cidr": "172.20.0.0/16",
        "gcp_lab_cidr": "172.21.0.0/16", "vlan_bands": DEFAULT_BANDS}})
    assert bands.proxmox_enabled is False
    assert bands.values == tuple(parse_vlan_bands(DEFAULT_BANDS))
    assert cidrs == {"aws": "172.20.0.0/16"}

    bands, cidrs = policy_inputs(SLOTS)
    assert bands == DEFAULT_POLICY_BANDS
    assert cidrs == CLOUDS


# Catches a malformed export being read as "no backends" instead of refused.
@pytest.mark.parametrize("config", [
    None,
    {"enabled_backends": ["proxmox", "azure"], "aws_lab_cidr": "172.20.0.0/16",
     "gcp_lab_cidr": "172.21.0.0/16", "vlan_bands": DEFAULT_BANDS},
    {"enabled_backends": "proxmox", "aws_lab_cidr": "172.20.0.0/16",
     "gcp_lab_cidr": "172.21.0.0/16", "vlan_bands": DEFAULT_BANDS},
    {"enabled_backends": ["aws"], "gcp_lab_cidr": "172.21.0.0/16",
     "vlan_bands": DEFAULT_BANDS},
    {"enabled_backends": ["proxmox"], "aws_lab_cidr": "172.20.0.0/16",
     "gcp_lab_cidr": "172.21.0.0/16", "vlan_bands": "entry:1-2"},
    # The pre-VLAN_BANDS key is refused, not read.
    {"enabled_backends": ["proxmox"], "aws_lab_cidr": "172.20.0.0/16",
     "gcp_lab_cidr": "172.21.0.0/16", "jumpbox_vlan_bands": DEFAULT_BANDS},
])
def test_policy_inputs_refuse_a_malformed_config(config):
    with pytest.raises(ValueError):
        policy_inputs({**SLOTS, "config": config})


# Catches an empty backend list rendering a policy, which the apply script would
# then read as "no Proxmox" and skip the jumpbox peer check for.
def test_policy_inputs_refuse_an_empty_backend_list():
    with pytest.raises(ValueError, match="enabled_backends is empty"):
        policy_inputs({**SLOTS, "config": {**SLOTS["config"], "enabled_backends": []}})


# Catches the policy churning (and Headscale restarting) because input order changed.
def test_output_order_is_deterministic():
    shuffled = {**SLOTS, "users": list(reversed(SLOTS["users"])),
                "groups": [{**SLOTS["groups"][0], "members": ["bob", "alice"]}]}
    first = render(BASE, SLOTS, DEFAULT_POLICY_BANDS, CLOUDS)
    second = render(BASE, shuffled, DEFAULT_POLICY_BANDS, {"gcp": CLOUDS["gcp"], "aws": CLOUDS["aws"]})
    assert first == second
    sources = [r["src"] for r in first["acls"][2:]]
    assert sources[0] == ["alice@"] and sources[2] == ["bob@"]


# Catches a disabled cloud's ranges being granted.
def test_disabled_cloud_is_absent():
    policy = render(BASE, SLOTS, DEFAULT_POLICY_BANDS, {"aws": "172.20.0.0/16"})
    text = json.dumps(policy)
    assert "172.20.25.0/26" in text
    assert "172.21." not in text


# Catches a group member reaching a different group's networks.
def test_group_membership_grants_only_that_groups_blocks():
    slots = {**SLOTS, "groups": [
        {"slug": "red-team", "members": ["alice"], "entry_vlan": 300, "internal_vlan": 400},
        {"slug": "blue-team", "members": ["bob"], "entry_vlan": 301, "internal_vlan": 401},
    ]}
    policy = render(BASE, slots, DEFAULT_POLICY_BANDS, {})
    assert _forward(policy, "alice@")["dst"] == [
        "10.100.0.0/24:*", "10.100.1.0/24:*", "10.100.2.0/24:*"]
    assert _forward(policy, "bob@")["dst"] == [
        "10.101.0.0/24:*", "10.101.1.0/24:*", "10.101.2.0/24:*"]


# Catches a group member or KOTH player reaching a group or arena internal
# network on Proxmox directly, in either direction: those networks are reached
# only by pivoting through a host on the entry network. A student's own
# internal network stays granted. Cloud slots are not covered (yet): they keep
# the previous release's grants, the group's internal slot included.
def test_proxmox_group_and_koth_internal_networks_are_never_granted_in_either_direction():
    slots = {**SLOTS, "koth": [{"game_id": 1, "entry_vlan": 350, "internal_vlan": 450}]}
    policy = render(BASE, slots, DEFAULT_POLICY_BANDS, CLOUDS)
    withheld = {"10.100.4.0/24", "10.150.4.0/24"}  # group 400, KOTH 450
    for rule in policy["acls"][2:]:
        granted = set(rule["src"]) | {d.rsplit(":", 1)[0] for d in rule["dst"]}
        assert not withheld & granted, rule
    for login, own_internal in (("alice@", "10.100.1.0/24"), ("bob@", "10.101.1.0/24")):
        assert f"{own_internal}:*" in _forward(policy, login)["dst"]
    assert "172.20.100.0/26:*" in _forward(policy, "alice@")["dst"]


def _fixture(name):
    return (ROOT / "tests" / "fixtures" / name).read_text()


# Catches a change to any cloud grant. The fixtures are the previous release's
# renders: a cloud-only site with groups and a KOTH game renders byte for byte
# the same, and a mixed site differs only by the withheld Proxmox internal
# networks (two groups' and one KOTH game's).
def test_cloud_grants_are_byte_identical_to_the_previous_release():
    slots = json.loads(_fixture("cloud_only_slots.json"))
    assert canonical(render(BASE, slots, *policy_inputs(slots))) == \
        _fixture("cloud_only_policy_previous_release.json")

    slots = json.loads(_fixture("mixed_slots.json"))
    previous = json.loads(_fixture("mixed_policy_previous_release.json"))
    withheld = {"10.100.4.0/24", "10.101.4.0/24", "10.150.4.0/24"}
    for rule in previous["acls"]:
        rule["src"] = [s for s in rule["src"] if s not in withheld]
        rule["dst"] = [d for d in rule["dst"] if d.rsplit(":", 1)[0] not in withheld]
    assert render(BASE, slots, *policy_inputs(slots)) == previous


# Catches an empty dst list (invalid policy) for a student with nothing routed.
def test_student_with_no_routed_block_gets_no_rule():
    slots = {**SLOTS, "users": [{"login": "carol", "entry_vlan": 600, "internal_vlan": 601}],
             "groups": []}
    policy = render(BASE, slots, DEFAULT_POLICY_BANDS, CLOUDS)
    assert policy["acls"] == [BASE["acls"][0], SELF_RULE]


def _with(**changes):
    return {**SLOTS, **changes}


# Catches inconsistent exports being rendered into a policy that grants a
# block to the wrong student or crashes Headscale.
@pytest.mark.parametrize("slots, clouds", [
    (_with(users=[{"login": "alice", "entry_vlan": 100, "internal_vlan": 200},
                  {"login": "Alice", "entry_vlan": 101, "internal_vlan": 201}], groups=[]), {}),
    (_with(users=[{"login": "alice", "entry_vlan": 100, "internal_vlan": 200},
                  {"login": "bob", "entry_vlan": 100, "internal_vlan": 201}], groups=[]), {}),
    (_with(users=[{"login": "alice", "entry_vlan": 100, "internal_vlan": 200},
                  {"login": "bob", "entry_vlan": 101, "internal_vlan": 200}], groups=[]), {}),
    (_with(users=[{"login": "alice", "entry_vlan": 100, "internal_vlan": 200},
                  {"login": "bob", "entry_vlan": 200, "internal_vlan": 201}], groups=[]), {}),
    (_with(groups=[{"slug": "red-team", "members": ["alice"], "entry_vlan": 101,
                    "internal_vlan": 400}]), {}),
    (_with(koth=[{"game_id": 1, "entry_vlan": 300, "internal_vlan": 450}]), {}),
    # Internal networks that are withheld are still claimed, so a clash is refused.
    (_with(koth=[{"game_id": 1, "entry_vlan": 350, "internal_vlan": 400}]), {}),
    (_with(groups=[{"slug": "red-team", "members": ["mallory"], "entry_vlan": 300,
                    "internal_vlan": 400}]), {}),
    (_with(users=[{"login": "alice", "entry_vlan": "100", "internal_vlan": 200}], groups=[]), {}),
    (_with(users=[{"login": "alice", "entry_vlan": True, "internal_vlan": 200}], groups=[]), {}),
    (_with(users=[{"login": "alice", "entry_vlan": 100}], groups=[]), {}),
    (_with(users="alice"), {}),
    (SLOTS, {"aws": "172.20.0.0/16", "gcp": "172.20.0.0/17"}),
    (SLOTS, {"aws": "172.20.0.0/24"}),
    (SLOTS, {"aws": "10.20.0.0/16"}),
    (SLOTS, {"azure": "172.22.0.0/16"}),
])
def test_invalid_or_overlapping_inputs_are_refused(slots, clouds):
    with pytest.raises(ValueError):
        render(BASE, slots, DEFAULT_POLICY_BANDS, clouds)


# Catches an internal VLAN granted on any backend where no band routes it.
def test_internal_vlan_outside_every_band_is_not_granted():
    bands = PolicyBands(tuple(parse_vlan_bands(
        "entry:100-199:0:0 group-entry:300-399:200:2 group-internal:400-500:300:4")),
        proxmox_enabled=True)
    dst = set(_forward(render(BASE, SLOTS, bands, CLOUDS), "alice@")["dst"])
    assert "10.100.0.0/24:*" in dst
    assert not {"10.100.1.0/24:*", "172.20.50.0/26:*", "172.21.50.0/26:*"} & dst


@pytest.mark.parametrize("base", [{}, {"acls": {}}, {"acls": ["rule"]}, []])
def test_base_without_an_acl_list_is_refused(base):
    with pytest.raises(ValueError):
        render(base, SLOTS, DEFAULT_POLICY_BANDS, {})


# Catches a diff that hides the removal of the blanket rule from the operator.
def test_diff_shows_the_blanket_rule_removed_and_login_rules_added():
    desired = render(BASE, SLOTS, DEFAULT_POLICY_BANDS, {})
    diff = policy_diff(BASE, desired)
    lines = diff.splitlines()
    assert lines[:2] == ["--- current", "+++ desired"]
    # The blanket rule's grants beyond autogroup:self are removed.
    for removed in ("node1-v4:*", "tag:jumpbox:*", "192.0.2.0/24:*"):
        assert any(line.startswith("-") and f'"{removed}"' in line for line in lines)
    assert any(line.startswith("+") and '"alice@"' in line for line in lines)
    assert any(line.startswith("+") and '"bob@:*"' in line for line in lines)
    assert not any(line.startswith("-") and "group:staff" in line for line in lines[2:])
    assert policy_diff(desired, json.loads(json.dumps(desired))) == ""


def _cli(*args):
    return subprocess.run([sys.executable, '-X', 'utf8', str(CLI), *args],
                          capture_output=True, encoding='utf-8', timeout=30)


# Catches the CLI rendering from anything but the base file and portal export.
def test_cli_render_emits_canonical_json_from_the_export(tmp_path):
    base, slots = tmp_path / "base.json", tmp_path / "slots.json"
    base.write_text(json.dumps(BASE))
    slots.write_text(json.dumps({**SLOTS, "config": {**SLOTS["config"],
                                                     "enabled_backends": ["aws"]}}))
    result = _cli("render", str(base), str(slots))
    assert result.returncode == 0, result.stderr
    expected = render(BASE, {**SLOTS, "config": {**SLOTS["config"], "enabled_backends": ["aws"]}},
                      replace(DEFAULT_POLICY_BANDS, proxmox_enabled=False), {"aws": CLOUDS["aws"]})
    assert result.stdout == json.dumps(expected, indent=2, sort_keys=True) + "\n"
    assert "10.100." not in result.stdout

    assert _cli("render", str(base), str(slots), "--bands", DEFAULT_BANDS).returncode != 0


def test_cli_diff_is_empty_when_equal_and_errors_go_to_stderr(tmp_path):
    current, desired = tmp_path / "current.json", tmp_path / "desired.json"
    current.write_text(json.dumps(BASE))
    desired.write_text(json.dumps(BASE, indent=4))
    result = _cli("diff", str(current), str(desired))
    assert (result.returncode, result.stdout) == (0, "")

    desired.write_text(json.dumps(render(BASE, SLOTS, DEFAULT_POLICY_BANDS, {})))
    result = _cli("diff", "--verbose", str(current), str(desired))
    assert result.returncode == 0
    assert "-        \"tag:jumpbox:*\"," in result.stdout

    desired.write_text("{not json")
    result = _cli("diff", str(current), str(desired))
    assert result.returncode != 0
    assert result.stdout == ""
    assert "desired.json" in result.stderr


# ---- missing-peers: the jumpbox's view after a reload ----------------------

def _node(name, user, ip, expiry=-62135596800):
    """One `headscale nodes list -o json` entry (v0.27), trimmed to what is read."""
    return {"given_name": name, "user": {"name": user}, "ip_addresses": [ip, "fd7a:115c:a1e0::9"],
            "expiry": {"seconds": expiry}}


NODES = [_node("alice-laptop", "alice", "100.64.0.1"), _node("bob-laptop", "bob", "100.64.0.2"),
         _node("jumpbox", "term-infrastructure", "100.64.0.3"), _node("prof", "instructor", "100.64.0.4")]


def _status(*ips, state="Running"):
    """`tailscale status --json` on the jumpbox, listing these peer addresses."""
    return {"BackendState": state,
            "Peer": {f"nodekey:{i}": {"HostName": f"h{i}", "TailscaleIPs": [ip]} for i, ip in enumerate(ips)}}


# Catches a Headscale reload that leaves the subnet router without the students
# the policy grants (measured on staging with v0.27.1: every student lost every lab).
def test_missing_peers_names_roster_devices_the_jumpbox_does_not_list():
    assert missing_peers(NODES, SLOTS, _status("100.64.0.1", "100.64.0.2", "100.64.0.4")) == []
    assert missing_peers(NODES, SLOTS, _status("100.64.0.4")) == [
        "alice-laptop (alice)", "bob-laptop (bob)"]
    assert missing_peers(NODES, SLOTS, {"Peer": None}) == ["alice-laptop (alice)", "bob-laptop (bob)"]


# Catches a stopped jumpbox passing the check: measured on staging, `tailscale
# down` leaves BackendState "Stopped" with the last netmap's peers still listed.
def test_missing_peers_counts_every_device_missing_unless_the_jumpbox_is_running():
    for state in ("Stopped", "NeedsLogin", "Starting", None):
        assert missing_peers(NODES, SLOTS, _status("100.64.0.1", "100.64.0.2", state=state)) == [
            "alice-laptop (alice)", "bob-laptop (bob)"], state


# Catches a false alarm (and a needless Headscale restart) for devices the
# jumpbox is not meant to list: staff and infrastructure users, and expired nodes.
def test_missing_peers_ignores_non_roster_and_expired_nodes():
    nodes = [_node("jumpbox", "term-infrastructure", "100.64.0.3"),
             _node("old", "alice", "100.64.0.8", expiry=1_000_000_000),
             _node("Alice-Phone", "ALICE", "100.64.0.9")]
    assert missing_peers(nodes, SLOTS, _status()) == ["Alice-Phone (ALICE)"]
    assert missing_peers(nodes[:2], SLOTS, _status()) == []


# Catches the portal host (a JUMPBOX_TAILNET_STAFF_IPS node) missing from the
# jumpbox's peers going unnoticed: measured on staging with v0.27.1, every
# KOTH probe then saw closed services until Headscale was restarted.
def test_missing_peers_names_a_staff_device_the_jumpbox_does_not_list():
    peers = _status("100.64.0.1", "100.64.0.2")
    assert missing_peers(NODES, SLOTS, peers) == []
    assert missing_peers(NODES, SLOTS, peers, staff_ips=["100.64.0.4"]) == ["prof (instructor)"]
    assert missing_peers(NODES, SLOTS, _status("100.64.0.1", "100.64.0.2", "100.64.0.4"),
                         staff_ips=["100.64.0.4"]) == []
    with pytest.raises(ValueError, match="JUMPBOX_TAILNET_STAFF_IPS"):
        missing_peers(NODES, SLOTS, peers, staff_ips=["100.64.0.0/24"])


# Catches a configured staff address with no live node passing the check:
# no node to iterate meant no missing entry, and the watchdog logged ok.
def test_missing_peers_counts_an_unresolved_staff_address_as_missing():
    peers = _status("100.64.0.1", "100.64.0.2", "100.64.0.4")
    assert missing_peers(NODES, SLOTS, peers, staff_ips=["100.64.0.77"]) == [
        "JUMPBOX_TAILNET_STAFF_IPS 100.64.0.77 (no live node holds it)"]
    expired = NODES + [_node("old-portal", "portal", "100.64.0.78", expiry=1_000_000_000)]
    assert missing_peers(expired, SLOTS, _status("100.64.0.1", "100.64.0.2", "100.64.0.78"),
                         staff_ips=["100.64.0.78"]) == [
        "JUMPBOX_TAILNET_STAFF_IPS 100.64.0.78 (no live node holds it)"]


def test_missing_peers_refuses_malformed_input():
    with pytest.raises(ValueError):
        missing_peers({"nodes": NODES}, SLOTS, _status())
    with pytest.raises(ValueError):
        missing_peers(NODES, SLOTS, ["not", "a", "status"])


def test_cli_missing_peers_prints_one_device_per_line(tmp_path):
    paths = {}
    for name, value in (("nodes", NODES), ("slots", SLOTS), ("status", _status("100.64.0.2"))):
        paths[name] = tmp_path / f"{name}.json"
        paths[name].write_text(json.dumps(value))
    result = _cli("missing-peers", str(paths["nodes"]), str(paths["slots"]), str(paths["status"]))
    assert (result.returncode, result.stdout) == (0, "alice-laptop (alice)\n")
    result = _cli("missing-peers", str(paths["nodes"]), str(paths["slots"]), str(paths["status"]),
                  "--staff-ips", "100.64.0.4, 100.64.0.3")
    assert (result.returncode, result.stdout) == (
        0, "alice-laptop (alice)\njumpbox (term-infrastructure)\nprof (instructor)\n")


# ---- individual mode is unchanged ------------------------------------------

# Catches any change to what an individual-only site grants. The fixture is the
# render of the release before group and KOTH internal networks were withdrawn,
# so the comparison is byte for byte against that release's output.
def test_an_individual_only_site_renders_byte_identical_to_the_previous_release(tmp_path):
    slots_file = ROOT / "tests" / "fixtures" / "individual_only_slots.json"
    slots = json.loads(slots_file.read_text())
    expected = (ROOT / "tests" / "fixtures" / "individual_only_policy.json").read_text()
    assert canonical(render(BASE, slots, *policy_inputs(slots))) == expected
    base = tmp_path / "base.json"
    base.write_text(json.dumps(BASE))
    result = _cli("render", str(base), str(slots_file))
    assert (result.returncode, result.stdout) == (0, expected)



# ---- base rules that would reopen a protected network ----------------------

PROTECTED_SLOTS = {**SLOTS, "koth": [{"game_id": 1, "entry_vlan": 350, "internal_vlan": 450}]}


def _base_with(*rules, groups=None, hosts=None):
    return {**BASE, "groups": {**BASE["groups"], **(groups or {})},
            "hosts": {**BASE["hosts"], **(hosts or {})},
            "acls": [BASE["acls"][0], BASE["acls"][1], *rules]}


# Catches an operator rule that hands a roster login (directly, through a
# group, an alias or a covering prefix) a group or KOTH internal network, or
# lets such a network reach roster devices: the generated rules withhold it,
# but Headscale unions every rule, so one base rule would reopen it.
@pytest.mark.parametrize("rule, extra", [
    ({"action": "accept", "src": ["alice@"], "dst": ["10.100.4.0/24:*"]}, {}),
    ({"action": "accept", "src": ["alice@"], "dst": ["10.100.4.10:88"]}, {}),
    ({"action": "accept", "src": ["group:players"], "dst": ["10.0.0.0/8:22"]},
     {"groups": {"group:players": ["Alice@"]}}),
    ({"action": "accept", "src": ["bob@"], "dst": ["lab-int:*"]},
     {"hosts": {"lab-int": "10.150.4.0/24"}}),
    ({"action": "accept", "src": ["bob@"], "dst": ["*:*"]}, {}),
    ({"action": "accept", "src": ["10.100.4.0/24"], "dst": ["alice@:*"]}, {}),
    ({"action": "accept", "src": ["10.0.0.0/8"], "dst": ["*:445"]}, {}),
    ({"action": "accept", "src": ["lab-int"], "dst": ["group:players:*"]},
     {"hosts": {"lab-int": "10.100.4.128/25"}, "groups": {"group:players": ["bob@"]}}),
    ({"action": "accept", "src": ["*"], "dst": ["autogroup:self:*"]}, {}),  # harmless: kept
])
def test_a_base_rule_reopening_a_protected_network_fails_the_render(rule, extra):
    base = _base_with(rule, **extra)
    if rule["src"] == ["*"]:
        render(base, PROTECTED_SLOTS, DEFAULT_POLICY_BANDS, {})
        return
    with pytest.raises(ValueError, match="protected"):
        render(base, PROTECTED_SLOTS, DEFAULT_POLICY_BANDS, {})


# Catches the check refusing what staff and the portal legitimately need: a
# group of non-roster staff, a portal host alias, and a tag.
def test_staff_and_portal_rules_into_protected_networks_are_kept():
    base = _base_with(
        {"action": "accept", "src": ["node1-v4"], "dst": ["10.150.4.0/24:*"]},
        {"action": "accept", "src": ["10.100.4.0/24"], "dst": ["group:staff:*"]},
        {"action": "accept", "src": ["tag:portal"], "dst": ["10.0.0.0/8:*"]})
    render(base, PROTECTED_SLOTS, DEFAULT_POLICY_BANDS, {})
    # A roster login added to the staff group makes the staff rule a breach.
    with pytest.raises(ValueError, match="protected"):
        render({**base, "groups": {"group:staff": ["instructor@", "alice@"]}},
               PROTECTED_SLOTS, DEFAULT_POLICY_BANDS, {})


# Catches the check firing on a site with nothing protected, or on the cloud
# backends, where isolation is not enforced.
def test_the_check_applies_only_to_protected_proxmox_networks():
    rule = {"action": "accept", "src": ["alice@"], "dst": ["10.100.4.0/24:*"]}
    render(_base_with(rule), {**SLOTS, "groups": []}, DEFAULT_POLICY_BANDS, {})
    render(_base_with(rule), PROTECTED_SLOTS, replace(DEFAULT_POLICY_BANDS, proxmox_enabled=False),
           {"aws": "172.20.0.0/16"})


NODES_WITH_PORTAL = NODES + [_node("portal", "term-infrastructure", "100.64.0.6")]


# Catches a tailnet address of a roster device, given as a literal in a base
# rule, reaching a protected network; the render cannot resolve it, so the
# protection command does, from Headscale's node list.
def test_protection_rejects_a_roster_device_address_in_a_base_rule():
    base = _base_with({"action": "accept", "src": ["100.64.0.1"], "dst": ["10.100.4.0/24:*"]})
    with pytest.raises(ValueError, match="protected"):
        protection(base, PROTECTED_SLOTS, NODES_WITH_PORTAL, [])
    ok = _base_with({"action": "accept", "src": ["100.64.0.6/32"], "dst": ["10.100.4.0/24:*"]})
    assert protection(ok, PROTECTED_SLOTS, NODES_WITH_PORTAL, [])["vlans"] == [400, 450]


# Catches the jumpbox's protected set drifting from the real assignments: it
# is every group's and non-ended KOTH game's internal tag, wherever it lies.
def test_protection_lists_every_group_and_koth_internal_tag():
    slots = {**PROTECTED_SLOTS, "groups": [
        {"slug": "red-team", "members": ["alice"], "entry_vlan": 300, "internal_vlan": 400},
        {"slug": "odd-team", "members": ["bob"], "entry_vlan": 305, "internal_vlan": 250}]}
    assert protection(BASE, slots, NODES, []) == {"vlans": [250, 400, 450], "staff_ips": []}


# Catches a staff exemption that is a network (a whole range, a default route)
# or a roster student's device: only single addresses of non-roster nodes.
@pytest.mark.parametrize("staff", [["100.64.0.0/10"], ["0.0.0.0/0"], ["100.64.0.6/32"],
                                   ["100.64.0.1"], ["100.64.0.99"], ["fd7a:115c:a1e0::9"],
                                   ["not-an-address"]])
def test_protection_accepts_only_verified_non_roster_node_addresses(staff):
    with pytest.raises(ValueError, match="JUMPBOX_TAILNET_STAFF_IPS"):
        protection(BASE, PROTECTED_SLOTS, NODES_WITH_PORTAL, staff)


def test_protection_keeps_verified_staff_and_portal_addresses():
    assert protection(BASE, PROTECTED_SLOTS, NODES_WITH_PORTAL, ["100.64.0.6", "100.64.0.4"]) == {
        "vlans": [400, 450], "staff_ips": ["100.64.0.4", "100.64.0.6"]}


def test_cli_protection_prints_json_and_refuses_bad_staff(tmp_path):
    paths = {}
    for name, value in (("base", BASE), ("slots", PROTECTED_SLOTS), ("nodes", NODES_WITH_PORTAL)):
        paths[name] = tmp_path / f"{name}.json"
        paths[name].write_text(json.dumps(value))
    result = _cli("protection", str(paths["base"]), str(paths["slots"]), str(paths["nodes"]),
                  "--staff-ips", "100.64.0.6")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"vlans": [400, 450], "staff_ips": ["100.64.0.6"]}
    bad = _cli("protection", str(paths["base"]), str(paths["slots"]), str(paths["nodes"]),
               "--staff-ips", "100.64.0.1")
    assert bad.returncode != 0 and bad.stdout == ""
