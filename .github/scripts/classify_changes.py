#!/usr/bin/env python3
"""Decide whether a CI run may take the prose-only path.

    python3 .github/scripts/classify_changes.py --event EVENT --sha SHA --ref REF \
        [--head HEAD_SHA] [--before PUSH_BEFORE_SHA] \
        [--base MERGE_GROUP_BASE_SHA] [--base-ref MERGE_GROUP_BASE_REF]

Prints the changed files and `docs_only=true|false`, and appends the same
line to $GITHUB_OUTPUT when it is set. Any doubt runs the full suite.

What is compared:

- pull_request: the checked-out merge commit against its first parent, which
  is exactly what merging changes. The checkout must be that merge commit
  (HEAD is --sha, with two parents, the second being the pull request's
  head), or the run is full.
- merge_group: the queue's checked-out commit (--head) against its common
  ancestor with the target branch on origin (--base-ref). The event base
  commit (--base) is required but can be the previous queue entry, which
  would omit earlier PRs from the comparison.
- push: the checked-out commit (HEAD is --sha) against the commit the branch
  pointed to before (--before), which must be an ancestor. A new branch, a
  force push or a missing commit runs full.
- a tag, and any other event (a release calling this workflow, a manual
  run): always full.

Prose is a Markdown file anywhere, or a file under docs/ with one of the
types in DOC_TYPES. Everything else runs the full suite.

The documentation path selects top-level tests/test_*.py files whose text
mentions .md, docs/, README or CHANGELOG. --documentation-tests prints
these paths one per line and fails if none match.
test_documentation_path_covers_all_unit_documentation_tests checks that
the selection covers all matching unit tests;
test_integration_tier_has_no_documentation_tests checks that no integration
test matches.

The diff runs with renames disabled, so a moved file counts under its old
and its new path, and paths are read NUL-separated, so no file name can split
into two or hide behind quoting. Standard library only.
"""

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

DOC_TYPES = ('.md', '.png', '.jpg', '.jpeg', '.gif', '.svg', '.txt')
DOCUMENTATION_REFERENCES = re.compile(rb'\.md|docs/|README|CHANGELOG')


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


def is_prose(path):
    return path.endswith('.md') or (path.startswith('docs/') and path.endswith(DOC_TYPES))


def documentation_tests(repo_root, *, candidates=None):
    """Return sorted paths mentioning documentation, relative to the repository.

    Without an explicit inventory, search only top-level test modules.
    """
    root = Path(repo_root)
    if candidates is None:
        candidates = (
            path.relative_to(root).as_posix()
            for path in (root / 'tests').glob('test_*.py', case_sensitive=True)
            if path.is_file()
        )
    return sorted(path for path in candidates
                  if DOCUMENTATION_REFERENCES.search((root / path).read_bytes()))


def comparison(repo, event, sha, ref, head, before, base, base_ref):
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
    if event == 'merge_group':
        if head != current:
            raise Unclassifiable(
                f'the checkout is {current}, not the merge group head {head or "(missing)"}')
        _commit(repo, base)
        prefix = 'refs/heads/'
        if not base_ref.startswith(prefix):
            raise Unclassifiable('the merge group is missing a target branch ref')
        remote_ref = f'refs/remotes/origin/{base_ref.removeprefix(prefix)}'
        target = _git(repo, 'show-ref', '--verify', '--hash', remote_ref).strip()
        old = _git(repo, 'merge-base', target, current).strip()
        return old, current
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


def classify(repo=REPO, event='', sha='', ref='', head='', before='', *, base='', base_ref=''):
    """(docs_only, files, why)."""
    try:
        old, new = comparison(repo, event, sha, ref, head, before, base, base_ref)
        out = _git(repo, 'diff', '--name-only', '-z', '--no-renames', old, new)
        files = [path for path in out.split('\0') if path]
        if not files:
            raise Unclassifiable(f'no file differs between {old} and {new}')
    except Unclassifiable as error:
        return False, [], f'{error}; running the full suite'
    code = [path for path in files if not is_prose(path)]
    if code:
        return False, files, f'{len(code)} of {len(files)} changed files are not prose: {code[0]}'
    return True, files, f'all {len(files)} changed files are prose'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in ('event', 'sha', 'ref', 'head', 'before', 'base', 'base-ref'):
        parser.add_argument(f'--{name}', default='')
    parser.add_argument('--repo', default=str(REPO))
    parser.add_argument('--documentation-tests', action='store_true',
                        help='print the paths to run on the prose-only path')
    args = parser.parse_args(argv)

    if args.documentation_tests:
        files = documentation_tests(args.repo)
        if not files:
            print('No documentation tests selected.', file=sys.stderr)
            return 1
        print('\n'.join(files))
        return 0

    docs_only, files, why = classify(args.repo, args.event, args.sha, args.ref,
                                     args.head, args.before, base=args.base, base_ref=args.base_ref)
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
