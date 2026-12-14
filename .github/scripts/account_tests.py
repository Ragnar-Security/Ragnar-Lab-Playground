#!/usr/bin/env python3
"""Test tiers and test accounting for CI.

    python3 .github/scripts/account_tests.py args TIER
    python3 .github/scripts/account_tests.py tiers [--out DIR]
    python3 .github/scripts/account_tests.py report TIER RUN_JSON
    python3 .github/scripts/account_tests.py compare TIER EXPECTED_JSON RUN_JSON

tests/accounting.toml is the one inventory of the tiers and of the skips and
expected failures a tier may report. CI runs exactly two tiers, `unit` and
`integration`, so the file must define exactly those, and the workflow must
select, report and compare each of them through this script.

`args` prints a tier's pytest selection, one argument per line. `tiers`
collects the repository root and every tier with the ci_inventory plugin and
fails when a collected test belongs to no tier or to two, when a tier
collects a test twice or nothing at all, when any collector is skipped or
broken, or when an allowlist entry names no test of its tier; with --out it
writes each tier's expected inventory. `report` reads the record
ci_inventory wrote for a suite's run: it prints the counts, the CPU count
and the xdist worker count, and fails on a broken or skipped collector, a
collected test without a result, a skip or an expected failure that is not
allowed with exactly that test id and reason, and on any unexpected pass of
an expected failure. `compare` fails unless the run collected exactly the
tier's expected inventory. Standard library only.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = Path(__file__).resolve().parent
CONFIG = 'tests/accounting.toml'
WORKFLOW = '.github/workflows/ci.yml'
TIERS = ('unit', 'integration')
OUTCOMES = ('passed', 'failed', 'error', 'skipped', 'xfailed', 'xpassed')


class AccountingError(Exception):
    pass


def load_config(path):
    """(tiers, {'skip': {tier: {(id, reason)}}, 'xfail': {...}})."""
    with open(path, 'rb') as handle:
        data = tomllib.load(handle)
    tiers = data.get('tiers')
    if not isinstance(tiers, dict) or sorted(tiers) != sorted(TIERS):
        raise AccountingError(
            f'{path} must define exactly the tiers CI runs ({", ".join(TIERS)}), '
            f'not {", ".join(sorted(tiers or {})) or "none"}')
    for name, tier in tiers.items():
        if not tier.get('paths'):
            raise AccountingError(f'tier {name!r} in {path} has no paths')
    allowed = {'skip': {}, 'xfail': {}}
    for kind in allowed:
        for entry in data.get(kind, []):
            tier, test, reason = entry.get('tier'), entry.get('test'), entry.get('reason')
            if tier not in tiers or not test or not reason:
                raise AccountingError(f'malformed [[{kind}]] entry in {path}: {entry!r}')
            if (test, reason) in allowed[kind].setdefault(tier, set()):
                raise AccountingError(f'duplicate [[{kind}]] entry in {path}: {test}')
            allowed[kind][tier].add((test, reason))
    return tiers, allowed


def check_workflow(text):
    """Problems unless the workflow selects, reports and compares exactly
    the configured tiers through this script."""
    problems = []
    for command in ('args', 'report', 'compare'):
        used = set(re.findall(rf'account_tests\.py {command} ([\w-]+)', text))
        if used != set(TIERS):
            problems.append(f'the workflow runs `account_tests.py {command}` for '
                            f'{", ".join(sorted(used)) or "no tier"}, not {", ".join(TIERS)}')
    return problems


def tier_args(tier):
    return [*tier['paths'], *(f'--ignore={path}' for path in tier.get('ignore', []))]


def collect(root, args, python=sys.executable):
    """The ci_inventory record of collecting args from root."""
    with tempfile.TemporaryDirectory() as scratch:
        record = Path(scratch) / 'inventory.json'
        env = dict(os.environ, CI_INVENTORY=str(record),
                   PYTHONPATH=os.pathsep.join(filter(None, [str(SCRIPTS),
                                                             os.environ.get('PYTHONPATH')])))
        result = subprocess.run(
            [python, '-X', 'utf8', '-m', 'pytest', '--collect-only', '-q',
             '-p', 'no:cacheprovider', '-p', 'ci_inventory', *args],
            cwd=root, env=env, capture_output=True, encoding='utf-8')
        # 5: nothing collected, which the caller reports per tier.
        if result.returncode not in (0, 5) or not record.exists():
            raise AccountingError(
                f'collecting {" ".join(args)} failed ({result.returncode}):\n'
                f'{result.stdout}{result.stderr}')
        return json.loads(record.read_text(encoding='utf-8'))


def _collection_problems(label, record):
    return [f'{label}: collector {entry["nodeid"] or "(session)"} {entry["outcome"]}: '
            f'{entry["detail"].splitlines()[-1] if entry["detail"] else ""}'
            for entry in record.get('collection', [])]


def _duplicates(label, items):
    seen, twice = set(), set()
    for test in items:
        (twice if test in seen else seen).add(test)
    return [f'{label}: {test} collected more than once' for test in sorted(twice)]


def check_tiers(root, tiers, allowed, python=sys.executable):
    """(root record, {tier: record}, problems)."""
    everything = collect(root, ['.'], python)
    records = {name: collect(root, tier_args(tier), python) for name, tier in tiers.items()}
    problems = _collection_problems('repository root', everything)
    members = {}
    for name, record in records.items():
        problems += _collection_problems(f'{name} tier', record)
        problems += _duplicates(f'{name} tier', record['items'])
        members[name] = set(record['items'])
        if not members[name]:
            problems.append(f'tier {name!r} collects no tests ({" ".join(tier_args(tiers[name]))})')
    for test in sorted(set(everything['items']).union(*members.values())):
        owners = sorted(name for name, ids in members.items() if test in ids)
        if not owners:
            problems.append(f'{test}: in no tier, so CI never runs it')
        elif len(owners) > 1:
            problems.append(f'{test}: in more than one tier ({", ".join(owners)})')
    # A misspelt id never matches, so the entry allows nothing; a deleted test
    # leaves an entry nothing needs.
    for kind, by_tier in sorted(allowed.items()):
        for name, entries in sorted(by_tier.items()):
            for test, _ in sorted(entries):
                if test not in members[name]:
                    problems.append(f'allowed {kind} {test} is not a test of the {name} tier')
    return everything, records, problems


def cpu_count():
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:
        return os.cpu_count()


def report(tier, record, allowed):
    """(lines to print, problems) for one suite run's ci_inventory record."""
    items = record.get('items', [])
    results = record.get('results', {})
    counts = dict.fromkeys(OUTCOMES, 0)
    for result in results.values():
        counts[result['outcome']] += 1
    workers = record.get('workers', 0)
    lines = [
        f'{tier} tier: {len(items)} tests collected: '
        + ', '.join(f'{counts[outcome]} {outcome}' for outcome in OUTCOMES),
        f'runner CPUs: {cpu_count()}; xdist workers: {workers or "none (serial run)"}',
    ]
    problems = _collection_problems(f'{tier} run', record)
    problems += _duplicates(f'{tier} run', items)
    if not items:
        problems.append(f'the {tier} run collected no tests')
    problems += [f'{test}: collected but never reported' for test in items if test not in results]
    problems += [f'{test}: reported but not collected' for test in sorted(results)
                 if test not in set(items)]
    seen = {'skip': set(), 'xfail': set()}
    for test in items:
        result = results.get(test)
        if result is None:
            continue
        outcome, reason = result['outcome'], result['reason']
        if outcome == 'skipped':
            kind = 'skip'
        elif outcome == 'xfailed':
            kind = 'xfail'
        elif outcome == 'xpassed':
            problems.append(f'unexpected pass of an expected failure: {test}: {reason}')
            continue
        else:
            continue
        if (test, reason) in allowed[kind].get(tier, set()):
            seen[kind].add((test, reason))
            lines.append(f'  allowed {kind}: {test}: {reason}')
        else:
            problems.append(f'unexpected {kind}: {test}: {reason}')
    collected = set(items)
    for kind in seen:
        for test, reason in sorted(allowed[kind].get(tier, set()) - seen[kind]):
            # Only a test this run collected can have "run"; a docs-only run
            # collects a subset and says nothing about the others.
            if test in collected:
                lines.append(f'  allowed {kind} but ran: {test} ({reason})')
    return lines, problems


def compare(tier, expected, run):
    """Problems unless the run collected exactly the expected inventory."""
    expected_items, run_items = set(expected['items']), set(run['items'])
    return ([f'{tier}: {test} expected but not run' for test in sorted(expected_items - run_items)]
            + [f'{tier}: {test} run but not in the tier' for test in sorted(run_items - expected_items)])


def _read_json(path):
    with open(path, encoding='utf-8') as handle:
        return json.load(handle)


def _summary(lines):
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if path:
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write('\n'.join(['```', *lines, '```', '']))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--root', default=str(REPO))
    parser.add_argument('--config', default=None, help=f'default: <root>/{CONFIG}')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('args').add_argument('tier', choices=TIERS)
    sub_tiers = sub.add_parser('tiers')
    sub_tiers.add_argument('--workflow', default=None, help=f'default: <root>/{WORKFLOW}')
    sub_tiers.add_argument('--out', default=None, help='write <tier>.json inventories here')
    sub_report = sub.add_parser('report')
    sub_report.add_argument('tier', choices=TIERS)
    sub_report.add_argument('run')
    sub_compare = sub.add_parser('compare')
    sub_compare.add_argument('tier', choices=TIERS)
    sub_compare.add_argument('expected')
    sub_compare.add_argument('run')
    args = parser.parse_args(argv)

    root = Path(args.root)
    try:
        tiers, allowed = load_config(args.config or root / CONFIG)
        if args.command == 'args':
            print('\n'.join(tier_args(tiers[args.tier])))
            return 0
        if args.command == 'tiers':
            workflow = Path(args.workflow or root / WORKFLOW).read_text(encoding='utf-8')
            problems = check_workflow(workflow)
            everything, records, more = check_tiers(root, tiers, allowed)
            problems += more
            lines = [f'collected from the repository root: {len(everything["items"])} tests']
            lines += [f'{name} tier: {len(record["items"])} tests' for name, record in records.items()]
            if args.out:
                Path(args.out).mkdir(parents=True, exist_ok=True)
                for name, record in records.items():
                    with open(Path(args.out) / f'{name}.json', 'w', encoding='utf-8') as handle:
                        json.dump({'items': record['items']}, handle, indent=1)
        elif args.command == 'report':
            lines, problems = report(args.tier, _read_json(args.run), allowed)
        else:
            problems = compare(args.tier, _read_json(args.expected), _read_json(args.run))
            lines = [f'{args.tier} tier: the run collected '
                     f'{"exactly" if not problems else "not"} the expected inventory']
    except (AccountingError, OSError, ValueError, KeyError, tomllib.TOMLDecodeError) as error:
        print(f'::error::{error}')
        return 1

    print('\n'.join(lines))
    for problem in problems:
        print(f'::error::{problem}')
    _summary(lines + [f'ERROR: {problem}' for problem in problems])
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
