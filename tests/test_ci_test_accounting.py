""".github/scripts/account_tests.py keeps CI honest about what it ran.

A test that silently stops running looks like a pass: a skip nobody expected,
or a test file outside every CI selection. These tests plant each violation
in a throwaway pytest project and require the check to fail on it, and they
check that the committed tests/accounting.toml is well formed.
"""

import importlib.util
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / '.github' / 'scripts' / 'account_tests.py'


def _load_accounting():
    spec = importlib.util.spec_from_file_location('account_tests', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


accounting = _load_accounting()

TIERS = """
[tiers.unit]
paths = ["tests"]
ignore = ["tests/integration"]

[tiers.integration]
paths = ["tests/integration"]
"""

# The same hook tests/conftest.py carries: every case records its id.
CONFTEST = """
def pytest_collection_modifyitems(items):
    for item in items:
        item.user_properties.append(('nodeid', item.nodeid))
"""

UNIT_TESTS = """
import os
import unittest

import pytest


def test_runs():
    pass


@pytest.mark.skipif(True, reason='needs a disposable database')
def test_marker_skip():
    pass


def test_body_skip():
    pytest.skip('host runs on UTC')


class TestCase(unittest.TestCase):
    def test_unittest_skip(self):
        self.skipTest('optional tool missing')
"""


def _write(root, files):
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(text))


@pytest.fixture
def project(tmp_path):
    root = tmp_path / 'project'
    _write(root, {
        'pyproject.toml': '[tool.pytest.ini_options]\n',
        'accounting.toml': TIERS,
        'tests/conftest.py': CONFTEST,
        'tests/test_unit.py': UNIT_TESTS,
        'tests/integration/test_flow.py': 'def test_flow():\n    pass\n',
    })
    return root


def _tiers(root, config='accounting.toml'):
    tiers, allowed = accounting.load_config(root / config)
    return accounting.check_tiers(root, tiers, allowed)


def test_every_test_in_exactly_one_tier_passes(project):
    everything, members, problems = _tiers(project)
    assert problems == []
    assert len(everything) == 5
    assert members['integration'] == {'tests/integration/test_flow.py::test_flow'}


# Catches a test directory outside every CI selection.
def test_test_outside_every_tier_fails(project):
    _write(project, {'tools/test_orphan.py': 'def test_orphan():\n    pass\n'})
    _, _, problems = _tiers(project)
    assert problems == ['tools/test_orphan.py::test_orphan: in no tier, so CI never runs it']


# Catches a selection change that runs the integration flows twice, or in a
# job without the stack they need.
def test_test_in_two_tiers_fails(project):
    _write(project, {'accounting.toml': TIERS.replace('ignore = ["tests/integration"]', '')})
    _, _, problems = _tiers(project)
    assert problems == ['tests/integration/test_flow.py::test_flow: '
                        'in more than one tier (integration, unit)']


def test_tier_that_collects_nothing_fails(project):
    (project / 'tests' / 'integration' / 'test_flow.py').unlink()
    _, _, problems = _tiers(project)
    assert any('collects no tests' in problem for problem in problems), problems


def test_collection_error_fails(project):
    _write(project, {'tests/test_broken.py': 'import no_such_module_anywhere\n'})
    with pytest.raises(accounting.AccountingError, match='collecting'):
        _tiers(project)


def test_allowed_skip_naming_no_test_of_its_tier_fails(project):
    _write(project, {'accounting.toml': TIERS + """
[[skip]]
tier = "unit"
test = "tests/test_unit.py::test_marker_skp"
reason = "needs a disposable database"
"""})
    _, _, problems = _tiers(project)
    assert problems == ['allowed skip tests/test_unit.py::test_marker_skp '
                        'is not a test of the unit tier']


ALLOWED = {
    ('tests/test_unit.py::test_marker_skip', 'needs a disposable database'),
    ('tests/test_unit.py::test_body_skip', 'host runs on UTC'),
    ('tests/test_unit.py::TestCase::test_unittest_skip', 'optional tool missing'),
}


def _junit(root, *args):
    report = root / 'unit.xml'
    subprocess.run(
        [sys.executable, '-X', 'utf8', '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
         f'--junit-xml={report}', *args],
        cwd=root, capture_output=True, encoding='utf-8', check=False)
    return accounting.read_junit(report)


def test_report_reads_pytest_junit_outcomes_and_reasons(project):
    cases = _junit(project, 'tests', '--ignore=tests/integration')
    skipped = {(test, reason) for test, outcome, reason in cases if outcome == 'skipped'}
    assert skipped == ALLOWED
    lines, problems = accounting.report('unit', cases, ALLOWED, 4)
    assert problems == []
    assert lines[0] == 'unit tier: 4 tests: 1 passed, 0 failed, 0 errors, 3 skipped'
    assert 'xdist workers: 4' in lines[1]


# Catches a test that newly skips, the way a missing tool or an import guard
# quietly turns a check off.
def test_report_fails_on_a_skip_not_on_the_allowlist(project):
    cases = _junit(project, 'tests', '--ignore=tests/integration')
    allowed = ALLOWED - {('tests/test_unit.py::test_body_skip', 'host runs on UTC')}
    _, problems = accounting.report('unit', cases, allowed, 4)
    assert problems == ['unexpected skip: tests/test_unit.py::test_body_skip: host runs on UTC']


# The test is allowed to skip for one reason; another reason is a new fault.
def test_report_fails_on_an_allowed_test_skipping_for_another_reason(project):
    cases = _junit(project, 'tests', '--ignore=tests/integration')
    allowed = (ALLOWED - {('tests/test_unit.py::test_marker_skip', 'needs a disposable database')}
               | {('tests/test_unit.py::test_marker_skip', 'MYSQL_URL not set')})
    _, problems = accounting.report('unit', cases, allowed, 4)
    assert problems == ['unexpected skip: tests/test_unit.py::test_marker_skip: '
                        'needs a disposable database']


def test_report_fails_on_a_module_skipped_during_collection(project):
    _write(project, {'tests/test_gone.py': """
        import pytest
        pytest.skip('whole module off', allow_module_level=True)
    """})
    cases = _junit(project, 'tests', '--ignore=tests/integration')
    _, problems = accounting.report('unit', cases, ALLOWED, 4)
    assert len(problems) == 1, problems
    assert problems[0].startswith('unexpected skip: <no nodeid> ') and 'test_gone' in problems[0]


def test_allowed_skip_that_ran_is_listed_not_failed(project):
    cases = _junit(project, 'tests', '--ignore=tests/integration')
    allowed = ALLOWED | {('tests/test_unit.py::test_runs', 'not needed')}
    lines, problems = accounting.report('unit', cases, allowed, 4)
    assert problems == []
    assert '  allowed but ran: tests/test_unit.py::test_runs (not needed)' in lines


def test_empty_report_fails(project):
    cases = _junit(project, 'tests/integration', '-k', 'nothing_matches')
    _, problems = accounting.report('integration', cases, set(), 'none (serial run)')
    assert problems == ['the integration report holds no test cases']


def test_report_command_exit_status(project):
    _junit(project, 'tests', '--ignore=tests/integration')
    clean = TIERS + ''.join(
        f'\n[[skip]]\ntier = "unit"\ntest = "{test}"\nreason = "{reason}"\n'
        for test, reason in sorted(ALLOWED))
    _write(project, {'accounting.toml': clean})
    command = ['--root', str(project), '--config', str(project / 'accounting.toml'),
               'report', 'unit', str(project / 'unit.xml')]
    assert accounting.main(command) == 0
    _write(project, {'accounting.toml': TIERS})
    assert accounting.main(command) == 1


@pytest.mark.parametrize('entry, message', [
    ('tier = "e2e"\ntest = "tests/x.py::t"\nreason = "r"', 'malformed'),
    ('tier = "unit"\ntest = "tests/x.py::t"', 'malformed'),
])
def test_malformed_allowlist_entry_is_refused(tmp_path, entry, message):
    config = tmp_path / 'accounting.toml'
    config.write_text(TIERS + f'\n[[skip]]\n{entry}\n')
    with pytest.raises(accounting.AccountingError, match=message):
        accounting.load_config(config)


def test_committed_config_defines_both_required_tiers():
    tiers, allowed = accounting.load_config(REPO / 'tests' / 'accounting.toml')
    assert accounting.tier_args(tiers['unit']) == ['tests', '--ignore=tests/integration']
    assert accounting.tier_args(tiers['integration']) == ['tests/integration']
    # The integration flows have nothing that may skip.
    assert not allowed.get('integration')
