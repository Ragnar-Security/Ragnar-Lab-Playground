#!/usr/bin/env python3
"""Test tiers and skip accounting for CI.

    python3 .github/scripts/account_tests.py args TIER
    python3 .github/scripts/account_tests.py tiers
    python3 .github/scripts/account_tests.py report TIER JUNIT_XML [--workers N]

tests/accounting.toml is the one definition of the tiers and of the skips a
tier may report.

`args` prints the pytest selection of a tier, one argument per line, for CI
to run. `tiers` collects the whole repository and every tier, and fails when
a collected test belongs to no tier (CI would never run it) or to more than
one, or when a tier collects nothing. `report` prints a tier's counts from
its JUnit XML, the runner's CPU count and the xdist worker count, and fails
on any skip whose test and reason are not both on the tier's allowlist. A
skip nobody expected is a test that silently stopped running.

Test ids come from the `nodeid` property tests/conftest.py records on every
test case; a skipped case without one (a whole module skipped during
collection) cannot match the allowlist and fails. Standard library only.
"""

import argparse
import os
import subprocess
import sys
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CONFIG = 'tests/accounting.toml'


class AccountingError(Exception):
    pass


def load_config(path):
    with open(path, 'rb') as handle:
        data = tomllib.load(handle)
    tiers = data.get('tiers')
    if not isinstance(tiers, dict) or not tiers:
        raise AccountingError(f'{path} defines no [tiers]')
    for name, tier in tiers.items():
        if not tier.get('paths'):
            raise AccountingError(f'tier {name!r} in {path} has no paths')
    allowed = {}
    for entry in data.get('skip', []):
        tier, test, reason = entry.get('tier'), entry.get('test'), entry.get('reason')
        if tier not in tiers or not test or not reason:
            raise AccountingError(f'malformed [[skip]] entry in {path}: {entry!r}')
        if (test, reason) in allowed.setdefault(tier, set()):
            raise AccountingError(f'duplicate [[skip]] entry in {path}: {test}')
        allowed[tier].add((test, reason))
    return tiers, allowed


def tier_args(tier):
    return [*tier['paths'], *(f'--ignore={path}' for path in tier.get('ignore', []))]


def collect(root, args, python=sys.executable):
    """The test ids pytest collects for args, run from root."""
    result = subprocess.run(
        [python, '-X', 'utf8', '-m', 'pytest', '--collect-only', '-q',
         '-p', 'no:cacheprovider', *args],
        cwd=root, capture_output=True, encoding='utf-8')
    # 5: nothing collected, which the caller reports per tier.
    if result.returncode not in (0, 5):
        raise AccountingError(
            f'collecting {" ".join(args)} failed ({result.returncode}):\n'
            f'{result.stdout}{result.stderr}')
    ids = set()
    # -q prints one id per line, then a blank line before the summary and
    # any warnings, whose text is not a list of ids.
    for line in result.stdout.splitlines():
        if not line.strip():
            break
        if '::' in line:
            ids.add(line.strip())
    return ids


def check_tiers(root, tiers, allowed, python=sys.executable):
    """Problems with tier membership, empty when every collected test is in
    exactly one tier and every allowed skip names a test of its tier."""
    everything = collect(root, ['.'], python)
    members = {name: collect(root, tier_args(tier), python) for name, tier in tiers.items()}
    problems = [f'tier {name!r} collects no tests ({" ".join(tier_args(tiers[name]))})'
                for name, ids in members.items() if not ids]
    for test in sorted(everything.union(*members.values())):
        owners = sorted(name for name, ids in members.items() if test in ids)
        if not owners:
            problems.append(f'{test}: in no tier, so CI never runs it')
        elif len(owners) > 1:
            problems.append(f'{test}: in more than one tier ({", ".join(owners)})')
    # A misspelt id would never match, and the skip it meant to allow would
    # fail every run; a deleted test leaves an entry nothing needs.
    for name, entries in sorted(allowed.items()):
        for test, _ in sorted(entries):
            if test not in members[name]:
                problems.append(f'allowed skip {test} is not a test of the {name} tier')
    return everything, members, problems


def read_junit(path):
    """[(test id, outcome, skip reason or None)] from a pytest JUnit XML."""
    root = ET.parse(path).getroot()
    cases = []
    for case in root.iter('testcase'):
        props = {prop.get('name'): prop.get('value') for prop in case.iter('property')}
        test = props.get('nodeid') or (
            f'<no nodeid> {case.get("classname", "")}::{case.get("name", "")}')
        children = {child.tag: child for child in case}
        reason = None
        if 'failure' in children:
            outcome = 'failed'
        elif 'error' in children:
            outcome = 'error'
        elif 'skipped' in children:
            outcome = 'skipped'
            reason = children['skipped'].get('message', '')
            if reason.startswith('Skipped: '):
                reason = reason[len('Skipped: '):]
        else:
            outcome = 'passed'
        cases.append((test, outcome, reason))
    return cases


def unexpected_skips(cases, allowed):
    """Skips whose (test id, reason) pair is not allowed."""
    return [(test, reason) for test, outcome, reason in cases
            if outcome == 'skipped' and (test, reason) not in allowed]


def cpu_count():
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:
        return os.cpu_count()


def report(tier, cases, allowed, workers):
    """(lines to print, problems)."""
    counts = {outcome: 0 for outcome in ('passed', 'failed', 'error', 'skipped')}
    for _, outcome, _ in cases:
        counts[outcome] += 1
    lines = [
        f'{tier} tier: {len(cases)} tests: {counts["passed"]} passed, '
        f'{counts["failed"]} failed, {counts["error"]} errors, {counts["skipped"]} skipped',
        f'runner CPUs: {cpu_count()}; xdist workers: {workers}',
    ]
    problems = []
    if not cases:
        problems.append(f'the {tier} report holds no test cases')
    bad = unexpected_skips(cases, allowed)
    skipped = {(test, reason) for test, outcome, reason in cases if outcome == 'skipped'}
    lines += [f'  allowed skip: {test}: {reason}' for test, reason in sorted(skipped - set(bad))]
    problems += [f'unexpected skip: {test}: {reason}' for test, reason in bad]
    for test, reason in sorted(allowed - skipped):
        lines.append(f'  allowed but ran: {test} ({reason})')
    return lines, problems


def _summary(lines):
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if path:
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write('\n'.join(['```', *lines, '```', '']))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--root', default=str(REPO))
    parser.add_argument('--config', default=None,
                        help=f'default: <root>/{CONFIG}')
    sub = parser.add_subparsers(dest='command', required=True)
    sub_args = sub.add_parser('args')
    sub_args.add_argument('tier')
    sub.add_parser('tiers')
    sub_report = sub.add_parser('report')
    sub_report.add_argument('tier')
    sub_report.add_argument('junit')
    sub_report.add_argument('--workers', default='none (serial run)')
    args = parser.parse_args(argv)

    root = Path(args.root)
    try:
        tiers, allowed = load_config(args.config or root / CONFIG)
        if args.command == 'args':
            if args.tier not in tiers:
                raise AccountingError(f'unknown tier {args.tier!r}; known: {", ".join(tiers)}')
            print('\n'.join(tier_args(tiers[args.tier])))
            return 0
        if args.command == 'tiers':
            everything, members, problems = check_tiers(root, tiers, allowed)
            lines = [f'collected from the repository root: {len(everything)} tests']
            lines += [f'{name} tier: {len(ids)} tests' for name, ids in members.items()]
        else:
            if args.tier not in tiers:
                raise AccountingError(f'unknown tier {args.tier!r}; known: {", ".join(tiers)}')
            lines, problems = report(args.tier, read_junit(args.junit),
                                     allowed.get(args.tier, set()), args.workers)
    except (AccountingError, OSError, ET.ParseError, tomllib.TOMLDecodeError) as error:
        print(f'::error::{error}')
        return 1

    print('\n'.join(lines))
    for problem in problems:
        print(f'::error::{problem}')
    _summary(lines + [f'ERROR: {problem}' for problem in problems])
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
