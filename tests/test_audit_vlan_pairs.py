"""The VLAN pair audit refuses what the user bands cannot serve."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.audit_vlan_pairs import audit

ROOT = Path(__file__).resolve().parent.parent


def _slots(users=(), groups=(), koth=()):
    bands = "entry:100-199:0:0 internal:200-299:100:1 group-entry:300-399:200:2 group-internal:400-500:300:4"
    return {"config": {"vlan_bands": bands}, "users": list(users), "groups": list(groups),
            "koth": list(koth)}


def _user(login, entry, internal):
    return {"login": login, "entry_vlan": entry, "internal_vlan": internal}


def test_a_clean_export_has_no_problems():
    assert audit(_slots([_user("alice", 100, 200), _user("bob", 199, 299)],
                        [{"slug": "red", "members": ["alice"], "entry_vlan": 300, "internal_vlan": 400}],
                        [{"game_id": 1, "entry_vlan": 350, "internal_vlan": 450}])) == []


# Catches a pair the old importers numbered past the 100th student.
def test_a_legacy_200_300_pair_is_reported():
    problems = audit(_slots([_user("alice", 100, 200), _user("zed", 200, 300)]))
    assert any("zed" in p and "200/300" in p for p in problems)
    assert any("VLAN 200" in p and "alice" in p and "zed" in p for p in problems)


@pytest.mark.parametrize("entry, internal", [(99, 199), (150, 251), (150, 150)])
def test_a_pair_outside_the_rule_is_reported(entry, internal):
    assert audit(_slots([_user("eve", entry, internal)]))


# Catches one tag held by owners of different kinds.
@pytest.mark.parametrize("groups, koth", [
    ([{"slug": "red", "members": [], "entry_vlan": 200, "internal_vlan": 400}], []),
    ([], [{"game_id": 7, "entry_vlan": 100, "internal_vlan": 450}]),
])
def test_cross_kind_collisions_are_reported(groups, koth):
    assert any(p.startswith("VLAN ") for p in audit(_slots([_user("alice", 100, 200)], groups, koth)))


def test_cli_exits_nonzero_and_names_each_problem(tmp_path):
    path = tmp_path / "slots.json"
    path.write_text(json.dumps(_slots([_user("zed", 200, 300)])))
    result = subprocess.run([sys.executable, '-X', 'utf8', str(ROOT / "scripts" / "audit_vlan_pairs.py"), str(path)],
                            capture_output=True, encoding='utf-8', timeout=30)
    assert result.returncode == 1 and "zed" in result.stdout


NEW_DEFAULT = "entry:100-199:0:0 internal:200-299:100:1 group-entry:300-399:200:2 group-internal:400-500:300:4"

# What a 1.1.0 portal's scripts/export_network_slots.py prints (git show
# v1.1.0:scripts/export_network_slots.py): its config names the jumpbox's
# bands under jumpbox_vlan_bands and has no vlan_bands.
EXPORT_1_1_0 = {
    "config": {
        "enabled_backends": ["proxmox"],
        "aws_lab_cidr": "172.20.0.0/16",
        "gcp_lab_cidr": "172.21.0.0/16",
        "jumpbox_vlan_bands": "entry:100-200:0:0 group-entry:300-399:200:2 group-internal:400-500:300:4",
    },
    "users": [_user("alice", 100, 200), _user("bob", 101, 201), _user("carol", 102, 202)],
    "groups": [{"slug": "red", "members": ["alice", "bob"], "entry_vlan": 300, "internal_vlan": 400}],
    "koth": [{"game_id": 3, "entry_vlan": 301, "internal_vlan": 401}],
}


def _cli(*args, stdin=None):
    return subprocess.run([sys.executable, '-X', 'utf8', str(ROOT / "scripts" / "audit_vlan_pairs.py"), *args],
                          input=stdin, capture_output=True, encoding='utf-8', timeout=30)


# Catches the upgrade precondition being impossible: the pre-upgrade export
# has no VLAN_BANDS, so the layout the upgrade sets must be given.
def test_a_1_1_0_export_passes_against_the_layout_the_upgrade_sets():
    assert audit(EXPORT_1_1_0, bands=NEW_DEFAULT) == []
    result = _cli("--bands", NEW_DEFAULT, "-", stdin=json.dumps(EXPORT_1_1_0))
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("ok: 3 users, 1 groups, 1 KOTH games")


def test_a_1_1_0_export_without_bands_is_refused_naming_the_option():
    with pytest.raises(ValueError, match="--bands"):
        audit(EXPORT_1_1_0)
    result = _cli("-", stdin=json.dumps(EXPORT_1_1_0))
    assert result.returncode == 2 and "--bands" in result.stderr


# Catches a 1.1.0 pair past the 100th student passing a layout that has
# no room for it.
def test_a_1_1_0_export_is_judged_by_the_given_layout():
    slots = dict(EXPORT_1_1_0, users=[_user("alice", 100, 200), _user("zed", 200, 300)])
    problems = audit(slots, bands=NEW_DEFAULT)
    assert any("zed" in p and "200/300" in p for p in problems)


# Catches the old JUMPBOX_VLAN_BANDS value given where the new layout belongs.
def test_bands_are_checked_with_the_portals_parser():
    with pytest.raises(ValueError, match="--bands.*internal"):
        audit(EXPORT_1_1_0, bands=EXPORT_1_1_0["config"]["jumpbox_vlan_bands"])


# Catches --bands silently overriding the layout the export was numbered under.
def test_bands_that_differ_from_the_exported_layout_are_refused():
    other = NEW_DEFAULT.replace("group-internal:400-500", "group-internal:400-499")
    with pytest.raises(ValueError, match="differs"):
        audit(_slots([_user("alice", 100, 200)]), bands=other)
    result = _cli("--bands", other, "-", stdin=json.dumps(_slots([_user("alice", 100, 200)])))
    assert result.returncode == 2 and "differs" in result.stderr


# Catches a malformed layout read as a pre-VLAN_BANDS export, so --bands
# overrides a value the export did carry.
@pytest.mark.parametrize("value", [None, 5, ["entry:100-199:0:0"]])
def test_a_malformed_exported_layout_is_refused_even_with_bands(value):
    slots = dict(_slots([_user("alice", 100, 200)]), config={"vlan_bands": value})
    with pytest.raises(ValueError, match="config.vlan_bands"):
        audit(slots, bands=NEW_DEFAULT)
    with pytest.raises(ValueError, match="config.vlan_bands"):
        audit(slots)


# Catches an incomplete export auditing as "ok": a missing array would
# silently skip every pair or tag it should hold.
@pytest.mark.parametrize("key", ["users", "groups", "koth"])
@pytest.mark.parametrize("value", ["absent", None, {}])
def test_an_export_without_each_array_is_refused(key, value):
    slots = dict(EXPORT_1_1_0)
    if value == "absent":
        del slots[key]
    else:
        slots[key] = value
    with pytest.raises(ValueError, match=key):
        audit(slots, bands=NEW_DEFAULT)
    result = _cli("--bands", NEW_DEFAULT, "-", stdin=json.dumps(slots))
    assert result.returncode == 2 and key in result.stderr and "ok" not in result.stdout


def test_an_export_without_config_is_refused():
    slots = {k: v for k, v in EXPORT_1_1_0.items() if k != "config"}
    with pytest.raises(ValueError, match="config"):
        audit(slots, bands=NEW_DEFAULT)


def test_bands_equal_to_the_exported_layout_are_accepted():
    reordered = " ".join(reversed(_slots()["config"]["vlan_bands"].split()))
    assert audit(_slots([_user("alice", 100, 200)]), bands=reordered) == []


# Catches the audit judging pairs by a different layout than the allocator's.
def test_audit_accepts_every_pair_the_allocator_numbers():
    from app.config import VLAN_BANDS
    from app.vlan_allocator import user_pair_for_index, vlan_layout
    users = [_user(f"s{i}", *user_pair_for_index(i)) for i in range(vlan_layout().roster_max)]
    assert audit({"config": {"vlan_bands": VLAN_BANDS}, "users": users,
                  "groups": [], "koth": []}) == []
