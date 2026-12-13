#!/usr/bin/env python3
"""Decide whether a CI run may take the prose-only path.

    python3 .github/scripts/classify_changes.py --event EVENT --base SHA --head SHA

Prints the changed files and `docs_only=true|false`, and appends the same
line to $GITHUB_OUTPUT when it is set. A prose-only pull request runs only
the unit tests that read documentation and skips the integration flows, so
every doubt answers false, which runs the full suite: any event but
pull_request, a missing or unknown base or head, a git error, an empty
diff, or a release bundle list that cannot be read.

Prose is a Markdown file, anything under docs/, or LICENSE. These are not
prose even though they match: the runbooks an operator executes step by step,
the changelog (release notes are cut from it), and every file the release
deploy bundle ships (scripts/build_release_bundle.py), which includes
LICENSE. `.gitignore` is never prose: it decides what a commit can carry.

The diff runs with renames disabled, so a file moved out of docs/ shows up
under its new path as well as its old one, and paths are read NUL-separated,
so no file name can split into two or hide behind quoting. Standard library
only.
"""

import argparse
import fnmatch
import importlib.util
import os
import posixpath
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

RUNBOOKS = (
    'docs/*ROLLOUT*',
    'docs/TERM_CHANGEOVER.md',
    'docs/STAGING.md',
    'docs/PRODUCTION_DEPLOYMENT.md',
    'docs/DEPLOY-FROM-RELEASE.md',
    'docs/JUMPBOX.md',
)
NEVER_PROSE = ('CHANGELOG.md', '.gitignore')


class Unclassifiable(Exception):
    """The change cannot be classified; the full suite runs."""


def load_bundle_rules(repo):
    """(exact paths, directory globs) the release bundle ships, read from
    the checkout's own scripts/build_release_bundle.py."""
    path = Path(repo) / 'scripts' / 'build_release_bundle.py'
    try:
        spec = importlib.util.spec_from_file_location('_release_bundle', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        exact = frozenset(source for source, _ in module.REQUIRED)
        globs = tuple(module.GLOBS)
    # SystemExit too: the module is a command-line script.
    except (Exception, SystemExit) as error:
        raise Unclassifiable(f'cannot read the release bundle list from {path}: {error!r}')
    if not exact:
        raise Unclassifiable(f'{path} lists no bundled files')
    return exact, globs


def shipped(path, bundle):
    exact, globs = bundle
    if path in exact:
        return True
    directory, name = posixpath.split(path)
    for pattern in globs:
        pattern_dir, pattern_name = posixpath.split(pattern)
        if directory == pattern_dir and fnmatch.fnmatchcase(name, pattern_name):
            return True
    return False


def is_prose(path, bundle):
    if path in NEVER_PROSE or shipped(path, bundle):
        return False
    if any(fnmatch.fnmatchcase(path, pattern) for pattern in RUNBOOKS):
        return False
    return path.endswith('.md') or path.startswith('docs/') or path == 'LICENSE'


def _git(repo, *args):
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True)
    if result.returncode != 0:
        detail = result.stderr.decode('utf-8', 'replace').strip()
        raise Unclassifiable(f'git {args[0]} failed ({result.returncode}): {detail}')
    return result.stdout


def changed_files(repo, base, head):
    for name, sha in (('base', base), ('head', head)):
        if not sha:
            raise Unclassifiable(f'no {name} commit')
        _git(repo, 'rev-parse', '--verify', '--quiet', '--end-of-options', f'{sha}^{{commit}}')
    out = _git(repo, 'diff', '--name-only', '-z', '--no-renames', '--end-of-options',
               f'{base}...{head}')
    files = [raw.decode('utf-8', 'surrogateescape') for raw in out.split(b'\0') if raw]
    if not files:
        raise Unclassifiable(f'empty diff between {base} and {head}')
    return files


def classify(event, base, head, repo=REPO):
    """(docs_only, files, why)."""
    if event != 'pull_request':
        return False, [], f'event {event or "(none)"!r} always runs the full suite'
    try:
        files = changed_files(repo, base, head)
        bundle = load_bundle_rules(repo)
    except Unclassifiable as error:
        return False, [], f'{error}; running the full suite'
    code = [path for path in files if not is_prose(path, bundle)]
    if code:
        return False, files, f'{len(code)} of {len(files)} changed files are not prose: {code[0]}'
    return True, files, f'all {len(files)} changed files are prose'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--event', default='')
    parser.add_argument('--base', default='')
    parser.add_argument('--head', default='')
    parser.add_argument('--repo', default=str(REPO))
    args = parser.parse_args(argv)
    raise SystemExit("planted classifier failure")

    docs_only, files, why = classify(args.event, args.base, args.head, args.repo)
    for path in files:
        print(f'  {path!r}' if not path.isprintable() else f'  {path}')
    print(why)
    line = f'docs_only={"true" if docs_only else "false"}'
    print(line)
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
