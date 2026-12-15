""".github/scripts/classify_changes.py decides whether a run may skip the
integration flows and most unit tests. A wrong "docs_only=true" lets untested
code through two required checks, so every case below that is not plain
prose must answer false, and so must every doubt.

The classifier tests build throwaway git repositories. A pull request is
classified the way CI sees it: the checkout is the merge commit of the head
into the base.
"""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / '.github' / 'scripts' / 'classify_changes.py'


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


classifier = _load(SCRIPT, 'classify_changes')
accounting = _load(SCRIPT.with_name('account_tests.py'), 'account_tests')


def _tier_test_files(tier):
    tiers, _ = accounting.load_config(REPO / accounting.CONFIG)
    inventory = accounting.collect(REPO, accounting.tier_args(tiers[tier]))
    files = {item.split('::', 1)[0] for item in inventory['items']}
    assert files, f'{tier} tier collected no tests'
    return files


def test_integration_tier_has_no_documentation_tests():
    matches = classifier.documentation_tests(REPO, candidates=_tier_test_files('integration'))
    assert not matches, (
        'Integration tests matching the documentation selector would be skipped on '
        f'prose-only changes: {", ".join(matches)}'
    )


def test_documentation_path_covers_all_unit_documentation_tests():
    selected = classifier.documentation_tests(REPO)
    assert selected, 'No documentation tests selected'
    required = classifier.documentation_tests(REPO, candidates=_tier_test_files('unit'))
    missing = set(required).difference(selected)
    assert not missing, (
        'Unit tests matching the documentation selector would be skipped on '
        f'prose-only changes: {", ".join(sorted(missing))}'
    )


BASE_FILES = {
    'app/views.py': 'VIEW = 1\n',
    'README.md': '# Portal\n',
    'CHANGELOG.md': '# Changelog\n',
    'LICENSE': 'License text\n',
    '.github/workflows/ci.yml': 'name: CI\n',
    'docs/GUIDE.md': '# Guide\n',
    'docs/diagram.png': 'png\n',
    'docs/notes.txt': 'notes\n',
    'docs/STAGING.md': '# Staging\n',
    'docs/DEPLOY-FROM-RELEASE.md': '# Deploy from release\n',
    'docs/example.yaml': 'key: value\n',
    '.gitignore': '*.pyc\n',
    'scripts/tool.sh': 'echo tool\n',
}


def _git(repo, *args, stdin=None):
    return subprocess.run(
        ['git', '-C', str(repo), '-c', 'user.name=CI Test', '-c', 'user.email=ci@example.invalid',
         '-c', 'commit.gpgsign=false', '-c', 'core.autocrlf=false', *args],
        check=True, capture_output=True, input=stdin).stdout.decode().strip()


def _commit(repo, message):
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-q', '--allow-empty', '-m', message)
    return _git(repo, 'rev-parse', 'HEAD')


def _write(root, files):
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)


def test_documentation_test_cli_selects_sorted_top_level_matches(tmp_path):
    _write(tmp_path, {
        'tests/test_d.py': '# Mentions CHANGELOG\n',
        'tests/test_c.py': '# Mentions README\n',
        'tests/test_b.py': '# Mentions docs/\n',
        'tests/test_a.py': '# Mentions .md\n',
        'tests/test_other.py': '# Mentions neither\n',
        'tests/helper.py': '# Mentions README\n',
        'tests/integration/test_nested.py': '# Mentions README\n',
    })

    result = subprocess.run(
        [sys.executable, str(SCRIPT), '--documentation-tests', '--repo', str(tmp_path)],
        check=True, capture_output=True, text=True,
    )

    assert result.stdout.splitlines() == [
        'tests/test_a.py', 'tests/test_b.py', 'tests/test_c.py', 'tests/test_d.py',
    ]


def test_documentation_test_cli_fails_when_selection_is_empty(tmp_path):
    _write(tmp_path, {'tests/test_other.py': '# No documentation references\n'})

    result = subprocess.run(
        [sys.executable, str(SCRIPT), '--documentation-tests', '--repo', str(tmp_path)],
        capture_output=True, text=True,
    )

    assert result.returncode == 1
    assert result.stdout == ''


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / 'repo'
    root.mkdir()
    _git(root, 'init', '-q', '-b', 'main')
    _write(root, BASE_FILES)
    return root, _commit(root, 'base')


def _edit(root, edits=(), renames=()):
    for old, new in renames:
        (root / new).parent.mkdir(parents=True, exist_ok=True)
        _git(root, 'mv', old, new)
    for path in edits:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, 'a') as handle:
            handle.write('changed\n')


def _pull_request(root, edits=(), renames=(), commit=None):
    """Commit the change on a branch, merge it into main the way GitHub
    builds refs/pull/N/merge, and return (merge commit, head commit)."""
    _git(root, 'checkout', '-q', '-b', 'feature')
    _edit(root, edits, renames)
    head = commit(root) if commit else _commit(root, 'change')
    # main has not moved since the branch started, so the merge result is the
    # head's tree. Built with plumbing, so no file system has to hold the
    # paths (see the odd-names test), then checked out by moving HEAD only.
    merge = _git(root, 'commit-tree', f'{head}^{{tree}}', '-p', 'main', '-p', head,
                 '-m', 'merge')
    _git(root, 'update-ref', 'refs/heads/main', merge)
    _git(root, 'symbolic-ref', 'HEAD', 'refs/heads/main')
    return merge, head


def _pr_docs_only(root, **change):
    merge, head = _pull_request(root, **change)
    docs_only, _, _ = classifier.classify(root, 'pull_request', merge, 'refs/pull/1/merge', head)
    return docs_only


def test_prose_only_pull_request_is_docs_only(repo):
    root, _ = repo
    assert _pr_docs_only(root, edits=['README.md', 'docs/GUIDE.md', 'docs/diagram.png',
                                      'docs/notes.txt', 'tests/README.md']) is True


def test_code_change_runs_the_full_suite(repo):
    root, _ = repo
    assert _pr_docs_only(root, edits=['docs/GUIDE.md', 'app/views.py']) is False


# Prose is a list of file types, not "anything under docs/": a test module,
# a config file or a script placed there is code.
@pytest.mark.parametrize('path', ['docs/test_smoke.py', 'docs/example.yaml', 'docs/run.sh',
                                  'docs/page.html', 'docs/Makefile'])
def test_non_prose_file_under_docs_runs_the_full_suite(repo, path):
    root, _ = repo
    assert _pr_docs_only(root, edits=['docs/GUIDE.md', path]) is False


# With rename detection the diff would name only the new path.
def test_rename_out_of_docs_runs_the_full_suite(repo):
    root, _ = repo
    assert _pr_docs_only(root, renames=[('docs/notes.txt', 'config/notes.txt')]) is False


def test_rename_of_code_into_docs_counts_the_old_path(repo):
    root, _ = repo
    merge, head = _pull_request(root, renames=[('scripts/tool.sh', 'docs/tool.md')])
    docs_only, files, _ = classifier.classify(root, 'pull_request', merge, 'refs/pull/1/merge', head)
    assert {'scripts/tool.sh', 'docs/tool.md'} <= set(files)
    assert docs_only is False


@pytest.mark.parametrize('path', [
    'CHANGELOG.md', 'docs/STAGING.md', 'docs/DEPLOY-FROM-RELEASE.md', 'docs/GUIDE.md',
])
def test_single_markdown_change_is_docs_only(repo, path):
    root, _ = repo
    assert _pr_docs_only(root, edits=[path]) is True


@pytest.mark.parametrize('path', [
    '.gitignore', 'LICENSE', 'app/views.py', 'scripts/tool.sh', '.github/workflows/ci.yml',
])
def test_non_prose_change_runs_the_full_suite(repo, path):
    root, _ = repo
    assert _pr_docs_only(root, edits=[path]) is False


def test_prose_named_with_newline_and_non_ascii_stays_one_path(repo):
    root, _ = repo
    names = ['docs/line\nbreak.md', 'docs/caf\u00e9.md']

    def commit_odd_names(root):
        blob = _git(root, 'hash-object', '-w', '--stdin', stdin=b'text\n')
        # Through the index, so no file system has to accept the names
        # (Windows refuses a newline unless NTFS path protection is off).
        for name in names:
            _git(root, '-c', 'core.protectNTFS=false', 'update-index', '--add',
                 '--cacheinfo', f'100644,{blob},{name}')
        _git(root, 'commit', '-q', '-m', 'odd names')
        return _git(root, 'rev-parse', 'HEAD')

    merge, head = _pull_request(root, commit=commit_odd_names)
    docs_only, files, _ = classifier.classify(root, 'pull_request', merge, 'refs/pull/1/merge', head)
    assert sorted(files) == sorted(names)
    assert docs_only is True


def test_empty_diff_runs_the_full_suite(repo):
    root, _ = repo
    assert _pr_docs_only(root) is False


# The checkout must be the merge commit of exactly this head.
def test_unexpected_checkout_or_parents_run_the_full_suite(repo):
    root, base = repo
    merge, head = _pull_request(root, edits=['docs/GUIDE.md'])
    pr = 'refs/pull/1/merge'
    assert classifier.classify(root, 'pull_request', merge, pr, head)[0] is True
    assert classifier.classify(root, 'pull_request', base, pr, head)[0] is False
    assert classifier.classify(root, 'pull_request', merge, pr, base)[0] is False
    assert classifier.classify(root, 'pull_request', merge, pr, '')[0] is False
    assert classifier.classify(root, 'pull_request', merge, pr, '--output=/tmp/x')[0] is False
    _git(root, 'checkout', '-q', head)
    assert classifier.classify(root, 'pull_request', head, pr, head)[0] is False


def test_git_error_runs_the_full_suite(repo, tmp_path, monkeypatch):
    root, _ = repo
    merge, head = _pull_request(root, edits=['docs/GUIDE.md'])
    monkeypatch.setenv('GIT_DIR', str(tmp_path / 'no-such-git-dir'))
    assert classifier.classify(root, 'pull_request', merge, 'refs/pull/1/merge', head)[0] is False


def test_push_of_prose_is_docs_only_and_push_of_code_is_not(repo):
    root, base = repo
    _edit(root, edits=['docs/GUIDE.md'])
    prose = _commit(root, 'prose')
    assert classifier.classify(root, 'push', prose, 'refs/heads/main', before=base)[0] is True
    _edit(root, edits=['app/views.py'])
    code = _commit(root, 'code')
    assert classifier.classify(root, 'push', code, 'refs/heads/main', before=prose)[0] is False
    # Several commits at once: the code commit in the middle still counts.
    _edit(root, edits=['README.md'])
    last = _commit(root, 'more prose')
    assert classifier.classify(root, 'push', last, 'refs/heads/main', before=prose)[0] is False


@pytest.mark.parametrize('before', ['', '0' * 40, 'not-a-revision'])
def test_push_without_a_usable_before_runs_the_full_suite(repo, before):
    root, _ = repo
    _edit(root, edits=['docs/GUIDE.md'])
    sha = _commit(root, 'prose')
    assert classifier.classify(root, 'push', sha, 'refs/heads/main', before=before)[0] is False


def test_force_push_runs_the_full_suite(repo):
    root, base = repo
    _edit(root, edits=['docs/GUIDE.md'])
    replaced = _commit(root, 'prose')
    _git(root, 'reset', '-q', '--hard', base)
    _edit(root, edits=['README.md'])
    sha = _commit(root, 'other prose')
    assert classifier.classify(root, 'push', sha, 'refs/heads/main', before=replaced)[0] is False


def test_tag_runs_the_full_suite(repo):
    root, base = repo
    _edit(root, edits=['docs/GUIDE.md'])
    sha = _commit(root, 'prose')
    assert classifier.classify(root, 'push', sha, 'refs/tags/v1.0.0', before=base)[0] is False


@pytest.fixture
def merge_group_cli(repo, tmp_path, monkeypatch):
    root, base = repo
    ref = 'refs/heads/gh-readonly-queue/main/pr-1-check'
    _git(root, 'checkout', '-q', '-b', ref.removeprefix('refs/heads/'))
    output = tmp_path / 'github_output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))

    def run(first_path, *, missing=None, unrelated_target=False):
        if missing != 'remote-ref':
            target = (_git(root, 'commit-tree', f'{base}^{{tree}}', '-m', 'unrelated target')
                      if unrelated_target else base)
            _git(root, 'update-ref', 'refs/remotes/origin/main', target)
        _edit(root, edits=[first_path])
        previous = _commit(root, 'first queued change')
        _edit(root, edits=['README.md'])
        head = _commit(root, 'last queued change')
        args = [
            '--repo', str(root), '--event', 'merge_group', '--ref', ref,
            '--sha', head, '--base', '' if missing == 'base' else previous,
            '--head', '' if missing == 'head' else head,
        ]
        if missing != 'base-ref':
            args.extend(['--base-ref', 'refs/heads/main'])
        assert classifier.main(args) == 0
        return output.read_text()

    return run


@pytest.mark.parametrize(('first_path', 'expected'), [
    pytest.param('docs/diagram.png', 'docs_only=true\n', id='prose'),
    pytest.param('app/views.py', 'docs_only=false\n', id='earlier-code'),
])
def test_merge_group_classifies_the_whole_range(merge_group_cli, capsys, first_path, expected):
    assert merge_group_cli(first_path) == expected
    paths = {line.strip() for line in capsys.readouterr().out.splitlines() if line.startswith('  ')}
    assert paths == {first_path, 'README.md'}


@pytest.mark.parametrize('missing', ['base', 'head', 'base-ref', 'remote-ref'])
def test_merge_group_with_missing_comparison_inputs_runs_the_full_suite(merge_group_cli, missing):
    assert merge_group_cli('docs/diagram.png', missing=missing) == 'docs_only=false\n'


def test_merge_group_without_a_common_ancestor_runs_the_full_suite(merge_group_cli):
    assert merge_group_cli('docs/diagram.png', unrelated_target=True) == 'docs_only=false\n'


@pytest.mark.parametrize('event', ['workflow_dispatch', 'workflow_call', ''])
def test_other_events_run_the_full_suite(repo, event, tmp_path, monkeypatch):
    root, _ = repo
    merge, head = _pull_request(root, edits=['docs/GUIDE.md'])
    output = tmp_path / 'github_output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    assert classifier.main(['--event', event, '--sha', merge, '--head', head,
                            '--ref', 'refs/heads/main', '--repo', str(root)]) == 0
    assert output.read_text() == 'docs_only=false\n'
