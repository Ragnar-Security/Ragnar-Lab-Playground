""".github/scripts/account_tests.py and its pytest plugin ci_inventory keep
CI honest about what it ran.

A test that silently stops running looks like a pass: a skip or an expected
failure nobody allowed, a module skipped at import, a test file outside every
CI selection, a tier no job runs, or a run that collected less than its tier.
These tests plant each violation in a throwaway pytest project, run real
pytest with the plugin, and require the check to fail on it.
"""

import importlib.util
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / '.github' / 'scripts'
WORKFLOW = REPO / '.github' / 'workflows' / 'ci.yml'


def _load_accounting():
    spec = importlib.util.spec_from_file_location('account_tests', SCRIPTS / 'account_tests.py')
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

UNIT_TESTS = """
import unittest

import pytest


def test_runs():
    pass


@pytest.mark.skipif(True, reason='needs a disposable database')
def test_marker_skip():
    pass


def test_body_skip():
    pytest.skip('host runs on UTC')


@pytest.mark.parametrize('value', ['a b', 'x::y'])
def test_odd_ids(value):
    pass


class TestCase(unittest.TestCase):
    def test_unittest_skip(self):
        self.skipTest('optional tool missing')
"""

ALLOWED_SKIPS = {
    ('tests/test_unit.py::test_marker_skip', 'needs a disposable database'),
    ('tests/test_unit.py::test_body_skip', 'host runs on UTC'),
    ('tests/test_unit.py::TestCase::test_unittest_skip', 'optional tool missing'),
}


def _write(root, files):
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(text))


def _allowlist(kind, entries):
    return ''.join(f'\n[[{kind}]]\ntier = "unit"\ntest = "{test}"\nreason = "{reason}"\n'
                   for test, reason in sorted(entries))


@pytest.fixture
def project(tmp_path):
    root = tmp_path / 'project'
    _write(root, {
        'pyproject.toml': '[tool.pytest.ini_options]\n',
        'accounting.toml': TIERS + _allowlist('skip', ALLOWED_SKIPS),
        'tests/test_unit.py': UNIT_TESTS,
        'tests/integration/test_flow.py': 'def test_flow():\n    pass\n',
    })
    return root


def _check_tiers(root):
    tiers, allowed = accounting.load_config(root / 'accounting.toml')
    return accounting.check_tiers(root, tiers, allowed)


def _run(root, *args, workers=None):
    """Run pytest with the plugin as CI does; the ci_inventory record."""
    record = root / 'run.json'
    env = dict(os.environ, CI_INVENTORY=str(record), PYTHONPATH=str(SCRIPTS))
    command = [sys.executable, '-X', 'utf8', '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
               '-p', 'ci_inventory', *args]
    if workers:
        command += ['-n', str(workers)]
    subprocess.run(command, cwd=root, env=env, capture_output=True, encoding='utf-8', check=False)
    return json.loads(record.read_text(encoding='utf-8'))


def _report(root, record):
    _, allowed = accounting.load_config(root / 'accounting.toml')
    return accounting.report('unit', record, allowed)


# --- tier membership -----------------------------------------------------------

def test_every_test_in_exactly_one_tier_passes(project):
    everything, records, problems = _check_tiers(project)
    assert problems == []
    assert len(everything['items']) == 7
    assert records['integration']['items'] == ['tests/integration/test_flow.py::test_flow']
    # Raw ids, as pytest made them: spaces and '::' inside parameters survive.
    assert 'tests/test_unit.py::test_odd_ids[a b]' in records['unit']['items']
    assert 'tests/test_unit.py::test_odd_ids[x::y]' in records['unit']['items']


# Catches a test directory outside every CI selection.
def test_test_outside_every_tier_fails(project):
    _write(project, {'tools/test_orphan.py': 'def test_orphan():\n    pass\n'})
    _, _, problems = _check_tiers(project)
    assert problems == ['tools/test_orphan.py::test_orphan: in no tier, so CI never runs it']


def test_test_in_two_tiers_fails(project):
    _write(project, {'accounting.toml': TIERS.replace('ignore = ["tests/integration"]', '')})
    _, _, problems = _check_tiers(project)
    assert problems == ['tests/integration/test_flow.py::test_flow: '
                        'in more than one tier (integration, unit)']


def test_tier_that_collects_nothing_fails(project):
    (project / 'tests' / 'integration' / 'test_flow.py').unlink()
    _, _, problems = _check_tiers(project)
    assert any('collects no tests' in problem for problem in problems), problems


def test_collection_error_fails(project):
    _write(project, {'tests/test_broken.py': 'import no_such_module_anywhere\n'})
    with pytest.raises(accounting.AccountingError, match='collecting'):
        _check_tiers(project)


# A module that skips itself at import never shows up as a test at all.
def test_module_skipped_during_collection_fails_the_tier_check(project):
    _write(project, {'tests/test_gone.py': """
        import pytest
        pytest.skip('whole module off', allow_module_level=True)

        def test_hidden():
            pass
    """})
    _, _, problems = _check_tiers(project)
    assert problems and all('tests/test_gone.py skipped' in p for p in problems), problems


def test_allowed_skip_naming_no_test_of_its_tier_fails(project):
    _write(project, {'accounting.toml': TIERS + _allowlist(
        'skip', {('tests/test_unit.py::test_marker_skp', 'needs a disposable database')})})
    _, _, problems = _check_tiers(project)
    assert problems == ['allowed skip tests/test_unit.py::test_marker_skp '
                        'is not a test of the unit tier']


# --- the tier inventory and the workflow -----------------------------------------

# Catches a tier that the file defines but no job runs, or a job running a
# tier the file does not account for.
@pytest.mark.parametrize('config', [
    TIERS + '\n[tiers.e2e]\npaths = ["tests/e2e"]\n',
    TIERS.replace('[tiers.integration]\npaths = ["tests/integration"]\n', ''),
    TIERS.replace('tiers.integration', 'tiers.browser'),
])
def test_config_with_other_tiers_is_refused(tmp_path, config):
    path = tmp_path / 'accounting.toml'
    path.write_text(config)
    with pytest.raises(accounting.AccountingError, match='exactly the tiers CI runs'):
        accounting.load_config(path)


def test_workflow_must_select_report_and_compare_both_tiers():
    text = WORKFLOW.read_text(encoding='utf-8')
    assert accounting.check_workflow(text) == []
    dropped = text.replace('account_tests.py report integration', 'true')
    assert accounting.check_workflow(dropped) == [
        'the workflow runs `account_tests.py report` for unit, not unit, integration']
    extra = text + '\n# python3 .github/scripts/account_tests.py args e2e\n'
    assert accounting.check_workflow(extra) == [
        'the workflow runs `account_tests.py args` for e2e, integration, unit, '
        'not unit, integration']


# --- a suite's own run --------------------------------------------------------------

def test_report_accepts_allowed_skips_and_counts_outcomes(project):
    record = _run(project, 'tests', '--ignore=tests/integration')
    lines, problems = _report(project, record)
    assert problems == []
    assert lines[0] == ('unit tier: 6 tests collected: 3 passed, 0 failed, 0 error, '
                        '3 skipped, 0 xfailed, 0 xpassed')
    assert 'xdist workers: none (serial run)' in lines[1]


def test_report_reads_xdist_runs(project):
    record = _run(project, 'tests', '--ignore=tests/integration', workers=2)
    lines, problems = _report(project, record)
    assert problems == []
    assert record['workers'] == 2 and 'xdist workers: 2' in lines[1]
    assert len(record['items']) == 6


# Catches a test that newly skips, the way a missing tool or an import guard
# quietly turns a check off.
def test_report_fails_on_a_skip_not_on_the_allowlist(project):
    _write(project, {'accounting.toml': TIERS + _allowlist(
        'skip', ALLOWED_SKIPS - {('tests/test_unit.py::test_body_skip', 'host runs on UTC')})})
    _, problems = _report(project, _run(project, 'tests', '--ignore=tests/integration'))
    assert problems == ['unexpected skip: tests/test_unit.py::test_body_skip: host runs on UTC']


def test_report_fails_on_an_allowed_test_skipping_for_another_reason(project):
    _write(project, {'accounting.toml': TIERS + _allowlist('skip', (
        ALLOWED_SKIPS - {('tests/test_unit.py::test_marker_skip', 'needs a disposable database')})
        | {('tests/test_unit.py::test_marker_skip', 'MYSQL_URL not set')})})
    _, problems = _report(project, _run(project, 'tests', '--ignore=tests/integration'))
    assert problems == ['unexpected skip: tests/test_unit.py::test_marker_skip: '
                        'needs a disposable database']


def test_report_fails_on_a_module_skipped_during_collection(project):
    _write(project, {'tests/test_gone.py': """
        import pytest
        pytest.skip('whole module off', allow_module_level=True)
    """})
    _, problems = _report(project, _run(project, 'tests', '--ignore=tests/integration'))
    assert len(problems) == 1 and problems[0].startswith(
        'unit run: collector tests/test_gone.py skipped'), problems


XFAIL_TESTS = """
import pytest


@pytest.mark.xfail(reason='known parser bug')
def test_expected_failure():
    assert False


@pytest.mark.xfail(reason='fixed upstream')
def test_unexpected_pass():
    pass
"""


# An expected failure is not a skip: a skip allowlist entry does not cover it,
# and an expected failure that passes is reported.
def test_report_separates_expected_failures_from_skips(project):
    _write(project, {'tests/test_xfail.py': XFAIL_TESTS})
    as_skips = {('tests/test_xfail.py::test_expected_failure', 'known parser bug')}
    _write(project, {'accounting.toml': TIERS + _allowlist('skip', ALLOWED_SKIPS | as_skips)})
    record = _run(project, 'tests', '--ignore=tests/integration')
    assert record['results']['tests/test_xfail.py::test_expected_failure']['outcome'] == 'xfailed'
    assert record['results']['tests/test_xfail.py::test_unexpected_pass']['outcome'] == 'xpassed'
    _, problems = _report(project, record)
    assert problems == [
        'unexpected xfail: tests/test_xfail.py::test_expected_failure: known parser bug',
        'unexpected pass of an expected failure: tests/test_xfail.py::test_unexpected_pass: '
        'fixed upstream']

    _write(project, {'accounting.toml': TIERS + _allowlist('skip', ALLOWED_SKIPS)
                     + _allowlist('xfail', as_skips)})
    _, problems = _report(project, record)
    assert problems == ['unexpected pass of an expected failure: '
                        'tests/test_xfail.py::test_unexpected_pass: fixed upstream']


def test_report_fails_on_a_collected_test_without_a_result(project):
    record = _run(project, 'tests', '--ignore=tests/integration')
    del record['results']['tests/test_unit.py::test_runs']
    _, problems = _report(project, record)
    assert problems == ['tests/test_unit.py::test_runs: collected but never reported']


def test_allowed_skip_that_ran_is_listed_only_for_collected_tests(project):
    _write(project, {'accounting.toml': TIERS + _allowlist('skip', ALLOWED_SKIPS | {
        ('tests/test_unit.py::test_runs', 'not needed'),
        ('tests/test_elsewhere.py::test_other', 'not collected here')})})
    lines, problems = _report(project, _run(project, 'tests/test_unit.py'))
    assert problems == []
    assert '  allowed skip but ran: tests/test_unit.py::test_runs (not needed)' in lines
    assert not any('test_elsewhere' in line for line in lines)


def test_empty_run_fails(project):
    _, problems = accounting.report('integration', _run(project, 'tests/integration', '-k', 'nothing'),
                                    {'skip': {}, 'xfail': {}})
    assert problems == ['the integration run collected no tests']


# --- the run against the tier's expected inventory -------------------------------

# Catches a run that selects less than its tier, for example an added -k or
# --deselect, or a path dropped from the command.
def test_compare_fails_when_the_run_differs_from_the_tier(project):
    _, records, _ = _check_tiers(project)
    expected = {'items': records['unit']['items']}
    full = _run(project, 'tests', '--ignore=tests/integration')
    assert accounting.compare('unit', expected, full) == []
    narrowed = _run(project, 'tests', '--ignore=tests/integration', '--deselect',
                    'tests/test_unit.py::test_runs')
    assert accounting.compare('unit', expected, narrowed) == [
        'unit: tests/test_unit.py::test_runs expected but not run']


def test_report_and_compare_commands_exit_status(project, tmp_path):
    _run(project, 'tests', '--ignore=tests/integration')
    base = ['--root', str(project), '--config', str(project / 'accounting.toml')]
    assert accounting.main([*base, 'report', 'unit', str(project / 'run.json')]) == 0
    _write(project, {'accounting.toml': TIERS})
    assert accounting.main([*base, 'report', 'unit', str(project / 'run.json')]) == 1
    expected = tmp_path / 'expected.json'
    expected.write_text(json.dumps({'items': ['tests/test_unit.py::test_runs']}))
    assert accounting.main([*base, 'compare', 'unit', str(expected),
                            str(project / 'run.json')]) == 1


@pytest.mark.parametrize('entry', [
    'tier = "e2e"\ntest = "tests/x.py::t"\nreason = "r"',
    'tier = "unit"\ntest = "tests/x.py::t"',
])
def test_malformed_allowlist_entry_is_refused(tmp_path, entry):
    config = tmp_path / 'accounting.toml'
    config.write_text(TIERS + f'\n[[xfail]]\n{entry}\n')
    with pytest.raises(accounting.AccountingError, match='malformed'):
        accounting.load_config(config)


def test_committed_config_selects_the_whole_integration_directory():
    tiers, allowed = accounting.load_config(REPO / 'tests' / 'accounting.toml')
    assert accounting.tier_args(tiers['unit']) == ['tests', '--ignore=tests/integration']
    assert accounting.tier_args(tiers['integration']) == ['tests/integration']
    # The integration flows have nothing that may skip or fail.
    assert not allowed['skip'].get('integration') and not allowed['xfail'].get('integration')
