"""pytest plugin: record what a run collected and how each test ended.

    PYTHONPATH=.github/scripts CI_INVENTORY=out.json python -m pytest -p ci_inventory ...

Writes one JSON file at the end of the session:

- "items": every collected test id exactly as pytest made it, in order;
- "collection": every collector that did not collect cleanly (a module
  skipped at import, an import error), which a CI tier never allows;
- "results": per test id, the outcome (passed, failed, error, skipped,
  xfailed, xpassed) and the skip or xfail reason;
- "workers": how many pytest-xdist workers collected, 0 for a serial run.

Under pytest-xdist the controller collects nothing itself: the ids come from
the workers' collections, and the reports from the workers' results, so the
file describes the run that actually happened. .github/scripts/account_tests.py
reads it. Standard library and pytest only.
"""

import json
import os

import pytest

RANK = {'passed': 0, 'skipped': 1, 'xfailed': 1, 'xpassed': 1, 'error': 2, 'failed': 3}


class _Inventory:
    def __init__(self, path):
        self.path = path
        self.items = None
        self.worker_items = {}
        self.collection = []
        self.results = {}

    def _outcome(self, report):
        if report.failed:
            return ('failed' if report.when == 'call' else 'error'), None
        if report.skipped:
            if hasattr(report, 'wasxfail'):
                return 'xfailed', report.wasxfail
            reason = report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
            if reason.startswith('Skipped: '):
                reason = reason[len('Skipped: '):]
            return 'skipped', reason
        if report.when == 'call' and hasattr(report, 'wasxfail'):
            return 'xpassed', report.wasxfail
        return 'passed', None

    @pytest.hookimpl(trylast=True)
    def pytest_collectreport(self, report):
        if not report.passed:
            self.collection.append({
                'nodeid': report.nodeid,
                'outcome': report.outcome,
                'detail': str(report.longrepr)[-2000:],
            })

    def pytest_collection_finish(self, session):
        self.items = [item.nodeid for item in session.items]

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids):
        self.worker_items[node.gateway.id] = list(ids)

    def pytest_runtest_logreport(self, report):
        outcome, reason = self._outcome(report)
        # One test sends a report per phase (setup, call, teardown); the
        # worst phase decides, so a teardown error outranks a passing call.
        previous = self.results.get(report.nodeid)
        if previous is None or RANK[outcome] > RANK[previous['outcome']]:
            self.results[report.nodeid] = {'outcome': outcome, 'reason': reason}

    def pytest_sessionfinish(self, session):
        if self.worker_items:
            # Every worker collects the whole selection; xdist refuses to run
            # when they differ, so any one of them is the run's inventory.
            items = next(iter(self.worker_items.values()))
        else:
            items = self.items or []
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump({
                'items': items,
                'collection': self.collection,
                'results': self.results,
                'workers': len(self.worker_items),
            }, handle, indent=1)


def pytest_configure(config):
    path = os.environ.get('CI_INVENTORY')
    # Only the process that owns the session writes: an xdist worker has
    # `workerinput` and reports to the controller instead.
    if path and not hasattr(config, 'workerinput'):
        config.pluginmanager.register(_Inventory(path), 'ci-inventory-recorder')
