"""map_outcomes: a strict fan-out for checks whose every result decides."""

import pytest

from app.concurrency import Outcome, map_outcomes


# Catches a raised check, or one that returns something else, turning into
# None (map_concurrent's best effort), which a caller could read as success.
@pytest.mark.parametrize('concurrency', [1, 4])
def test_map_outcomes_turns_exceptions_into_failures_never_none(concurrency):
    def check(item):
        if item == 'raises':
            raise RuntimeError('boom')
        if item == 'none':
            return None
        if item == 'bool':
            return True
        return Outcome(item == 'ok', '' if item == 'ok' else 'tcp 22')

    items = ['ok', 'raises', 'none', 'bool', 'closed']
    assert map_outcomes(check, items, concurrency=concurrency) == [
        Outcome(True), Outcome(False, 'error'), Outcome(False, 'error'),
        Outcome(False, 'error'), Outcome(False, 'tcp 22')]
    assert map_outcomes(check, []) == []
