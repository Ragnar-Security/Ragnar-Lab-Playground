"""scripts/accept_lab_network.py records that the jumpbox serves the lab-hosts
file the portal would render, and that no MAC on the cluster already uses a
lab family, before any lab may use fixed addresses or lab DNS."""

import importlib
from datetime import datetime

import pytest

from app import lab_network
from app.models import LabNetworkActivation, VMRecord, db
from scripts import accept_lab_network
from tests.test_live_contract_guards import FakeProxmox


def _config():
    return importlib.import_module('app.config')


@pytest.fixture
def site(app, monkeypatch):
    monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', '10-29')
    fake = FakeProxmox([{'vmid': 9001, 'name': 'lab-template', 'node': 'node1', 'template': 1}])
    fake.cluster_options = {'mac_prefix': 'BC:24:11'}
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


def test_accept_refuses_unowned_family_mac(site, capsys):
    app, fake, expected = site
    # A template NIC in the fixed family: never owned by a portal record.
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


def test_accept_allows_family_macs_on_live_portal_records(site):
    app, fake, expected = site
    fake.add_guest(70123, 'group-team-a-dc', status='running')
    fake.guests[70123]['config']['net1'] = 'virtio,bridge=vmbr1,tag=242,macaddr=02:4c:0a:00:f2:0a'
    with app.app_context():
        now = datetime.now()
        db.session.add(VMRecord(vmid=70123, vm_name='group-team-a-dc', vm_type='qemu',
                                node='node1', template_name='Lab/dc', student_name='team-a',
                                created_at=now, expires_at=now, is_entry_point=False))
        db.session.commit()
    assert accept_lab_network.main([expected, '--apply']) == 0
    assert _recorded(app) == expected

    # Once the record is destroyed, the same MAC is unowned.
    with app.app_context():
        VMRecord.query.filter_by(vmid=70123).one().destroyed = True
        db.session.commit()
    assert accept_lab_network.main([expected]) == 1
