"""Key rotation must never leave a student without a working Headscale key.

The rig stands in for both hosts: `ssh` runs the remote command locally,
`docker` forwards to a stateful fake `headscale` or to the real
`scripts/update_headscale_keys.py` against SQLite, and every fake appends to
one call log so the order of mutations is observable.
"""

import csv
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from app.models import db
from scripts import rotate_headscale_keys as rotation

ROOT = Path(__file__).resolve().parent.parent
FIELDNAMES = ["SIS User ID", "SIS Login ID", "email", "headscale_key"]
REQUIRED = [
    "PORTAL_HOST",
    "PORTAL_DIR",
    "PORTAL_COMPOSE",
    "HEADSCALE_HOST",
    "HEADSCALE_DIR",
    "HEADSCALE_KEEP_USER",
    "HEADSCALE_STAFF",
    "KEY_DAYS",
    "REMOTE_BACKUP_DIR",
]
FUTURE = int(time.time()) + 30 * 86400
PAST = int(time.time()) - 86400
OLD = {
    "infra": "hskey-auth-OLDINFRA0000000000000000000000000000000",
    "staffer": "hskey-auth-OLDSTAFF0000000000000000000000000000000",
    "alice": "hskey-auth-OLDALICE0000000000000000000000000000000",
    "alice-expired": "hskey-auth-EXPALICE0000000000000000000000000000000",
    "bob": "hskey-auth-OLDBOB000000000000000000000000000000000",
}

FAKE_HEADSCALE = r'''
import json, os, secrets, sys, time
state_path = os.environ["HS_STATE"]
state = json.load(open(state_path))
args = sys.argv[1:]

def log(line):
    with open(os.environ["CALL_LOG"], "a") as handle:
        handle.write(line + "\n")

def opt(*names):
    for name in names:
        if name in args:
            return args[args.index(name) + 1]

def user(uid):
    return next(u for u in state["users"] if u["id"] == uid)

def shown(k, *, created=False):
    out = {"user": user(k["user_id"]), "id": k["id"],
           "key": k["key"] if created else k["key"][:20] + "-...",
           "expiration": {"seconds": k["exp"]}, "created_at": {"seconds": 1}}
    if k["reusable"]:
        out["reusable"] = True
    return out

if args == ["version"]:
    log("headscale version")
    print("headscale version v" + os.environ.get("HS_VERSION", "0.29.8"))
    print("commit: example")
elif args[:2] == ["users", "list"]:
    log("headscale users list")
    pause = os.environ.get("HS_PAUSE")
    if pause:
        # Hold this run mid-rotation so a test can act while it owns the lock.
        open(pause + ".waiting", "w").close()
        deadline = time.time() + 30
        while not os.path.exists(pause) and time.time() < deadline:
            time.sleep(0.05)
    print(json.dumps(state["users"], indent="\t"))
elif args[:2] == ["preauthkeys", "list"]:
    if args != ["preauthkeys", "list", "-o", "json"]:
        sys.exit(1)
    log("headscale preauthkeys list")
    print(json.dumps([shown(k) for k in state["keys"]], indent="\t"))
elif args[:2] == ["preauthkeys", "create"]:
    uid = int(opt("-u", "--user"))
    log(f"headscale preauthkeys create {uid} reusable={'--reusable' in args} expiration={opt('-e', '--expiration')}")
    key = {"id": max(k["id"] for k in state["keys"]) + 1, "user_id": uid,
           "key": "hskey-auth-" + secrets.token_hex(24),
           "reusable": "--reusable" in args, "exp": int(time.time()) + 86400}
    state["keys"].append(key)
    json.dump(state, open(state_path, "w"))
    if os.environ.get("CREATE_GARBAGE"):
        # A key created, then reported in a shape the tool does not expect.
        print("Created pre-auth key " + key["key"] + " (expires soon)")
        print("warning: " + key["key"], file=sys.stderr)
    else:
        response = shown(key, created=True)
        if os.environ.get("CREATE_WRONG_OWNER"):
            response["user"] = user(4)
        print(json.dumps(response, indent="\t"))
elif args[:2] == ["preauthkeys", "expire"]:
    if len(args) != 4 or args[2] != "--id":
        sys.exit(1)
    match = [k for k in state["keys"] if k["id"] == int(args[3])]
    if not match or os.environ.get("EXPIRE_FAIL"):
        sys.exit(1)
    uid = match[0]["user_id"]
    if not os.environ.get("EXPIRE_NO_EFFECT"):
        match[0]["exp"] = int(time.time()) - 1
        json.dump(state, open(state_path, "w"))
    log(f"headscale preauthkeys expire {uid} {match[0]['id']}")
    print("Key expired")
else:
    print("fake headscale: unsupported " + " ".join(args), file=sys.stderr)
    sys.exit(2)
'''

FAKE_DOCKER = r'''
import os, sys
args = sys.argv[1:]

def log(line):
    with open(os.environ["CALL_LOG"], "a") as handle:
        handle.write(line + "\n")

assert args[0] == "compose", args
rest = args[1:]
if rest[0] == "-f":
    rest = rest[2:]
assert rest[:2] == ["exec", "-T"], args
service, command = rest[2], rest[3:]
if service == "headscale":
    os.execvp(command[0], command)
if service == "vm-automation":
    if command[:2] == ["test", "-f"]:
        sys.exit(1 if os.environ.get("NO_UPDATE_SCRIPT") else 0)
    if command[:2] == ["python", "scripts/update_headscale_keys.py"]:
        log("docker update_headscale_keys")
        if os.environ.get("FAIL_DB_UPDATE"):
            sys.stdin.read()
            print("db is down", file=sys.stderr)
            sys.exit(1)
        script = os.path.join(os.environ["REAL_SCRIPTS"], "update_headscale_keys.py")
        os.execv(sys.executable, [sys.executable, script] + command[2:])
print("fake docker: unsupported " + " ".join(args), file=sys.stderr)
sys.exit(2)
'''

FAKE_SSH = r'''
import os, subprocess, sys
args = sys.argv[1:]
i = 0
while args[i].startswith("-"):
    i += 2 if args[i] in ("-o", "-i", "-p", "-l") else 1
host, command = args[i], " ".join(args[i + 1:])
data = sys.stdin.buffer.read()
with open(os.environ["CALL_LOG"], "a") as handle:
    handle.write(f"ssh {host}\n")
    if "students_merged.XXXXXXXXXX" in command and "python3 -c" not in command:
        # The portal roster delivery: did the local CSV already hold the
        # bytes it sends?
        local = os.environ["LOCAL_CSV"]
        same = os.path.exists(local) and open(local, "rb").read() == data
        handle.write(f"deliver local_written={int(same)}\n")
with open(os.environ["SSH_COMMANDS"], "a") as handle:
    handle.write(command + "\n=====\n")
sys.exit(subprocess.run(["sh", "-c", command], input=data).returncode)
'''

# The test account cannot join group 1000; record the request instead.
FAKE_CHGRP = r'''
import os, sys
with open(os.environ["CALL_LOG"], "a") as handle:
    handle.write("chgrp " + " ".join(sys.argv[1:]) + "\n")
'''

FAKE_SCP = r'''
import hashlib, os, shutil, sys
args = [a for a in sys.argv[1:]]
paths = []
i = 0
while i < len(args):
    if args[i] in ("-o", "-i", "-P"):
        i += 2
        continue
    if not args[i].startswith("-"):
        paths.append(args[i])
    i += 1
src, dst = paths
local = os.environ["LOCAL_CSV"]
same = os.path.exists(local) and open(local, "rb").read() == open(src, "rb").read()
with open(os.environ["CALL_LOG"], "a") as handle:
    handle.write(f"scp local_written={int(same)}\n")
shutil.copyfile(src, dst.split(":", 1)[1])
'''

FAKE_SHA256SUM = r'''
import hashlib, sys
for path in sys.argv[1:]:
    print(hashlib.sha256(open(path, "rb").read()).hexdigest() + "  " + path)
'''


def _tool(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _write_roster(path: Path, rows):
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(FIELDNAMES)
        writer.writerows(rows)


class Rig:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.repo = tmp_path / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        (self.repo / "data").mkdir()
        for name in ("rotate_headscale_keys.sh", "rotate_headscale_keys.py", "site_env.sh"):
            shutil.copy(ROOT / "scripts" / name, self.repo / "scripts" / name)
        self.local_csv = self.repo / "data" / "students_merged.csv"

        self.portal = tmp_path / "portal"
        (self.portal / "data").mkdir(parents=True)
        self.portal_csv = self.portal / "data" / "students_merged.csv"
        # The keep user and a staff login appear on the roster only to prove
        # that exclusion comes from site.env, not from roster membership.
        _write_roster(
            self.portal_csv,
            [
                ["1001", "alice", "alice@example.edu", OLD["alice"]],
                ["1002", "bob", "bob@example.edu", OLD["bob"]],
                ["1003", "staffer", "staffer@example.edu", OLD["staffer"]],
                ["1004", "infra", "infra@example.edu", OLD["infra"]],
            ],
        )
        self.portal_csv_before = self.portal_csv.read_bytes()
        self.headscale_dir = tmp_path / "headscale"
        self.headscale_dir.mkdir()
        self.key_file = self.headscale_dir / "students_with_keys.csv"
        self.key_file.write_text("".join(f"{login},{login}@example.edu,{OLD[login]}\n"
                                         for login in ("alice", "bob", "staffer", "infra")))
        self.key_file.chmod(0o600)
        self.key_file_before = self.key_file.read_bytes()
        self.backups = tmp_path / "backups"

        self.hs_state = tmp_path / "hs_state.json"
        self.hs_state.write_text(
            json.dumps(
                {
                    "users": [
                        {"id": 1, "name": "infra"},
                        {"id": 2, "name": "staffer"},
                        {"id": 3, "name": "alice"},
                        {"id": 4, "name": "bob"},
                    ],
                    "keys": [
                        {"id": 1, "user_id": 1, "key": OLD["infra"], "reusable": True, "exp": FUTURE},
                        {"id": 2, "user_id": 2, "key": OLD["staffer"], "reusable": True, "exp": FUTURE},
                        {"id": 3, "user_id": 3, "key": OLD["alice-expired"], "reusable": True, "exp": PAST},
                        {"id": 4, "user_id": 3, "key": OLD["alice"], "reusable": True, "exp": FUTURE},
                        {"id": 5, "user_id": 4, "key": OLD["bob"], "reusable": True, "exp": FUTURE},
                    ],
                }
            )
        )

        self.db_path = tmp_path / "portal.db"
        self.engine = create_engine(f"sqlite:///{self.db_path}")
        db.Model.metadata.create_all(self.engine)
        now = datetime.now().isoformat(sep=" ")  # see test_update_headscale_keys.py
        with self.engine.begin() as conn:
            for login in ("alice", "bob", "staffer", "infra"):
                conn.execute(
                    text("INSERT INTO student_whitelist (login_id, headscale_key, added_at) VALUES (:l, :k, :t)"),
                    {"l": login, "k": OLD[login], "t": now},
                )
            conn.execute(
                text(
                    "INSERT INTO users (login_id, password_hash, is_admin, headscale_key, created_at, disabled, session_version) "
                    "VALUES ('alice', 'x', 0, :k, :t, 0, 0)"
                ),
                {"k": OLD["alice"], "t": now},
            )

        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        _tool(self.bin, "headscale", FAKE_HEADSCALE)
        _tool(self.bin, "docker", FAKE_DOCKER)
        _tool(self.bin, "ssh", FAKE_SSH)
        _tool(self.bin, "scp", FAKE_SCP)
        _tool(self.bin, "sha256sum", FAKE_SHA256SUM)
        _tool(self.bin, "chgrp", FAKE_CHGRP)
        (self.bin / "python3").symlink_to(sys.executable)
        self.log = tmp_path / "calls.log"
        self.log.touch()
        self.ssh_log = tmp_path / "ssh_commands.log"
        self.ssh_log.touch()
        # The lock term_changeover.sh takes too.
        self.headscale_lock = self.headscale_dir / ".rotate.lock"
        self.portal_lock = self.portal / "data" / ".rotate.lock"

        self.site_env = tmp_path / "site.env"
        self.site_env.write_text(
            "\n".join(
                [
                    "PORTAL_HOST=portal-host",
                    f"PORTAL_DIR={self.portal}",
                    "PORTAL_COMPOSE=docker-compose.prod.yml",
                    "HEADSCALE_HOST=headscale-host",
                    f"HEADSCALE_DIR={self.headscale_dir}",
                    "HEADSCALE_KEEP_USER=infra",
                    "HEADSCALE_STAFF='staffer, ta2'",
                    "KEY_DAYS=150d",
                    f"REMOTE_BACKUP_DIR={self.backups}",
                    # The group new files get here: the chgrp stub changes nothing.
                    f"PORTAL_ROSTER_GID={os.getgid()}",
                ]
            )
            + "\n"
        )

    def env(self, **extra):
        env = dict(os.environ)
        for name in REQUIRED:
            env.pop(name, None)
        env.update(
            PATH=f"{self.bin}:{os.environ['PATH']}",
            SITE_ENV_FILE=str(self.site_env),
            CALL_LOG=str(self.log),
            SSH_COMMANDS=str(self.ssh_log),
            HS_STATE=str(self.hs_state),
            REAL_SCRIPTS=str(ROOT / "scripts"),
            LOCAL_CSV=str(self.local_csv),
            DATABASE_URL=f"sqlite:///{self.db_path}",
        )
        env.update(extra)
        return env

    def run(self, *args, **extra):
        return subprocess.run(
            ["bash", str(self.repo / "scripts" / "rotate_headscale_keys.sh"), *args],
            env=self.env(**extra),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def start(self, *args, **extra):
        return subprocess.Popen(
            ["bash", str(self.repo / "scripts" / "rotate_headscale_keys.sh"), *args],
            env=self.env(**extra),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def hold(self, lock: Path, age_hours: float = 0, token: str = "someone-else"):
        """Leave a lock as another operator's run would."""
        lock.mkdir()
        (lock / "owner").write_text(f"token={token}\nby=other-operator@elsewhere pid=4242\n")
        if age_hours:
            then = time.time() - age_hours * 3600
            os.utime(lock, (then, then))

    def portal_commands(self):
        """Shell commands sent over SSH, minus the Headscale steps (which
        carry the script's own source and would match any pattern in it)."""
        sent = self.ssh_log.read_text().split("\n=====\n")
        return [c for c in sent if c.strip() and "python3 -c" not in c]

    def calls(self):
        return self.log.read_text().splitlines()

    def mutations(self):
        return [
            c
            for c in self.calls()
            if " create " in c or " expire " in c or c.startswith("deliver") or "update_headscale_keys" in c
        ]

    def hs_keys(self):
        return json.loads(self.hs_state.read_text())["keys"]

    def active_keys(self, user_id):
        now = time.time()
        return {k["key"] for k in self.hs_keys() if k["user_id"] == user_id and k["exp"] > now}

    def all_key_values(self):
        return [k["key"] for k in self.hs_keys()]

    def csv_keys(self, path):
        with path.open(newline="", encoding="utf-8") as handle:
            return {row["SIS Login ID"]: row["headscale_key"] for row in csv.DictReader(handle)}

    def db_keys(self, table):
        with self.engine.connect() as conn:
            return dict(conn.execute(text(f"SELECT login_id, headscale_key FROM {table}")).all())


@pytest.fixture
def rig(tmp_path):
    rig = Rig(tmp_path)
    yield rig
    rig.engine.dispose()


def _assert_no_key_leaked(rig, result):
    output = result.stdout + result.stderr
    for value in rig.all_key_values():
        assert value not in output


@pytest.mark.parametrize("missing", REQUIRED)
def test_each_missing_site_variable_is_named_before_any_host_is_contacted(rig, missing):
    rig.site_env.write_text(
        "\n".join(line for line in rig.site_env.read_text().splitlines() if not line.startswith(missing + "="))
        + "\n"
    )

    result = rig.run()

    assert result.returncode != 0
    assert missing in result.stderr
    assert rig.calls() == []


@pytest.mark.parametrize("version", ["0.27.1", "0.29.7", "0.30.0"])
def test_rotation_refuses_unsupported_headscale_before_changes(rig, version):
    result = rig.run("--apply", "--yes", HS_VERSION=version)
    assert result.returncode != 0
    assert "0.29.8" in result.stderr
    assert rig.mutations() == []
    assert not rig.local_csv.exists()
    assert rig.portal_csv.read_bytes() == rig.portal_csv_before


@pytest.mark.parametrize(("replacement", "old_id", "message"), [
    (6, 5, "an old key ID does not belong to this user"),
    (5, 4, "no verified live replacement"),
])
def test_rotation_refuses_a_foreign_key_even_with_a_valid_user_id(rig, replacement, old_id, message):
    state = json.loads(rig.hs_state.read_text())
    state["keys"].append({"id": 6, "user_id": 3, "key": "second-alice-key",
                          "reusable": True, "exp": FUTURE})
    rig.hs_state.write_text(json.dumps(state))
    rig.hold(rig.headscale_lock, token="this-run")
    request = {"lock_token": "this-run", "users": {"alice": {
        "id": 3, "key_ids": [old_id], "replacement_id": replacement,
    }}}
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "rotate_headscale_keys.py"), "--remote", "expire"],
        cwd=rig.headscale_dir, env=rig.env(), input=json.dumps(request),
        capture_output=True, text=True, check=True,
    )
    assert json.loads(result.stdout)["failed"] == {"alice": message}
    assert OLD["alice"] in rig.active_keys(3)
    assert rig.active_keys(4) == {OLD["bob"]}


def test_rotation_refuses_to_distribute_a_create_reply_from_another_owner(rig):
    result = rig.run("--apply", "--yes", "--only", "alice", CREATE_WRONG_OWNER="1")
    assert result.returncode != 0
    assert "creating a key for alice failed" in result.stderr
    assert OLD["alice"] in rig.active_keys(3) and rig.active_keys(4) == {OLD["bob"]}
    assert rig.portal_csv.read_bytes() == rig.portal_csv_before
    _assert_no_key_leaked(rig, result)


def test_rotation_does_not_report_a_key_as_expired_when_it_is_still_live(rig):
    result = rig.run("--apply", "--yes", "--only", "alice", EXPIRE_NO_EFFECT="1")
    assert result.returncode != 0
    assert "key ID 4 is still live" in result.stderr
    assert OLD["alice"] in rig.active_keys(3)
    assert rig.active_keys(4) == {OLD["bob"]}
    _assert_no_key_leaked(rig, result)


def test_rotation_preserves_previous_index_if_the_csv_cannot_be_replaced(rig, monkeypatch):
    monkeypatch.chdir(rig.headscale_dir)
    rig.hold(rig.headscale_lock, token="this-run")
    index = rig.headscale_dir / "students_with_keys.ids"
    old = {hashlib.sha256(OLD["alice"].encode()).hexdigest(): [3, 4, "1:0"]}
    index.write_text(json.dumps(old))
    index.chmod(0o600)
    real_replace = os.replace

    def fail_csv_replace(source, destination):
        if destination == "students_with_keys.csv":
            raise PermissionError("test interruption")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_csv_replace)
    with pytest.raises(PermissionError):
        rotation.remote_keyfile({
            "lock_token": "this-run", "backup_dir": str(rig.backups), "stamp": "fixed",
            "rows": {"alice": {"email": "alice@example.edu", "value": "new-alice-key",
                               "id": 6, "user_id": 3, "created_at": "2:0"}},
        })
    assert rig.key_file.read_bytes() == rig.key_file_before
    assert json.loads(index.read_text()) == {**old, hashlib.sha256(b"new-alice-key").hexdigest(): [3, 6, "2:0"]}
    [index_backup] = rig.backups.glob("*.ids")
    [csv_backup] = rig.backups.glob("*.csv")
    assert json.loads(index_backup.read_text()) == old
    assert csv_backup.read_bytes() == rig.key_file_before


@pytest.mark.parametrize("version", ["0.29.8+dirty", "0.29.10"])
def test_rotation_accepts_later_patch_with_version_details(rig, version):
    result = rig.run(HS_VERSION=version)
    assert result.returncode == 0, result.stderr
    assert "Dry run: nothing was changed" in result.stdout


def test_rotation_inventory_and_expiry_isolate_owners(rig):
    preview = rig.run()
    assert preview.returncode == 0, preview.stderr
    assert "alice: 1 active key(s)" in preview.stdout
    assert "bob: 1 active key(s)" in preview.stdout
    result = rig.run("--apply", "--yes", "--only", "alice")
    assert result.returncode == 0, result.stderr
    assert OLD["alice"] not in rig.active_keys(3)
    assert rig.active_keys(4) == {OLD["bob"]}


def test_dry_run_reports_the_plan_and_changes_nothing(rig):
    result = rig.run()

    assert result.returncode == 0, result.stderr
    assert rig.mutations() == []
    assert rig.portal_csv.read_bytes() == rig.portal_csv_before
    assert not rig.local_csv.exists()
    assert rig.db_keys("student_whitelist")["alice"] == OLD["alice"]
    assert rig.active_keys(3) == {OLD["alice"]}
    assert "alice" in result.stdout and "bob" in result.stdout
    _assert_no_key_leaked(rig, result)


def test_apply_without_yes_refuses_when_nobody_can_confirm(rig):
    result = rig.run("--apply")

    assert result.returncode != 0
    assert "--yes" in result.stderr
    assert rig.mutations() == []
    assert rig.portal_csv.read_bytes() == rig.portal_csv_before


def test_apply_rotates_in_the_safe_order(rig):
    result = rig.run("--apply", "--yes")

    assert result.returncode == 0, result.stdout + result.stderr
    events = rig.mutations()
    creates = [i for i, c in enumerate(events) if " create " in c]
    deliver = [i for i, c in enumerate(events) if c.startswith("deliver")]
    update = [i for i, c in enumerate(events) if "update_headscale_keys" in c]
    expires = [i for i, c in enumerate(events) if " expire " in c]
    assert creates and deliver and update and expires
    assert max(creates) < min(deliver) < min(update) and max(update) < min(expires)
    # The local CSV already held the new keys when it was delivered.
    assert events[deliver[0]] == "deliver local_written=1"
    assert all("reusable=True expiration=150d" in events[i] for i in creates)

    new_alice = rig.csv_keys(rig.local_csv)["alice"]
    new_bob = rig.csv_keys(rig.local_csv)["bob"]
    assert new_alice not in (OLD["alice"], "") and new_bob not in (OLD["bob"], "")
    assert stat.S_IMODE(rig.local_csv.stat().st_mode) == 0o600
    assert rig.csv_keys(rig.portal_csv) == rig.csv_keys(rig.local_csv)
    assert rig.db_keys("users")["alice"] == new_alice
    assert rig.db_keys("student_whitelist")["bob"] == new_bob
    assert rig.active_keys(3) == {new_alice}
    assert rig.active_keys(4) == {new_bob}
    # The old roster and key file survive in the backup directory for a rollback.
    backups = sorted(rig.backups.iterdir())
    assert sorted(b.read_bytes() for b in backups) == sorted([rig.portal_csv_before,
                                                              rig.key_file_before])
    # A key that had already expired is left alone.
    assert "headscale preauthkeys expire 3 3" not in rig.calls()
    _assert_no_key_leaked(rig, result)


def test_failed_database_update_keeps_old_keys_working(rig):
    result = rig.run("--apply", "--yes", FAIL_DB_UPDATE="1")

    assert result.returncode != 0
    assert not [c for c in rig.calls() if " expire " in c]
    assert OLD["alice"] in rig.active_keys(3)
    assert OLD["bob"] in rig.active_keys(4)
    assert "not expired" in result.stderr.lower()
    _assert_no_key_leaked(rig, result)


def test_staff_and_keep_user_keep_their_keys(rig):
    result = rig.run("--apply", "--yes")

    assert result.returncode == 0, result.stdout + result.stderr
    touched = {c.split()[3] for c in rig.calls() if " create " in c or " expire " in c}
    assert touched == {"3", "4"}
    assert rig.active_keys(1) == {OLD["infra"]}
    assert rig.active_keys(2) == {OLD["staffer"]}
    assert rig.csv_keys(rig.portal_csv)["staffer"] == OLD["staffer"]
    assert rig.csv_keys(rig.portal_csv)["infra"] == OLD["infra"]
    assert rig.db_keys("student_whitelist")["staffer"] == OLD["staffer"]


def test_only_limits_rotation_to_the_named_logins(rig):
    result = rig.run("--apply", "--yes", "--only", "alice")

    assert result.returncode == 0, result.stdout + result.stderr
    touched = {c.split()[3] for c in rig.calls() if " create " in c or " expire " in c}
    assert touched == {"3"}
    assert rig.active_keys(4) == {OLD["bob"]}
    assert rig.csv_keys(rig.portal_csv)["bob"] == OLD["bob"]
    assert rig.db_keys("student_whitelist")["bob"] == OLD["bob"]
    assert rig.csv_keys(rig.portal_csv)["alice"] != OLD["alice"]
    _assert_no_key_leaked(rig, result)


@pytest.mark.parametrize("login", ["nobody", "staffer", "infra"])
def test_only_refuses_logins_outside_the_rotatable_roster(rig, login):
    result = rig.run("--apply", "--yes", "--only", f"alice,{login}")

    assert result.returncode != 0
    assert login in result.stderr
    assert rig.mutations() == []


def test_student_missing_from_headscale_stops_apply_before_any_key_is_created(rig):
    state = json.loads(rig.hs_state.read_text())
    state["users"] = [u for u in state["users"] if u["name"] != "bob"]
    # Headscale 0.29.8 removes the user's pre-auth keys with the user.
    state["keys"] = [key for key in state["keys"] if key["user_id"] != 4]
    rig.hs_state.write_text(json.dumps(state))

    result = rig.run("--apply", "--yes")

    assert result.returncode != 0
    assert "bob" in result.stderr
    assert rig.mutations() == []


def test_portal_without_the_update_script_stops_apply_before_any_key_is_created(rig):
    result = rig.run("--apply", "--yes", NO_UPDATE_SCRIPT="1")

    assert result.returncode != 0
    assert "update_headscale_keys.py" in result.stderr
    assert rig.mutations() == []


def test_student_unknown_to_the_portal_database_keeps_the_old_key(rig):
    # Expiring a key the portal cannot replace would strand that student.
    with rig.engine.begin() as conn:
        conn.execute(text("DELETE FROM student_whitelist WHERE login_id = 'bob'"))

    result = rig.run("--apply", "--yes")

    assert result.returncode != 0
    assert OLD["bob"] in rig.active_keys(4)
    assert OLD["alice"] not in rig.active_keys(3)
    assert "bob" in result.stdout + result.stderr
    _assert_no_key_leaked(rig, result)


def test_unknown_student_fails_the_run_after_expiring_only_stored_logins(rig):
    # A partial rotation leaves a live old credential behind: that is not
    # success, and the operator must see it in the exit status.
    with rig.engine.begin() as conn:
        conn.execute(text("DELETE FROM student_whitelist WHERE login_id = 'bob'"))

    result = rig.run("--apply", "--yes")

    assert result.returncode != 0
    assert "headscale preauthkeys expire 3 4" in rig.calls()
    assert not [c for c in rig.calls() if c.startswith("headscale preauthkeys expire 4")]
    assert "bob" in result.stderr
    assert "--allow-partial" in result.stderr
    _assert_no_key_leaked(rig, result)


def test_allow_partial_accepts_a_student_unknown_to_the_portal_database(rig):
    with rig.engine.begin() as conn:
        conn.execute(text("DELETE FROM student_whitelist WHERE login_id = 'bob'"))

    result = rig.run("--apply", "--yes", "--allow-partial")

    assert result.returncode == 0, result.stdout + result.stderr
    assert OLD["bob"] in rig.active_keys(4)
    assert OLD["alice"] not in rig.active_keys(3)
    assert "bob" in result.stdout + result.stderr
    _assert_no_key_leaked(rig, result)


def test_portal_roster_is_readable_only_by_its_owner_and_the_app_group(rig):
    result = rig.run("--apply", "--yes")

    assert result.returncode == 0, result.stdout + result.stderr
    assert stat.S_IMODE(rig.portal_csv.stat().st_mode) == 0o640
    assert rig.portal_csv.stat().st_gid == os.getgid()
    delivery = next(c for c in rig.portal_commands() if "mv -f" in c)
    assert f'chgrp {os.getgid()} "$staged"' in delivery
    assert 'chmod 640 "$staged"' in delivery
    assert not re.search(r"chmod\s+0?644\b", delivery), delivery
    assert delivery.index("chmod 640") < delivery.index("stat -c") < delivery.index("mv -f")
    assert any(c.startswith(f"chgrp {os.getgid()} ") for c in rig.calls())


def test_backup_and_temp_names_carry_pid_and_randomness(rig):
    # Two runs in the same second must never share a temp or backup path.
    result = rig.run("--apply", "--yes")

    assert result.returncode == 0, result.stdout + result.stderr
    [backup] = [b for b in rig.backups.iterdir() if b.name.startswith("students_merged-")]
    assert re.fullmatch(r"students_merged-pre-rotation-\d{8}-\d{6}-\d+-[0-9a-f]{8}\.csv", backup.name)
    # The portal staging file is a new mktemp file in the private staging
    # directory, never a name derived from the time.
    assert f"mktemp {rig.portal}/data/.changeover/students_merged.XXXXXXXXXX" in "\n".join(
        rig.portal_commands())
    assert sorted(p.name for p in (rig.portal / "data").iterdir()) == [".changeover",
                                                                       "students_merged.csv"]
    assert list((rig.portal / "data" / ".changeover").iterdir()) == []


def test_locks_are_released_after_a_successful_rotation(rig):
    result = rig.run("--apply", "--yes")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not rig.headscale_lock.exists()
    assert not rig.portal_lock.exists()


def test_locks_are_released_after_a_failed_rotation(rig):
    result = rig.run("--apply", "--yes", FAIL_DB_UPDATE="1")

    assert result.returncode != 0
    assert not rig.headscale_lock.exists()
    assert not rig.portal_lock.exists()


def test_a_second_concurrent_rotation_refuses_while_the_first_holds_the_lock(rig, tmp_path):
    pause = tmp_path / "resume"
    first = rig.start("--apply", "--yes", HS_PAUSE=str(pause))
    try:
        deadline = time.time() + 30
        while not Path(str(pause) + ".waiting").exists():
            assert first.poll() is None, first.communicate()
            assert time.time() < deadline
            time.sleep(0.05)

        second = rig.run("--apply", "--yes")

        assert second.returncode != 0
        assert "lock" in second.stderr.lower()
        assert not [c for c in rig.calls() if " create " in c]
    finally:
        pause.touch()
        out, err = first.communicate(timeout=60)
    assert first.returncode == 0, out + err
    # The refused run left the first run's lock alone, so the first finished.
    assert not rig.headscale_lock.exists()
    assert not rig.portal_lock.exists()


@pytest.mark.parametrize("side", ["headscale", "portal"])
def test_a_held_lock_stops_apply_before_anything_changes(rig, side):
    held = rig.headscale_lock if side == "headscale" else rig.portal_lock
    rig.hold(held)

    result = rig.run("--apply", "--yes")

    assert result.returncode != 0
    assert "other-operator@elsewhere" in result.stderr
    assert rig.mutations() == []
    assert rig.portal_csv.read_bytes() == rig.portal_csv_before
    # The other run's lock stays; ours, if taken, is given back.
    assert (held / "owner").read_text().startswith("token=someone-else")
    other = rig.portal_lock if side == "headscale" else rig.headscale_lock
    assert not other.exists()


def test_a_stale_lock_is_broken_only_with_the_explicit_flag(rig):
    rig.hold(rig.headscale_lock, age_hours=7)

    refused = rig.run("--apply", "--yes")

    assert refused.returncode != 0
    assert "--break-stale-lock" in refused.stderr
    assert rig.mutations() == []
    assert rig.headscale_lock.exists()

    result = rig.run("--apply", "--yes", "--break-stale-lock")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not rig.headscale_lock.exists()
    assert OLD["alice"] not in rig.active_keys(3)


def test_break_stale_lock_never_breaks_a_fresh_lock(rig):
    rig.hold(rig.portal_lock, age_hours=1)

    result = rig.run("--apply", "--yes", "--break-stale-lock")

    assert result.returncode != 0
    assert rig.mutations() == []
    assert (rig.portal_lock / "owner").read_text().startswith("token=someone-else")


def test_a_run_whose_lock_was_taken_over_stops_before_creating_keys(rig, tmp_path):
    # Fencing: if someone breaks this run's lock mid-flight, every later step
    # sees the foreign token and refuses instead of interleaving with them.
    pause = tmp_path / "resume"
    run = rig.start("--apply", "--yes", HS_PAUSE=str(pause))
    try:
        deadline = time.time() + 30
        while not Path(str(pause) + ".waiting").exists():
            assert run.poll() is None, run.communicate()
            assert time.time() < deadline
            time.sleep(0.05)
        (rig.headscale_lock / "owner").write_text("token=usurper\nby=other-operator@elsewhere\n")
    finally:
        pause.touch()
        out, err = run.communicate(timeout=60)

    assert run.returncode != 0
    assert not [c for c in rig.calls() if " create " in c]
    assert rig.portal_csv.read_bytes() == rig.portal_csv_before
    assert (rig.headscale_lock / "owner").read_text().startswith("token=usurper")
    assert not rig.portal_lock.exists()


def test_dry_run_takes_no_lock_and_ignores_one(rig):
    rig.hold(rig.headscale_lock)

    result = rig.run()

    assert result.returncode == 0, result.stderr
    assert not rig.portal_lock.exists()
    assert (rig.headscale_lock / "owner").read_text().startswith("token=someone-else")


# Catches the rotation leaving the Headscale host's key file on the old keys:
# the term changeover reads that file, so after a rotation it rebuilt both
# rosters and reseeded the portal with keys the rotation had expired.
def test_apply_puts_the_new_keys_in_the_headscale_key_file_too(rig):
    result = rig.run("--apply", "--yes", "--only", "alice")

    assert result.returncode == 0, result.stdout + result.stderr
    new_alice = rig.csv_keys(rig.local_csv)["alice"]
    assert rig.key_file.read_text() == (f"alice,alice@example.edu,{new_alice}\n"
                                        f"bob,bob@example.edu,{OLD['bob']}\n"
                                        f"staffer,staffer@example.edu,{OLD['staffer']}\n"
                                        f"infra,infra@example.edu,{OLD['infra']}\n")
    assert stat.S_IMODE(rig.key_file.stat().st_mode) == 0o600
    assert sorted(p.name for p in rig.headscale_dir.iterdir()) == ["students_with_keys.csv", "students_with_keys.ids"]
    index = rig.headscale_dir / "students_with_keys.ids"
    [created] = [row["id"] for row in rig.hs_keys() if row["key"] == new_alice]
    assert json.loads(index.read_text()) == {hashlib.sha256(new_alice.encode()).hexdigest(): [3, created, "1:0"]}
    assert stat.S_IMODE(index.stat().st_mode) == 0o600
    [backup] = [b for b in rig.backups.iterdir() if b.name.startswith("headscale-keys-")]
    assert backup.read_bytes() == rig.key_file_before
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    _assert_no_key_leaked(rig, result)


# Catches a failed key creation relaying Headscale's raw output, which can
# carry the key it just created.
def test_a_key_creation_failure_never_prints_headscale_output(rig):
    result = rig.run("--apply", "--yes", CREATE_GARBAGE="1")

    assert result.returncode != 0
    assert "creating a key for alice failed" in result.stderr
    assert "output is not shown" in result.stderr
    _assert_no_key_leaked(rig, result)
    assert rig.key_file.read_bytes() == rig.key_file_before
    assert rig.portal_csv.read_bytes() == rig.portal_csv_before


# Catches a failed expiry being reported through Headscale's error text
# (which quotes the key) instead of by the key's ID.
def test_a_failed_expiry_is_reported_by_key_id(rig):
    result = rig.run("--apply", "--yes", EXPIRE_FAIL="1")

    assert result.returncode != 0
    assert "expiring old keys failed for: alice (key ID 4" in result.stderr
    assert "bob (key ID 5" in result.stderr
    for value in rig.all_key_values():
        assert value[-12:] not in result.stdout + result.stderr


# Catches key-bearing staging files an interrupted run left surviving the
# next run, on the workstation and on both hosts.
def test_apply_removes_staging_files_an_interrupted_run_left(rig):
    stale = [rig.repo / "data" / ".students_merged-abc123.tmp",
             rig.portal / "data" / ".students_merged-rotation-20991231-000000-1-abcdef01.tmp",
             rig.headscale_dir / ".students_with_keys.Ab3dE5gH7j"]
    (rig.portal / "data" / ".changeover").mkdir(mode=0o700)
    stale.append(rig.portal / "data" / ".changeover" / "students_merged.Ab3dE5gH7j")
    for path in stale:
        path.write_text("stale copy with keys\n")

    result = rig.run("--apply", "--yes")

    assert result.returncode == 0, result.stdout + result.stderr
    assert [path for path in stale if path.exists()] == []
    assert "removed 4 staging file(s)" in result.stdout


# Catches a roster delivered with a group other than PORTAL_ROSTER_GID because
# chgrp "succeeded" without giving the file that group.
def test_a_roster_without_the_configured_group_is_not_delivered(rig):
    other = os.getgid() + 4242
    result = rig.run("--apply", "--yes", PORTAL_ROSTER_GID=str(other))

    assert result.returncode != 0
    assert f"not {os.getuid()} {other} 640" in result.stderr
    assert rig.portal_csv.read_bytes() == rig.portal_csv_before
    assert not [c for c in rig.calls() if " expire " in c]
    assert list((rig.portal / "data" / ".changeover").iterdir()) == []


# Stands in for `mv` and `rm`: the first time one is given RACE_LOCK, another
# run breaks that stale lock and takes it just before the command runs.
FAKE_RACING_TOOL = r'''
import os, shutil, sys
lock = os.environ.get("RACE_LOCK", "")
real = "/bin/" + os.path.basename(sys.argv[0])
args = sys.argv[1:]
if lock and not os.path.exists(lock + ".raced") and lock in [a.rstrip("/") for a in args]:
    shutil.rmtree(lock)
    os.mkdir(lock)
    with open(os.path.join(lock, "owner"), "w") as handle:
        handle.write("token=racer\nby=racing-operator\n")
    open(lock + ".raced", "w").close()
os.execv(real, [real] + args)
'''


# Catches --break-stale-lock removing a lock another run took in the moment
# between seeing the stale lock and breaking it.
def test_breaking_a_stale_lock_never_removes_a_lock_another_run_just_took(rig):
    rig.hold(rig.headscale_lock, age_hours=7)
    _tool(rig.bin, "mv", FAKE_RACING_TOOL)
    _tool(rig.bin, "rm", FAKE_RACING_TOOL)

    result = rig.run("--apply", "--yes", "--break-stale-lock", RACE_LOCK=str(rig.headscale_lock))

    assert result.returncode != 0
    assert (rig.headscale_lock / "owner").read_text().startswith("token=racer")
    assert rig.mutations() == []
    assert rig.portal_csv.read_bytes() == rig.portal_csv_before
