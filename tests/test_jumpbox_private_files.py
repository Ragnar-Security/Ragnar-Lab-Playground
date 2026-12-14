"""Secrets in the jumpbox tooling: what a dry run prints, where the Tailscale
auth key and the initial account passwords are written, and what survives
an interrupted or failed run."""

import fcntl
import hashlib
import os
import stat
from pathlib import Path

import pytest

from tests.test_jumpbox_scripts import (
    ACCOUNTS,
    CONFIGURE,
    DNSMASQ,
    LOG_CALL,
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

# Catches a dry run printing a private netplan file (which can hold Wi-Fi
# passwords), or a digest of it, into the terminal or a log.
def test_configure_dry_run_never_prints_a_private_files_content_or_digest(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    netplan = sysroot / NETPLAN
    netplan.write_text("network:\n  wifis:\n    wlan0:\n      access-points:\n"
                       f"        lab:\n          password: {WIFI_SECRET}\n")
    netplan.chmod(0o600)

    result = _run(CONFIGURE, [], env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert WIFI_SECRET not in result.stdout + result.stderr
    assert hashlib.sha256(netplan.read_bytes()).hexdigest() not in result.stdout
    assert f"/{NETPLAN}: content changes; content not shown" in result.stdout


# Catches a listed file whose current owner-only copy is diffed line by line.
def test_configure_dry_run_hides_a_currently_private_copy_of_a_listed_file(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    dnsmasq = sysroot / DNSMASQ
    dnsmasq.parent.mkdir(parents=True)
    dnsmasq.write_text(f"# token {DNSMASQ_SECRET}\n")
    dnsmasq.chmod(0o600)

    result = _run(CONFIGURE, [], env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert DNSMASQ_SECRET not in result.stdout + result.stderr
    assert f"/{DNSMASQ}: content changes; content not shown" in result.stdout


# --- the Tailscale auth key ---------------------------------------------------

KEY_DIR = "run/jumpbox-ts-authkey"


# Catches the key being taken from the environment, where it has passed
# through a command line.
def test_configure_refuses_an_auth_key_in_the_environment(tmp_path):
    env, _ = _configure_env(tmp_path)
    log = _fake_tailscale(tmp_path, "NeedsLogin")
    env.update(TS_LOG=str(log), JUMPBOX_TS_AUTHKEY=TS_KEY)

    result = _run(CONFIGURE, ["--apply", "--no-try", "--tailscale"], env)

    assert result.returncode != 0
    assert "JUMPBOX_TS_AUTHKEY is no longer read" in result.stderr
    assert "--authkey-stdin" in result.stderr
    assert not log.exists()
    assert TS_KEY not in result.stdout + result.stderr


# Catches the key file outliving a run that is killed while `tailscale up`
# runs (an interrupt or a dropped SSH session).
def test_auth_key_file_is_removed_when_the_run_is_terminated(tmp_path):
    env, sysroot = _configure_env(tmp_path)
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
    assert keyfile.parent == sysroot / KEY_DIR
    assert not keyfile.exists()
    assert sorted(p.name for p in keyfile.parent.iterdir()) == ["lock"]
    assert TS_KEY not in result.stdout + result.stderr


def _key_dir(sysroot: Path) -> Path:
    key_dir = sysroot / KEY_DIR
    key_dir.mkdir(mode=0o700)
    key_dir.chmod(0o700)
    return key_dir


# Catches a key file an interrupted run left behind staying on disk, and a
# sweep that removes anything but such a file.
def test_apply_removes_only_key_files_an_earlier_run_left_behind(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    env["TS_LOG"] = str(_fake_tailscale(tmp_path, "Running"))
    key_dir = _key_dir(sysroot)
    stale = key_dir / "ts-authkey.Ab12Cd"
    stale.write_text(TS_KEY)
    kept = [key_dir / "ts-authkey.Ab12Cd7", key_dir / "notes.txt"]
    for path in kept:
        path.write_text("keep")
    (key_dir / "ts-authkey.Zz99Yy").mkdir()
    outside = tmp_path / "outside"
    outside.write_text("keep")
    (key_dir / "ts-authkey.Qq11Ww").symlink_to(outside)

    result = _run(CONFIGURE, ["--apply", "--no-try", "--tailscale"], env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not stale.exists()
    assert all(path.exists() for path in kept)
    assert (key_dir / "ts-authkey.Zz99Yy").is_dir()
    assert (key_dir / "ts-authkey.Qq11Ww").is_symlink() and outside.exists()
    assert "removed 1 auth key file(s)" in result.stderr


# Catches the key being written where another account could swap a directory
# on its path.
@pytest.mark.parametrize("loosen, mode", [("", 0o775), ("run", 0o777), ("run", 0o1777)],
                         ids=["sysroot-group-writable", "run-world-writable", "run-sticky"])
def test_apply_refuses_a_key_path_others_can_write(tmp_path, loosen, mode):
    env, sysroot = _configure_env(tmp_path)
    log = _fake_tailscale(tmp_path, "NeedsLogin")
    env["TS_LOG"] = str(log)
    (sysroot / loosen).chmod(mode)

    result = _run(CONFIGURE, ["--apply", "--no-try", "--tailscale", "--authkey-stdin"],
                  env, input=TS_KEY + "\n")

    assert result.returncode != 0
    assert "writable by a user other than root" in result.stderr
    assert "ARGV up" not in (log.read_text() if log.exists() else "")
    assert not (sysroot / KEY_DIR).exists()


# Catches two runs joining at once, where one run's sweep could remove the
# key file the other is joining with.
def test_apply_refuses_to_join_while_another_run_holds_the_key_lock(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    log = _fake_tailscale(tmp_path, "NeedsLogin")
    env["TS_LOG"] = str(log)
    key_dir = _key_dir(sysroot)
    in_progress = key_dir / "ts-authkey.Xy12Zw"
    in_progress.write_text(TS_KEY)

    with open(key_dir / "lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = _run(CONFIGURE, ["--apply", "--no-try", "--tailscale", "--authkey-stdin"],
                      env, input=TS_KEY + "\n")

    assert result.returncode != 0
    assert "another jumpbox_configure.sh run is joining Headscale" in result.stderr
    assert in_progress.exists()
    assert "ARGV up" not in (log.read_text() if log.exists() else "")


# --- initial account passwords ------------------------------------------------

def _accounts_env(tmp_path: Path, **failures: str):
    """create against stubs that record, at each step, whether the account was
    locked, and whether the password or row was already on disk."""
    env = _base_env(tmp_path, "")
    bin_dir = tmp_path / "bin"
    sysroot = tmp_path / "root"
    (sysroot / "root").mkdir(parents=True)
    for d in (sysroot, sysroot / "root"):
        d.chmod(0o755)
    creds_dir = sysroot / "root" / "jumpbox-credentials"
    state = tmp_path / "state"
    state.mkdir()
    passwd = tmp_path / "passwd"
    passwd.touch()
    _tool(bin_dir, "getent",
          '[ "$1" = passwd ] || exit 2\n'
          'grep "^$2:" "$PASSWD_FILE" || exit 2\n')
    _tool(bin_dir, "useradd", LOG_CALL +
          'comment=""\n'
          'while [ $# -gt 1 ]; do\n'
          '  case "$1" in -c) comment="$2"; shift ;; esac\n'
          "  shift\n"
          "done\n"
          'printf "%s:x:1001:1001:%s:/home/%s:/bin/bash\\n" "$1" "$comment" "$1" >> "$PASSWD_FILE"\n')
    _tool(bin_dir, "usermod", LOG_CALL +
          'case "$1" in\n'
          '  -c) awk -F: -v OFS=: -v u="$3" -v c="$2" \'$1 == u { $5 = c } { print }\' '
          '"$PASSWD_FILE" > "$PASSWD_FILE.new" && mv "$PASSWD_FILE.new" "$PASSWD_FILE" ;;\n'
          '  -L) [ "$2" != "${FAIL_LOCK:-}" ] || exit 1 ;;\n'
          "  *) exit 2 ;;\n"
          "esac\n")
    _tool(bin_dir, "chage", LOG_CALL +
          'if [ "$1" = -E ] && [ "$2" = 0 ]; then touch "$STATE_DIR/$3.expired"; fi\n'
          'if [ "$1" = -E ] && [ "$2" = -1 ]; then\n'
          '  [ "$3" != "${FAIL_UNLOCK:-}" ] || exit 1\n'
          '  if grep -qs "^$3," "$CREDS_DIR"/jumpbox-credentials-*.csv; then\n'
          '    echo ROW_BEFORE_UNLOCK >> "$CALL_LOG"\n'
          "  fi\n"
          '  rm -f "$STATE_DIR/$3.expired"\n'
          "fi\n")
    _tool(bin_dir, "chpasswd",
          'IFS= read -r line\n'
          'login="${line%%:*}"\n'
          'printf "chpasswd %s\\n" "$login" >> "$CALL_LOG"\n'
          '[ -e "$STATE_DIR/$login.expired" ] || echo SET_WHILE_UNLOCKED >> "$CALL_LOG"\n'
          'grep -qxF "$login,${line#*:}" "$CREDS_DIR"/*.pending || { echo UNRECORDED >> "$CALL_LOG"; exit 3; }\n'
          '[ "$login" != "${FAIL_PASSWORD:-}" ] || exit 1\n')
    env.update(PASSWD_FILE=str(passwd), CREDS_DIR=str(creds_dir), STATE_DIR=str(state),
               JUMPBOX_SYSROOT=str(sysroot), **failures)
    return env, creds_dir, state, passwd


MERGED = ("SIS User ID,SIS Login ID,email,headscale_key\n"
          f"100000001,alice,alice@example.edu,{ROSTER_KEY}\n"
          f"100000002,bob,bob@example.edu,{ROSTER_KEY}\n")


def _roster(tmp_path: Path, text: str = MERGED, encoding: str = "utf-8") -> Path:
    path = tmp_path / "students.csv"
    path.write_text(text, encoding=encoding)
    return path


def _credential_files(creds_dir: Path):
    return sorted(creds_dir.glob("jumpbox-credentials-*.csv"))


def _rows(path: Path):
    return [row.split(",")[0] for row in path.read_text().splitlines()]


# Catches the multi-column misparse that put a whole row, pre-auth key
# included, on the useradd command line and into the error output.
def test_create_reads_the_login_column_by_header_and_never_passes_other_columns(tmp_path):
    env, _, _, _ = _accounts_env(tmp_path)

    result = _run(ACCOUNTS, ["create", str(_roster(tmp_path))], env)

    assert result.returncode == 0, result.stdout + result.stderr
    calls = _calls(tmp_path)
    assert "useradd -m -s /bin/bash -c jumpbox-accounts password pending alice" in calls
    assert "useradd -m -s /bin/bash -c jumpbox-accounts password pending bob" in calls
    for leaked in (ROSTER_KEY, "example.edu", "100000001"):
        assert leaked not in calls + result.stdout + result.stderr


# Catches a header row whose login column is ambiguous being read anyway.
@pytest.mark.parametrize("header", ["SIS Login ID,SIS Login ID", "SIS Login ID,sis login id ",
                                    "SIS User ID,Login"])
def test_create_refuses_a_missing_duplicate_or_ambiguous_login_column(tmp_path, header):
    env, creds_dir, _, _ = _accounts_env(tmp_path)

    result = _run(ACCOUNTS, ["create", str(_roster(tmp_path, f"{header}\nalice,bob\n"))], env)

    assert result.returncode != 0
    assert "exactly one \"SIS Login ID\" column" in result.stderr
    assert "useradd" not in _calls(tmp_path)
    assert not creds_dir.exists()


# Catches a byte-order mark hiding the header or a quoted comma shifting the
# columns of a spreadsheet export.
def test_create_reads_an_export_with_a_byte_order_mark_and_quoted_commas(tmp_path):
    env, creds_dir, _, _ = _accounts_env(tmp_path)
    text = 'Student,SIS User ID,SIS Login ID\n"Doe, Alice",100000001,alice\n"Roe, Bob",100000002,Bob\n'

    result = _run(ACCOUNTS, ["create", str(_roster(tmp_path, text, "utf-8-sig"))], env)

    assert result.returncode == 0, result.stdout + result.stderr
    [creds] = _credential_files(creds_dir)
    assert _rows(creds) == ["alice", "bob"]


# Catches the default credentials file landing in the working directory, a
# directory or file other accounts can read, and the journal left behind.
def test_create_writes_a_new_owner_only_file_in_a_private_directory(tmp_path):
    env, creds_dir, _, _ = _accounts_env(tmp_path)

    result = _run(ACCOUNTS, ["create", str(_roster(tmp_path))], env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert stat.S_IMODE(creds_dir.stat().st_mode) == 0o700
    [creds] = _credential_files(creds_dir)
    assert stat.S_IMODE(creds.stat().st_mode) == 0o600
    assert _rows(creds) == ["alice", "bob"]
    assert list(creds_dir.glob("*.pending")) == []
    assert not (Path.cwd() / "jumpbox-credentials.csv").exists()
    assert str(creds) in result.stdout


# Catches a password set while the account can log in, set before it is on
# disk, or delivered before the account is usable.
def test_create_sets_each_password_while_locked_and_records_it_first(tmp_path):
    env, _, state, passwd = _accounts_env(tmp_path)

    result = _run(ACCOUNTS, ["create", str(_roster(tmp_path))], env)

    assert result.returncode == 0, result.stdout + result.stderr
    calls = _calls(tmp_path)
    for problem in ("SET_WHILE_UNLOCKED", "UNRECORDED", "ROW_BEFORE_UNLOCK"):
        assert problem not in calls
    lines = calls.splitlines()
    for login in ("alice", "bob"):
        assert lines.index(f"usermod -L {login}") < lines.index(f"chpasswd {login}")
        assert lines.index(f"chage -E 0 {login}") < lines.index(f"chpasswd {login}")
        assert lines.index(f"chage -d 0 {login}") < lines.index(f"chage -E -1 {login}")
        assert not (state / f"{login}.expired").exists()
    assert "password pending" not in passwd.read_text()


# Catches a row whose login is not an account name reaching useradd, or its
# content (which may be a key, a name or an ID) reaching the output.
def test_create_refuses_an_invalid_login_by_line_number_and_creates_nothing(tmp_path):
    env, creds_dir, _, _ = _accounts_env(tmp_path)
    roster = _roster(tmp_path, "SIS User ID,SIS Login ID\n100000001,alice\n100000002,Bad Name;rm\n"
                               "100000003,bob\n100000004,-option\n")

    result = _run(ACCOUNTS, ["create", str(roster)], env)

    assert result.returncode != 0
    assert "line(s) 3, 5" in result.stderr
    assert "Bad Name" not in result.stdout + result.stderr
    assert "-option" not in result.stdout + result.stderr
    assert "useradd" not in _calls(tmp_path)
    assert not creds_dir.exists()


# Catches the passwords following a symbolic link, or being appended to a
# file another account created first.
def test_create_refuses_an_existing_credentials_path(tmp_path):
    env, creds_dir, _, _ = _accounts_env(tmp_path)
    creds_dir.mkdir(mode=0o700)
    target = tmp_path / "elsewhere.csv"
    (creds_dir / "creds.csv").symlink_to(target)
    env["JUMPBOX_CREDENTIALS_FILE"] = "/root/jumpbox-credentials/creds.csv"

    result = _run(ACCOUNTS, ["create", str(_roster(tmp_path))], env)

    assert result.returncode != 0
    assert "already exists" in result.stderr
    assert not target.exists()
    assert "useradd" not in _calls(tmp_path)


@pytest.mark.parametrize("mode", [0o770, 0o755, 0o777])
def test_create_refuses_a_credentials_directory_others_can_enter(tmp_path, mode):
    env, creds_dir, _, _ = _accounts_env(tmp_path)
    creds_dir.mkdir()
    creds_dir.chmod(mode)

    result = _run(ACCOUNTS, ["create", str(_roster(tmp_path))], env)

    assert result.returncode != 0
    assert "mode 0700" in result.stderr or "writable by a user other than root" in result.stderr
    assert list(creds_dir.iterdir()) == []
    assert "useradd" not in _calls(tmp_path)


# Catches a private directory under a directory another account can write,
# which lets that account swap the whole directory.
@pytest.mark.parametrize("loosen, mode", [("", 0o775), ("root", 0o777), ("root", 0o1777)],
                         ids=["sysroot-group-writable", "parent-world-writable", "parent-sticky"])
def test_create_refuses_a_credentials_path_under_a_writable_directory(tmp_path, loosen, mode):
    env, creds_dir, _, _ = _accounts_env(tmp_path)
    (Path(env["JUMPBOX_SYSROOT"]) / loosen).chmod(mode)

    result = _run(ACCOUNTS, ["create", str(_roster(tmp_path))], env)

    assert result.returncode != 0
    assert "writable by a user other than root" in result.stderr
    assert not creds_dir.exists()
    assert "useradd" not in _calls(tmp_path)


# Catches two create runs at once, which could both provision one account.
def test_create_refuses_to_run_while_another_create_holds_the_lock(tmp_path):
    env, creds_dir, _, _ = _accounts_env(tmp_path)
    creds_dir.mkdir(mode=0o700)

    with open(creds_dir / ".jumpbox-accounts.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = _run(ACCOUNTS, ["create", str(_roster(tmp_path))], env)

    assert result.returncode != 0
    assert "another create run is in progress" in result.stderr
    assert "useradd" not in _calls(tmp_path)
    assert _credential_files(creds_dir) == []


# Catches an account that could not be locked being given a password anyway.
def test_create_reports_an_account_it_could_not_lock_and_sets_no_password(tmp_path):
    env, _, _, _ = _accounts_env(tmp_path, FAIL_LOCK="bob")

    result = _run(ACCOUNTS, ["create", str(_roster(tmp_path))], env)

    assert result.returncode != 0
    assert "bob could not be locked" in result.stdout
    calls = _calls(tmp_path)
    assert "chpasswd alice" in calls and "chpasswd bob" not in calls


# Catches a failed account left usable or delivered: it must stay locked, be
# absent from the credentials file, and be completed (not skipped) next run.
@pytest.mark.parametrize("failure", ["FAIL_PASSWORD", "FAIL_UNLOCK"])
def test_a_failed_account_stays_locked_and_undelivered_and_a_rerun_completes_it(tmp_path, failure):
    env, creds_dir, state, passwd = _accounts_env(tmp_path, **{failure: "bob"})
    roster = _roster(tmp_path)

    first = _run(ACCOUNTS, ["create", str(roster)], env)

    assert first.returncode != 0
    [first_file] = _credential_files(creds_dir)
    assert _rows(first_file) == ["alice"]
    assert (state / "bob.expired").exists() and not (state / "alice.expired").exists()
    assert "bob:x:1001:1001:jumpbox-accounts password pending:" in passwd.read_text()
    [journal] = creds_dir.glob("*.pending")
    assert stat.S_IMODE(journal.stat().st_mode) == 0o600
    assert _rows(journal) == ["alice", "bob"]
    assert "UNRECORDED" not in _calls(tmp_path)

    (tmp_path / "calls.log").unlink()
    del env[failure]
    second = _run(ACCOUNTS, ["create", str(roster)], env)

    assert second.returncode == 0, second.stdout + second.stderr
    calls = _calls(tmp_path)
    assert "SKIP: alice already exists" in second.stdout
    assert "RESUME: bob" in second.stdout
    assert "useradd" not in calls and "UNRECORDED" not in calls
    assert not (state / "bob.expired").exists()
    [second_file] = [f for f in _credential_files(creds_dir) if f != first_file]
    assert _rows(second_file) == ["bob"]
    assert "password pending" not in passwd.read_text()
    assert os.path.exists(journal)
