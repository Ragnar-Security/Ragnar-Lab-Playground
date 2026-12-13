#!/usr/bin/env python3
"""Decide whether a CI run may take the prose-only path.

    python3 .github/scripts/classify_changes.py --event EVENT --sha SHA --ref REF \
        [--head PR_HEAD_SHA] [--before PUSH_BEFORE_SHA]

Prints the changed files and `docs_only=true|false`, and appends the same
line to $GITHUB_OUTPUT when it is set. A prose-only run executes only the
unit tests that read documentation and skips the integration flows, so every
doubt answers false, which runs the full suite.

What is compared:

- pull_request: the checked-out merge commit against its first parent, which
  is exactly what merging changes. The checkout must be that merge commit
  (HEAD is --sha, with two parents, the second being the pull request's
  head), or the run is full.
- push: the checked-out commit (HEAD is --sha) against the commit the branch
  pointed to before (--before), which must be an ancestor. A new branch, a
  force push or a missing commit runs full.
- a tag, and any other event (a release calling this workflow, a manual
  run): always full.

Prose is a Markdown file anywhere, or a file under docs/ with one of the
types in DOC_TYPES. Everything else runs the full suite, and so do these
even though they match: the runbooks an operator executes step by step, the
changelog (release notes are cut from it), and every file the release deploy
bundle ships, as scripts/build_release_bundle.py selects them from the trees
on both sides of the change. A bundle list that cannot be computed runs full.

The diff runs with renames disabled, so a moved file counts under its old
and its new path, and paths are read NUL-separated, so no file name can split
into two or hide behind quoting. Standard library only.
"""

import argparse
import fnmatch
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

DOC_TYPES = ('.md', '.png', '.jpg', '.jpeg', '.gif', '.svg', '.txt')
RUNBOOKS = (
    'docs/*ROLLOUT*',
    'docs/TERM_CHANGEOVER.md',
    'docs/STAGING.md',
    'docs/PRODUCTION_DEPLOYMENT.md',
    'docs/DEPLOY-FROM-RELEASE.md',
    'docs/JUMPBOX.md',
)
NEVER_PROSE = ('CHANGELOG.md',)


class Unclassifiable(Exception):
    """The change cannot be classified; the full suite runs."""


def _git(repo, *args):
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True)
    if result.returncode != 0:
        detail = result.stderr.decode('utf-8', 'replace').strip()
        raise Unclassifiable(f'git {args[0]} failed ({result.returncode}): {detail}')
    return result.stdout.decode('utf-8', 'surrogateescape')


def _commit(repo, revision):
    if not revision:
        raise Unclassifiable('a required commit is missing')
    return _git(repo, 'rev-parse', '--verify', '--quiet', '--end-of-options',
                f'{revision}^{{commit}}').strip()


def bundled_paths(repo, revisions):
    """Repository paths the release bundle ships from any of revisions, as
    the checkout's own builder selects them."""
    path = Path(repo) / 'scripts' / 'build_release_bundle.py'
    try:
        spec = importlib.util.spec_from_file_location('_release_bundle', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        shipped = set()
        for revision in revisions:
            shipped.update(source for source, _ in module.select(module.tracked_blobs(revision)))
    # SystemExit too: the builder reports a broken manifest by exiting.
    except (Exception, SystemExit) as error:
        raise Unclassifiable(f'cannot compute the release bundle from {path}: {error!r}')
    if not shipped:
        raise Unclassifiable(f'{path} selects no files')
    return shipped


def is_prose(path, shipped):
    if path in NEVER_PROSE or path in shipped:
        return False
    if any(fnmatch.fnmatchcase(path, pattern) for pattern in RUNBOOKS):
        return False
    return path.endswith('.md') or (path.startswith('docs/') and path.endswith(DOC_TYPES))


def comparison(repo, event, sha, ref, head, before):
    """(old commit, new commit) the run is about."""
    if ref.startswith('refs/tags/'):
        raise Unclassifiable(f'{ref} is a tag')
    current = _commit(repo, 'HEAD')
    if current != _commit(repo, sha):
        raise Unclassifiable(f'the checkout is {current}, not {sha}')
    if event == 'pull_request':
        parents = _git(repo, 'rev-list', '--parents', '-n', '1', current).split()[1:]
        if len(parents) != 2:
            raise Unclassifiable(f'{current} is not a merge commit')
        if parents[1] != _commit(repo, head):
            raise Unclassifiable(f'the merge commit merges {parents[1]}, not the head {head}')
        return parents[0], current
    if event == 'push':
        if not before or set(before) == {'0'}:
            raise Unclassifiable('the push created the branch')
        old = _commit(repo, before)
        ancestry = subprocess.run(['git', '-C', str(repo), 'merge-base', '--is-ancestor',
                                   old, current], capture_output=True)
        if ancestry.returncode != 0:
            raise Unclassifiable(f'{old} is not an ancestor of {current}')
        return old, current
    raise Unclassifiable(f'event {event or "(none)"!r} always runs the full suite')


def classify(repo=REPO, event='', sha='', ref='', head='', before=''):
    """(docs_only, files, why)."""
    try:
        old, new = comparison(repo, event, sha, ref, head, before)
        out = _git(repo, 'diff', '--name-only', '-z', '--no-renames', old, new)
        files = [path for path in out.split('\0') if path]
        if not files:
            raise Unclassifiable(f'no file differs between {old} and {new}')
        shipped = bundled_paths(repo, (old, new))
    except Unclassifiable as error:
        return False, [], f'{error}; running the full suite'
    code = [path for path in files if not is_prose(path, shipped)]
    if code:
        return False, files, f'{len(code)} of {len(files)} changed files are not prose: {code[0]}'
    return True, files, f'all {len(files)} changed files are prose'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in ('event', 'sha', 'ref', 'head', 'before'):
        parser.add_argument(f'--{name}', default='')
    parser.add_argument('--repo', default=str(REPO))
    args = parser.parse_args(argv)

    docs_only, files, why = classify(args.repo, args.event, args.sha, args.ref,
                                     args.head, args.before)
    for path in files:
        print(f'  {path}' if path.isprintable() else f'  {path!r}')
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
