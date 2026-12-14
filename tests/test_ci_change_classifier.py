""".github/scripts/classify_changes.py decides whether a run may skip the
integration flows and most unit tests. A wrong "docs_only=true" lets untested
code through two required checks, so every case below that is not plain
prose must answer false, and so must every doubt.

Each test builds a throwaway git repository holding the real release bundle
builder and the files it requires, so the bundle rule runs the builder's own
selection. A pull request is classified the way CI sees it: the checkout is
the merge commit of the head into the base.
"""

import importlib.util
import posixpath
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / '.github' / 'scripts' / 'classify_changes.py'
BUILDER = REPO / 'scripts' / 'build_release_bundle.py'


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


classifier = _load(SCRIPT, 'classify_changes')
builder = _load(BUILDER, 'build_release_bundle_for_tests')

BASE_FILES = {
    'app/views.py': 'VIEW = 1\n',
    'README.md': '# Portal\n',
    'docs/GUIDE.md': '# Guide\n',
    'docs/diagram.png': 'png\n',
    'docs/notes.txt': 'notes\n',
    'docs/STAGING.md': '# Staging\n',
    'docs/INTERNAL_VLAN_ROLLOUT.md': '# Rollout\n',
    'docs/example.yaml': 'key: value\n',
    '.gitignore': '*.pyc\n',
    'scripts/tool.sh': 'echo tool\n',
}


def _bundle_files():
    """A file for every path the real builder requires, and one per glob."""
    files = {source: f'{source}\n' for source, _ in builder.REQUIRED}
    for pattern in builder.GLOBS:
        if not pattern.startswith('config/'):
            directory, name = posixpath.split(pattern)
            files[f'{directory}/{name.replace("*", "x")}'] = 'glob match\n'
    return files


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


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / 'repo'
    (root / 'scripts').mkdir(parents=True)
    _git(root, 'init', '-q', '-b', 'main')
    _write(root, {**_bundle_files(), **BASE_FILES})
    shutil.copy(BUILDER, root / 'scripts')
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
    'docs/STAGING.md', 'docs/INTERNAL_VLAN_ROLLOUT.md', 'docs/TERM_CHANGEOVER.md',
    'docs/PRODUCTION_DEPLOYMENT.md', 'docs/DEPLOY-FROM-RELEASE.md', 'docs/JUMPBOX.md',
])
def test_runbook_change_runs_the_full_suite(repo, path):
    root, _ = repo
    assert _pr_docs_only(root, edits=['docs/GUIDE.md', path]) is False


@pytest.mark.parametrize('path', ['.gitignore', 'CHANGELOG.md', 'LICENSE'])
def test_gitignore_changelog_and_bundled_files_run_the_full_suite(repo, path):
    root, _ = repo
    assert _pr_docs_only(root, edits=[path]) is False


# The bundle rule comes from the builder's selection, not a copy of its list.
def test_doc_the_builder_ships_runs_the_full_suite(repo):
    root, _ = repo
    script = root / 'scripts' / 'build_release_bundle.py'
    script.write_text(script.read_text().replace(
        "REQUIRED = [\n", "REQUIRED = [\n    ('docs/GUIDE.md', None),\n", 1))
    _commit(root, 'ship the guide')
    assert _pr_docs_only(root, edits=['docs/GUIDE.md']) is False


def test_broken_bundle_manifest_runs_the_full_suite(repo):
    root, _ = repo
    script = root / 'scripts' / 'build_release_bundle.py'
    script.write_text(script.read_text().replace(
        "REQUIRED = [\n", "REQUIRED = [\n    ('docs/MISSING.md', None),\n", 1))
    _commit(root, 'require a file that is not there')
    assert _pr_docs_only(root, edits=['docs/GUIDE.md']) is False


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


@pytest.mark.parametrize('event', ['workflow_dispatch', 'workflow_call', 'merge_group', ''])
def test_other_events_run_the_full_suite(repo, event, tmp_path, monkeypatch):
    root, _ = repo
    merge, head = _pull_request(root, edits=['docs/GUIDE.md'])
    output = tmp_path / 'github_output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    assert classifier.main(['--event', event, '--sha', merge, '--head', head,
                            '--ref', 'refs/heads/main', '--repo', str(root)]) == 0
    assert output.read_text() == 'docs_only=false\n'
