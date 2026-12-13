"""What the Headscale policy tooling prints and leaves on disk.

A policy names every roster login, and a node listing can carry key
material. These tests pin that a default policy diff names no login, that
the node list the checks keep holds only the fields they read, and that the
files written along the way are owner-only.
"""

import json
import stat
import subprocess
import sys
from pathlib import Path

from scripts.headscale_policy import canonical, policy_inputs, policy_summary, render
from tests.test_ops_scripts import (
    EXAMPLE_POLICY,
    POLICY_NODES,
    POLICY_SLOTS,
    _apply_policy,
    _policy_rig,
    _watchdog,
    _watchdog_rig,
)

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "scripts" / "headscale_policy.py"
NODE_SECRET = "hskey-auth-NodeListingSecret0123456789"


def _desired():
    return render(EXAMPLE_POLICY, POLICY_SLOTS, *policy_inputs(POLICY_SLOTS))


def _cli(*args):
    return subprocess.run([sys.executable, str(CLI), *args],
                          capture_output=True, text=True, timeout=30)


# Catches a default diff that puts roster logins into a shared log, and a
# summary that hides which rules change.
def test_policy_summary_counts_and_positions_rules_without_naming_a_login():
    desired = _desired()
    summary = policy_summary(EXAMPLE_POLICY, desired)

    assert "alice" not in summary and "bob" not in summary
    assert summary.splitlines()[0].startswith("policy: ")
    assert "  added:   acls[" in summary
    assert "--verbose" in summary
    assert policy_summary(desired, json.loads(json.dumps(desired))) == ""


def test_policy_summary_names_a_changed_section_but_not_its_members():
    current = {"groups": {"group:staff": ["carol@"]}, "acls": []}
    desired = {"groups": {"group:staff": ["carol@", "dave@"]}, "acls": []}
    summary = policy_summary(current, desired)

    assert "other sections that differ: groups" in summary
    assert "carol" not in summary and "dave" not in summary


def test_policy_summary_identifies_removed_and_changed_rules_by_position():
    rule = {"action": "accept", "src": ["erin@"], "dst": ["10.100.0.0/24:*"]}
    other = {"action": "accept", "src": ["frank@"], "dst": ["10.101.0.0/24:*"]}
    current = {"acls": [rule, other]}
    desired = {"acls": [dict(rule, dst=["10.102.0.0/24:*"])]}
    summary = policy_summary(current, desired)

    assert "0 rule(s) added, 1 removed, 1 changed, 0 unchanged" in summary
    assert "changed: acls[0]" in summary
    assert "removed: acls[1]" in summary
    assert "erin" not in summary and "frank" not in summary


def test_cli_diff_prints_the_summary_by_default_and_the_full_diff_with_verbose(tmp_path):
    current, desired = tmp_path / "current.json", tmp_path / "desired.json"
    current.write_text(json.dumps(EXAMPLE_POLICY))
    desired.write_text(canonical(_desired()))

    default = _cli("diff", str(current), str(desired))
    assert default.returncode == 0, default.stderr
    assert "alice" not in default.stdout and "policy: " in default.stdout

    verbose = _cli("diff", "--verbose", str(current), str(desired))
    assert verbose.returncode == 0, verbose.stderr
    assert '"alice@"' in verbose.stdout


# Catches apply_headscale_policy.sh printing the named principals in its
# default dry run, which term_changeover.sh and operators keep in logs.
def test_apply_policy_dry_run_names_no_roster_login_unless_verbose(tmp_path):
    env, _, _, _ = _policy_rig(tmp_path)

    result = _apply_policy(env)
    assert result.returncode == 0, result.stderr
    assert "policy: " in result.stdout and "rule(s) added" in result.stdout
    assert "alice" not in result.stdout and "bob" not in result.stdout

    verbose = _apply_policy(env, "--verbose")
    assert verbose.returncode == 0, verbose.stderr
    assert '"alice@"' in verbose.stdout


def _executable(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(0o755)


def _spy_on_temporary_files(tmp_path: Path, env: dict) -> Path:
    """Records, when the jumpbox status is read (the node list exists by
    then), every file under TMPDIR that holds the node secret or is not
    owner-only, then runs the rig's tailscale stub."""
    nodes = [dict(node, pre_auth_key={"key": NODE_SECRET, "reusable": True},
                  machine_key="mkey:" + "a" * 64) for node in POLICY_NODES]
    Path(env["NODES_FILE"]).write_text(json.dumps(nodes))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    env["TMPDIR"] = str(scratch)
    spy_dir = tmp_path / "spy"
    spy_dir.mkdir()
    report = tmp_path / "spy.log"
    _executable(spy_dir / "tailscale",
                "#!/bin/sh\n"
                f'grep -rl "{NODE_SECRET}" "$TMPDIR" >> "{report}"\n'
                f'find "$TMPDIR" -type f ! -perm 600 >> "{report}"\n'
                f'echo checked >> "{report}"\n'
                f'exec "{tmp_path}/bin/tailscale" "$@"\n')
    env["PATH"] = f"{spy_dir}:{env['PATH']}"
    return report


# Catches node key material, or a group- or world-readable roster file,
# reaching the local temporary directory during an apply.
def test_apply_policy_keeps_no_node_key_and_only_owner_only_temporary_files(tmp_path):
    env, _, _, _ = _policy_rig(tmp_path)
    report = _spy_on_temporary_files(tmp_path, env)

    result = _apply_policy(env, "--apply")

    assert result.returncode == 0, result.stdout + result.stderr
    lines = report.read_text().splitlines()
    assert "checked" in lines
    assert [line for line in lines if line != "checked"] == []
    assert NODE_SECRET not in result.stdout + result.stderr


def test_watchdog_keeps_no_node_key_and_only_owner_only_temporary_files(tmp_path):
    env, _, _ = _watchdog_rig(tmp_path)
    report = _spy_on_temporary_files(tmp_path, env)

    result = _watchdog(env)

    assert result.returncode == 0, result.stdout + result.stderr
    lines = report.read_text().splitlines()
    assert "checked" in lines
    assert [line for line in lines if line != "checked"] == []


# Catches a staged policy that is group- or world-readable on the Headscale
# host while it waits for the check, or that is copied over with scp.
def test_apply_policy_streams_the_policy_into_an_owner_only_staged_file(tmp_path):
    env, policy, _, desired = _policy_rig(tmp_path)
    spy_dir = tmp_path / "spy"
    spy_dir.mkdir()
    report = tmp_path / "staged.log"
    _executable(spy_dir / "docker",
                "#!/bin/sh\n"
                'case "$*" in *"policy check"*)\n'
                f'  for f in "{policy.parent}"/* "{policy.parent}"/.*; do\n'
                f'    [ -f "$f" ] && [ "$f" != "{policy}" ] && stat -c "%a %n" "$f" >> "{report}"\n'
                "  done ;;\n"
                "esac\n"
                f'exec "{tmp_path}/bin/docker" "$@"\n')
    env["PATH"] = f"{spy_dir}:{env['PATH']}"

    result = _apply_policy(env, "--apply")

    assert result.returncode == 0, result.stdout + result.stderr
    staged = report.read_text().splitlines()
    assert len(staged) == 1
    assert staged[0].split()[0] == "600"
    assert "scp " not in Path(env["SSH_LOG"]).read_text()
    assert policy.read_text() == desired
    assert stat.S_IMODE(policy.stat().st_mode) == 0o644


# Catches a staged upload left on the Headscale host when the check refuses
# the policy.
def test_apply_policy_removes_the_staged_policy_when_the_check_fails(tmp_path):
    env, policy, original, _ = _policy_rig(tmp_path, CHECK_FAIL="1")

    result = _apply_policy(env, "--apply")

    assert result.returncode != 0
    assert policy.read_text() == original
    assert sorted(p.name for p in policy.parent.iterdir()) == ["acl.json"]
