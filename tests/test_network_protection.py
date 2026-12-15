"""The portal's side of group and KOTH internal-network protection.

On Proxmox a group's or KOTH game's internal network is reached only by
pivoting through a host on its entry network. The operator's apply script
installs the jumpbox's drop and the Headscale policy, verifies both, and then
records the protected VLANs here. A deployment that relies on the protection
starts only once its internal VLAN is recorded, and an entry VLAN is never
handed out while the jumpbox still drops it.
"""

import io
import json
from datetime import datetime

import pytest
from sqlalchemy import create_engine, inspect

from app import network_protection
from app.models import ProtectedVlan, ProtectedVlanVerification, db
from app.vlan_allocator import VlanInUse, allocate_pair
from scripts import migrate_add_protected_vlans, record_protected_vlans
from scripts.headscale_policy import nft_table_fingerprint


def _tags():
    return sorted(row.tag for row in ProtectedVlan.query.all())


def record_verified_protection(tags):
    """Seed the state that a successful operator apply leaves behind."""
    revision = network_protection.invalidate(applying=True)
    network_protection.record(tags, revision=revision, observed_at=network_protection.lease_clock(),
                              file_sha256='a' * 64, table_sha256='b' * 64,
                              ssh_sha256='c' * 64 if tags else None)


# Catches a stale tag surviving a newer verification (a deleted group's
# internal VLAN would stay "protected" and block its reuse forever), or a
# partial write leaving a mixed set.
def test_recording_replaces_the_whole_set(app):
    with app.app_context():
        record_verified_protection([450, 400])
        assert _tags() == [400, 450]
        record_verified_protection([401])
        assert _tags() == [401]
        assert network_protection.protected_tags() == {401}
        record_verified_protection([])
        assert _tags() == []


@pytest.mark.parametrize("tags", [[1], [4095], ["400"], [True], [400, 400.5]])
def test_recording_refuses_an_invalid_tag_and_keeps_the_old_set(app, tags):
    with app.app_context():
        record_verified_protection([400])
        with pytest.raises(ValueError):
            record_verified_protection(tags)
        assert _tags() == [400]


# Catches a group or KOTH deployment starting before the jumpbox drop and the
# narrowed policy for its internal network are verified (the players would
# reach it straight from the VPN), or while its entry network is still dropped.
def test_a_protected_deployment_needs_its_internal_vlan_recorded_and_its_entry_free(app):
    with app.app_context():
        refusal = network_protection.deployment_refusal(300, 400)
        assert refusal and "400" in refusal and "apply_headscale_policy.sh" in refusal
        record_verified_protection([400])
        assert network_protection.deployment_refusal(300, 400) is None
        record_verified_protection([300, 400])
        refusal = network_protection.deployment_refusal(300, 400)
        assert refusal and "300" in refusal


# Catches a VLAN the jumpbox still drops being handed out as a network players
# must reach directly: an entry network, or a student's own internal network.
def test_allocation_never_hands_out_a_protected_tag_as_a_reachable_network(app):
    with app.app_context():
        record_verified_protection([300, 400, 100, 200])
        with pytest.raises(VlanInUse, match="protected"):
            allocate_pair('group', explicit_entry=300, explicit_internal=401)
        with pytest.raises(VlanInUse, match="protected"):
            allocate_pair('user', explicit_entry=101, explicit_internal=200)
        # A protected tag may become another group's internal network: it stays protected.
        assert allocate_pair('group', explicit_entry=301, explicit_internal=400) == (301, 400)
        # Automatic allocation skips a protected tag for an entry VLAN, and may
        # reuse one as an internal VLAN, which stays protected.
        assert allocate_pair('group') == (301, 400)
        assert allocate_pair('user') == (101, 201)


def test_record_script_reads_the_protection_json_and_reports_it(app, monkeypatch, capsys):
    monkeypatch.setattr(record_protected_vlans, "create_app", lambda **_: app)
    with app.app_context():
        network_protection.invalidate(applying=True)
        snapshot = network_protection.snapshot()
    reading = {**snapshot, "vlans": [450, 400], "live": {
        "file_sha256": "a" * 64, "active": True, "ssh_active": True,
        "ssh_table": {"nftables": [{"table": {"family": "inet", "name": "jumpbox_ssh"}}]},
        "table": {
            "nftables": [{"table": {"family": "inet", "name": "jumpbox_lab_egress"}}],
        },
    }}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(reading)))
    assert record_protected_vlans.main() == 0
    assert "recorded 2 protected VLAN(s): 400, 450" in capsys.readouterr().out
    with app.app_context():
        assert _tags() == [400, 450]
    monkeypatch.setattr("sys.stdin", io.StringIO('{"vlans": "400"}'))
    assert record_protected_vlans.main() == 1
    with app.app_context():
        assert _tags() == [400, 450]


# Catches the dry run's read of the recorded set changing it.
def test_record_script_shows_the_recorded_set_without_changing_it(app, monkeypatch, capsys):
    monkeypatch.setattr(record_protected_vlans, "create_app", lambda **_: app)
    with app.app_context():
        record_verified_protection([450, 400])
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"vlans": [], "staff_ips": []})))
    assert record_protected_vlans.main(["--show"]) == 0
    assert json.loads(capsys.readouterr().out) == {"vlans": [400, 450], "verification_problem": None}
    with app.app_context():
        assert _tags() == [400, 450]


@pytest.mark.parametrize("changed, refusal", [
    ("both", "tailnet-protection.json"),
    ("table", "tailnet_internal"),
    ("unreachable", "could not read"),
    ("ssh-disabled", "staff-only SSH filter"),
    ("listeners", "listening sockets"),
    ("none", None),
])
def test_deploy_admission_uses_current_jumpbox_observation(app, monkeypatch, capsys, changed, refusal):
    monkeypatch.setattr(record_protected_vlans, "create_app", lambda **_: app)
    protection = {"vlans": [400], "staff_ips": []}
    live = {
        "file_sha256": "a" * 64,
        "ssh_active": True,
        "ssh_table": {"nftables": [
            {"table": {"family": "inet", "name": "jumpbox_ssh"}},
        ]},
        "listeners": "",
        "active": True,
        "table": {"nftables": [
            {"table": {"family": "inet", "name": "jumpbox_lab_egress", "handle": 1}},
            {"set": {"family": "inet", "table": "jumpbox_lab_egress",
                     "name": "tailnet_internal", "type": "ifname", "elem": ["vlan400"]}},
        ]},
    }

    def invoke(*args, payload=None):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        code = record_protected_vlans.main(args)
        return code, capsys.readouterr().out

    code, out = invoke("--begin-apply")
    assert code == 0
    revision = json.loads(out)["revision"]
    code, out = invoke("--snapshot")
    assert code == 0
    snapshot = json.loads(out)
    code, _ = invoke(payload={**snapshot, **protection, "live": live})
    assert code == 0

    code, out = invoke("--snapshot")
    assert code == 0
    snapshot = json.loads(out)
    assert snapshot["revision"] != revision
    if changed in ("both", "table"):
        live["table"]["nftables"][1]["set"]["elem"] = []
    if changed == "both":
        live["file_sha256"] = "b" * 64
    if changed == "unreachable":
        live = None
    if changed == "ssh-disabled":
        live["ssh_active"] = False
    code, _ = invoke("--refresh", payload={**snapshot, "live": live,
                                           "jumpbox_check_passed": changed != "listeners"})
    assert code == (1 if refusal else 0)

    with app.app_context():
        assert _tags() == [400]  # still blocks reuse as an entry VLAN
        reason = network_protection.deployment_refusal(300, 400)
        if refusal:
            assert refusal in reason
            assert "apply_headscale_policy.sh --apply" in reason
        else:
            assert reason is None


def test_matching_observation_recovers_after_transient_read_failure(app):
    with app.app_context():
        record_verified_protection([400])
        first = network_protection.snapshot()
        network_protection.refresh(first["revision"], first["observed_at"],
                                   None, None, None, readable=False, jumpbox_check_passed=None)
        assert "could not read" in network_protection.deployment_refusal(300, 400)

        next_read = network_protection.snapshot()
        network_protection.refresh(next_read["revision"], next_read["observed_at"],
                                   "a" * 64, "b" * 64, "c" * 64,
                                   readable=True, jumpbox_check_passed=True)
        assert network_protection.deployment_refusal(300, 400) is None


def test_legacy_vlan_record_cannot_admit_a_deploy(app):
    with app.app_context():
        db.session.add(ProtectedVlan(tag=400, verified_at=datetime.now()))
        db.session.commit()
        reason = network_protection.deployment_refusal(300, 400)
        assert reason and "apply_headscale_policy.sh --apply" in reason


def test_group_deployment_refused_when_watchdog_stops_renewing(app, monkeypatch):
    monkeypatch.setattr(network_protection, "lease_clock", lambda: 1800)
    with app.app_context():
        record_verified_protection([400])
        monkeypatch.setattr(network_protection, "lease_clock", lambda: 2460)
        reason = network_protection.deployment_refusal(300, 400)
        assert reason and "too old" in reason and "watchdog" in reason


def test_apply_closes_admission_and_a_stalled_apply_is_reported(app, monkeypatch):
    monkeypatch.setattr(network_protection, "lease_clock", lambda: 1800)
    with app.app_context():
        record_verified_protection([400])
        network_protection.invalidate(applying=True)
        assert "apply is in progress" in network_protection.deployment_refusal(300, 400)
        assert not network_protection.snapshot()["apply_overdue"]

        monkeypatch.setattr(network_protection, "lease_clock", lambda: 3600)
        assert network_protection.snapshot()["apply_overdue"]
        assert "30 minutes" in network_protection.deployment_refusal(300, 400)


def test_rollback_invalidation_cannot_be_undone_by_an_inflight_watchdog(app):
    with app.app_context():
        record_verified_protection([400])
        snapshot = network_protection.snapshot()
        network_protection.invalidate()
        network_protection.refresh(snapshot["revision"], snapshot["observed_at"],
                                   "a" * 64, "b" * 64, "c" * 64,
                                   readable=True, jumpbox_check_passed=True)
        assert network_protection.deployment_refusal(300, 400)
        assert _tags() == [400]


def test_fingerprint_ignores_handles_counter_values_and_set_order_but_not_verdicts():
    first = {"nftables": [
        {"table": {"family": "inet", "name": "jumpbox_ssh", "handle": 1}},
        {"set": {"name": "staff_v4", "elem": ["100.64.0.1", "100.64.0.2"], "handle": 2}},
        {"rule": {"expr": [{"counter": {"packets": 0, "bytes": 0}}, {"drop": None}], "handle": 3}},
    ]}
    second = {"nftables": [
        {"table": {"family": "inet", "name": "jumpbox_ssh", "handle": 4}},
        {"set": {"name": "staff_v4", "elem": ["100.64.0.2", "100.64.0.1"], "handle": 5}},
        {"rule": {"expr": [{"counter": {"packets": 2, "bytes": 100}}, {"drop": None}], "handle": 6}},
    ]}
    assert nft_table_fingerprint(first) == nft_table_fingerprint(second)
    second["nftables"][2]["rule"]["expr"][1] = {"accept": None}
    assert nft_table_fingerprint(first) != nft_table_fingerprint(second)


def test_migration_creates_the_table_once(tmp_path):
    url = f"sqlite:///{tmp_path / 'db.sqlite'}"
    migrate_add_protected_vlans.run_migration(url)
    migrate_add_protected_vlans.run_migration(url)
    names = {c["name"] for c in inspect(create_engine(url)).get_columns("protected_vlans")}
    assert names == {"tag", "verified_at"}

    def columns(table):
        return [(c.name, type(c.type).__name__, c.nullable, c.primary_key) for c in table.columns]

    assert columns(migrate_add_protected_vlans._table()) == columns(ProtectedVlan.__table__)
    assert columns(migrate_add_protected_vlans._verification_table()) == columns(ProtectedVlanVerification.__table__)
