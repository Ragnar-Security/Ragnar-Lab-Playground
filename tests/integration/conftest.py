"""
Integration test fixtures for Playwright browser tests.
Tests run against a live Flask server (either docker-compose.test.yml or local),
or against a portal that they start themselves (live_portal.py, whole_portal.py).
"""
import os
import re
import time

import pytest
import requests


DEFAULT_BASE_URL = 'http://localhost:5099'


@pytest.fixture(scope="session")
def base_url(pytestconfig):
    """Honor TEST_BASE_URL first, then pytest-playwright's --base-url."""
    return (os.getenv('TEST_BASE_URL')
            or pytestconfig.getoption('base_url')
            or DEFAULT_BASE_URL)

@pytest.fixture(scope="session", autouse=True)
def ensure_server(base_url):
    """Fail clearly when the live server never becomes healthy."""
    max_retries = 30
    for _ in range(max_retries):
        try:
            resp = requests.get(f"{base_url}/auth/health", timeout=2)
            if resp.status_code == 200:
                return base_url
        except requests.RequestException:
            pass
        time.sleep(1)
    pytest.fail(f"Test server not available at {base_url}")


# What a browser says when it gets no answer or an error. Tests lose and refuse
# answers on purpose, but never a file of the portal: one that is not there is a
# mistake.
_NO_ANSWER = re.compile(r'Failed to load resource: net::')
_REFUSED = re.compile(r'Failed to load resource: the server responded with a status of')


@pytest.fixture(autouse=True)
def console_errors(browser, monkeypatch):
    """No test passes while a page has an error in its console: a script that
    breaks, something that the content security policy stops, or a script, style
    or font that is missing. Holds for every window of every test."""
    errors = []

    def on_console(message):
        address = message.location.get('url', '')
        is_expected = _NO_ANSWER.match(message.text) or (
            _REFUSED.match(message.text) and '/static/' not in address)
        if message.type == 'error' and not is_expected:
            errors.append(f'{message.text} ({address})')

    new_context = browser.new_context

    def watched_context(**options):
        context = new_context(**options)
        context.on('console', on_console)
        context.on('weberror', lambda problem: errors.append(str(problem.error)))
        return context
    monkeypatch.setattr(browser, 'new_context', watched_context)
    yield errors
    assert not errors
