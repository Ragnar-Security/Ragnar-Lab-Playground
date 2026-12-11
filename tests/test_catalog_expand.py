from copy import deepcopy

import pytest

from app.catalog.expand import DELETED, deep_merge, expand_document, strip_deleted
from app.template_manager import TemplateConfigError


def _expand(root, *, files=None, enabled=('proxmox', 'aws', 'gcp'), **kwargs):
    return expand_document(root, files or {}, enabled=enabled, **kwargs)


def test_deep_merge_mappings_recursive_lists_replace():
    base = {'connect': {'port': 22, 'protocol': 'ssh'}, 'services': ['shell'],
            'tag': 'old', 'extra': {'legacy': True}}
    override = {'connect': {'port': 2222}, 'services': ['web'], 'tag': 'new',
                'extra': False}
    assert deep_merge(base, override) == {
        'connect': {'port': 2222, 'protocol': 'ssh'}, 'services': ['web'],
        'tag': 'new', 'extra': False,
    }


def test_null_deletes_inherited_default_across_sibling_and_transitive_profiles():
    root = {
        'defaults': {'uptime_minutes': 90, 'extend_time_minutes': 30},
        'group_profiles': {
            'remove': {'uptime_minutes': None},
            'parent': {'extends': 'remove'},
            'restore': {'uptime_minutes': 180},
        },
        'deployment_groups': [
            {'display_name': 'Example', 'extends': ['restore', 'parent'],
             'templates': [{'name': 'guest'}]},
            {'display_name': 'Restored by profile', 'extends': ['parent', 'restore']},
            {'display_name': 'Restored directly', 'extends': 'parent', 'uptime_minutes': 60},
        ],
    }
    assert _expand(root) == {'deployment_groups': [
        {'display_name': 'Example', 'extend_time_minutes': 30,
         'templates': [{'name': 'guest'}]},
        {'display_name': 'Restored by profile', 'extend_time_minutes': 30, 'uptime_minutes': 180},
        {'display_name': 'Restored directly', 'extend_time_minutes': 30, 'uptime_minutes': 60},
    ]}
    deleted = deep_merge({'keep': 1, 'drop': 2}, {'drop': None})
    assert deleted == {'keep': 1, 'drop': DELETED}
    assert strip_deleted(deleted) == {'keep': 1}
    assert deep_merge(deleted, {'drop': 3}) == {'keep': 1, 'drop': 3}


@pytest.mark.parametrize('machine,expected_machine', [
    ({'extends': 'remove', 'image': 'base'}, {'name': 'guest'}),
    ({'image': 'base', 'template_locations': {'node-a': 100},
      'proxmox': {'template_locations': None, 'cores': 2}},
     {'name': 'guest', 'template_locations': {'node-a': 100},
      'proxmox': {'template_locations': None, 'cores': 2}}),
    ({'image': 'base', 'template_locations': {'node-a': 100},
      'storage_locations': None, 'proxmox': {'cores': 2}},
     {'name': 'guest', 'template_locations': {'node-a': 100}, 'proxmox': {'cores': 2}}),
    ({'extends': 'nested', 'image': 'base', 'proxmox': None},
     {'name': 'guest', 'template_locations': {'node-a': 100}, 'storage_locations': {'node-a': 'pool'}}),
])
def test_deleted_key_is_not_refilled_from_image_or_nodes(machine, expected_machine):
    root = {
        'nodes': {'node-a': {'storage': 'pool'}},
        'images': {'base': {'proxmox': {'node-a': 100}}},
        'profiles': {'remove': {'template_locations': None, 'storage_locations': None},
                     'nested': {'proxmox': {'cores': 2}}},
        'deployment_groups': [{'display_name': 'Example', 'templates': [
            {'name': 'guest', **machine},
        ]}],
    }
    assert _expand(root) == {
        'deployment_groups': [{'display_name': 'Example', 'templates': [expected_machine]}],
    }


def test_available_null_removes_inherited_window():
    root = {
        'group_profiles': {'window': {'available': {'from': '2030-01-01T00:00:00Z'}}},
        'deployment_groups': [
            {'display_name': 'Example', 'extends': 'window', 'available': None,
             'templates': [{'name': 'guest'}]},
        ],
    }
    assert _expand(root) == {'deployment_groups': [
        {'display_name': 'Example', 'templates': [{'name': 'guest'}]},
    ]}


def test_extends_order_left_to_right_then_own_keys():
    root = {
        'profiles': {
            'base': {'cores': 1, 'memory': 1024, 'connect': {'protocol': 'ssh'}},
            'left': {'extends': 'base', 'cores': 2, 'memory': 2048},
            'right': {'cores': 4, 'memory': 4096, 'connect': {'port': 2222}},
        },
        'deployment_groups': [{'display_name': 'Example', 'templates': [
            {'name': 'guest', 'extends': ['left', 'right'], 'cores': 8},
        ]}],
    }
    assert _expand(root) == {'deployment_groups': [
        {'display_name': 'Example', 'templates': [
            {'name': 'guest', 'cores': 8, 'memory': 4096,
             'connect': {'protocol': 'ssh', 'port': 2222}},
        ]},
    ]}


def test_repeated_ancestor_is_reapplied_in_later_profile():
    root = {
        'profiles': {'base': {'cores': 1}, 'sized': {'extends': 'base', 'cores': 8},
                     'remote': {'extends': 'base', 'connect': {'protocol': 'ssh'}}},
        'deployment_groups': [{'display_name': 'Example', 'templates': [
            {'name': 'guest', 'extends': ['sized', 'remote']},
        ]}],
    }
    assert _expand(root) == {'deployment_groups': [{'display_name': 'Example', 'templates': [
        {'name': 'guest', 'cores': 1, 'connect': {'protocol': 'ssh'}},
    ]}]}


@pytest.mark.parametrize('last,chain', [('first', 'first -> second -> first'),
                                       ('missing', 'first -> second -> missing')])
def test_cycle_and_unknown_profile_refused_with_chain(last, chain):
    root = {
        'profiles': {'first': {'extends': 'second'}, 'second': {'extends': last}},
        'deployment_groups': [{'display_name': 'Example', 'templates': [
            {'name': 'guest', 'extends': 'first'},
        ]}],
    }
    with pytest.raises(TemplateConfigError, match=chain):
        _expand(root)


def test_machine_cannot_extend_group_profile():
    root = {
        'group_profiles': {'shared': {'uptime_minutes': 45}},
        'deployment_groups': [{'display_name': 'Example', 'extends': 'shared', 'templates': [
            {'name': 'guest', 'extends': 'shared'},
        ]}],
    }
    with pytest.raises(TemplateConfigError, match=r'(?i)machine.*shared'):
        _expand(root)


def test_fill_goes_into_nested_proxmox_block_when_present():
    root = {
        'images': {'base': {'proxmox': {'node-a': {'vmid': 100, 'name': 'base-build'}}}},
        'deployment_groups': [{'display_name': 'Example', 'templates': [
            {'name': 'guest', 'image': 'base', 'proxmox': {}},
        ]}],
    }
    assert _expand(root) == {'deployment_groups': [
        {'display_name': 'Example', 'templates': [{'name': 'guest', 'proxmox': {
            'template_locations': {'node-a': 100}, 'template_names': {'node-a': 'base-build'},
        }}]},
    ]}


def test_partial_explicit_template_locations_never_extended():
    root = {
        'images': {'base': {'proxmox': {
            'node-a': {'vmid': 100, 'name': 'registered-build'},
            'node-b': {'vmid': 200, 'name': 'registered-build'},
        }}},
        'profiles': {'pinned': {'template_locations': {'node-a': 110},
                                'template_names': {'node-a': 'pinned-build'}}},
        'deployment_groups': [{'display_name': 'Example', 'templates': [
            {'name': 'guest', 'extends': 'pinned', 'image': 'base', 'proxmox': {'cores': 2}},
        ]}],
    }
    assert _expand(root) == {'deployment_groups': [
        {'display_name': 'Example', 'templates': [{
            'name': 'guest', 'template_locations': {'node-a': 110},
            'template_names': {'node-a': 'pinned-build'}, 'proxmox': {'cores': 2},
        }]},
    ]}


def test_storage_only_for_effective_nodes():
    root = {
        'nodes': {'node-a': {'storage': 'pool-a'}, 'node-b': {'storage': 'pool-b'},
                  'node-c': {'storage': 'pool-c'}, 'node-d': {},
                  'node-e': {'storage': 'pool-e'}},
        'images': {'base': {'proxmox': {'node-a': 100, 'node-b': 200}}},
        'deployment_groups': [{'display_name': 'Example', 'templates': [{
            'name': 'guest', 'image': 'base', 'template_locations': {'node-a': 100},
            'proxmox': {'template_locations': {'node-b': 210, 'node-d': 400, 'node-e': None}},
        }]}],
    }
    assert _expand(root) == {
        'deployment_groups': [{'display_name': 'Example', 'templates': [{
            'name': 'guest', 'template_locations': {'node-a': 100},
            'proxmox': {'template_locations': {'node-b': 210, 'node-d': 400},
                        'storage_locations': {'node-b': 'pool-b'}},
        }]}],
    }


def test_profile_instance_type_kept_when_image_fills_aws_image_id():
    root = {
        'images': {'base': {'aws': {'image_id': 'image-token'}}},
        'profiles': {'sized': {'aws': {'instance_type': 'small'}}},
        'deployment_groups': [{'display_name': 'Example', 'backend': 'aws', 'templates': [
            {'name': 'guest', 'extends': 'sized', 'image': 'base'},
            {'name': 'without-image', 'extends': 'sized', 'image': 'base', 'aws': {'image_id': None}},
        ]}],
    }
    assert _expand(root) == {'deployment_groups': [
        {'display_name': 'Example', 'backend': 'aws', 'templates': [
            {'name': 'guest', 'aws': {'instance_type': 'small', 'image_id': 'image-token'}},
            {'name': 'without-image', 'aws': {'instance_type': 'small'}},
        ]},
    ]}


@pytest.mark.parametrize('enabled', [('proxmox', 'aws'), ('proxmox', 'aws', 'gcp', 'azure')])
def test_only_candidate_backends_filled(enabled):
    root = {
        'images': {'base': {'proxmox': {'node-a': 100}, 'aws': {'image_id': 'image-token'},
                            'gcp': {'image': 'image-token'}, 'azure': {'image': 'image-token'}}},
        'deployment_groups': [{'display_name': 'Example', 'backend': 'proxmox',
                               'overflow': ['aws'], 'templates': [{'name': 'guest', 'image': 'base'}]}],
    }
    assert _expand(root, enabled=enabled) == {'deployment_groups': [
        {'display_name': 'Example', 'backend': 'proxmox', 'overflow': ['aws'], 'templates': [
            {'name': 'guest', 'template_locations': {'node-a': 100}, 'aws': {'image_id': 'image-token'}},
        ]},
    ]}


def test_disabled_candidate_backend_is_not_filled():
    root = {
        'images': {'base': {'proxmox': {'node-a': 100}, 'aws': {'image_id': 'image-token'}}},
        'deployment_groups': [{'display_name': 'Example', 'backend': 'proxmox',
                               'overflow': ['aws'], 'templates': [{'name': 'guest', 'image': 'base'}]}],
    }
    assert _expand(root, enabled=('proxmox',)) == {'deployment_groups': [
        {'display_name': 'Example', 'backend': 'proxmox', 'overflow': ['aws'],
         'templates': [{'name': 'guest', 'template_locations': {'node-a': 100}}]},
    ]}


def test_machine_backend_override_selects_its_own_image():
    root = {
        'images': {'base': {'proxmox': {'node-a': 100}, 'aws': {'image_id': 'image-token'}}},
        'deployment_groups': [{'display_name': 'Example', 'backend': 'proxmox', 'templates': [
            {'name': 'guest', 'backend': 'aws', 'image': 'base'},
        ]}],
    }
    assert _expand(root) == {'deployment_groups': [
        {'display_name': 'Example', 'backend': 'proxmox', 'templates': [
            {'name': 'guest', 'backend': 'aws', 'aws': {'image_id': 'image-token'}},
        ]},
    ]}


def test_group_defaults_limited_to_four_keys():
    root = {
        'defaults': {'uptime_minutes': 90, 'extend_time_minutes': 30,
                     'backend': 'proxmox', 'load_balancing': {'mode': 'fixed', 'fixed_node': 'node-a'}},
        'deployment_groups': [{'display_name': 'Example', 'uptime_minutes': 45,
                               'load_balancing': {'fixed_node': None},
                               'templates': [{'name': 'guest'}]}],
    }
    assert _expand(root) == {'deployment_groups': [
        {'display_name': 'Example', 'uptime_minutes': 45, 'extend_time_minutes': 30,
         'backend': 'proxmox', 'load_balancing': {'mode': 'fixed'}, 'templates': [{'name': 'guest'}]},
    ]}
    for forbidden in ('enabled', 'admin_only', 'group_mode', 'koth_mode', 'templates', 'cores'):
        invalid = {**root, 'defaults': {**root['defaults'], forbidden: True}}
        with pytest.raises(TemplateConfigError, match=forbidden):
            _expand(invalid)


def test_extends_image_and_markers_absent_from_output():
    root = {
        'catalog_version': 2,
        'include': ['parts/*.yaml'],
        'defaults': {'uptime_minutes': 60},
        'profiles': {'initial': {'connect': {'protocol': 'ssh', 'username': 'guest'}}},
    }
    files = {'parts/lab.yaml': {
        'images': {'base': {'proxmox': {'node-a': 100}}},
        'profiles': {'locked': {'extends': 'initial', 'connect': {'username': None}}},
        'group_profiles': {'open': {'enabled': True}},
        'deployment_groups': [{'display_name': 'Example', 'extends': 'open', 'templates': [
            {'name': 'guest', 'image': 'base', 'extends': 'locked'},
        ]}],
    }}
    original = deepcopy((root, files))
    assert _expand(root, files=files) == {'deployment_groups': [
        {'display_name': 'Example', 'enabled': True, 'uptime_minutes': 60, 'templates': [
            {'name': 'guest', 'connect': {'protocol': 'ssh'}, 'template_locations': {'node-a': 100}},
        ]},
    ]}
    assert (root, files) == original


@pytest.mark.parametrize('include', [None, [], ['parts/*.yaml']])
def test_include_without_files_is_refused(include):
    with pytest.raises(TemplateConfigError, match='include'):
        _expand({'include': include})


def test_image_unknown_even_when_no_backend_enabled():
    root = {'deployment_groups': [{'display_name': 'Example', 'templates': [
        {'name': 'guest', 'image': 'missing'},
    ]}]}
    with pytest.raises(TemplateConfigError, match=r'(?i)image.*missing'):
        _expand(root, enabled=())


_NAMED = {'images': {'base': {'proxmox': {
    'node-a': {'vmid': 100, 'name': 'base-a'},
    'node-b': {'vmid': 200, 'name': 'base-b'},
}}}}


# Catches an explicit template_names map silently dropping the registry's
# name check on the nodes it does not mention.
def test_registry_names_kept_beside_explicit_template_names():
    root = dict(_NAMED, deployment_groups=[{'display_name': 'Example', 'templates': [
        {'name': 'guest', 'image': 'base', 'template_names': {'node-a': 'pinned-a'}},
    ]}])
    [machine] = _expand(root)['deployment_groups'][0]['templates']
    assert machine['template_names'] == {'node-a': 'pinned-a', 'node-b': 'base-b'}


@pytest.mark.parametrize('names', [None, {'node-b': None}])
def test_null_template_names_with_registry_names_refused(names):
    root = dict(_NAMED, deployment_groups=[{'display_name': 'Example', 'templates': [
        {'name': 'guest', 'image': 'base', 'template_names': names},
    ]}])
    with pytest.raises(TemplateConfigError, match="template_names.*name check"):
        _expand(root)


def test_unnamed_registry_entry_allows_null_template_names():
    root = {'images': {'legacy': {'proxmox': {'node-a': 100}}},
            'deployment_groups': [{'display_name': 'Example', 'templates': [
                {'name': 'guest', 'image': 'legacy', 'template_names': None}]}]}
    [machine] = _expand(root)['deployment_groups'][0]['templates']
    assert machine == {'name': 'guest', 'template_locations': {'node-a': 100}}


def test_explicit_vmid_does_not_receive_another_templates_name():
    root = {
        'images': {'base': {'proxmox': {
            'node-a': {'vmid': 100, 'name': 'base-build'},
            'node-b': {'vmid': 200, 'name': 'base-build'},
            'node-c': {'vmid': 300, 'name': 'base-build'},
        }}},
        'deployment_groups': [{'display_name': 'Example', 'templates': [
            {'name': 'guest', 'image': 'base', 'template_locations': {'node-a': 110, 'node-b': 200}},
        ]}],
    }
    assert _expand(root) == {'deployment_groups': [
        {'display_name': 'Example', 'templates': [{'name': 'guest',
            'template_locations': {'node-a': 110, 'node-b': 200},
            'template_names': {'node-b': 'base-build'},
        }]},
    ]}


@pytest.mark.parametrize('entry', [{'proxmox': None}, {'proxmox': {'node-a': {'name': 'base-build'}}}])
def test_unusable_image_names_its_fragment(entry):
    root = {'include': ['parts/*.yaml'], 'deployment_groups': [
        {'display_name': 'Example', 'templates': [{'name': 'guest', 'image': 'base'}]},
    ]}
    with pytest.raises(TemplateConfigError, match=r'parts/images\.yaml.*base'):
        _expand(root, files={'parts/images.yaml': {'images': {'base': entry}}})


@pytest.mark.parametrize('root,match', [
    ({'include': ['*.yaml']}, 'include'),
    ({'defaults': {'enabled': True}}, 'enabled'),
    ({'nodes': []}, 'nodes'),
    ({'deployment_groups': [{'display_name': 'Example', 'extends': 'missing'}]}, 'missing'),
])
def test_expansion_errors_name_the_supplied_root(root, match):
    with pytest.raises(TemplateConfigError, match=rf'catalog\.yaml.*{match}'):
        _expand(root, root_name='catalog.yaml')


def test_aliases_survive_merge_and_strip_without_mutating_inputs():
    left = {'drop': True, 'cores': 2}
    right = {'drop': None, 'memory': 1024}
    for _ in range(10):
        left = {'a': left, 'b': left}
        right = {'a': right, 'b': right}
    root = {
        'profiles': {'base': {'connect': left}},
        'deployment_groups': [{'display_name': 'Example', 'templates': [
            {'name': 'guest', 'extends': 'base', 'connect': right},
        ]}],
    }
    merged = _expand(root)['deployment_groups'][0]['templates'][0]['connect']
    for _ in range(10):
        assert merged['a'] is merged['b']
        merged, left, right = merged['a'], left['a'], right['a']
    assert merged == {'cores': 2, 'memory': 1024}
    assert left == {'drop': True, 'cores': 2}
    assert right == {'drop': None, 'memory': 1024}


def test_fill_does_not_mutate_another_key_sharing_the_same_yaml_block():
    shared = {'instance_type': 'small'}
    root = {
        'images': {'base': {'aws': {'image_id': 'image-token'}}},
        'deployment_groups': [{'display_name': 'Example', 'backend': 'aws', 'templates': [
            {'name': 'guest', 'image': 'base', 'aws': shared, 'customize': shared},
        ]}],
    }
    assert _expand(root) == {'deployment_groups': [
        {'display_name': 'Example', 'backend': 'aws', 'templates': [
            {'name': 'guest', 'aws': {'instance_type': 'small', 'image_id': 'image-token'},
             'customize': {'instance_type': 'small'}},
        ]},
    ]}
