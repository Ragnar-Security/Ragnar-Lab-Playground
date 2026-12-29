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


def test_the_connection_is_refused_before_a_malformed_header_is_built(monkeypatch, caplog):
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_ID', 'portal')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_SECRET', SECRET + '\n')
    with patch('app.proxmox_service.ProxmoxAPI') as proxmox_api:
        with pytest.raises(proxmox_service.ProxmoxConnectionError) as caught:
            proxmox_service.get_proxmox_connection()

    proxmox_api.assert_not_called()
    assert 'PROXMOX_TOKEN_SECRET' in caplog.text
    assert 'PROXMOX_TOKEN_SECRET' in caught.value.detail
    assert SECRET not in caplog.text + str(caught.value) + caught.value.detail


def _formatted(exc):
    return ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))


def test_a_client_error_is_raised_without_the_credential(monkeypatch, caplog):
    monkeypatch.setattr(proxmox_service, 'PROXMOX_USER', 'svc@pve')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_ID', 'portal')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_SECRET', SECRET)
    leak = ValueError(f"Invalid header value b'PVEAPIToken=svc@pve!portal={SECRET}'")
    with patch('app.proxmox_service.ProxmoxAPI', side_effect=leak):
        with pytest.raises(proxmox_service.ProxmoxConnectionError) as caught:
            proxmox_service.get_proxmox_connection()

    assert 'Invalid header value' in caplog.text
    assert 'Invalid header value' in caught.value.detail
    assert SECRET not in caplog.text + _formatted(caught.value) + caught.value.detail


def test_a_password_in_a_client_error_is_redacted(monkeypatch, caplog):
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_ID', '')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_SECRET', '')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_PASSWORD', 'hunter2-but-longer')
    leak = RuntimeError('login failed for password=hunter2-but-longer')
    with patch('app.proxmox_service.ProxmoxAPI', side_effect=leak):
        with pytest.raises(proxmox_service.ProxmoxConnectionError) as caught:
            proxmox_service.get_proxmox_connection()

    assert 'login failed' in caplog.text
    assert 'hunter2-but-longer' not in caplog.text + _formatted(caught.value)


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


# ---- every user and token Proxmox itself accepts ---------------------------
#
# Proxmox's user schema allows any character but whitespace, ':' and '/' in
# the user part, '!' included; it splits a token ID at the last '!'.


@pytest.mark.parametrize('user', ['svc!ops@pve', 'a@b@pve', 'jdoe@my-ldap.1'])
def test_every_proxmox_user_id_passes(monkeypatch, user):
    reload_config(monkeypatch, **{**VALID, 'PROXMOX_USER': user}).validate_config()


def test_a_token_owner_with_an_exclamation_mark_can_connect(monkeypatch):
    monkeypatch.setattr(proxmox_service, 'PROXMOX_USER', 'svc!ops@pve')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_ID', 'portal')
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_SECRET', SECRET)
    with patch('app.proxmox_service.ProxmoxAPI') as proxmox_api:
        proxmox_service.get_proxmox_connection()

    assert proxmox_api.call_args.kwargs['user'] == 'svc!ops@pve'


@pytest.mark.parametrize('key, value', [
    ('PROXMOX_USER', 'svc:ops@pve'),
    ('PROXMOX_USER', 'svc/ops@pve'),
    ('PROXMOX_USER', 'svc@1realm'),
    ('PROXMOX_USER', 'svc\x01@pve'),
    ('PROXMOX_TOKEN_ID', 'p'),
])
def test_what_proxmox_refuses_is_refused(monkeypatch, key, value):
    assert key in _startup_error(monkeypatch, **{key: value})


# ---- the cluster inventory -------------------------------------------------


class _FailingInventory:
    """A client whose cluster/resources call fails quoting its header."""

    def __init__(self):
        self.cluster = self
        self.resources = self

    def get(self, **_kwargs):
        error = ValueError(f"Invalid header value b'PVEAPIToken=svc@pve!portal={SECRET}\\r\\n'")
        error.status_code = 404
        raise error


def _every_text(error):
    """Message and traceback of `error` and of everything chained to it."""
    seen = []
    while error is not None and error not in seen:
        seen.append(error)
        error = error.__cause__ or error.__context__
    return ''.join(str(item) + ''.join(traceback.format_exception(
        type(item), item, item.__traceback__)) for item in seen)


@pytest.fixture
def cold_inventory(monkeypatch):
    monkeypatch.setattr(proxmox_service, 'PROXMOX_TOKEN_SECRET', SECRET)
    proxmox_service.reset_cluster_vm_index()
    yield _FailingInventory()
    proxmox_service.reset_cluster_vm_index()


@pytest.mark.parametrize('allow_stale', [True, False])
def test_a_cold_inventory_failure_is_raised_without_the_credential(cold_inventory, allow_stale):
    with pytest.raises(Exception) as caught:
        proxmox_service.get_cluster_vm_index(cold_inventory, allow_stale=allow_stale)

    assert SECRET not in _every_text(caught.value)
    assert 'Invalid header value' in str(caught.value)
    # What callers decide on survives: a 404 still reads as "may be absent".
    assert proxmox_service.is_proxmox_not_found(caught.value)


def test_the_backend_logs_a_cold_inventory_failure_without_the_credential(
        cold_inventory, caplog):
    from app.backends.proxmox import ProxmoxBackend
    backend = ProxmoxBackend(client=cold_inventory)
    caplog.set_level(logging.DEBUG)

    assert backend._display_index() is None
    with pytest.raises(Exception) as listing:
        backend.list_managed()
    from app.backends.base import ManagedResource
    with pytest.raises(Exception) as deleting:
        backend.delete_resource(ManagedResource(
            backend=backend.name, kind='instance', provider_id='700', name='x', vmid=700))

    assert 'cluster inventory unavailable' in caplog.text
    assert SECRET not in caplog.text
    assert SECRET not in _every_text(listing.value)
    assert SECRET not in _every_text(deleting.value)


def test_a_route_logs_a_cold_inventory_failure_without_the_credential(cold_inventory, caplog):
    from app.routes import utils

    class _Unreadable(_FailingInventory):
        def nodes(self, _node):
            return self

        def qemu(self, _vmid):
            return self

        @property
        def config(self):
            return self

        def get(self, **kwargs):
            if 'type' in kwargs:
                return super().get(**kwargs)
            raise RuntimeError("500 Internal Server Error: Configuration file "
                               "'nodes/pve/qemu-server/700.conf' does not exist")

    caplog.set_level(logging.DEBUG)
    utils._verify_vm_exists(_Unreadable(), 'pve', 700, 'qemu')

    assert 'inventory is unavailable' in caplog.text
    assert SECRET not in caplog.text
