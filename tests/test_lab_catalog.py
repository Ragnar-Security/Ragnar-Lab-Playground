"""Multi-machine lab keys in the catalog: `address` and `start_after`/`ready`
on a machine, `dns` on a group. One function, lab_catalog_errors, checks them
with the real deployment context in every place a group is used, and a lab
without them behaves exactly as before on any site."""

import copy
import hashlib
import importlib
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from app import lab_network, lab_order
from app.lab_readiness import ReadyCheck, parse_ready
from app.models import KothGame, LabNetworkActivation, VMIDReservation, VMRecord, db
from app.routes import vm_creation
from app.template_manager import validate_template_config
from tests.test_admin_only_groups import (  # noqa: F401  (portal is a fixture)
    DEFAULT_CATALOG, _koth_game, _post, catalog, machine, portal,
)

ROOT = Path(__file__).resolve().parent.parent
NETGEN = ROOT / 'scripts' / 'jumpbox_netgen.py'
ORIGIN_MAIN_PAYLOAD = ROOT / 'tests' / 'fixtures' / 'lab_catalog_templates_payload.json'

PX = {'backend': 'proxmox', 'koth': False}
PX_UNSET = {**PX, 'fixed': ''}
KOTH = {'backend': 'proxmox', 'koth': True}
AWS = {'backend': 'aws', 'koth': False}


def _config():
    return importlib.import_module('app.config')


def m(name, **keys):
    entry = {'name': name, 'type': 'qemu', 'memory': 1024, 'cores': 1, 'storage': 10,
             'template_locations': {'node1': 9001}}
    entry.update(keys)
    return entry


def lab(*machines, dns=None, name='Lab'):
    group = {'display_name': name, 'enabled': True, 'group_mode': True,
             'templates': [copy.deepcopy(machine) for machine in machines]}
    group['templates'][0].setdefault('entry_point', True)
    if dns is not None:
        group['dns'] = dns
    return group


def chain_of_waves(count, *, timeout):
    machines = [m('w0', ready={'agent': True, 'timeout_seconds': timeout})]
    for i in range(1, count):
        machines.append(m(f'w{i}', start_after=[f'w{i - 1}'],
                          ready={'agent': True, 'timeout_seconds': timeout}))
    return machines


def directory_lab():
    """A directory server, a member that waits for it, and an entry point."""
    return lab(m('jump', entry_point=True),
               m('dc', entry_point=False, address=10,
                 ready={'tcp': [53, 88, 389], 'timeout_seconds': 900}),
               m('member', entry_point=False, address=20, start_after=['dc']),
               dns='dc')


@pytest.fixture
def fixed_hosts_10_29(monkeypatch):
    monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', '10-29')


def _activate(app):
    with app.app_context():
        db.session.add(LabNetworkActivation(
            id=1, fingerprint=lab_network.site_fingerprint(), accepted_at=datetime.now()))
        db.session.commit()


# --- off unless configured ---------------------------------------------------

# Catches an ordinary catalog changing on any site: its validation and the
# launch page's payload are exactly what main produces, with the setting off
# and on an enabled, activated site.
@pytest.mark.parametrize('site', ['disabled', 'enabled_and_activated'])
def test_group_without_lab_keys_unchanged(site, portal, monkeypatch):
    plain = copy.deepcopy(DEFAULT_CATALOG)
    plain['deployment_groups'][0]['templates'].append(
        dict(machine('legacy'), static_mac='02:00:00:00:00:01'))
    plain['deployment_groups'].append({
        'display_name': 'Arena', 'enabled': True, 'koth_mode': True, 'group_mode': True,
        'templates': [machine('hill', entry_point=True)]})
    portal.set_catalog(plain)
    if site == 'enabled_and_activated':
        monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', '10-29')
        _activate(portal.app)
        with portal.app.app_context():
            assert lab_network.activation_error() is None
    with portal.app.app_context():
        assert validate_template_config(plain) == ([], [])
        assert all(lab_network.lab_catalog_errors(group, backend='proxmox', koth=False) == []
                   for group in plain['deployment_groups'])
    expected = json.loads(ORIGIN_MAIN_PAYLOAD.read_text(encoding='utf-8'))
    for login in ('admin', 'member'):
        answer = portal.client(login).get('/templates').get_json()
        for lab in answer['deployment_groups']:
            # What the launch page has been told since then
            for key in ('hosts', 'path', 'runs_on', 'login', 'admin_only'):
                lab.pop(key, None)
        assert answer == expected[login]


def test_valid_directory_lab_has_no_errors(fixed_hosts_10_29):
    assert lab_network.lab_catalog_errors(directory_lab(), **PX) == []
    # start_after and ready: {agent: true} need no site setting.
    ordered = lab(m('a', ready={'agent': True}), m('b', start_after=['a'], entry_point=False))
    assert lab_network.lab_catalog_errors(ordered, **PX) == []


def test_ordered_lab_without_addresses_needs_no_setting(monkeypatch):
    monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', '')
    ordered = lab(m('a', ready={'agent': True}), m('b', start_after=['a'], entry_point=False))
    assert lab_network.lab_catalog_errors(ordered, **PX) == []


@pytest.mark.parametrize('group,ctx,fragment', [
    (lab(m('dc', address=10)), PX_UNSET, 'LAB_FIXED_HOSTS'),
    (lab(m('dc', address=10), dns='dc'), PX_UNSET, 'LAB_FIXED_HOSTS'),
    (lab(m('dc', address=60)), PX, 'outside LAB_FIXED_HOSTS 10-29'),
    (lab(m('dc', address=True)), PX, 'address must be an integer'),
    (lab(m('a', address=10), m('b', address=10, entry_point=False)), PX, 'address 10 is used by a and b'),
    (lab(m('dc', address=10, type='lxc')), PX, 'LXC'),
    (lab(m('dc', address=10, proxmox={'type': 'lxc'})), PX, 'LXC'),
    (lab(m('dc', ready={'agent': True}, type='lxc')), PX, 'LXC'),
    (lab(m('dc', address=10, entry_point=False, static_mac='02:00:00:00:00:01')), PX, 'static_mac'),
    (lab(m('dc', address=10), m('m', static_mac='02:00:00:00:00:02', entry_point=False), dns='dc'), PX, 'static_mac'),
    (lab(m('dc', address=10, entry_point=True, internal_nic=False)), PX, 'no internal network NIC'),
    (lab(m('dc', proxmox={'address': 10, 'internal_nic': False})), PX, 'no internal network NIC'),
    (lab(m('dc'), dns='dc'), PX, 'dns server dc has no address'),
    (lab(m('dc', address=10), dns='nope'), PX, "unknown machine 'nope'"),
    (lab(m('dc', address=10), dns=['dc']), PX, 'dns must name'),
    (lab(m('dc', address=10, entry_point=False), m('ws', entry_point=True, internal_nic=False), dns='dc'), PX, 'cannot reach the lab DNS server'),
    (lab(m('a', start_after=['a'])), PX, 'a names itself'),
    (lab(m('a', start_after=['zz'])), PX, "unknown machine 'zz'"),
    (lab(m('a', start_after='b'), m('b', ready={'agent': True})), PX, 'start_after must be a list'),
    (lab(m('a', start_after=['b', 'b']), m('b', ready={'agent': True})), PX, 'names b twice'),
    (lab(m('a', start_after=['b'], ready={'agent': True}), m('b', start_after=['a'], ready={'agent': True})), PX, 'start_after cycle: a -> b -> a'),
    (lab(m('dc'), m('m', start_after=['dc'])), PX, 'dc is named in start_after but declares no ready'),
    (lab(m('dc', ready={'tcp': [389]}), m('m', start_after=['dc'])), PX, 'ready.tcp needs address'),
    (lab(m('dc', address=10, ready={'tcp': [0]})), PX, 'port'),
    (lab(m('dc', address=10, ready={'tcp': [53, 53]})), PX, 'port'),
    (lab(m('dc', address=10, ready={'tcp': list(range(1, 10))})), PX, 'port'),
    (lab(m('dc', ready={'agent': True, 'timeout_seconds': 5})), PX, 'timeout_seconds'),
    (lab(m('dc', ready={'agent': False})), PX, 'ready needs'),
    (lab(m('dc', ready=True)), PX, 'ready must be a mapping'),
    (lab(*chain_of_waves(4, timeout=600)), PX, 'stage deadline of 900 s'),
    (lab(m('dc', ready={'banner': 1})), PX, "unknown ready key 'banner'"),
    (lab(m('dc', address=10)), KOTH, 'koth'),
    (dict(lab(m('dc', address=10)), koth_mode=True), PX, 'koth'),
    (lab(m('dc', address=10, entry_point=False), m('ct', type='lxc'), dns='dc'), PX, 'LXC'),
    (lab(m('dc', address=10), m('dc', address=11, entry_point=False), dns='dc'), PX, 'machine name dc is used twice'),
    (lab(m('a', ready={'agent': True}), m('a', start_after=['a'], entry_point=False)), PX, 'machine name a is used twice'),
    (lab(m('a', proxmox={'name': 'b'}, ready={'agent': True}), m('b', entry_point=False, start_after=['b'])), PX, 'machine name b is used twice'),
    (lab(m('dc', ready={'agent': True, 'tcp': False})), PX, 'ready.tcp'),
    (lab(m('dc', ready={'agent': True, 'tcp': []})), PX, 'ready.tcp'),
    (lab(m('dc', ready={'agent': True, 'tcp': None})), PX, 'ready.tcp'),
    (lab(m('dc', ready={'agent': None, 'tcp': [22]}, address=10)), PX, 'ready.agent'),
    (lab(m('dc', ready={'agent': True, 'timeout_seconds': None})), PX, 'timeout_seconds'),
    (lab(m('a', ready={'agent': True}), m('b', start_after=['a'])), KOTH, 'koth'),
    (lab(m('dc', address=10)), AWS, 'lab networks'),
    (lab(m('dc'), dns='dc'), AWS, 'lab networks'),
    (lab(m('dc', aws={'start_after': ['db']}), m('db')), AWS, 'lab networks'),
    (lab(m('dc', gcp={'ready': {'agent': True}})), dict(AWS, backend='gcp'), 'lab networks'),
    (lab(m('dc', gcp={'address': 10})), dict(AWS, backend='gcp', fixed=''), 'lab networks'),
])
def test_lab_key_refusals(group, ctx, fragment, monkeypatch):
    ctx = dict(ctx)
    monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', ctx.pop('fixed', '10-29'))
    errors = lab_network.lab_catalog_errors(group, **ctx)
    assert any(fragment in error for error in errors), errors
    assert all(error.startswith("deployment_group 'Lab': ") for error in errors), errors


# Catches two machines of one lab getting one VM name: their guests, records
# and KOTH boxes could not be told apart. A cloud never uses proxmox.name.
@pytest.mark.parametrize('machines,ctx,refused', [
    ([m('web'), m('web')], PX, 'web'),
    ([m('Web 1'), m('web1')], PX, 'web1'),
    ([m('a', proxmox={'name': 'web'}), m('b', proxmox={'name': 'web'})], PX, 'web'),
    ([m('a', proxmox={'name': 'web'}), m('web')], KOTH, 'web'),
    ([m('a'), m('a')], AWS, 'a'),
    ([m('a', proxmox={'name': 'web'}), m('web')], AWS, None),
    ([m('a', proxmox={'name': 'b'}), m('b', proxmox={'name': 'a'})], PX, None),
])
def test_machines_of_one_lab_need_their_own_names(machines, ctx, refused):
    errors = lab_network.lab_catalog_errors(lab(*machines), **ctx)
    if refused is None:
        assert errors == []
    else:
        [error] = errors
        assert error.startswith(f"deployment_group 'Lab': machine name {refused} is used twice")


# Catches the rule missing where a lab is listed, deployed or made an arena.
def test_a_repeated_machine_name_is_listed_and_never_deployed(portal):
    twins = [machine('one', entry_point=True), machine('two')]
    for twin in twins:
        twin['proxmox'] = {'name': 'web'}
    portal.set_catalog(catalog(
        lab(*twins, name='Twin Lab'),
        {'display_name': 'Arena', 'enabled': True, 'koth_mode': True, 'templates': twins}))
    game = _koth_game(portal, name='g', status='draft')
    admin = portal.client('admin')
    errors = admin.get('/templates').get_json()['config_errors']
    assert [name for name in ('Twin Lab', 'Arena') if any(
        name in error and 'web is used twice' in error for error in errors)] == [
            'Twin Lab', 'Arena'], errors
    _status, body = _post(portal.client('member'), '/create', deployment_group='Twin Lab')
    assert body['success'] is False and 'used twice' in body['error'], body
    response = admin.post(f'/koth/api/games/{game}/deploy')
    assert response.status_code == 400 and 'used twice' in response.get_json()['error']
    assert portal.clones() == [] and portal.deletes() == []


# Catches a reserved lab MAC reaching the cluster through static_mac, which
# would take another machine's fixed address or lab DNS setting.
def test_static_mac_in_a_lab_family_refused_only_when_enabled(monkeypatch):
    group = lab(m('box', static_mac='06:4C:0A:01:11:EB'))
    monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', '')
    assert lab_network.lab_catalog_errors(group, **PX) == []
    monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', '10-29')
    [error] = lab_network.lab_catalog_errors(group, **PX)
    assert 'lab network MAC' in error


def test_backend_unknown_skips_only_the_backend_rule(fixed_hosts_10_29):
    assert lab_network.lab_catalog_errors(lab(m('dc', address=10)), backend=None, koth=False) == []


# --- the four places a group is checked --------------------------------------

def test_listing_reports_lab_errors_with_group_context(portal, monkeypatch):
    monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', '10-29')
    bad = lab(m('dc', address=60), name='Directory Lab')
    arena = {'display_name': 'Arena', 'enabled': True, 'koth_mode': True, 'group_mode': True,
             'templates': [machine('hill', entry_point=True, internal_nic=True)]}
    arena['templates'][0]['address'] = 10
    portal.set_catalog(catalog(bad, arena))
    errors = portal.client('admin').get('/templates').get_json()['config_errors']
    assert any(e.startswith("deployment_group 'Directory Lab': machine dc: address 60 is outside")
               for e in errors), errors
    assert any(e.startswith("deployment_group 'Arena': ") and 'koth' in e for e in errors), errors
    # Students keep the unchanged listing.
    assert 'config_errors' not in portal.client('member').get('/templates').get_json()


# Catches /create acting on a lab the catalog refuses: no lock, no
# reservation, no provider call.
def test_create_refuses_invalid_lab_with_zero_provider_calls(portal, monkeypatch):
    portal.set_catalog(catalog(lab(m('dc', address=10), name='Directory Lab')))
    locks = []
    monkeypatch.setattr(vm_creation, '_acquire_deploy_lock', lambda prefix: locks.append(prefix))
    for login in ('member', 'admin'):
        form = {'deployment_group': 'Directory Lab'}
        if login == 'admin':
            form['group_slug'] = 'team-a'
        status, body = _post(portal.client(login), '/create', **form)
        assert body['success'] is False, body
        assert 'LAB_FIXED_HOSTS' in body['error']
    assert locks == [] and portal.fake.calls == []
    with portal.app.app_context():
        assert VMIDReservation.query.count() == 0 and VMRecord.query.count() == 0


def test_koth_refuses_group_with_lab_keys_before_any_write(portal, monkeypatch):
    monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', '10-29')
    hill = machine('hill', entry_point=True)
    hill['address'] = 10
    arena = {'display_name': 'Arena', 'enabled': True, 'koth_mode': True,
             'group_mode': True, 'templates': [hill]}
    portal.set_catalog(catalog(arena))
    admin = portal.client('admin')
    ended = _koth_game(portal, name='old', status='ended', group='Old Arena')
    response = admin.post('/koth/api/games', json={
        'name': 'g', 'deployment_group_name': 'Arena',
        'entry_vlan_tag': 550, 'internal_vlan_tag': 551,
        'team_group_ids': [portal.ids['team-a']]})
    assert response.status_code == 400, response.data
    assert 'koth' in response.get_json()['error']
    with portal.app.app_context():
        assert [game.id for game in KothGame.query.all()] == [ended]

    draft = _koth_game(portal, name='draft', status='draft')
    response = admin.post(f'/koth/api/games/{draft}/deploy')
    assert response.status_code == 400, response.data
    assert 'koth' in response.get_json()['error']
    with portal.app.app_context():
        assert db.session.get(KothGame, draft).status == 'draft'
    assert portal.clones() == [] and portal.deletes() == []


# --- start order and readiness -----------------------------------------------

def test_waves_follow_the_longest_chain():
    templates = [m('a'), m('b', start_after=['a']), m('c', start_after=['b', 'a']), m('d')]
    assert lab_order.plan_start_order(templates) == {'a': 0, 'b': 1, 'c': 2, 'd': 0}
    assert lab_order.plan_start_order([m('a'), m('b')]) is None
    nested = [m('a'), m('b', proxmox={'start_after': ['a']})]
    assert lab_order.plan_start_order(nested) == {'a': 0, 'b': 1}


# Catches a machine without a name, which is created as "vm", ending the launch
# of an ordered lab with a KeyError.
def test_a_machine_without_a_name_starts_in_the_first_wave():
    nameless = m('x')
    del nameless['name']
    group = lab(m('a', ready={'agent': True}), m('b', start_after=['a']), nameless)
    assert lab_network.lab_catalog_errors(group, **PX) == []
    facts = vm_creation._lab_record_facts(group['templates'])
    assert [wave for wave, _ready in facts] == [0, 1, 0]
    assert [ready is not None for _wave, ready in facts] == [True, False, False]


def test_ready_on_unnamed_machine_accepted_and_ignored(fixed_hosts_10_29):
    group = lab(m('dc', address=10, ready={'tcp': [389], 'timeout_seconds': 900}),
                m('solo', entry_point=False, ready={'agent': True, 'timeout_seconds': 900}))
    assert lab_network.lab_catalog_errors(group, **PX) == []
    assert lab_order.plan_start_order(group['templates']) is None


def test_stage_deadline_counts_the_longest_wait_of_each_wave(fixed_hosts_10_29):
    # Two named machines in wave 0 wait together: 600 s, not 1,200.
    within = lab(m('a', ready={'agent': True, 'timeout_seconds': 600}),
                 m('b', ready={'agent': True, 'timeout_seconds': 300}),
                 m('c', start_after=['a', 'b'], ready={'agent': True, 'timeout_seconds': 300}),
                 m('d', start_after=['c']))
    assert lab_network.lab_catalog_errors(within, **PX) == []
    over = copy.deepcopy(within)
    over['templates'][2]['ready']['timeout_seconds'] = 301
    [error] = lab_network.lab_catalog_errors(over, **PX)
    assert '901 s' in error and 'stage deadline of 900 s' in error


def test_ready_check_encode_decode_round_trip_and_fits_64():
    widest = ReadyCheck(agent=True, tcp=tuple(range(65528, 65536)), timeout_seconds=900)
    for check in (widest, ReadyCheck(agent=True, tcp=(), timeout_seconds=600),
                  ReadyCheck(agent=False, tcp=(53, 88, 389), timeout_seconds=30)):
        text = check.encode()
        assert len(text) <= 64 and ReadyCheck.decode(text) == check
    assert ReadyCheck(agent=True, tcp=(53, 88, 389), timeout_seconds=900).encode() == 'agent;tcp=53,88,389;t=900'
    check, errors = parse_ready({'tcp': [389, 53]})
    assert errors == [] and check == ReadyCheck(agent=False, tcp=(389, 53), timeout_seconds=600)
    for bad in ('', 'agent;t=5', 'tcp=0;t=600', 'bogus;t=600', 'agent'):
        with pytest.raises(ValueError):
            ReadyCheck.decode(bad)


# --- one source with the jumpbox ---------------------------------------------

# Catches the portal and the jumpbox computing MACs separately: the portal's
# MAC comes from the netgen module the jumpbox renders with.
def test_portal_and_jumpbox_share_one_mac_function(fixed_hosts_10_29, monkeypatch):
    ng = _config().jumpbox_netgen()
    fixed = lab_network.LabNicPlan(internal_tag=242, host=10, dns_host=10)
    member = lab_network.LabNicPlan(internal_tag=242, host=None, dns_host=10)
    assert lab_network.internal_mac(fixed, 70123) == ng.fixed_mac(242, 10, 10) == '02:4c:0a:00:f2:0a'
    assert lab_network.internal_mac(member, 70123) == ng.member_mac(70123, 10)
    alone = lab_network.LabNicPlan(internal_tag=242, host=10, dns_host=None)
    entry = lab_network.LabNicPlan(internal_tag=242, host=10, dns_host=10, entry_nic=True)
    assert lab_network.needs_vmid_mac(member) and not lab_network.needs_vmid_mac(alone)
    # With lab DNS only an entry NIC's MAC comes from the VMID, so a fixed
    # machine without an entry NIC needs none.
    assert ng.EMPTY_ENTRY_DNS and lab_network.needs_vmid_mac(entry)
    assert not lab_network.needs_vmid_mac(fixed)
    monkeypatch.setattr(ng, 'fixed_mac', lambda tag, host, dns_host=0: f'netgen:{tag}:{host}:{dns_host}')
    assert lab_network.internal_mac(fixed, 70123) == 'netgen:242:10:10'


def test_nic_plan_dns_host_and_lab_address(fixed_hosts_10_29, monkeypatch):
    group = directory_lab()
    templates = group['templates']
    dns_host = lab_network.dns_host_of(templates, group['dns'])
    assert dns_host == 10
    assert lab_network.dns_host_of(templates, None) is None
    plans = [lab_network.nic_plan(t, lab_dns_host=dns_host, internal_vlan=242, entry_vlan=142)
             for t in templates]
    assert plans == [lab_network.LabNicPlan(242, None, 10, entry_nic=True),
                     lab_network.LabNicPlan(242, 10, 10), lab_network.LabNicPlan(242, 20, 10)]
    # Without an entry VLAN the entry point has no entry NIC.
    assert lab_network.nic_plan(templates[0], lab_dns_host=10, internal_vlan=242,
                                entry_vlan=None) == lab_network.LabNicPlan(242, None, 10)
    assert lab_network.nic_plan(m('plain'), lab_dns_host=None, internal_vlan=242) is None
    assert lab_network.lab_address(242, 10) == '10.142.1.10'
    assert lab_network.lab_address(450, 20) == '10.150.4.20'
    ng = _config().jumpbox_netgen()
    monkeypatch.setattr(ng, 'EMPTY_ENTRY_DNS', False)
    assert lab_network.entry_nic_mac(plans[0], 70123) is None
    monkeypatch.setattr(ng, 'EMPTY_ENTRY_DNS', True)
    assert lab_network.entry_nic_mac(plans[0], 70123) == '0a:4c:00:01:11:eb'
    assert lab_network.entry_nic_mac(lab_network.LabNicPlan(242, 10, None, entry_nic=True),
                                     70123) is None
    assert lab_network.entry_nic_mac(plans[1], 70123) is None


def test_site_fingerprint_equals_jumpbox_render(fixed_hosts_10_29):
    rendered = subprocess.run(
        [sys.executable, str(NETGEN), 'dnsmasq-lab-hosts', '--fixed-hosts', '10-29',
         '--bands', _config().VLAN_BANDS], capture_output=True, check=True).stdout
    assert lab_network.site_fingerprint() == hashlib.sha256(rendered).hexdigest()


def test_site_fingerprint_is_none_when_unset(monkeypatch):
    monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', '')
    assert lab_network.site_fingerprint() is None
    assert lab_network.fixed_hosts() is None


def test_activation_error_needs_a_matching_row(app, monkeypatch):
    with app.app_context():
        monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', '')
        assert 'not activated' in lab_network.activation_error()
        monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', '10-29')
        assert 'not activated' in lab_network.activation_error()
        db.session.add(LabNetworkActivation(id=1, fingerprint='0' * 64, accepted_at=datetime.now()))
        db.session.commit()
        assert 'not activated' in lab_network.activation_error()
        db.session.get(LabNetworkActivation, 1).fingerprint = lab_network.site_fingerprint()
        db.session.commit()
        assert lab_network.activation_error() is None
        # A changed range on the portal side needs a new activation.
        monkeypatch.setattr(_config(), 'LAB_FIXED_HOSTS', '10-30')
        assert 'not activated' in lab_network.activation_error()
