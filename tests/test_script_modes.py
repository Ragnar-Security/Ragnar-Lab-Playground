"""Every script the docs or other scripts run directly is committed executable.

The release bundle copies the git mode (scripts/build_release_bundle.py), so
a script committed 100644 fails with "Permission denied" when an operator
runs `scripts/<name>.sh` as the docs say, and `test -x` on it fails. Without
git the test fails rather than skipping: it would have checked nothing.
"""

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# A command that runs a repository file directly: optional sudo and VAR=value
# prefixes, then the path, never after `bash`, `sh`, `python3` or `source`.
DIRECT = re.compile(
    r"^(?:sudo\s+(?:-\S+\s+)*)?(?:[A-Z_][A-Z0-9_]*=\S*\s+)*(?:\./)?"
    r"((?:[\w-]+/)*[\w.-]+\.(?:sh|py))(?=\s|$)")
# What separates the commands of one line: a pipe, a list or a sequence.
SEPARATOR = re.compile(r"\|\|?|&&|;")
# `test -x '$VAR'` on a helper whose default is `VAR="${VAR:-./name}"`.
TEST_X = re.compile(r"""test -x '\$(\w+)'""")


def _modes():
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-s", "-z"],
                         check=True, capture_output=True).stdout
    modes = {}
    for entry in out.split(b"\0"):
        if entry:
            meta, path = entry.decode().split("\t", 1)
            modes[path] = meta.split()[0]
    return modes


def _commands(path, text):
    """(text, inline) for what may be a command: every line of a shell
    script; fenced lines and inline code spans of a Markdown file."""
    if path.endswith(".sh"):
        return [(line.strip().lstrip("#").strip(), False) for line in text.splitlines()]
    commands, fenced = [], False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            fenced = not fenced
            continue
        # A comment in a fenced block is prose, not a command.
        if fenced and not line.strip().startswith("#"):
            commands.append((line.strip(), False))
        commands += [(span, True) for span in re.findall(r"`([^`]+)`", line)]
    return commands


def _segments(command):
    """Each command of a line: `a | b`, `a && b` and `a; b` run both."""
    return [segment.strip() for segment in SEPARATOR.split(command) if segment.strip()]


def _directly_run(modes):
    """{script: where it is run directly}, among the files git tracks."""
    run = {}
    for path in modes:
        if not path.endswith((".md", ".sh")):
            continue
        text = (ROOT / path).read_text(encoding="utf-8", errors="replace")
        for command, inline in _commands(path, text):
            for segment in _segments(command):
                match = DIRECT.match(segment)
                if not match:
                    continue
                target = match.group(1)
                # Prose names Python files in inline code (`scripts/init_db.py`
                # reads...), and file-tree listings name the root modules
                # (`run_prod.py  # ...`); only a fenced or script line runs a
                # script under a directory.
                if target.endswith(".py") and (inline or "/" not in target):
                    continue
                if target in modes:
                    run.setdefault(target, set()).add(path)
        if path.endswith(".sh"):
            for variable in TEST_X.findall(text):
                default = re.search(rf'{variable}="\$\{{{variable}:-\./([\w.-]+)\}}"', text)
                if default:
                    helper = f"{Path(path).parent.as_posix()}/{default.group(1)}"
                    if helper in modes:
                        run.setdefault(helper, set()).add(f"{path} (test -x)")
    return run


# The live credential files, and every temporary, partial or restore file the
# roster tools leave on an interrupted run (data/.changeover/ staging, the
# merge tool's and converter's rename sources, the Headscale helper's
# staging file, the rollback's staging file, an older rollback's .restoring
# file and an older run's .tmp copy).
CREDENTIAL_FILES = ("data/students_merged.csv", "students_with_keys.csv",
                    "headscale/students_with_keys.csv", "data/canvas-export.csv",
                    "data/.changeover/students_merged.Ab3dE5gH7j",
                    "data/.changeover/.probe.Ab3dE5gH7j",
                    "data/.students_merged-k2j3h4.tmp", ".roster-k2j3h4.tmp",
                    ".students_with_keys.Ab3dE5gH7j", "data/.undo.Ab3dE5gH7j",
                    "data/students_merged.csv.restoring",
                    "data/students_merged.csv.20261212-170000.tmp")
# An instruction to put a file in git: commit, push or force-add it.
TO_GIT = re.compile(r"\b(?:commit|push|git add -f|force-add)\b", re.IGNORECASE)
CREDENTIAL_WORDS = re.compile(
    r"credential|students_merged|students_with_keys|roster|key file|pre-auth key|canvas export",
    re.IGNORECASE)
# "Commit only their neutral example files" names the live files only to
# exclude them.
REFUSAL = re.compile(r"\b(?:never|not|untracked|must remain|example files)\b", re.IGNORECASE)


# Catches a script or doc telling the operator to commit or push a roster or
# key file: the repository is public, and those files hold live VPN keys.
def test_nothing_tells_the_operator_to_commit_a_credential_file():
    offending = []
    for path in _modes():
        if not path.endswith((".md", ".sh", ".py")) or path.startswith("tests/"):
            continue
        text = (ROOT / path).read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), 1):
            if TO_GIT.search(line) and CREDENTIAL_WORDS.search(line) and not REFUSAL.search(line):
                offending.append(f"{path}:{number}: {line.strip()}")
    assert offending == []
    script = (ROOT / "scripts" / "term_changeover.sh").read_text()
    assert "Commit and push" not in script
    assert "Keep it untracked" in script


def _ignored(root):
    result = subprocess.run(["git", "-C", str(root), "check-ignore", "--no-index", *CREDENTIAL_FILES],
                            capture_output=True, text=True)
    return sorted(result.stdout.split())


# Catches a credential file, or a temporary copy of one an interrupted run
# left, that `git add -A` would stage, in the main checkout or a linked
# worktree, and one already tracked, which an ignore rule cannot hide.
def test_credential_files_are_ignored_and_none_is_tracked(tmp_path):
    assert _ignored(ROOT) == sorted(CREDENTIAL_FILES)
    worktree = tmp_path / "linked"
    subprocess.run(["git", "-C", str(ROOT), "worktree", "add", "-q", "--detach", str(worktree), "HEAD"],
                   check=True, capture_output=True)
    try:
        # A linked worktree has the committed .gitignore: give it this one.
        (worktree / ".gitignore").write_bytes((ROOT / ".gitignore").read_bytes())
        assert _ignored(worktree) == sorted(CREDENTIAL_FILES)
    finally:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "remove", "--force", str(worktree)],
                       capture_output=True)
    tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], check=True,
                             capture_output=True).stdout.decode().split("\0")
    credential = re.compile(r"(?:^|/)(?:[^/]+\.csv|students_with_keys[^/]*|\.students_merged[^/]*"
                            r"|\.roster-[^/]*|\.undo\.[^/]*|[^/]+\.restoring)$|^data/\.changeover/")
    assert [path for path in tracked if credential.search(path)
            and not path.startswith("tests/")] == []


def _under_umask_002(*command, **kwargs):
    return subprocess.run(["bash", "-c", 'umask 002 && exec "$@"', "umask", *command],
                          capture_output=True, encoding='utf-8', timeout=60, **kwargs)


# Catches the roster converter writing student records readable by other
# accounts, including over a file an older run left world-readable.
def test_the_roster_converter_writes_owner_only(tmp_path):
    (tmp_path / "students.yml").write_text('- "100000001"\n- "100000002"\n')
    (tmp_path / "canvas.csv").write_text(
        "Student,SIS User ID,SIS Login ID\nA,100000001,alice\nB,100000002,bob\n")
    out = tmp_path / "roster.csv"
    out.write_text("old\n")
    out.chmod(0o664)
    result = _under_umask_002(sys.executable, "-X", "utf8", str(ROOT / "scripts" / "convert_canvas_roster.py"),
                              str(tmp_path / "students.yml"), str(out),
                              "--canvas", str(tmp_path / "canvas.csv"))
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert "alice" in out.read_text()


# `docker compose exec -T headscale headscale ...` for the Headscale helper.
# Each call is logged to DOCKER_LOG; KEY_FAIL names a login whose key fails.
# Pre-auth keys live in the JSON list HS_KEYS ({id, user, key, expired}).
HEADSCALE_DOCKER_STUB = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[6:]  # after: compose exec -T headscale headscale
with open(os.environ["DOCKER_LOG"], "a") as log:
    log.write(" ".join(args) + "\\n")
state = os.environ["HS_KEYS"]
keys = json.load(open(state)) if os.path.exists(state) else []
def save():
    json.dump(keys, open(state, "w"))
ids = {"alice": 11, "bob": 12, "carol": 13}
fixture = json.load(open(os.environ["HS_FIXTURE"]))
if args == ["version"]:
    print("headscale version v" + os.environ.get("HS_VERSION", "0.29.8"))
    print("commit: example")
elif args[:2] == ["users", "list"]:
    users = [{"id": 1, "name": "keep-user"}, {"id": 2, "name": "olduser"}]
    if os.environ.get("WITH_TAGGED_USER"):
        users.append({"id": 2147455555, "name": "tagged-devices"})
    if os.environ.get("WITH_STUDENTS"):
        users += [dict(row, id=ids[login], name=login)
                  for row, login in zip(fixture["users"], ("alice", "bob"))]
    print(json.dumps(users))
elif args[:2] == ["nodes", "list"]:
    print(json.dumps(fixture["nodes"] if os.environ.get("WITH_TAGGED") else []))
elif args[:2] == ["users", "destroy"] and os.environ.get("DESTROY_FAIL"):
    sys.exit(1)
elif args[:2] == ["users", "create"]:
    print(json.dumps({"id": ids[args[2]], "name": args[2]}))
elif args[:2] == ["preauthkeys", "create"]:
    uid = int(args[args.index("--user") + 1])
    if ids.get(os.environ.get("KEY_FAIL", "")) == uid:
        sys.exit(1)
    key = {"id": 100 + len(keys), "user": uid, "key": f"key-{uid}", "expired": False}
    keys.append(key)
    save()
    if ids.get(os.environ.get("NO_REPLY", "")) == uid:
        # Headscale made the key; the reply never arrived whole.
        sys.exit(255)
    print(json.dumps(dict(fixture["create"], id=key["id"], key=key["key"],
                          user={"id": 12 if os.environ.get("CREATE_WRONG_OWNER") else uid})))
elif args[:2] == ["preauthkeys", "list"]:
    if args != ["preauthkeys", "list", "-o", "json"]:
        sys.exit(1)
    print(json.dumps([dict(fixture["list"][0], id=k["id"], user={"id": k["user"]},
                           created_at=k.get("created_at", fixture["list"][0]["created_at"]),
                           expiration={"seconds": 1 if k["expired"] else 4102444800})
                      for k in keys] or None))
    if os.environ.get("STEAL_LOCK_ON_LIST"):
        with open(".rotate.lock/owner", "w") as handle:
            handle.write("token=another-run\\n")
elif args[:2] == ["preauthkeys", "expire"]:
    if args[2:3] != ["--id"]:
        sys.exit(1)
    if not os.environ.get("EXPIRE_NO_EFFECT"):
        for k in keys:
            if str(k["id"]) == args[3]:
                k["expired"] = True
        save()
"""
# The jq filters headscale_term_changeover.sh runs, on JSON from the stub above.
JQ_STUB = """#!/usr/bin/env python3
import json, sys
args, values, flags = sys.argv[1:], {}, set()
while args and args[0].startswith("-"):
    option = args.pop(0)
    if option in ("--arg", "--argjson"):
        name, value = args.pop(0), args.pop(0)
        values[name] = value if option == "--arg" else json.loads(value)
    else:
        flags.add(option)
program, text = args[0], sys.stdin.read()
if "-R" in flags:
    out = [json.dumps(line) for line in text.splitlines()]
elif "-s" in flags:
    out = [json.dumps([json.loads(line) for line in text.splitlines() if line])]
else:
    data = json.loads(text)
    if program == "length":
        out = [str(len(data))]
    elif program == ".id":
        out = [str(data["id"])]
    elif "inside($keep)" in program:
        out = [f"{u['id']}|{u['name']}" for u in data if u["name"] != values["n"]
               and u["name"] not in values["keep"] and u["name"] not in values["staff"]]
    elif ".user.name==$u" in program:
        out = [str(n["id"]) for n in data if n["user"]["name"] == values["u"]]
    else:
        out = [str(u["id"]) for u in data if u["name"] == values["n"]]
print("\\n".join(out))
"""


ROSTER = "Student,SIS User ID,SIS Login ID\nA,100000001,alice\nB,100000002,bob\n"


def _helper(tmp_path, *, key_fail="", writable=True, roster_text=ROSTER, args=("--apply",),
            keys_state=None, journal=None, no_reply="", key_file="olduser,olduser@example.edu,old-key\n",
            prepare=None, key_index=None, **extra_env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("docker", HEADSCALE_DOCKER_STUB), ("jq", JQ_STUB)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    work = tmp_path / "headscale"
    work.mkdir()
    if prepare is not None:
        prepare(work)
    hs_keys = tmp_path / "hs-keys.json"
    if keys_state is not None:
        hs_keys.write_text(json.dumps(keys_state))
    if journal is not None:
        (work / ".changeover-key-journal").write_text(journal)
    roster = tmp_path / "roster.csv"
    roster.write_text(roster_text)
    keys = work / "students_with_keys.csv"
    keys.write_text(key_file)
    keys.chmod(0o664)
    if key_index is not None:
        index = work / "students_with_keys.ids"
        index.write_text(json.dumps({hashlib.sha256(value.encode()).hexdigest():
                                     [*ids, "1797428155:973764611"] if len(ids) == 2 else ids
                                     for value, ids in key_index.items()}))
        index.chmod(0o600)
    # Another name for the same inode: what an account sharing the old,
    # group-writable file would still see after the run.
    other = tmp_path / "other-view.csv"
    os.link(keys, other)
    if not writable:
        work.chmod(0o555)
    log = tmp_path / "docker.log"
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", HEADSCALE_KEEP_USER="keep-user",
               HEADSCALE_STAFF="staff-one", EMAIL_DOMAIN="example.edu", KEY_DAYS="45d",
               DOCKER_LOG=str(log), KEY_FAIL=key_fail, HS_KEYS=str(hs_keys), NO_REPLY=no_reply,
               HS_FIXTURE=str(ROOT / "tests" / "fixtures" / "headscale_0298.json"),
               **extra_env)
    try:
        result = _under_umask_002("bash", str(ROOT / "scripts" / "headscale_term_changeover.sh"),
                                  str(roster), *args, cwd=work, env=env)
    finally:
        work.chmod(0o755)
    calls = log.read_text().splitlines() if log.exists() else []
    return result, keys, other, calls, work


def _hs_keys(tmp_path):
    path = tmp_path / "hs-keys.json"
    return json.loads(path.read_text()) if path.exists() else []


# Catches the Headscale helper writing keys into the live file in place: a
# group-writable file another account shares kept its mode and received the
# new keys, and the umask decided the mode of a new one.
@pytest.mark.parametrize("version", ["0.27.1", "0.29.7", "0.30.0"])
def test_headscale_helper_refuses_unsupported_versions(tmp_path, version):
    result, keys, _, calls, work = _helper(tmp_path, HS_VERSION=version)
    assert result.returncode != 0
    assert "0.29.8" in result.stderr
    assert calls == ["version"]
    assert not (work / ".rotate.lock").exists()
    assert keys.read_text() == "olduser,olduser@example.edu,old-key\n"


@pytest.mark.parametrize("version", ["0.29.8+dirty", "0.29.10"])
def test_headscale_helper_accepts_later_patch_with_version_details(tmp_path, version):
    result, _, _, _, _ = _helper(tmp_path, HS_VERSION=version, args=())
    assert result.returncode == 0, result.stderr
    assert "DRY RUN" in result.stdout


def test_headscale_helper_refuses_a_replacement_whose_id_was_reused(tmp_path):
    keys = [{"id": 70, "user": 2, "key": "superseded-key", "expired": False},
            {"id": 71, "user": 2, "key": "unrelated-key", "expired": False,
             "created_at": {"seconds": 1797428158}}]
    result, _, _, calls, _ = _helper(
        tmp_path, keys_state=keys, key_index={"old-key": [2, 71]},
        args=("--retire",), roster_text="2 70\n")
    assert result.returncode != 0
    assert "no verified live replacement" in result.stderr
    assert not any(call.startswith("preauthkeys expire") for call in calls)


def test_headscale_helper_reports_lock_loss_with_exit_75(tmp_path):
    keys = [{"id": 70, "user": 2, "key": "superseded-key", "expired": False},
            {"id": 71, "user": 2, "key": "old-key", "expired": False}]
    result, _, _, calls, work = _helper(
        tmp_path, keys_state=keys, key_index={"old-key": [2, 71]},
        args=("--retire",), roster_text="2 70\n", STEAL_LOCK_ON_LIST="1")
    assert result.returncode == 75
    assert not any(call.startswith("preauthkeys expire") for call in calls)
    assert (work / ".rotate.lock" / "owner").read_text() == "token=another-run\n"


def test_headscale_helper_accounts_for_tagged_node_by_id(tmp_path):
    result, _, _, calls, _ = _helper(tmp_path, WITH_TAGGED="1", WITH_TAGGED_USER="1",
                                     args=("--apply", "--verbose"))
    assert result.returncode == 0, result.stderr
    assert "tagged infrastructure node IDs: 3" in result.stdout
    assert not any(call.startswith("nodes delete --identifier 3 ") for call in calls)
    assert "users destroy --identifier 2147455555 --force" not in calls


def test_the_headscale_helper_replaces_the_key_file_owner_only(tmp_path):
    result, keys, other, _, work = _helper(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert keys.read_text() == ("alice,alice@example.edu,key-11\n"
                                "bob,bob@example.edu,key-12\n")
    assert stat.S_IMODE(keys.stat().st_mode) == 0o600
    assert other.read_text() == "olduser,olduser@example.edu,old-key\n"
    assert sorted(p.name for p in work.iterdir()) == ["students_with_keys.csv", "students_with_keys.ids"]
    index = work / "students_with_keys.ids"
    assert stat.S_IMODE(index.stat().st_mode) == 0o600
    assert json.loads(index.read_text()) == {
        hashlib.sha256(b"key-11").hexdigest(): [11, 100, "1797428155:973764611"],
        hashlib.sha256(b"key-12").hexdigest(): [12, 101, "1797428155:973764611"],
    }


# Catches a partial key file replacing the live one when a key cannot be
# made, and the keys made before the failure staying live with nobody
# holding them.
def test_the_headscale_helper_stops_on_a_key_failure_and_keeps_the_live_file(tmp_path):
    result, keys, _, calls, work = _helper(tmp_path, key_fail="bob")
    assert result.returncode != 0
    assert "roster entry 2" in result.stderr
    assert "bob" not in result.stdout + result.stderr
    assert keys.read_text() == "olduser,olduser@example.edu,old-key\n"
    assert sorted(p.name for p in work.iterdir()) == ["students_with_keys.csv"]
    assert [(k["user"], k["expired"]) for k in _hs_keys(tmp_path)] == [(11, True)]
    assert "The keys this run created were expired." in result.stderr


# Catches a rerun after a run that died mid-issuance leaving that run's keys
# live: the journal names them by ID, and they are expired before any new key.
def test_the_headscale_helper_expires_an_earlier_runs_undelivered_keys_first(tmp_path):
    abandoned = [{"id": 89, "user": 11, "key": "before-11", "expired": False},
                 {"id": 90, "user": 11, "key": "abandoned-11", "expired": False},
                 {"id": 91, "user": 12, "key": "old-key", "expired": False}]
    # The dead run recorded user 11 with key 89 and user 12 with none, then
    # asked for a key each; it never learned key 90's ID.
    result, keys, _, calls, work = _helper(
        tmp_path, keys_state=abandoned, journal="11 89\n12 -\n", key_index={"old-key": [12, 91]},
        key_file="bob,bob@example.edu,old-key\n", WITH_STUDENTS="1")
    assert result.returncode == 0, result.stdout + result.stderr
    state = {k["id"]: k for k in _hs_keys(tmp_path)}
    assert state[90]["expired"] is True
    assert state[89]["expired"] is False
    # A journaled key the live key file holds was delivered: it stays.
    assert state[91]["expired"] is False
    first_create = next(i for i, call in enumerate(calls) if call.startswith("preauthkeys create"))
    assert calls.index("preauthkeys expire --id 90") < first_create
    assert sorted(p.name for p in work.iterdir()) == ["students_with_keys.csv", "students_with_keys.ids"]


# Catches a protected login on the roster being issued a student key.
@pytest.mark.parametrize("login", ["keep-user", "Staff-One"])
def test_the_headscale_helper_refuses_a_protected_login_on_the_roster(tmp_path, login):
    result, keys, _, calls, _ = _helper(
        tmp_path, roster_text=ROSTER + f"C,100000003,{login}\n")
    assert result.returncode != 0
    assert "protected login" in result.stderr and "nothing was changed" in result.stderr
    assert not [call for call in calls if not call.startswith(("users list", "version"))]
    assert keys.read_text() == "olduser,olduser@example.edu,old-key\n"


# Catches the helper reading students the merge tool drops: a row without a
# SIS User ID was a student to the helper (it got a user and a key) and not
# to the portal roster.
def test_the_headscale_helper_drops_a_row_without_a_sis_user_id_as_the_merge_tool_does(tmp_path):
    result, _, _, _, _ = _helper(tmp_path, roster_text=ROSTER + "C,,carol\n", args=())
    assert result.returncode == 0, result.stdout + result.stderr
    assert "roster: 2 students (1 row(s) without a SIS User ID dropped)" in result.stdout
    assert "carol" not in result.stdout


# Catches the helper's output naming students; --verbose names them.
def test_the_headscale_helper_names_logins_only_with_verbose(tmp_path):
    (tmp_path / "quiet").mkdir()
    (tmp_path / "loud").mkdir()
    quiet = _helper(tmp_path / "quiet", args=())[0]
    loud = _helper(tmp_path / "loud", args=("--verbose",))[0]
    assert quiet.returncode == 0 and loud.returncode == 0, quiet.stderr + loud.stderr
    assert "alice" not in quiet.stdout and "olduser" not in quiet.stdout
    assert "alice" in loud.stdout and "olduser" in loud.stdout


# Catches --retire expiring a key the live key file still holds.
def test_headscale_helper_checks_expiry_before_reporting_retirement(tmp_path):
    state = [{"id": 70, "user": 2, "key": "superseded-key", "expired": False},
             {"id": 71, "user": 2, "key": "old-key", "expired": False}]
    result, _, _, _, _ = _helper(
        tmp_path, keys_state=state, roster_text="2 70\n", args=("--retire",),
        EXPIRE_NO_EFFECT="1", key_index={"old-key": [2, 71]})
    assert result.returncode != 0
    assert "FAILED to expire key ID(s): 70" in result.stderr
    assert "expired 0 key(s)" in result.stdout
    assert {row["id"]: row["expired"] for row in _hs_keys(tmp_path)} == {70: False, 71: False}


def test_headscale_helper_keeps_journal_when_expiry_did_not_take_effect(tmp_path):
    state = [{"id": 89, "user": 11, "key": "baseline-key", "expired": False},
             {"id": 90, "user": 11, "key": "undelivered-key", "expired": False}]
    result, _, _, calls, work = _helper(
        tmp_path, keys_state=state, journal="11 89\n", EXPIRE_NO_EFFECT="1")
    assert result.returncode != 0
    assert "key ID 90" in result.stderr
    assert not any(call.startswith("preauthkeys create ") for call in calls)
    assert (work / ".changeover-key-journal").read_text() == "11 89\n"


def test_the_headscale_helper_retires_listed_keys_but_never_a_live_one(tmp_path):
    state = [{"id": 70, "user": 2, "key": "retired-key", "expired": False},
             {"id": 71, "user": 2, "key": "old-key", "expired": False}]
    ids = tmp_path / "retire.txt"
    ids.write_text("2 70\n2 71\n")
    result, keys, _, _, _ = _helper(tmp_path, keys_state=state, roster_text=ids.read_text(),
                                    args=("--retire",), key_index={"old-key": [2, 71]})
    assert result.returncode == 0, result.stdout + result.stderr
    assert {k["id"]: k["expired"] for k in _hs_keys(tmp_path)} == {70: True, 71: False}
    assert "expired 1 key(s)" in result.stdout and "1 left active" in result.stdout
    assert "retired-key" not in result.stdout + result.stderr


# Catches a key Headscale created but whose reply never reached the helper
# staying live and unrecorded: it is found by comparing the user's keys with
# the ones journaled before the request, and expired.
def test_the_headscale_helper_expires_a_key_whose_creation_reply_was_lost(tmp_path):
    result, keys, _, _, work = _helper(tmp_path, no_reply="bob")
    assert result.returncode != 0
    assert keys.read_text() == "olduser,olduser@example.edu,old-key\n"
    assert [(k["user"], k["expired"]) for k in _hs_keys(tmp_path)] == [(11, True), (12, True)]
    assert "The keys this run created were expired." in result.stderr
    assert sorted(p.name for p in work.iterdir()) == ["students_with_keys.csv"]


# Catches the helper changing Headscale while another run holds the roster
# lock, or under a lock that is not the one it was given.
@pytest.mark.parametrize("token", [None, "this-run"])
def test_the_headscale_helper_changes_nothing_without_the_roster_lock(tmp_path, token):
    def held(work):
        (work / ".rotate.lock").mkdir()
        (work / ".rotate.lock" / "owner").write_text("token=someone-else\n")
    extra = {} if token is None else {"ROSTER_LOCK_TOKEN": token}
    result, keys, _, calls, work = _helper(tmp_path, prepare=held, **extra)
    assert result.returncode != 0
    assert ".rotate.lock" in result.stderr and "nothing was changed" in result.stderr
    assert not [call for call in calls if call.startswith(("users destroy", "nodes delete",
                                                            "users create", "preauthkeys"))]
    assert (work / ".rotate.lock" / "owner").read_text() == "token=someone-else\n"


# Catches a key being retired before its user's replacement works: here the
# key file's key for user 2 has expired.
def test_the_headscale_helper_retires_no_key_without_a_live_replacement(tmp_path):
    state = [{"id": 70, "user": 2, "key": "retired-key", "expired": False},
             {"id": 71, "user": 2, "key": "old-key", "expired": True}]
    result, _, _, _, _ = _helper(tmp_path, keys_state=state, roster_text="2 70\n", args=("--retire",),
                                 key_index={"old-key": [2, 71]})
    assert result.returncode != 0
    assert "FAILED to expire key ID(s): 70" in result.stderr
    assert {k["id"]: k["expired"] for k in _hs_keys(tmp_path)} == {70: False, 71: True}


# Catches a live key file that cannot be read being taken as "no live keys",
# which let every key it holds be expired.
def test_the_headscale_helper_stops_when_the_live_key_file_cannot_be_read(tmp_path):
    state = [{"id": 70, "user": 2, "key": "retired-key", "expired": False},
             {"id": 71, "user": 2, "key": "old-key", "expired": False}]
    result, _, _, _, _ = _helper(tmp_path, keys_state=state, roster_text="2 70\n2 71\n",
                                 args=("--retire",), key_file="olduser,old-key\n")
    assert result.returncode != 0
    assert "cannot read" in result.stderr and "students_with_keys.csv" in result.stderr
    assert {k["id"]: k["expired"] for k in _hs_keys(tmp_path)} == {70: False, 71: False}


# A failed removal must not leave a departing user's keys usable.
def test_headscale_helper_expires_departing_keys_before_attempting_to_remove_user(tmp_path):
    state = [{"id": 80, "user": 2, "key": "old-key", "expired": False},
             {"id": 81, "user": 2, "key": "other-old-key", "expired": False},
             {"id": 82, "user": 12, "key": "continuing-key", "expired": False}]
    result, keys, _, calls, _ = _helper(tmp_path, keys_state=state, DESTROY_FAIL="1")
    assert result.returncode != 0
    assert "FAILED to remove user id 2" in result.stderr
    assert keys.read_text() == "olduser,olduser@example.edu,old-key\n"
    assert {row["id"]: row["expired"] for row in _hs_keys(tmp_path)} == {
        80: True, 81: True, 82: False,
    }
    removal = calls.index("users destroy --identifier 2 --force")
    assert calls.index("preauthkeys expire --id 80") < removal
    assert calls.index("preauthkeys expire --id 81") < removal
    assert "preauthkeys list -o json" in calls[calls.index("preauthkeys expire --id 81") + 1:removal]
    assert not any(call.startswith("preauthkeys create ") for call in calls)


def test_headscale_helper_rejects_a_create_reply_from_another_user(tmp_path):
    result, keys, _, _, _ = _helper(tmp_path, CREATE_WRONG_OWNER="1")
    assert result.returncode != 0
    assert "could not read the new pre-auth key" in result.stderr
    assert keys.read_text() == "olduser,olduser@example.edu,old-key\n"
    assert [(row["user"], row["expired"]) for row in _hs_keys(tmp_path)] == [(11, True)]


@pytest.mark.parametrize("changed", [False, True])
def test_headscale_helper_reconciles_only_if_delivery_is_known(tmp_path, changed):
    contents = "alice,alice@example.edu,legacy-key\n"
    digest = hashlib.sha256((contents + ("changed" if changed else "")).encode()).hexdigest()
    state = [{"id": 89, "user": 11, "key": "legacy-key", "expired": False},
             {"id": 90, "user": 11, "key": "possibly-delivered", "expired": False}]
    result, _, _, calls, work = _helper(
        tmp_path, WITH_STUDENTS="1", keys_state=state, key_file=contents,
        journal=f"version=2 {digest}\n11 89@1797428155:973764611\n")
    assert (result.returncode != 0) == changed
    assert ("preauthkeys expire --id 90" in calls) != changed
    assert (work / ".changeover-key-journal").exists() == changed
    if changed:
        assert "cannot verify whether the key was delivered" in result.stderr


def test_headscale_helper_keeps_reused_ids_out_of_journal_cleanup(tmp_path):
    state = [{"id": 89, "user": 11, "key": "old-baseline", "expired": False},
             {"id": 90, "user": 11, "key": "reused-id", "expired": False}]
    key_file = "alice,alice@example.edu,old-baseline\n"
    digest = hashlib.sha256(key_file.encode()).hexdigest()
    result, _, _, calls, _ = _helper(
        tmp_path, WITH_STUDENTS="1", keys_state=state, key_file=key_file,
        journal=f"version=2 {digest}\n11 89@1797428155:973764611\nissued 11 90 1:0\n")
    assert result.returncode != 0
    assert "key ID 90: creation time changed" in result.stderr
    assert "preauthkeys expire --id 90" not in calls


def test_headscale_helper_publishes_the_index_before_replacing_the_csv(tmp_path):
    def fail_replacement(work):
        mv = tmp_path / "bin" / "mv"
        mv.write_text('#!/bin/bash\n[[ "${*: -1}" != students_with_keys.csv ]] || exit 1\nexec /bin/mv "$@"\n')
        mv.chmod(0o755)

    result, keys, _, _, work = _helper(tmp_path, prepare=fail_replacement)
    assert result.returncode != 0
    assert "could not move the new key file into place" in result.stderr
    assert keys.read_text() == "olduser,olduser@example.edu,old-key\n"
    index = work / "students_with_keys.ids"
    assert json.loads(index.read_text())[hashlib.sha256(b"key-11").hexdigest()] == [
        11, 100, "1797428155:973764611",
    ]
    assert all(row["expired"] for row in _hs_keys(tmp_path))


def test_headscale_helper_does_not_trust_a_missing_index_key_during_recovery(tmp_path):
    state = [{"id": 89, "user": 11, "key": "before", "expired": False},
             {"id": 90, "user": 11, "key": "possibly-delivered", "expired": False}]
    result, _, _, calls, work = _helper(
        tmp_path, WITH_STUDENTS="1", keys_state=state, key_file="alice,alice@example.edu,old-key\n",
        journal="11 89\n", key_index={"old-key": [11, 99]})
    assert result.returncode != 0
    assert "cannot verify whether the key was delivered" in result.stderr
    assert "preauthkeys expire --id 90" not in calls
    assert (work / ".changeover-key-journal").is_file()


# Catches the helper removing last term's users before it knows it can write
# the new key file.
@pytest.mark.parametrize("wrong_index", [None, [11, 91]])
def test_headscale_helper_reissues_only_the_unverified_users_key(tmp_path, wrong_index):
    state = [{"id": 90, "user": 11, "key": "previous-a", "expired": False},
             {"id": 91, "user": 12, "key": "previous-b", "expired": False}]
    index = {"previous-b": [12, 91]}
    if wrong_index is not None:
        index["previous-a"] = wrong_index
    result, keys, _, calls, _ = _helper(
        tmp_path, keys_state=state, WITH_STUDENTS="1", args=("--apply", "--keep-verified"),
        key_file="alice,alice@example.edu,previous-a\nbob,bob@example.edu,previous-b\n",
        key_index=index)
    assert result.returncode == 0, result.stderr
    assert keys.read_text() == "alice,alice@example.edu,key-11\nbob,bob@example.edu,previous-b\n"
    assert not any(call.startswith("preauthkeys create --user 12 ") for call in calls)
    assert not any(call == "preauthkeys expire --id 91" for call in calls)


def test_headscale_helper_refuses_another_users_id_in_retirement(tmp_path):
    state = [{"id": 90, "user": 11, "key": "previous-a", "expired": False},
             {"id": 91, "user": 12, "key": "previous-b", "expired": False}]
    result, _, _, calls, _ = _helper(
        tmp_path, keys_state=state, WITH_STUDENTS="1", args=("--retire",), roster_text="11 91\n",
        key_file="alice,alice@example.edu,previous-a\nbob,bob@example.edu,previous-b\n",
        key_index={"previous-a": [11, 90], "previous-b": [12, 91]})
    assert result.returncode != 0
    assert "does not belong to the listed user" in result.stderr
    assert not any(call.startswith("preauthkeys expire") for call in calls)


def test_the_headscale_helper_removes_nobody_when_it_cannot_stage_the_key_file(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root writes into a read-only directory")
    result, keys, _, calls, _ = _helper(tmp_path, writable=False)
    assert result.returncode != 0
    assert not [call for call in calls if call.startswith(("users destroy", "nodes delete",
                                                            "users create", "preauthkeys"))]
    assert keys.read_text() == "olduser,olduser@example.edu,old-key\n"


# Catches a script the runbooks run directly, or one a script checks with
# `test -x`, being committed without its executable bit.
def test_every_directly_run_script_is_committed_executable():
    modes = _modes()
    run = _directly_run(modes)
    for expected in ("scripts/term_changeover.sh", "scripts/apply_headscale_policy.sh",
                     "scripts/headscale_term_changeover.sh"):
        assert expected in run, expected
    not_executable = {script: sorted(where) for script, where in run.items()
                      if modes[script] != "100755"}
    assert not_executable == {}


# Catches a documented command naming a script without its directory: run
# from the repository root, as the docs do, `audit_vlan_pairs.py -` is not
# found, and the mode guard cannot check what it cannot resolve.
def test_every_documented_command_names_a_script_by_its_repository_path():
    modes = _modes()
    bare = []
    for path in modes:
        if not path.endswith(".md"):
            continue
        for command, inline in _commands(path, (ROOT / path).read_text(encoding="utf-8")):
            segments = _segments(command)
            # Prose refers to a script by name with its flags
            # (`jumpbox_configure.sh --apply`), and fenced blocks hold word
            # lists and file trees; an inline pipeline is a command to copy.
            if not inline or len(segments) == 1:
                continue
            for segment in segments:
                words = segment.split()
                while words and (words[0] in ("sudo", "python", "python3", "bash", "sh")
                                 or "=" in words[0] or words[0].startswith("-")):
                    words.pop(0)
                if words and re.fullmatch(r"[\w.-]+\.(?:sh|py)", words[0]) and any(
                        f"{folder}/{words[0]}" in modes for folder in ("scripts", "jumpbox")):
                    bare.append(f"{path}: {command}")
    assert bare == []


# The documented pre-upgrade audit runs these two directly from the bundle
# and the checkout (`scripts/export_network_slots.py | ...`).
def test_the_pair_audit_entry_points_are_committed_executable():
    modes = _modes()
    assert modes["scripts/export_network_slots.py"] == "100755"
    assert modes["scripts/audit_vlan_pairs.py"] == "100755"


def test_the_guard_reads_every_command_of_a_pipeline():
    assert [DIRECT.match(s).group(1) for s in _segments(
        "scripts/export_network_slots.py | scripts/audit_vlan_pairs.py - && scripts/x.sh")] == [
        "scripts/export_network_slots.py", "scripts/audit_vlan_pairs.py", "scripts/x.sh"]
