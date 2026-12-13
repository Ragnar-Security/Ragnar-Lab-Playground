""".github/scripts/classify_changes.py decides whether a pull request may skip
the integration flows and most unit tests. A wrong "docs_only=true" lets
untested code through two required checks, so every case below that is not
plain prose must answer false, and so must every doubt.

Each test builds a throwaway git repository with the real release bundle
script, so the bundle-shipped rule reads the same lists the release does.
"""

import importlib.util
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / '.github' / 'scripts' / 'classify_changes.py'
WORKFLOW = REPO / '.github' / 'workflows' / 'ci.yml'


def _load_classifier():
    spec = importlib.util.spec_from_file_location('classify_changes', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


classifier = _load_classifier()

BASE_FILES = {
    'app/views.py': 'VIEW = 1\n',
    'README.md': '# Portal\n',
    'docs/GUIDE.md': '# Guide\n',
    'docs/STAGING.md': '# Staging\n',
    'docs/INTERNAL_VLAN_ROLLOUT.md': '# Rollout\n',
    'docs/example.yaml': 'key: value\n',
    'CHANGELOG.md': '# Changelog\n',
    'LICENSE': 'License text\n',
    '.gitignore': '*.pyc\n',
    'scripts/tool.sh': 'echo tool\n',
}


def _git(repo, *args, stdin=None):
    return subprocess.run(
        ['git', '-C', str(repo), '-c', 'user.name=CI Test', '-c', 'user.email=ci@example.invalid',
         '-c', 'commit.gpgsign=false', '-c', 'core.autocrlf=false', *args],
        check=True, capture_output=True, input=stdin).stdout


def _commit(repo, message):
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-q', '--allow-empty', '-m', message)
    return _git(repo, 'rev-parse', 'HEAD').decode().strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / 'repo'
    (root / 'scripts').mkdir(parents=True)
    _git(root, 'init', '-q', '-b', 'main')
    shutil.copy(REPO / 'scripts' / 'build_release_bundle.py', root / 'scripts')
    for path, text in BASE_FILES.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return root, _commit(root, 'base')


def _change(root, edits=(), renames=()):
    for old, new in renames:
        (root / new).parent.mkdir(parents=True, exist_ok=True)
        _git(root, 'mv', old, new)
    for path in edits:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, 'a') as handle:
            handle.write('changed\n')
    return _commit(root, 'change')


def _classify(root, base, head, event='pull_request'):
    docs_only, _, _ = classifier.classify(event, base, head, root)
    return docs_only


def test_prose_only_pull_request_is_docs_only(repo):
    root, base = repo
    head = _change(root, edits=['README.md', 'docs/GUIDE.md', 'docs/example.yaml',
                                'tests/README.md'])
    assert _classify(root, base, head) is True


def test_code_change_runs_the_full_suite(repo):
    root, base = repo
    head = _change(root, edits=['docs/GUIDE.md', 'app/views.py'])
    assert _classify(root, base, head) is False


# With rename detection the diff would name only the new path.
def test_rename_out_of_docs_runs_the_full_suite(repo):
    root, base = repo
    head = _change(root, renames=[('docs/example.yaml', 'config/example.yaml')])
    assert _classify(root, base, head) is False


def test_rename_of_code_into_docs_counts_the_old_path(repo):
    root, base = repo
    head = _change(root, renames=[('scripts/tool.sh', 'docs/tool.sh')])
    docs_only, files, _ = classifier.classify('pull_request', base, head, root)
    assert {'scripts/tool.sh', 'docs/tool.sh'} <= set(files)
    assert docs_only is False


@pytest.mark.parametrize('path', [
    'docs/STAGING.md', 'docs/INTERNAL_VLAN_ROLLOUT.md', 'docs/TERM_CHANGEOVER.md',
    'docs/PRODUCTION_DEPLOYMENT.md', 'docs/DEPLOY-FROM-RELEASE.md', 'docs/JUMPBOX.md',
])
def test_runbook_change_runs_the_full_suite(repo, path):
    root, base = repo
    head = _change(root, edits=['docs/GUIDE.md', path])
    assert _classify(root, base, head) is False


@pytest.mark.parametrize('path', ['.gitignore', 'CHANGELOG.md', 'LICENSE'])
def test_gitignore_changelog_and_bundled_files_run_the_full_suite(repo, path):
    root, base = repo
    head = _change(root, edits=[path])
    assert _classify(root, base, head) is False


def test_prose_named_with_newline_and_non_ascii_stays_one_path(repo):
    root, base = repo
    names = ['docs/line\nbreak.md', 'docs/caf\u00e9.md']
    blob = _git(root, 'hash-object', '-w', '--stdin', stdin=b'text\n').decode().strip()
    # Through the index, so no file system has to accept the names (Windows
    # refuses a newline unless NTFS path protection is off).
    for name in names:
        _git(root, '-c', 'core.protectNTFS=false', 'update-index', '--add', '--cacheinfo',
             f'100644,{blob},{name}')
    _git(root, 'commit', '-q', '-m', 'odd names')
    head = _git(root, 'rev-parse', 'HEAD').decode().strip()
    docs_only, files, _ = classifier.classify('pull_request', base, head, root)
    assert sorted(files) == sorted(names)
    assert docs_only is True


def test_empty_diff_runs_the_full_suite(repo):
    root, base = repo
    head = _commit(root, 'empty')
    assert _classify(root, base, head) is False


@pytest.mark.parametrize('base', ['', '0' * 40, 'not-a-revision', '--output=/tmp/x'])
def test_missing_or_bad_base_runs_the_full_suite(repo, base):
    root, _ = repo
    head = _change(root, edits=['docs/GUIDE.md'])
    assert _classify(root, base, head) is False


def test_git_error_runs_the_full_suite(repo, tmp_path, monkeypatch):
    root, base = repo
    head = _change(root, edits=['docs/GUIDE.md'])
    monkeypatch.setenv('GIT_DIR', str(tmp_path / 'no-such-git-dir'))
    assert _classify(root, base, head) is False


def test_unreadable_bundle_list_runs_the_full_suite(repo):
    root, base = repo
    (root / 'scripts' / 'build_release_bundle.py').write_text('raise SystemExit(1)\n')
    _commit(root, 'break the bundle script')
    head = _change(root, edits=['docs/GUIDE.md'])
    assert _classify(root, base, head) is False


@pytest.mark.parametrize('event', ['push', 'workflow_dispatch', 'merge_group', ''])
def test_unknown_or_non_pull_request_event_runs_the_full_suite(repo, event, tmp_path,
                                                              monkeypatch):
    root, base = repo
    head = _change(root, edits=['docs/GUIDE.md'])
    output = tmp_path / 'github_output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    assert classifier.main(['--event', event, '--base', base, '--head', head,
                            '--repo', str(root)]) == 0
    assert output.read_text() == 'docs_only=false\n'


def _github_glob(pattern):
    """GitHub's path filter syntax for the patterns ci.yml uses."""
    regex = ''
    index = 0
    while index < len(pattern):
        if pattern.startswith('**', index):
            regex += '.*'
            index += 2
        elif pattern[index] == '*':
            regex += '[^/]*'
            index += 1
        else:
            regex += re.escape(pattern[index])
            index += 1
    return re.compile(regex)


def _push_filter_runs(patterns, path):
    included = False
    for pattern in patterns:
        negated = pattern.startswith('!')
        if _github_glob(pattern.lstrip('!')).fullmatch(path):
            included = not negated
    return included


# The push trigger cannot run the classifier, so it repeats its rules as a
# path filter. Catches the two drifting apart: a runbook or bundled file that
# a push to main would skip, or prose that would run the suite.
def test_push_path_filter_agrees_with_the_classifier_on_every_tracked_file():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    patterns = workflow[True]['push']['paths']
    bundle = classifier.load_bundle_rules(REPO)
    tracked = subprocess.run(['git', '-C', str(REPO), 'ls-files', '-z'], check=True,
                             capture_output=True).stdout.decode().split('\0')
    tracked = [path for path in tracked if path]
    assert len(tracked) > 200
    disagree = [path for path in tracked
                if _push_filter_runs(patterns, path) == classifier.is_prose(path, bundle)]
    assert not disagree, disagree
