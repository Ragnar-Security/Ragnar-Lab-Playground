"""Loading templates.yaml: version dispatch, v2 expansion and the image registry.

A file without `catalog_version` (or with `catalog_version: 1`) must load
exactly as before. A version 2 file expands in memory into the same v1
structure, without contacting Proxmox, and an equivalent hand-written v1 file
must deploy identically.
"""

import dataclasses
import importlib
from pathlib import Path

import pytest
import yaml

from app.catalog.expand import expand_document
from app.catalog.images import validate_image_entry
from app.template_manager import TemplateConfigError, load_template_config


FIXTURES = Path(__file__).parent / 'fixtures'
V2_ROOT = FIXTURES / 'catalog_v2' / 'templates.yaml'
V1_EQUIVALENT = FIXTURES / 'catalog_v2_expected_v1.yaml'
WORKSTATION_NAME = 'workstation-0000000-202701010000'


@pytest.fixture
def catalog_file(monkeypatch):
    def use(path):
        monkeypatch.setattr('app.template_manager.TEMPLATES_FILE', str(path))
        return path
    return use


@pytest.fixture(autouse=True)
def proxmox_only(monkeypatch):
    monkeypatch.setattr(importlib.import_module('app.config'), 'ENABLED_BACKENDS', ('proxmox',))


def _write(directory, name, text):
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


# --- version dispatch --------------------------------------------------------

V1_WITH_LEGACY_YAML = """\
deployment_groups:
  - display_name: Legacy
    description: yes
    enabled: on
    uptime_minutes: 0755
    extend_time_minutes: 1:30
    enabled: true
    templates:
      - name: box
        memory: 2048
"""


# Catches the v2 loader leaking into v1 files: duplicate keys, YAML 1.1
# booleans, octal and base-60 numbers all keep PyYAML's meaning there.
def test_v1_files_unchanged_including_empty_and_non_mapping_errors(tmp_path, catalog_file):
    legacy = catalog_file(_write(tmp_path, 'legacy.yaml', V1_WITH_LEGACY_YAML))
    assert load_template_config() == yaml.safe_load(legacy.read_text(encoding='utf-8'))
    loaded = load_template_config()['deployment_groups'][0]
    assert loaded['description'] is True
    assert loaded['uptime_minutes'] == 0o755
    assert loaded['extend_time_minutes'] == 90

    explicit = catalog_file(_write(tmp_path, 'explicit.yaml',
                                   'catalog_version: 1\ndeployment_groups: []\n'))
    assert load_template_config() == {'catalog_version': 1, 'deployment_groups': []}
    assert explicit.exists()

    catalog_file(_write(tmp_path, 'empty.yaml', ''))
    with pytest.raises(TemplateConfigError, match='is empty'):
        load_template_config()
    catalog_file(_write(tmp_path, 'list.yaml', '- a\n- b\n'))
    with pytest.raises(TemplateConfigError, match='must contain a YAML mapping'):
        load_template_config()
    catalog_file(_write(tmp_path, 'broken.yaml', 'deployment_groups: [\n'))
    with pytest.raises(TemplateConfigError, match='Unable to load template catalog'):
        load_template_config()
    catalog_file(tmp_path / 'missing.yaml')
    with pytest.raises(TemplateConfigError, match='Unable to load template catalog'):
        load_template_config()


@pytest.mark.parametrize('value', ['true', '2.0', '3', '"2"', '0'])
def test_catalog_version_true_or_float_refused(tmp_path, catalog_file, value):
    catalog_file(_write(tmp_path, 'templates.yaml',
                        f'catalog_version: {value}\ndeployment_groups: []\n'))
    with pytest.raises(TemplateConfigError, match='catalog_version must be 1 or 2'):
        load_template_config()


# --- v2 scalars ----------------------------------------------------------------

def test_v2_yes_no_on_off_are_strings(tmp_path, catalog_file):
    catalog_file(_write(tmp_path, 'templates.yaml', """\
catalog_version: 2
deployment_groups:
  - display_name: Words
    description: yes
    enabled: TRUE
    group_mode: False
    templates:
      - name: no
        type: on
        static_mac: off
        tag: y
"""))
    [group] = load_template_config()['deployment_groups']
    assert group['description'] == 'yes'
    assert group['enabled'] is True
    assert group['group_mode'] is False
    assert group['templates'] == [{'name': 'no', 'type': 'on', 'static_mac': 'off', 'tag': 'y'}]


@pytest.mark.parametrize('scalar', ['0755', '-012', '1:30', '1:30.5', '190:20:30', '08', '0:30', '08:00'])
@pytest.mark.parametrize('where', ['root', 'fragment'])
def test_v2_leading_zero_and_sexagesimal_refused(tmp_path, catalog_file, scalar, where):
    group = f'deployment_groups:\n  - display_name: Lab\n    uptime_minutes: {scalar}\n'
    if where == 'root':
        catalog_file(_write(tmp_path, 'templates.yaml', 'catalog_version: 2\n' + group))
        name, line = 'templates.yaml', 4
    else:
        _write(tmp_path, 'catalog.d/lab.yaml', group)
        catalog_file(_write(tmp_path, 'templates.yaml',
                            'catalog_version: 2\ninclude: ["catalog.d/*.yaml"]\n'))
        name, line = 'catalog.d/lab.yaml', 3
    with pytest.raises(TemplateConfigError) as excinfo:
        load_template_config()
    message = str(excinfo.value)
    assert name in message
    assert f'line {line}' in message
    assert 'quote' in message
    assert scalar in message


# Catches the strict loader applied before the version is known.
def test_v1_scalar_rules_unchanged(tmp_path, catalog_file):
    text = 'catalog_version: 1\nnumbers: [0755, 1:30, 0x1F, 08, 0:30]\nflags: [yes, no, on, off]\nk: 1\nk: 2\n'
    catalog_file(_write(tmp_path, 'templates.yaml', text))
    assert load_template_config() == {'catalog_version': 1, 'numbers': [0o755, 90, 31, '08', '0:30'],
                                      'flags': [True, False, True, False], 'k': 2}


# Catches a document that resolves to version 2 without the strict checks
# having run: through a merge key, a duplicate, a quoted key or a non-plain
# value. Each also carries a duplicate key the strict loader would refuse.
@pytest.mark.parametrize('declaration', [
    '<<: {catalog_version: 2}\n',
    'catalog_version: 2\ncatalog_version: 2\n',
    '"catalog_version": 2\n',
    'catalog_version: 0x2\n',
    'catalog_version: !!int "2"\n',
    'catalog_version: 1\ncatalog_version: 2\n',
])
def test_v2_must_be_declared_directly_in_the_root(tmp_path, catalog_file, declaration):
    catalog_file(_write(tmp_path, 'templates.yaml',
                        declaration + 'defaults: {}\ndefaults: {uptime_minutes: 5}\n'))
    with pytest.raises(TemplateConfigError, match='declare catalog_version: 2 directly in the root'):
        load_template_config()


# Catches a string such as `off` (text in version 2) enabling a lab, or
# deciding any other flag, by being truthy.
@pytest.mark.parametrize('where,key,value', [
    ('group', 'enabled', 'off'), ('group', 'group_mode', '"true"'),
    ('group', 'koth_mode', 'yes'), ('group', 'admin_only', '1'),
    ('machine', 'internal_nic', 'no'), ('machine', 'entry_point', '1'),
    ('machine', 'full_clone', 'on'), ('nested', 'full_clone', 'off'),
])
def test_v2_flags_must_be_booleans(tmp_path, catalog_file, where, key, value):
    group_line = f'    {key}: {value}\n' if where == 'group' else ''
    machine_line = f'        {key}: {value}\n' if where == 'machine' else ''
    nested = f'        proxmox:\n          {key}: {value}\n' if where == 'nested' else ''
    catalog_file(_write(tmp_path, 'templates.yaml', (
        'catalog_version: 2\ndeployment_groups:\n  - display_name: Lab\n' + group_line
        + '    templates:\n      - name: box\n        type: qemu\n' + machine_line + nested)))
    with pytest.raises(TemplateConfigError, match=f'{key} must be true or false'):
        load_template_config()


def test_v2_duplicate_key_in_root_refused(tmp_path, catalog_file):
    catalog_file(_write(tmp_path, 'templates.yaml',
                        'catalog_version: 2\ndefaults: {}\ndefaults: {}\n'))
    with pytest.raises(TemplateConfigError, match="duplicate key 'defaults'"):
        load_template_config()


# --- v2 expansion ----------------------------------------------------------------

def test_v2_render_equals_hand_written_v1_golden(catalog_file):
    catalog_file(V2_ROOT)
    expected = yaml.safe_load(V1_EQUIVALENT.read_text(encoding='utf-8'))
    assert load_template_config() == expected


def test_catalog_load_makes_no_proxmox_call(catalog_file, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError('catalog load contacted Proxmox')
    monkeypatch.setattr('proxmoxer.ProxmoxAPI', refuse)
    proxmox_service = importlib.import_module('app.proxmox_service')
    monkeypatch.setattr(proxmox_service, 'ProxmoxAPI', refuse)
    monkeypatch.setattr(proxmox_service, 'get_proxmox_connection', refuse)
    catalog_file(V2_ROOT)
    assert load_template_config()['deployment_groups'][0]['templates'][0][
        'template_names'] == {'node1': WORKSTATION_NAME, 'node2': WORKSTATION_NAME}


def test_inactive_azure_registry_block_accepted_and_ignored(tmp_path, catalog_file):
    catalog_file(_write(tmp_path, 'templates.yaml', """\
catalog_version: 2
images:
  base:
    proxmox:
      node1: 9100
    azure:
      image: /images/base-0000000
deployment_groups:
  - display_name: Lab
    enabled: true
    templates:
      - name: box
        type: qemu
        image: base
"""))
    [group] = load_template_config()['deployment_groups']
    assert group['templates'] == [{'name': 'box', 'type': 'qemu',
                                   'template_locations': {'node1': 9100}}]

    catalog_file(_write(tmp_path, 'bad.yaml', """\
catalog_version: 2
images:
  base:
    proxmox:
      node1: 9100
    azure:
      image: 5
"""))
    with pytest.raises(TemplateConfigError, match="image 'base': azure.image"):
        load_template_config()


def test_same_registry_validates_under_phase9_contract():
    entry = {'proxmox': {'node1': {'vmid': 9100, 'name': 'base-0000000-202701010000'},
                         'node2': 9200},
             'aws': {'image_id': 'ami-00000000'}, 'gcp': {'image': 'base-image'},
             'azure': {'image': '/images/base-0000000'}}
    assert validate_image_entry('base', entry, active_backends=('proxmox',)) == []
    assert validate_image_entry('base', entry, active_backends=('proxmox', 'azure')) == []

    root = {'images': {'base': entry}, 'deployment_groups': [
        {'display_name': 'Lab', 'backend': 'azure', 'templates': [{'name': 'box', 'image': 'base'}]}]}
    [group] = expand_document(root, {}, enabled=('proxmox', 'azure'))['deployment_groups']
    assert group['templates'] == [{'name': 'box', 'azure': {'image': '/images/base-0000000'}}]


@pytest.mark.parametrize('entry,fragment', [
    ({'proxmox': {'node1': 0}}, 'positive integer'),
    ({'proxmox': {'node1': True}}, 'positive integer'),
    ({'proxmox': {'node1': {'vmid': '9100'}}}, 'positive integer'),
    ({'proxmox': {'node1': {'vmid': 9100, 'name': ''}}}, 'name'),
    ({'proxmox': {'node1': {'vmid': 9100, 'nmae': 'x'}}}, "did you mean 'name'"),
    ({'proxmox': []}, 'mapping'),
    ({'aws': {'image_id': ''}}, 'aws.image_id'),
    ({'gcp': {'imag': 'x'}}, "did you mean 'image'"),
    ({'proxmx': {'node1': 9100}}, "did you mean 'proxmox'"),
])
def test_image_entry_errors(entry, fragment):
    errors = validate_image_entry('base', entry, active_backends=('proxmox',))
    assert errors and any(fragment in error for error in errors), errors


# --- identical deployments -----------------------------------------------------

@pytest.fixture
def portal(app, monkeypatch):
    from app.backends import register_backend_factory
    from app.backends.proxmox import ProxmoxBackend
    from app.models import User, db
    from tests.test_live_contract_guards import FakeProxmox

    fake = FakeProxmox([
        {'vmid': 9101, 'name': WORKSTATION_NAME, 'node': 'node1', 'template': 1},
        {'vmid': 9201, 'name': WORKSTATION_NAME, 'node': 'node2', 'template': 1},
        {'vmid': 9102, 'name': 'server-template', 'node': 'node1', 'template': 1},
    ])
    # Equal nodes tie; a nearly full node2 makes every deploy choose node1.
    fake.node_memory['node2'] = {'total': 64 * 1024 ** 3, 'used': 62 * 1024 ** 3}
    register_backend_factory('proxmox', lambda: ProxmoxBackend(client=fake))
    monkeypatch.setattr('app.proxmox_service.ProxmoxAPI', lambda *args, **kwargs: fake)
    with app.app_context():
        user = User(login_id='student', entry_vlan_tag=101, internal_vlan_tag=201)
        user.set_password('Correct-Horse-9')
        user.session_version = 1
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    client = app.test_client()
    with client.session_transaction() as session:
        session['user_id'] = user_id
        session['session_version'] = 1
    return app, fake, client


def _deploy(portal, monkeypatch, group):
    """Deploy one group; return what reached Proxmox, then clean up."""
    from app.backends.proxmox import ProxmoxBackend
    from app.models import VMRecord, db
    from app.proxmox_service import _clear_node_reservations, _clear_vmid_reservations

    app, fake, client = portal
    specs = []
    real_create = ProxmoxBackend.create

    def recording(self, spec, location, **kwargs):
        specs.append((spec, location))
        return real_create(self, spec, location, **kwargs)
    monkeypatch.setattr(ProxmoxBackend, 'create', recording)
    response = client.post('/create', data={'deployment_group': group})
    body = response.get_json()
    assert response.status_code == 200 and body['success'] is True, body
    monkeypatch.setattr(ProxmoxBackend, 'create', real_create)

    clones = [(call[1], {key: value for key, value in call[2].items() if key != 'newid'})
              for call in fake.calls if call[0] == 'POST' and call[1][-1:] == ('clone',)]
    volatile = {'vmid', 'deployment_id', 'expires_at'}
    spec_fields = [({key: value for key, value in dataclasses.asdict(spec).items()
                     if key not in volatile}, location) for spec, location in specs]

    with app.app_context():
        for record in VMRecord.query.all():
            record.destroyed = True
            fake.guests.pop(record.vmid, None)
        db.session.commit()
    fake.calls.clear()
    _clear_node_reservations()
    _clear_vmid_reservations()
    return clones, spec_fields


def test_v2_and_equivalent_v1_produce_identical_clone_inputs(portal, monkeypatch, catalog_file):
    client = portal[2]
    observed = {}
    for label, path in (('v1', V1_EQUIVALENT), ('v2', V2_ROOT)):
        catalog_file(path)
        listing = client.get('/templates').get_json()
        deployments = {group: _deploy(portal, monkeypatch, group)
                       for group in ('Desktop Lab', 'Server Lab')}
        observed[label] = (listing, deployments)

    assert observed['v1'][0] == observed['v2'][0]
    for group in ('Desktop Lab', 'Server Lab'):
        v1_clones, v1_specs = observed['v1'][1][group]
        v2_clones, v2_specs = observed['v2'][1][group]
        assert v1_clones == v2_clones
        assert v1_specs == v2_specs
    listing, deployments = observed['v2']
    assert [group['display_name'] for group in listing['deployment_groups']] == [
        'Desktop Lab', 'Server Lab']
    assert listing['deployment_groups'][1]['extend_time_minutes'] == 1440
    clones, specs = deployments['Desktop Lab']
    assert len(clones) == 1 and clones[0][1]['full'] == 1
    assert clones[0][1]['storage'] == 'fast-pool'
    assert specs[0][0]['template']['template_names'] == {
        'node1': WORKSTATION_NAME, 'node2': WORKSTATION_NAME}
    server_clones, _ = deployments['Server Lab']
    assert server_clones[0][0][1:4] == ('node1', 'qemu', '9102')
