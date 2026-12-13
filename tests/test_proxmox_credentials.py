"""Proxmox API credentials must never reach a log line or a traceback.

A token travels in the Authorization header that proxmoxer builds on each
request. A copied value with a newline or space makes that header invalid,
and the HTTP stack's error repeats the whole header, secret included. The
settings are therefore checked at startup, and every Proxmox error the
service and the orphan reaper log is scrubbed of credential values.
"""

import logging
import traceback
from unittest.mock import patch

import pytest

from app import orphan_reaper, proxmox_service
from tests.test_config import _restore_reloaded_config, reload_config  # noqa: F401

SECRET = '3f2b8c1e-7a4d-4e6f-9b0a-5c8d2e1f4a7b'
VALID = {
    'PROXMOX_HOST': 'pve.example.test',
    'PROXMOX_USER': 'svc@pve',
    'PROXMOX_TOKEN_ID': 'portal',
    'PROXMOX_TOKEN_SECRET': SECRET,
}


def _startup_error(monkeypatch, **overrides):
    cfg = reload_config(monkeypatch, **{**VALID, **overrides})
    with pytest.raises(ValueError) as caught:
        cfg.validate_config()
    return str(caught.value)


def test_a_well_formed_token_passes(monkeypatch):
    reload_config(monkeypatch, **VALID).validate_config()


@pytest.mark.parametrize('key, value', [
    ('PROXMOX_TOKEN_SECRET', SECRET + '\n'),
    ('PROXMOX_TOKEN_SECRET', ' ' + SECRET),
    ('PROXMOX_TOKEN_SECRET', SECRET[:8] + '\t' + SECRET[9:]),
    ('PROXMOX_TOKEN_SECRET', SECRET[:-1] + '\x7f'),
    ('PROXMOX_TOKEN_SECRET', SECRET[:-1] + '\u00e9'),
    ('PROXMOX_TOKEN_ID', 'portal\r'),
    ('PROXMOX_TOKEN_ID', 'svc@pve!portal'),
    ('PROXMOX_TOKEN_ID', 'my token'),
    ('PROXMOX_USER', 'svc@pve\n'),
    ('PROXMOX_USER', 'svc pve@pve'),
])
def test_a_malformed_token_setting_is_refused_naming_only_the_setting(monkeypatch, key, value):
    message = _startup_error(monkeypatch, **{key: value})

    assert key in message
    assert value not in message
    assert SECRET not in message


@pytest.mark.parametrize('present, missing', [
    ('PROXMOX_TOKEN_ID', 'PROXMOX_TOKEN_SECRET'),
    ('PROXMOX_TOKEN_SECRET', 'PROXMOX_TOKEN_ID'),
])
def test_half_a_token_is_refused_even_with_a_password(monkeypatch, present, missing):
    message = _startup_error(monkeypatch, PROXMOX_PASSWORD='fallback-password',
                             **{missing: ''})

    assert missing in message
    assert SECRET not in message


def test_production_wants_a_proxmox_shaped_secret(monkeypatch):
    message = _startup_error(monkeypatch, FLASK_ENV='production',
                             SECRET_KEY='a3f1' * 16, PROXMOX_TOKEN_SECRET='not-a-real-token')

    assert 'PROXMOX_TOKEN_SECRET' in message
    assert 'not-a-real-token' not in message


def test_the_connection_is_refused_before_a_malformed_header_is_built(monkeypatch):
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_ID', 'portal')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_SECRET', SECRET + '\n')
    with patch('app.proxmox_service.ProxmoxAPI') as proxmox_api:
        with pytest.raises(proxmox_service.ProxmoxConnectionError) as caught:
            proxmox_service.get_proxmox_connection()

    proxmox_api.assert_not_called()
    assert 'PROXMOX_TOKEN_SECRET' in str(caught.value)
    assert SECRET not in str(caught.value)


def _formatted(exc):
    return ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))


def test_a_client_error_is_raised_without_the_credential(monkeypatch):
    monkeypatch.setattr(proxmox_service, 'PROXMOX_USER', 'svc@pve')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_ID', 'portal')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_SECRET', SECRET)
    leak = ValueError(f"Invalid header value b'PVEAPIToken=svc@pve!portal={SECRET}'")
    with patch('app.proxmox_service.ProxmoxAPI', side_effect=leak):
        with pytest.raises(proxmox_service.ProxmoxConnectionError) as caught:
            proxmox_service.get_proxmox_connection()

    assert 'Invalid header value' in str(caught.value)
    assert SECRET not in _formatted(caught.value)


def test_a_password_in_a_client_error_is_redacted(monkeypatch):
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_ID', '')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_SECRET', '')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_PASSWORD', 'hunter2-but-longer')
    leak = RuntimeError('login failed for password=hunter2-but-longer')
    with patch('app.proxmox_service.ProxmoxAPI', side_effect=leak):
        with pytest.raises(proxmox_service.ProxmoxConnectionError) as caught:
            proxmox_service.get_proxmox_connection()

    assert 'hunter2-but-longer' not in _formatted(caught.value)


class _LeakyCluster:
    """The cluster/resources call fails the way an invalid header does."""

    def __init__(self, message):
        self.message = message
        self.cluster = self
        self.resources = self

    def get(self, **_kwargs):
        raise ValueError(self.message)


@pytest.mark.parametrize('entry', ['sweep', 'pass'])
def test_the_orphan_reaper_logs_no_credential(app, monkeypatch, caplog, entry):
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_SECRET', SECRET)
    leaky = _LeakyCluster(f"Invalid header value b'PVEAPIToken=svc@pve!portal={SECRET}\\n'")
    caplog.set_level(logging.ERROR, logger=orphan_reaper.logger.name)
    with app.app_context(), patch.object(orphan_reaper, 'ORPHAN_REAPER_ENABLED', True):
        if entry == 'sweep':
            orphan_reaper.reset_reaper_schedule()
            with patch.object(orphan_reaper, 'reap_orphaned_vms',
                              side_effect=ValueError(leaky.message)):
                orphan_reaper.maybe_reap_orphaned_vms(leaky, monotonic_now=1.0)
        else:
            orphan_reaper.reap_orphaned_vms(leaky)

    handler_text = caplog.text
    records = [record for record in caplog.records if record.name == orphan_reaper.logger.name]
    assert records, 'the failure must still be logged'
    for record in records:
        rendered = logging.Formatter().format(record)
        assert SECRET not in rendered
    assert SECRET not in handler_text
    assert 'Invalid header value' in handler_text
