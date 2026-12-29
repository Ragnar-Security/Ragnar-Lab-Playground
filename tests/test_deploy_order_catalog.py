"""The deploy_order catalog key: shape, who follows it, which tiers fit."""

import copy
import importlib

import pytest

from app import deploy_order
from app.template_manager import validate_template_config

config = importlib.import_module('app.config')
ALL = ('proxmox', 'aws', 'gcp')


def machine(name='box', *, clouds=('aws', 'gcp'), **keys):
    entry = {'name': name, 'type': 'qemu', 'memory': 2048, 'cores': 1, 'entry_point': True,
             'template_locations': {'node1': 9000}}
    if 'aws' in clouds:
        entry['aws'] = {'image_id': 'ami-placeholder', 'instance_type': 't3.small'}
    if 'gcp' in clouds:
        entry['gcp'] = {'image': 'projects/p/global/images/i', 'machine_type': 'e2-small'}
    entry.update(keys)
    return entry


def group(**keys):
    return {'display_name': 'Lab', 'enabled': True, 'templates': [machine()], **keys}


def tiers(*names):
    return [{'backend': name} for name in names]


@pytest.fixture(autouse=True)
def three_backends(monkeypatch):
    monkeypatch.setattr(config, 'ENABLED_BACKENDS', ALL)
    monkeypatch.setattr(config, 'VPN_MODE', 'headscale')
    monkeypatch.setattr(config, 'AWS_MAX_VMS', 40)
    monkeypatch.setattr(config, 'GCP_MAX_VMS', 40)


def order_of(lab, site=None):
    catalog = {'deployment_groups': [lab], **(site or {})}
    order, errors = deploy_order.evaluate(catalog, lab, ALL)
    assert errors == []
    return order


def errors_of(lab, site=None):
    errors, _warnings = validate_template_config(
        {'deployment_groups': [lab], **(site or {})})
    return errors


@pytest.mark.parametrize('names', [('proxmox', 'aws', 'gcp'), ('aws', 'gcp', 'proxmox')])
def test_the_written_order_is_the_tier_order(names):
    order = order_of(group(), {'deploy_order': tiers(*names)})
    assert [(t.number, t.backend) for t in order.tiers] == list(enumerate(names, start=1))
    assert order.on_unavailable == 'next'


def test_thresholds_reach_the_tier():
    order = order_of(group(deploy_order=[
        {'backend': 'proxmox', 'max_memory_percent': 80, 'max_vms': 100},
        {'backend': 'aws', 'max_vms': 30}], on_unavailable='stop'))
    assert [(t.limits.max_memory_percent, t.limits.max_vms) for t in order.tiers] == [
        (80, 100), (None, 30)]
    assert order.on_unavailable == 'stop'


def test_a_groups_own_order_replaces_the_site_order_as_a_whole():
    site = {'deploy_order': tiers('proxmox', 'aws', 'gcp'), 'on_unavailable': 'stop'}
    order = order_of(group(deploy_order=tiers('gcp')), site)
    assert [t.backend for t in order.tiers] == ['gcp']
    assert order.on_unavailable == 'next'


@pytest.mark.parametrize('lab', [
    group(backend='aws'),
    group(templates=[machine(backend='aws')]),
    group(koth_mode=True),
])
def test_pinned_and_koth_groups_follow_no_order(lab):
    site = {'deploy_order': tiers('gcp', 'proxmox')}
    assert order_of(lab, site) is None
    assert errors_of(lab, site) == []


# Catches a catalog without the key changing in any way.
def test_a_catalog_without_the_key_has_no_order():
    lab = group()
    assert order_of(lab) is None
    assert validate_template_config({'deployment_groups': [lab]}) == ([], [])


@pytest.mark.parametrize('raw, message', [
    (None, 'must be a list'),
    ([], 'must be a list'),
    ('proxmox', 'must be a list'),
    (['proxmox'], 'must be a mapping'),
    ([{'max_vms': 3}], 'unknown backend None'),
    ([{'backend': 'azure'}], "unknown backend 'azure'"),
    ([{'backend': 'aws'}, {'backend': 'aws'}], 'listed twice'),
    ([{'backend': 'aws', 'max_vm': 3}], 'unknown key max_vm'),
    ([{'backend': 'aws', 'max_vms': 0}], 'max_vms must be a positive integer'),
    ([{'backend': 'aws', 'max_vms': True}], 'max_vms must be a positive integer'),
    ([{'backend': 'aws', 'max_vms': None}], 'max_vms must be a positive integer'),
    ([{'backend': 'aws', 'max_memory_percent': 80}], 'applies to proxmox only'),
    ([{'backend': 'proxmox', 'max_memory_percent': 0}], 'above 0'),
    ([{'backend': 'proxmox', 'max_memory_percent': 101}], 'at most 100'),
    ([{'backend': 'proxmox', 'max_memory_percent': '80'}], 'must be a number'),
])
def test_a_malformed_order_is_refused_wherever_it_stands(raw, message):
    assert any(message in error for error in errors_of(group(deploy_order=raw)))
    site_errors = errors_of(group(), {'deploy_order': raw})
    assert any(message in error for error in site_errors)
    # A site mistake is one problem, not one per group; /create still sees it.
    assert len(site_errors) == len(set(site_errors)) and not any(
        "'Lab'" in error for error in site_errors)
    catalog = {'deploy_order': raw}
    order, errors = deploy_order.evaluate(catalog, group(), ALL)
    assert order is None and errors


def test_a_tier_must_be_enabled(monkeypatch):
    monkeypatch.setattr(config, 'ENABLED_BACKENDS', ('proxmox', 'aws'))
    assert any("'gcp' is not enabled" in error
               for error in errors_of(group(), {'deploy_order': tiers('proxmox', 'gcp')}))


def test_on_unavailable_is_next_or_stop_beside_an_order():
    assert any('must be next or stop' in e for e in errors_of(
        group(deploy_order=tiers('aws'), on_unavailable='skip')))
    assert any('needs a deploy_order beside it' in e
               for e in errors_of(group(on_unavailable='stop')))
    assert any('needs a deploy_order beside it' in e
               for e in errors_of(group(on_unavailable='stop'),
                                  {'deploy_order': tiers('aws')}))
    assert any('needs a deploy_order beside it' in e
               for e in errors_of(group(), {'on_unavailable': 'stop'}))


@pytest.mark.parametrize('lab, message', [
    (group(backend='aws', deploy_order=tiers('aws')), 'cannot be combined'),
    (group(koth_mode=True, deploy_order=tiers('proxmox')), 'koth_mode'),
    (group(templates=[machine(backend='aws')], deploy_order=tiers('aws')),
     'a machine cannot set backend'),
])
def test_an_order_excludes_every_other_backend_choice(lab, message):
    assert any(message in error for error in errors_of(lab))


UNFIT = [
    (lambda: group(templates=[machine('a'), machine('b', clouds=('gcp',))]), "machine 'b' has no 'aws' block"),
    (lambda: group(group_mode=True), 'group_mode'),
    (lambda: group(templates=[machine('a'),
                              machine('b', entry_point=False, start_after=['a'])]),
     'need the proxmox backend'),
]


@pytest.mark.parametrize('lab, message', UNFIT)
def test_an_unusable_tier_is_an_error_in_a_groups_own_order(lab, message):
    ordered = dict(lab(), deploy_order=tiers('proxmox', 'aws'))
    assert any('entry 2 (aws)' in e and message in e for e in errors_of(ordered))


@pytest.mark.parametrize('lab, message', UNFIT[:2])
def test_an_unusable_tier_of_the_site_order_is_left_out_with_a_note(lab, message):
    lab = lab()
    site = {'deploy_order': tiers('aws', 'proxmox')}
    order = order_of(lab, site)
    # The tier keeps the number it has in the order as written.
    assert [(t.number, t.backend) for t in order.tiers] == [(2, 'proxmox')]
    assert errors_of(lab, site) == []
    [note] = deploy_order.notes({'deployment_groups': [lab], **site}, ALL)
    assert 'tier 1 (aws) is left out' in note and message in note


@pytest.mark.parametrize('vpn_mode', ['external', 'none'])
def test_a_cloud_tier_needs_headscale(monkeypatch, vpn_mode):
    monkeypatch.setattr(config, 'VPN_MODE', vpn_mode)
    assert any('VPN_MODE=headscale' in e
               for e in errors_of(group(deploy_order=tiers('proxmox', 'aws'))))
    order = order_of(group(), {'deploy_order': tiers('aws', 'proxmox')})
    assert [t.backend for t in order.tiers] == ['proxmox']


def broken(backend, **block):
    return machine(**{backend: block})


@pytest.mark.parametrize('lab, names, key', [
    (broken('aws', instance_type='t3.small'), ('aws', 'gcp'), 'image_id'),
    (broken('aws', image_id='', instance_type='t3.small'), ('aws', 'gcp'), 'image_id'),
    (broken('gcp', image='i', machine_type='e2-small', disk_gb='30'), ('gcp', 'aws'), 'disk_gb'),
    (machine(aws=None), ('aws', 'gcp'), 'image_id'),
    (machine(template_locations={}), ('proxmox', 'aws'), 'template_locations'),
    (machine(proxmox={'template_locations': None}), ('proxmox', 'aws'), 'template_locations'),
])
def test_a_mistake_in_a_spec_never_moves_the_lab_to_another_tier(lab, names, key):
    catalog_group = group(templates=[lab])
    site = {'deploy_order': tiers(*names)}
    order, errors = deploy_order.evaluate(
        {'deployment_groups': [catalog_group], **site}, catalog_group, ALL)
    assert order is None
    [error] = errors
    assert key in error and "'box'" in error and names[0] in error
    assert errors_of(catalog_group, site) == errors


def test_a_cloud_only_machine_does_not_fit_proxmox():
    cloud_only = machine()
    del cloud_only['template_locations']
    order = order_of(group(templates=[cloud_only]), {'deploy_order': tiers('proxmox', 'aws')})
    assert [t.backend for t in order.tiers] == ['aws']


def test_a_group_no_site_tier_fits_is_an_error():
    lab = group(templates=[machine(clouds=())])
    assert any('no tier of the site' in e
               for e in errors_of(lab, {'deploy_order': tiers('aws', 'gcp')}))


# A cap lowered in an emergency must not make the catalog refuse to deploy.
def test_a_threshold_above_the_hard_limit_is_a_warning(monkeypatch):
    monkeypatch.setattr(config, 'AWS_MAX_VMS', 10)
    monkeypatch.setattr(config, 'MEMORY_THRESHOLD', 85.0)
    errors, warnings = validate_template_config({
        'deploy_order': [{'backend': 'proxmox', 'max_memory_percent': 90},
                         {'backend': 'aws', 'max_vms': 30}],
        'deployment_groups': [group()]})
    assert errors == []
    assert any('AWS_MAX_VMS=10' in w for w in warnings)
    assert any('memory threshold 85' in w for w in warnings)


def test_validation_does_not_change_the_catalog():
    catalog = {'deploy_order': tiers('proxmox', 'aws'), 'deployment_groups': [group()]}
    before = copy.deepcopy(catalog)
    validate_template_config(catalog)
    deploy_order.notes(catalog, ALL)
    assert catalog == before
