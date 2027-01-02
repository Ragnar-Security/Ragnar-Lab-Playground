"""Which networks a machine is on, and the way the pages draw to it. A line
between two stops says "connected", so it may only come from a fact."""

from types import SimpleNamespace

import pytest

from app.lab_topology import common_networks, networks_of, path_of, record_networks

BOTH = ('entry', 'internal')


# ---- Networks of a machine ---------------------------------------------------

@pytest.mark.parametrize('backend, template, networks', [
    ('proxmox', {'type': 'qemu', 'entry_point': True}, BOTH),
    ('proxmox', {'type': 'qemu', 'entry_point': True, 'internal_nic': True}, BOTH),
    ('proxmox', {'type': 'qemu', 'entry_point': True, 'internal_nic': False}, ('entry',)),
    ('proxmox', {'type': 'qemu'}, ('internal',)),
    # The key only means something on an entry point.
    ('proxmox', {'type': 'qemu', 'internal_nic': False}, ('internal',)),
    # A container that is an entry point always gets both cards.
    ('proxmox', {'type': 'lxc', 'entry_point': True, 'internal_nic': False}, BOTH),
    ('proxmox', {'entry_point': True, 'internal_nic': False}, BOTH),
    ('proxmox', {'type': 'lxc'}, ('internal',)),
    # A cloud machine has one card, whatever the Proxmox keys say.
    ('aws', {'type': 'qemu', 'entry_point': True}, ('entry',)),
    ('gcp', {'entry_point': True, 'internal_nic': True}, ('entry',)),
    ('aws', {}, ('internal',)),
    ('gcp', {'entry_point': False}, ('internal',)),
])
def test_networks_follow_the_cards_a_machine_gets(backend, template, networks):
    assert networks_of(template, backend) == networks


# Catches reading the entry of the catalog where the nested block is deployed.
@pytest.mark.parametrize('template, on_proxmox, on_a_cloud', [
    ({'type': 'qemu', 'entry_point': True, 'proxmox': {'internal_nic': False}},
     ('entry',), ('entry',)),
    ({'type': 'qemu', 'entry_point': True, 'proxmox': {'entry_point': False}},
     ('internal',), ('entry',)),
    ({'type': 'qemu', 'internal_nic': False, 'proxmox': {'entry_point': True, 'internal_nic': True}},
     BOTH, ('internal',)),
    ({'type': 'qemu', 'entry_point': True, 'internal_nic': False, 'proxmox': {'type': 'lxc'}},
     BOTH, ('entry',)),
])
def test_the_nested_block_decides_on_proxmox_only(template, on_proxmox, on_a_cloud):
    assert networks_of(template, 'proxmox') == on_proxmox
    assert networks_of(template, 'aws') == on_a_cloud


# Catches the table of networks and the real network cards drifting apart.
@pytest.mark.parametrize('template', [
    {'type': kind, 'entry_point': entry, 'internal_nic': internal}
    for kind in ('qemu', 'lxc') for entry in (True, False) for internal in (True, False)])
def test_networks_match_what_the_portal_creates_on_proxmox(template, monkeypatch):
    from datetime import datetime
    from unittest.mock import MagicMock

    from app.routes import vm_creation

    monkeypatch.setattr(vm_creation, 'wait_for_proxmox_task', lambda *a, **k: {'success': True})
    config = vm_creation.extract_template_config({'name': 'box', **template})
    entry_vlan = 1101 if config['is_entry_point'] else None
    proxmox = MagicMock()
    if config['type'] == 'lxc':
        vm_creation.create_lxc_container(proxmox, 'node1', 100, 'box', config, datetime.now(),
                                         internal_vlan_tag=2101, entry_vlan_tag=entry_vlan)
        cards = [value for key, value in proxmox.nodes().lxc.create.call_args.kwargs.items()
                 if key.startswith('net')]
    else:
        vm_creation.create_qemu_vm(proxmox, 'node1', 'node1', 100, 'box', 7101, config,
                                   datetime.now(), internal_vlan_tag=2101, entry_vlan_tag=entry_vlan)
        cards = [value for call in proxmox.nodes().qemu().config.put.call_args_list
                 for key, value in call.kwargs.items() if key.startswith('net')]
    found = tuple(name for name, tag in (('entry', 1101), ('internal', 2101))
                  if any(f'tag={tag}' in card for card in cards))
    assert networks_of(template, 'proxmox') == found


@pytest.mark.parametrize('stored, networks', [
    ('entry,internal', BOTH), ('entry', ('entry',)), ('internal', ('internal',)),
    (None, None), ('', None),
    # Written by a later release that knows more networks: half an answer
    # would be a wrong one.
    ('entry,dmz', None),
])
def test_networks_of_a_record(stored, networks):
    assert record_networks(SimpleNamespace(networks=stored)) == networks


# Catches promising the networks of the first place for a lab that may land on
# another one.
def test_networks_are_common_only_if_every_place_gives_the_same():
    two_cards_on_proxmox = {'type': 'qemu', 'entry_point': True}
    assert common_networks(two_cards_on_proxmox, ['proxmox']) == BOTH
    assert common_networks(two_cards_on_proxmox, ['aws', 'gcp']) == ('entry',)
    assert common_networks(two_cards_on_proxmox, ['proxmox', 'aws']) is None
    assert common_networks({'type': 'qemu'}, ['proxmox', 'aws']) == ('internal',)
    assert common_networks({'type': 'qemu'}, []) is None


# ---- The path ----------------------------------------------------------------

def _host(name, networks, entry=None):
    return {'name': name, 'networks': networks,
            'entry': bool(networks and 'entry' in networks) if entry is None else entry}


def _stops(hosts, router=None, vpn_mode='headscale'):
    """Each stop of hosts as (network, joined, names)."""
    return [(stop['network'], stop['joined'], [host['name'] for host in stop['hosts']])
            for stop in path_of(hosts, router=router, vpn_mode=vpn_mode)
            if stop['kind'] == 'hosts']


def test_the_exact_shape():
    assert path_of([_host('attacker', ['entry', 'internal']), _host('files', ['internal'])],
                   router='us-east1', vpn_mode='external') == [
        {'kind': 'you', 'note': 'vpn'},
        {'kind': 'router', 'note': 'us-east1'},
        {'kind': 'hosts', 'network': 'entry', 'joined': True,
         'hosts': [{'name': 'attacker', 'entry': True}]},
        {'kind': 'hosts', 'network': 'internal', 'joined': True,
         'hosts': [{'name': 'files', 'entry': False}]},
    ]


def test_without_a_vpn_or_a_router():
    assert path_of([_host('a', BOTH)], router=None, vpn_mode='none')[:2] == [
        {'kind': 'you', 'note': None},
        {'kind': 'hosts', 'network': 'entry', 'joined': True,
         'hosts': [{'name': 'a', 'entry': True}]}]


@pytest.mark.parametrize('hosts, stops', [
    ([_host('a', BOTH)], [('entry', True, ['a'])]),
    ([_host('a', ['entry'])], [('entry', True, ['a'])]),
    # One bridge is enough, and the order of the catalog stays inside a stop.
    ([_host('files', ['internal']), _host('web', ['entry']), _host('a', BOTH)],
     [('entry', True, ['web', 'a']), ('internal', True, ['files'])]),
    # No host is on both: the two groups are shown, a connection is not.
    ([_host('a', ['entry']), _host('files', ['internal'])],
     [('entry', True, ['a']), ('internal', False, ['files'])]),
    ([_host('x', ['internal']), _host('y', ['internal'])], [('internal', True, ['x', 'y'])]),
    ([], []),
])
def test_a_line_needs_a_host_on_both_networks(hosts, stops):
    assert _stops(hosts) == stops


def test_a_cloud_lab_on_two_networks_shows_no_way_between_them():
    hosts = [_host('a', networks_of({'entry_point': True}, 'aws')),
             _host('b', networks_of({}, 'aws'))]
    assert _stops(hosts, router='us-east-1') == [('entry', True, ['a']), ('internal', False, ['b'])]


# Catches an old record being drawn as a bridge: nobody stored whether an
# entry host had the second card.
def test_machines_from_before_the_column_are_not_classified():
    two_cards = _host('had-two-cards', None, entry=True)
    one_card = _host('had-one-card', None, entry=True)
    inner = _host('files', None, entry=False)
    assert _stops([two_cards, inner]) == [(None, False, ['had-two-cards', 'files'])]
    assert _stops([one_card, inner]) == [(None, False, ['had-one-card', 'files'])]
    # Beside known hosts they stand apart, at the end, and lead nowhere.
    assert _stops([two_cards, _host('db', ['internal']), _host('web', ['entry'])]) == [
        ('entry', True, ['web']), ('internal', False, ['db']), (None, False, ['had-two-cards'])]


# Catches code that only works for two networks.
def test_more_networks_only_need_a_longer_list(monkeypatch):
    from app import lab_topology
    monkeypatch.setattr(lab_topology, 'NETWORKS', ('entry', 'dmz', 'internal', 'core'))
    hosts = [_host('db', ['core']), _host('a', ['entry', 'dmz']), _host('web', ['dmz', 'internal']),
             _host('files', ['internal'])]
    assert _stops(hosts) == [('entry', True, ['a']), ('dmz', True, ['web']),
                             ('internal', True, ['files']), ('core', False, ['db'])]
