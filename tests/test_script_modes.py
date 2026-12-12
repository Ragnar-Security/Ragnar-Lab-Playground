"""Every script the docs or other scripts run directly is committed executable.

The release bundle copies the git mode (scripts/build_release_bundle.py), so
a script committed 100644 fails with "Permission denied" when an operator
runs `scripts/<name>.sh` as the docs say, and `test -x` on it fails. Without
git the test fails rather than skipping: it would have checked nothing.
"""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# A command that runs a repository file directly: optional sudo and VAR=value
# prefixes, then the path, never after `bash`, `sh`, `python3` or `source`.
DIRECT = re.compile(
    r"^(?:sudo\s+(?:-\S+\s+)*)?(?:[A-Z_][A-Z0-9_]*=\S*\s+)*(?:\./)?"
    r"((?:[\w-]+/)*[\w.-]+\.(?:sh|py))(?=\s|$)")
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
        if fenced:
            commands.append((line.strip(), False))
        commands += [(span, True) for span in re.findall(r"`([^`]+)`", line)]
    return commands


def _directly_run(modes):
    """{script: where it is run directly}, among the files git tracks."""
    run = {}
    for path in modes:
        if not path.endswith((".md", ".sh")):
            continue
        text = (ROOT / path).read_text(encoding="utf-8", errors="replace")
        for command, inline in _commands(path, text):
            match = DIRECT.match(command)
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
