"""Every script the docs or other scripts run directly is committed executable.

The release bundle copies the git mode (scripts/build_release_bundle.py), so
a script committed 100644 fails with "Permission denied" when an operator
runs `scripts/<name>.sh` as the docs say, and `test -x` on it fails. Without
git the test fails rather than skipping: it would have checked nothing.
"""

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
HEADSCALE_DOCKER_STUB = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[6:]  # after: compose exec -T headscale headscale
with open(os.environ["DOCKER_LOG"], "a") as log:
    log.write(" ".join(args) + "\\n")
ids = {"alice": 11, "bob": 12}
if args[:2] == ["users", "list"]:
    print(json.dumps([{"id": 1, "name": "keep-user"}, {"id": 2, "name": "olduser"}]))
elif args[:2] == ["nodes", "list"]:
    print("[]")
elif args[:2] == ["users", "create"]:
    print(json.dumps({"id": ids[args[2]]}))
elif args[:2] == ["preauthkeys", "create"]:
    uid = int(args[args.index("--user") + 1])
    if ids.get(os.environ.get("KEY_FAIL", "")) == uid:
        sys.exit(1)
    print(f"key-{uid}")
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


def _helper(tmp_path, *, key_fail="", writable=True):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("docker", HEADSCALE_DOCKER_STUB), ("jq", JQ_STUB)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    work = tmp_path / "headscale"
    work.mkdir()
    roster = tmp_path / "roster.csv"
    roster.write_text("Student,SIS User ID,SIS Login ID\nA,100000001,alice\nB,100000002,bob\n")
    keys = work / "students_with_keys.csv"
    keys.write_text("olduser,olduser@example.edu,old-key\n")
    keys.chmod(0o664)
    # Another name for the same inode: what an account sharing the old,
    # group-writable file would still see after the run.
    other = tmp_path / "other-view.csv"
    os.link(keys, other)
    if not writable:
        work.chmod(0o555)
    log = tmp_path / "docker.log"
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", HEADSCALE_KEEP_USER="keep-user",
               HEADSCALE_STAFF="staff-one", EMAIL_DOMAIN="example.edu", KEY_DAYS="45d",
               DOCKER_LOG=str(log), KEY_FAIL=key_fail)
    try:
        result = _under_umask_002("bash", str(ROOT / "scripts" / "headscale_term_changeover.sh"),
                                  str(roster), "--apply", cwd=work, env=env)
    finally:
        work.chmod(0o755)
    calls = log.read_text().splitlines() if log.exists() else []
    return result, keys, other, calls, work


# Catches the Headscale helper writing keys into the live file in place: a
# group-writable file another account shares kept its mode and received the
# new keys, and the umask decided the mode of a new one.
def test_the_headscale_helper_replaces_the_key_file_owner_only(tmp_path):
    result, keys, other, _, work = _helper(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert keys.read_text() == ("alice,alice@example.edu,key-11\n"
                                "bob,bob@example.edu,key-12\n")
    assert stat.S_IMODE(keys.stat().st_mode) == 0o600
    assert other.read_text() == "olduser,olduser@example.edu,old-key\n"
    assert sorted(p.name for p in work.iterdir()) == ["students_with_keys.csv"]


# Catches a partial key file replacing the live one when a key cannot be made.
def test_the_headscale_helper_stops_on_a_key_failure_and_keeps_the_live_file(tmp_path):
    result, keys, _, _, work = _helper(tmp_path, key_fail="bob")
    assert result.returncode != 0
    assert "bob" in result.stdout + result.stderr
    assert keys.read_text() == "olduser,olduser@example.edu,old-key\n"
    assert sorted(p.name for p in work.iterdir()) == ["students_with_keys.csv"]


# Catches the helper removing last term's users before it knows it can write
# the new key file.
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
