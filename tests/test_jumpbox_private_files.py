"""Secrets in the jumpbox tooling: what a dry run prints, where the Tailscale
auth key and the initial account passwords are written, and what survives
an interrupted run."""

import hashlib
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_jumpbox_scripts import (
    ACCOUNTS,
    CONFIGURE,
    DNSMASQ,
    LOG_CALL,
    NETGEN,
    NETPLAN,
    _base_env,
    _calls,
    _configure_env,
    _fake_tailscale,
    _run,
    _tool,
)

WIFI_SECRET = "WifiSecret-correct-horse-123"
DNSMASQ_SECRET = "dnsmasq-SecretToken-456"
TS_KEY = "hskey-auth-" + "PrivateFilesExample0123456789"
ROSTER_KEY = "hskey-auth-" + "RosterKeyMustNotLeak0123456789"


# --- dry-run output -----------------------------------------------------------

def test_netgen_hash_only_diff_prints_digests_and_no_content(tmp_path):
    current, generated = tmp_path / "current", tmp_path / "generated"
    current.write_text(f"password: {WIFI_SECRET}\n")
    generated.write_text("network: {}\n")
    result = subprocess.run(
        [sys.executable, str(NETGEN), "diff", "--hash-only", "--label", "/etc/x.yaml",
         str(current), str(generated)], capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, result.stderr
    assert WIFI_SECRET not in result.stdout and "network" not in result.stdout
    assert hashlib.sha256(current.read_bytes()).hexdigest() in result.stdout
    assert hashlib.sha256(generated.read_bytes()).hexdigest() in result.stdout

    current.unlink()
    absent = subprocess.run(
        [sys.executable, str(NETGEN), "diff", "--hash-only", str(current), str(generated)],
        capture_output=True, text=True, timeout=30)
    assert absent.returncode == 0, absent.stderr
    assert "sha256 current:   absent" in absent.stdout


# Catches a dry run printing the lines it would remove from a private
# netplan file, which can hold Wi-Fi passwords, into the terminal or a log.
def test_configure_dry_run_never_prints_a_private_files_content(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    netplan = sysroot / NETPLAN
    netplan.write_text("network:\n  wifis:\n    wlan0:\n      access-points:\n"
                       f"        lab:\n          password: {WIFI_SECRET}\n")
    netplan.chmod(0o600)

    result = _run(CONFIGURE, [], env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert WIFI_SECRET not in result.stdout + result.stderr
    assert hashlib.sha256(netplan.read_bytes()).hexdigest() in result.stdout


# Catches a file the script writes world-readable (mode 644) whose current
# owner-only version is diffed line by line.
def test_configure_dry_run_hides_a_currently_private_file_with_a_public_target(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    dnsmasq = sysroot / DNSMASQ
    dnsmasq.parent.mkdir(parents=True)
    dnsmasq.write_text(f"# token {DNSMASQ_SECRET}\n")
    dnsmasq.chmod(0o600)

    result = _run(CONFIGURE, [], env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert DNSMASQ_SECRET not in result.stdout + result.stderr
    assert f"/{DNSMASQ}: content not shown" in result.stdout


# --- the Tailscale auth key file ----------------------------------------------

def _key_env(tmp_path: Path, mode: int = 0o700):
    env, _ = _configure_env(tmp_path)
    keys = tmp_path / "keys"
    keys.mkdir()
    keys.chmod(mode)
    env["JUMPBOX_TS_KEY_DIR"] = str(keys)
    return env, keys


# Catches the key file outliving a run that is killed while `tailscale up`
# runs (an interrupt or a dropped SSH session).
def test_auth_key_file_is_removed_when_the_run_is_terminated(tmp_path):
    env, keys = _key_env(tmp_path)
    path_log = tmp_path / "keyfile.path"
    _tool(tmp_path / "bin", "tailscale",
          'case "$1" in\n'
          '  status) echo \'{"BackendState": "NeedsLogin"}\' ;;\n'
          '  up) for a; do case "$a" in --auth-key=file:*)\n'
          f'      printf "%s" "${{a#--auth-key=file:}}" > "{path_log}" ;; esac; done\n'
          '      kill -TERM "$PPID" ;;\n'
          "esac\n")

    result = _run(CONFIGURE, ["--apply", "--no-try", "--tailscale", "--authkey-stdin"],
                  env, input=TS_KEY + "\n")

    assert result.returncode != 0
    keyfile = Path(path_log.read_text())
    assert keyfile.parent == keys / "jumpbox-ts-authkey"
    assert not keyfile.exists()
    assert list(keyfile.parent.iterdir()) == []
    assert TS_KEY not in result.stdout + result.stderr


# Catches a key file an earlier interrupted run left behind staying on disk.
def test_apply_removes_auth_key_files_an_earlier_run_left_behind(tmp_path):
    env, keys = _key_env(tmp_path)
    env["TS_LOG"] = str(_fake_tailscale(tmp_path, "Running"))
    stale_dir = keys / "jumpbox-ts-authkey"
    stale_dir.mkdir(mode=0o700)
    stale = stale_dir / "ts-authkey.Ab12Cd"
    stale.write_text(TS_KEY)
    stale.chmod(0o600)

    result = _run(CONFIGURE, ["--apply", "--no-try", "--tailscale"], env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not stale.exists()
    assert "removed 1 auth key file(s)" in result.stderr


# Catches the key being written where another account can replace or read it.
@pytest.mark.parametrize("mode", [0o777, 0o770])
def test_apply_refuses_a_key_directory_others_can_write(tmp_path, mode):
    env, keys = _key_env(tmp_path, mode)
    log = _fake_tailscale(tmp_path, "NeedsLogin")
    env["TS_LOG"] = str(log)

    result = _run(CONFIGURE, ["--apply", "--no-try", "--tailscale", "--authkey-stdin"],
                  env, input=TS_KEY + "\n")

    assert result.returncode != 0
    assert "writable by no one else" in result.stderr
    assert "ARGV up" not in (log.read_text() if log.exists() else "")
    assert not (keys / "jumpbox-ts-authkey").exists()


# --- initial account passwords ------------------------------------------------

def _accounts_env(tmp_path: Path, creds_dir: Path, fail_for: str = ""):
    env = _base_env(tmp_path, "")
    bin_dir = tmp_path / "bin"
    passwd = tmp_path / "passwd"
    passwd.touch()
    _tool(bin_dir, "getent",
          '[ "$1" = passwd ] || exit 2\n'
          'grep "^$2:" "$PASSWD_FILE"\n')
    _tool(bin_dir, "useradd", LOG_CALL +
          'comment=""\n'
          'while [ $# -gt 1 ]; do\n'
          '  case "$1" in -c) comment="$2"; shift ;; esac\n'
          "  shift\n"
          "done\n"
          'printf "%s:x:1001:1001:%s:/home/%s:/bin/bash\\n" "$1" "$comment" "$1" >> "$PASSWD_FILE"\n')
    _tool(bin_dir, "usermod", LOG_CALL +
          '[ "$1" = -c ] || exit 2\n'
          'awk -F: -v OFS=: -v u="$3" -v c="$2" \'$1 == u { $5 = c } { print }\' '
          '"$PASSWD_FILE" > "$PASSWD_FILE.new" && mv "$PASSWD_FILE.new" "$PASSWD_FILE"\n')
    # Refuses a password that is not already recorded in a credentials file,
    # and fails for FAIL_FOR, as chpasswd can on a real host.
    _tool(bin_dir, "chpasswd",
          'IFS= read -r line\n'
          'login="${line%%:*}"\n'
          'printf "chpasswd %s\\n" "$login" >> "$CALL_LOG"\n'
          'grep -qxF "$login,${line#*:}" "$CREDS_DIR"/*.csv || { echo UNRECORDED >> "$CALL_LOG"; exit 3; }\n'
          '[ "$login" != "$FAIL_FOR" ] || exit 1\n')
    _tool(bin_dir, "chage", LOG_CALL)
    _tool(bin_dir, "passwd", LOG_CALL)
    env.update(PASSWD_FILE=str(passwd), CREDS_DIR=str(creds_dir), FAIL_FOR=fail_for,
               JUMPBOX_CREDENTIALS_DIR=str(creds_dir))
    return env, passwd


MERGED = ("SIS User ID,SIS Login ID,email,headscale_key\n"
          f"100000001,alice,alice@example.edu,{ROSTER_KEY}\n"
          f"100000002,bob,bob@example.edu,{ROSTER_KEY}\n")


def _credential_files(creds_dir: Path):
    return sorted(creds_dir.glob("jumpbox-credentials-*.csv"))


# Catches the multi-column misparse that put a whole row, pre-auth key
# included, on the useradd command line and into the error output.
def test_create_reads_the_login_column_by_header_and_never_passes_other_columns(tmp_path):
    creds_dir = tmp_path / "creds"
    env, _ = _accounts_env(tmp_path, creds_dir)
    roster = tmp_path / "students_merged.csv"
    roster.write_text(MERGED)

    result = _run(ACCOUNTS, ["create", str(roster)], env)

    assert result.returncode == 0, result.stdout + result.stderr
    calls = _calls(tmp_path)
    assert "useradd -m -s /bin/bash -c jumpbox-accounts password pending alice" in calls
    assert "useradd -m -s /bin/bash -c jumpbox-accounts password pending bob" in calls
    for leaked in (ROSTER_KEY, "example.edu", "100000001"):
        assert leaked not in calls + result.stdout + result.stderr


# Catches the default credentials file landing in the working directory, and
# a credentials directory or file other accounts can read.
def test_create_writes_a_new_owner_only_file_in_a_private_directory(tmp_path):
    creds_dir = tmp_path / "creds"
    env, _ = _accounts_env(tmp_path, creds_dir)
    roster = tmp_path / "students.csv"
    roster.write_text(MERGED)

    result = subprocess.run(["bash", str(ACCOUNTS), "create", str(roster)], env=env, cwd=tmp_path,
                            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)

    assert result.returncode == 0, result.stdout + result.stderr
    assert stat.S_IMODE(creds_dir.stat().st_mode) == 0o700
    [creds] = _credential_files(creds_dir)
    assert stat.S_IMODE(creds.stat().st_mode) == 0o600
    assert [row.split(",")[0] for row in creds.read_text().splitlines()] == ["alice", "bob"]
    assert not (tmp_path / "jumpbox-credentials.csv").exists()
    assert str(creds) in result.stdout


# Catches a row whose login is not an account name reaching useradd, or its
# content (which may be a key, a name or an ID) reaching the output.
def test_create_refuses_an_invalid_login_by_line_number_and_creates_nothing(tmp_path):
    creds_dir = tmp_path / "creds"
    env, _ = _accounts_env(tmp_path, creds_dir)
    roster = tmp_path / "students.csv"
    roster.write_text("SIS User ID,SIS Login ID\n100000001,alice\n100000002,Bad Name;rm\n"
                      "100000003,bob\n100000004,-option\n")

    result = _run(ACCOUNTS, ["create", str(roster)], env)

    assert result.returncode != 0
    assert "line(s) 3, 5" in result.stderr
    assert "Bad Name" not in result.stdout + result.stderr
    assert "-option" not in result.stdout + result.stderr
    assert "useradd" not in _calls(tmp_path)
    assert not creds_dir.exists() or _credential_files(creds_dir) == []


# Catches the passwords following a symlink, or being appended to a file
# another account owns or created first.
def test_create_refuses_an_existing_credentials_path(tmp_path):
    creds_dir = tmp_path / "creds"
    env, _ = _accounts_env(tmp_path, creds_dir)
    creds_dir.mkdir(mode=0o700)
    target = tmp_path / "elsewhere.csv"
    link = creds_dir / "creds.csv"
    link.symlink_to(target)
    env["JUMPBOX_CREDENTIALS_FILE"] = str(link)
    roster = tmp_path / "students.csv"
    roster.write_text(MERGED)

    result = _run(ACCOUNTS, ["create", str(roster)], env)

    assert result.returncode != 0
    assert "already exists" in result.stderr
    assert not target.exists()
    assert "useradd" not in _calls(tmp_path)


@pytest.mark.parametrize("mode", [0o770, 0o755, 0o777])
def test_create_refuses_a_credentials_directory_others_can_enter(tmp_path, mode):
    creds_dir = tmp_path / "creds"
    env, _ = _accounts_env(tmp_path, creds_dir)
    creds_dir.mkdir()
    creds_dir.chmod(mode)
    roster = tmp_path / "students.csv"
    roster.write_text(MERGED)

    result = _run(ACCOUNTS, ["create", str(roster)], env)

    assert result.returncode != 0
    assert "mode 0700" in result.stderr
    assert list(creds_dir.iterdir()) == []
    assert "useradd" not in _calls(tmp_path)


# Catches an account left with a password nobody recorded: the row must be on
# disk before chpasswd runs, a failed account must be locked, and a second
# run must give it a password instead of skipping it as already existing.
def test_a_failed_password_locks_the_account_and_a_rerun_completes_it(tmp_path):
    creds_dir = tmp_path / "creds"
    env, passwd = _accounts_env(tmp_path, creds_dir, fail_for="bob")
    roster = tmp_path / "students.csv"
    roster.write_text(MERGED)

    first = _run(ACCOUNTS, ["create", str(roster)], env)

    assert first.returncode != 0
    calls = _calls(tmp_path)
    assert "UNRECORDED" not in calls
    assert "passwd -l bob" in calls and "passwd -l alice" not in calls
    assert "usermod -c  alice" in calls and "usermod -c  bob" not in calls
    assert "bob:x:1001:1001:jumpbox-accounts password pending:" in passwd.read_text()

    (tmp_path / "calls.log").unlink()
    env["FAIL_FOR"] = ""
    [first_file] = _credential_files(creds_dir)
    second = _run(ACCOUNTS, ["create", str(roster)], env)

    assert second.returncode == 0, second.stdout + second.stderr
    calls = _calls(tmp_path)
    assert "SKIP: alice already exists" in second.stdout
    assert "RESUME: bob" in second.stdout
    assert "useradd" not in calls
    assert "chpasswd bob" in calls and "chage -d 0 bob" in calls and "usermod -c  bob" in calls
    assert "UNRECORDED" not in calls
    [newest] = [f for f in _credential_files(creds_dir) if f != first_file]
    assert [row.split(",")[0] for row in newest.read_text().splitlines()] == ["bob"]
