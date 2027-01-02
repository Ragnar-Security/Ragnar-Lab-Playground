"""scripts/accept_lab_network.py records that the jumpbox serves the lab-hosts
file the portal would render, and that no MAC on the cluster already uses a
lab family, before any lab may use fixed addresses or lab DNS. It accepts only
a credential that provably sees the whole cluster."""

import importlib
from datetime import datetime

import pytest

from app import lab_network
from app.models import LabNetworkActivation, VMRecord, db
from scripts import accept_lab_network
from tests.test_live_contract_guards import FakeProxmox

AUDIT_ENV = ('PROXMOX_AUDIT_USER', 'PROXMOX_AUDIT_TOKEN_ID', 'PROXMOX_AUDIT_TOKEN_SECRET')


def _config():
    return importlib.import_module('app.config')


@pytest.fixture
def site(app, monkeypatch):
    monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', '10-29')
    for name in AUDIT_ENV:
        monkeypatch.delenv(name, raising=False)
    fake = FakeProxmox([{'vmid': 9001, 'name': 'lab-template', 'node': 'node1', 'template': 1}])
    fake.cluster_options = {'mac_prefix': 'BC:24:11'}
    fake.permissions = {'/': {'Sys.Audit': 1}, '/vms': {'VM.Audit': 1}}
    fake.guests[9001]['config']['net0'] = 'virtio=BC:24:11:00:00:01,bridge=vmbr1'
    monkeypatch.setattr(accept_lab_network, 'create_app', lambda **kwargs: app)
    monkeypatch.setattr(accept_lab_network, 'get_proxmox_connection', lambda: fake)
    with app.app_context():
        expected = lab_network.site_fingerprint()
    return app, fake, expected


def _recorded(app):
    with app.app_context():
        row = db.session.get(LabNetworkActivation, 1)
        return row.fingerprint if row else None


def test_accept_records_only_a_matching_fingerprint(site, capsys):
    app, fake, expected = site
    assert accept_lab_network.main(['0' * 64, '--apply']) == 1
    assert 'differs' in capsys.readouterr().err
    assert _recorded(app) is None

    assert accept_lab_network.main([expected]) == 0
    assert 'dry run' in capsys.readouterr().out
    assert _recorded(app) is None

    assert accept_lab_network.main([expected.upper(), '--apply']) == 0
    assert _recorded(app) == expected
    with app.app_context():
        assert lab_network.activation_error() is None

    for bad in ('not-a-fingerprint', 'a' * 63):
        assert accept_lab_network.main([bad, '--apply']) == 2


def test_accept_refuses_without_the_portal_setting(site, monkeypatch, capsys):
    app, fake, expected = site
    monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', '')
    assert accept_lab_network.main([expected, '--apply']) == 2
    assert 'LAB_FIXED_HOSTS' in capsys.readouterr().err
    assert _recorded(app) is None


@pytest.mark.parametrize('prefix', ['02:4C', '06:4c:00', '0A', '02'])
def test_accept_refuses_overlapping_mac_prefix(site, prefix, capsys):
    app, fake, expected = site
    fake.cluster_options = {'mac_prefix': prefix}
    assert accept_lab_network.main([expected, '--apply']) == 1
    assert 'mac_prefix' in capsys.readouterr().err
    assert _recorded(app) is None


# Catches activation on a partial view: Proxmox hides mac_prefix without
# Sys.Audit on / and lists only the guests a credential has VM.Audit on, so
# an absent prefix or missing privilege is a refusal that says what to grant.
@pytest.mark.parametrize('options, permissions, fragment', [
    ({}, {'/': {'Sys.Audit': 1}, '/vms': {'VM.Audit': 1}}, 'mac_prefix'),
    ({'mac_prefix': 'BC:24:11'}, {'/': {}, '/vms': {'VM.Audit': 1}}, 'Sys.Audit on /'),
    ({'mac_prefix': 'BC:24:11'}, {'/': {'Sys.Audit': 1}, '/vms': {}}, 'VM.Audit on /vms'),
    ({'mac_prefix': 'BC:24:11'}, {'/': {'Sys.Audit': 0}, '/vms': {'VM.Audit': 0}}, 'VM.Audit on /vms'),
])
def test_accept_refuses_an_incomplete_cluster_view(site, options, permissions, fragment, capsys):
    app, fake, expected = site
    fake.cluster_options = options
    fake.permissions = permissions
    assert accept_lab_network.main([expected, '--apply']) == 1
    err = capsys.readouterr().err
    assert fragment in err and 'PROXMOX_AUDIT_TOKEN_ID' in err
    assert _recorded(app) is None


def test_accepts_sys_audit_scoped_to_root_without_propagation(site):
    app, fake, expected = site
    fake.permissions = {'/': {'Sys.Audit': 0}, '/vms': {'VM.Audit': 1}}
    assert accept_lab_network.main([expected, '--apply']) == 0
    assert _recorded(app) == expected


# Catches the portal's own token being widened for a one-off check: a
# separate audit token, when given, is the only credential the script uses.
def test_accept_uses_the_separate_audit_credential(site, monkeypatch):
    app, fake, expected = site
    built = []

    def audit_api(host, **kwargs):
        built.append((host, kwargs))
        return fake

    monkeypatch.setattr(accept_lab_network, 'ProxmoxAPI', audit_api)
    monkeypatch.setattr(accept_lab_network, 'get_proxmox_connection',
                        lambda: pytest.fail('the portal credential was used'))
    monkeypatch.setattr(_config(), 'PROXMOX_HOST', 'proxmox.example.test')
    monkeypatch.setenv('PROXMOX_AUDIT_USER', 'auditor@pve')
    monkeypatch.setenv('PROXMOX_AUDIT_TOKEN_ID', 'lab-audit')
    monkeypatch.setenv('PROXMOX_AUDIT_TOKEN_SECRET', 'placeholder-secret')
    assert accept_lab_network.main([expected, '--apply']) == 0
    [(host, kwargs)] = built
    assert host == 'proxmox.example.test'
    assert (kwargs['user'], kwargs['token_name'], kwargs['token_value']) == (
        'auditor@pve', 'lab-audit', 'placeholder-secret')


def test_accept_refuses_a_partial_audit_credential(site, monkeypatch, capsys):
    app, fake, expected = site
    monkeypatch.setenv('PROXMOX_AUDIT_TOKEN_ID', 'lab-audit')
    assert accept_lab_network.main([expected, '--apply']) == 2
    err = capsys.readouterr().err
    assert 'PROXMOX_AUDIT_USER' in err and 'placeholder' not in err
    assert _recorded(app) is None


# Catches a pasted line break in the audit token ending in a traceback that
# quotes the whole Authorization header, token included.
@pytest.mark.parametrize('name, value', [
    ('PROXMOX_AUDIT_TOKEN_SECRET', 'placeholder\nsecret'),
    ('PROXMOX_AUDIT_TOKEN_ID', 'placeholder\nid'),
    ('PROXMOX_AUDIT_USER', 'placeholder\n@pve'),
])
def test_accept_refuses_a_malformed_audit_credential_without_showing_it(
        site, monkeypatch, capsys, name, value):
    app, _fake, expected = site
    monkeypatch.setattr(_config(), 'PROXMOX_HOST', 'proxmox.example.test')
    for key, good in zip(AUDIT_ENV, ('auditor@pve', 'lab-audit', 'placeholder-secret')):
        monkeypatch.setenv(key, value if key == name else good)
    assert accept_lab_network.main([expected, '--apply']) == 2
    err = capsys.readouterr().err
    assert name in err and 'placeholder' not in err
    assert _recorded(app) is None


def test_accept_refuses_unowned_family_mac(site, capsys):
    app, fake, expected = site
    # A template NIC in the fixed family.
    fake.guests[9001]['config']['net1'] = 'virtio,bridge=vmbr1,tag=242,macaddr=02:4C:00:00:F2:0A'
    assert accept_lab_network.main([expected, '--apply']) == 1
    err = capsys.readouterr().err
    assert '9001' in err and '02:4c:00:00:f2:0a' in err
    assert _recorded(app) is None

    # A container's hwaddr is read too.
    del fake.guests[9001]['config']['net1']
    fake.add_guest(9100, 'ct', vm_type='lxc')
    fake.guests[9100]['config']['net0'] = 'name=eth0,bridge=vmbr1,hwaddr=06:4C:0A:00:23:8C,ip=dhcp'
    assert accept_lab_network.main([expected, '--apply']) == 1
    assert '9100' in capsys.readouterr().err


# Catches a family MAC hidden by a pending edit, or one about to be applied:
# both the running and the pending NIC configuration are read.
@pytest.mark.parametrize('current, pending', [
    ('virtio=02:4C:00:00:F2:0A,bridge=vmbr1', 'virtio=BC:24:11:00:00:02,bridge=vmbr1'),
    ('virtio=BC:24:11:00:00:02,bridge=vmbr1', 'virtio=0A:4C:00:01:11:EB,bridge=vmbr1'),
])
def test_accept_reads_current_and_pending_nic_config(site, current, pending, capsys):
    app, fake, expected = site
    fake.add_guest(7001, 'other')
    fake.guests[7001]['config']['net0'] = current
    fake.guests[7001]['pending'] = {'net0': pending}
    assert accept_lab_network.main([expected, '--apply']) == 1
    assert '7001' in capsys.readouterr().err
    assert _recorded(app) is None


# Catches a VMID-only ownership exception: until the clone path can prove
# which generated MAC a record owns, every existing family MAC is refused,
# including one on a guest a live portal record names.
def test_accept_refuses_family_macs_even_on_live_portal_records(site):
    app, fake, expected = site
    fake.add_guest(70123, 'group-team-a-dc', status='running')
    fake.guests[70123]['config']['net1'] = 'virtio,bridge=vmbr1,tag=242,macaddr=02:4c:0a:00:f2:0a'
    with app.app_context():
        now = datetime.now()
        db.session.add(VMRecord(vmid=70123, vm_name='group-team-a-dc', vm_type='qemu',
                                node='node1', template_name='Lab/dc', student_name='team-a',
                                created_at=now, expires_at=now, is_entry_point=False))
        db.session.commit()
    assert accept_lab_network.main([expected, '--apply']) == 1
    assert _recorded(app) is None
