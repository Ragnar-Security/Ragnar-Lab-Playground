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
