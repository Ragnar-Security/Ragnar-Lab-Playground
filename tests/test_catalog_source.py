from pathlib import Path

import pytest
import yaml

from app.catalog.source import StrictLoader, load_source, merge_sources
from app.template_manager import TemplateConfigError


def _file(directory, name, content):
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')
    return path


def _symlink(path, target, *, directory=False):
    try:
        path.symlink_to(target, target_is_directory=directory)
    except (NotImplementedError, OSError) as exc:
        if isinstance(exc, OSError) and not (
            isinstance(exc, PermissionError) or getattr(exc, 'winerror', None) == 1314
        ):
            raise
        pytest.skip(f'Creating symlinks is unavailable: {exc}')


def test_order_is_pattern_order_then_sorted_path(tmp_path):
    for path, name in [('z/b.yaml', 'Fourth'), ('a/x.yaml', 'Fifth'), ('z/a.yaml', 'Third'),
                       ('z/Z.yaml', 'Second')]:
        _file(tmp_path, path, f'deployment_groups: [{{display_name: {name}}}]\n')
    root = {'include': ['z/*.yaml', 'a/*.yaml'], 'deployment_groups': [{'display_name': 'First'}]}
    source = load_source(tmp_path / 'templates.yaml', root)
    assert [name for name, _ in source.files] == ['z/Z.yaml', 'z/a.yaml', 'z/b.yaml', 'a/x.yaml']
    assert merge_sources(source)['deployment_groups'] == [
        {'display_name': 'First'}, {'display_name': 'Second'}, {'display_name': 'Third'},
        {'display_name': 'Fourth'}, {'display_name': 'Fifth'},
    ]


def test_file_matched_twice_loads_once(tmp_path, monkeypatch):
    fragment = _file(tmp_path, 'parts/one.yaml', 'profiles: {small: {cores: 2}}\n').resolve()
    root = {'catalog_version': 2, 'include': ['parts/*.yaml', '**/one.yaml']}
    reads = []
    original = Path.open

    def observe_open(path, *args, **kwargs):
        reads.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', observe_open)
    source = load_source(tmp_path / 'templates.yaml', root)
    assert source.files == (('parts/one.yaml', {'profiles': {'small': {'cores': 2}}}),)
    assert merge_sources(source)['profiles'] == {'small': {'cores': 2}}
    assert reads == [fragment]


@pytest.mark.parametrize('pattern', [
    '/outside/*.yaml', '\\outside\\*.yaml', 'C:/outside/*.yaml', 'd:outside/*.yaml',
    r'c:\outside\*.yaml', r'\\server\share\*.yaml', '//server/share/*.yaml',
    '../parts/*.yaml', 'parts/../*.yaml', r'parts\..\*.yaml',
])
def test_posix_and_windows_absolute_rooted_drive_unc_and_dotdot_patterns_refused(tmp_path, pattern):
    with pytest.raises(TemplateConfigError, match='relative') as exc:
        load_source(tmp_path / 'templates.yaml', {'include': [pattern]})
    assert 'templates.yaml' in str(exc.value)


@pytest.mark.parametrize('pattern', ['linked/*.yaml', '*/*.yaml', '**/*.yaml'])
def test_symlinked_directory_escaping_root_refused(tmp_path, pattern):
    root = tmp_path / 'catalog'
    root.mkdir()
    outside = _file(tmp_path, 'outside/private.yaml', 'profiles: {not-a-fragment: {}}\n')
    _symlink(root / 'linked', outside.parent, directory=True)
    with pytest.raises(TemplateConfigError, match=r'(?i)escapes.*root') as exc:
        load_source(root / 'templates.yaml', {'include': [pattern]})
    assert 'linked' in str(exc.value)


def test_symlink_inside_root_allowed(tmp_path):
    original = _file(tmp_path, 'parts/real.yaml', 'images: {base: {}}\n')
    _symlink(tmp_path / 'linked.yaml', original)
    _symlink(tmp_path / 'alias', original.parent, directory=True)
    source = load_source(tmp_path / 'templates.yaml', {
        'include': ['linked.yaml', 'alias/*.yaml', 'parts/*.yaml'],
    })
    assert source.files == (('linked.yaml', {'images': {'base': {}}}),)
    assert merge_sources(source)['images'] == {'base': {}}


def test_non_regular_match_refused(tmp_path):
    (tmp_path / 'folder.yaml').mkdir()
    with pytest.raises(TemplateConfigError, match=r'(?i)folder\.yaml.*regular file'):
        load_source(tmp_path / 'templates.yaml', {'include': ['*.yaml']})


def test_zero_match_pattern_is_an_error(tmp_path):
    _file(tmp_path, 'parts/one.yaml', 'profiles: {}\n')
    with pytest.raises(TemplateConfigError, match=r'(?i)templates\.yaml.*missing.*(no match|matches no)'):
        load_source(tmp_path / 'templates.yaml', {'include': ['parts/*.yaml', 'missing/*.yaml']})


def test_duplicate_key_in_one_mapping_refused(tmp_path):
    text = 'profiles:\n  base: {cores: 2, cores: 4}\n'
    with pytest.raises(yaml.YAMLError, match=r'(?i)duplicate.*cores'):
        yaml.load(text, Loader=StrictLoader)
    _file(tmp_path, 'fragment.yaml', text)
    with pytest.raises(TemplateConfigError, match=r'(?is)fragment\.yaml.*duplicate.*cores'):
        load_source(tmp_path / 'templates.yaml', {'include': ['fragment.yaml']})


def test_yaml_merge_can_override_an_inherited_key(tmp_path):
    _file(tmp_path, 'fragment.yaml', 'profiles:\n  base: &base {cores: 2, memory: 1024}\n'
                                   '  large: {<<: *base, cores: 4}\n')
    source = load_source(tmp_path / 'templates.yaml', {'include': ['fragment.yaml']})
    assert merge_sources(source)['profiles'] == {
        'base': {'cores': 2, 'memory': 1024}, 'large': {'cores': 4, 'memory': 1024},
    }


def test_recursive_yaml_alias_refused_with_filename(tmp_path):
    _file(tmp_path, 'fragment.yaml', 'profiles: {base: &base {connect: *base}}\n')
    with pytest.raises(TemplateConfigError, match=r'fragment\.yaml.*recursive.*base'):
        load_source(tmp_path / 'templates.yaml', {'include': ['fragment.yaml']})


def test_duplicate_yaml_anchor_refused_with_filename(tmp_path):
    _file(tmp_path, 'fragment.yaml', 'profiles: &same {base: &same {cores: 2}}\n')
    with pytest.raises(TemplateConfigError, match=r'(?is)fragment\.yaml.*duplicate anchor.*same'):
        load_source(tmp_path / 'templates.yaml', {'include': ['fragment.yaml']})


@pytest.mark.parametrize('key', ['catalog_version', 'defaults', 'nodes', 'include', 'unrecognized'])
def test_root_only_keys_and_nested_include_refused(tmp_path, key):
    _file(tmp_path, 'fragment.yaml', f'{key}: null\n')
    with pytest.raises(TemplateConfigError, match=rf'(?i)fragment\.yaml.*{key}'):
        load_source(tmp_path / 'templates.yaml', {'include': ['fragment.yaml']})


@pytest.mark.parametrize('section,definition,root_value', [
    ('profiles', '{shared: {}}', {'shared': {}}),
    ('group_profiles', '{shared: {}}', {'shared': {}}),
    ('images', '{shared: {}}', {'shared': {}}),
    ('deployment_groups', '[{display_name: shared}]', [{'display_name': 'shared'}]),
])
def test_cross_file_duplicates_name_both_files(tmp_path, section, definition, root_value):
    _file(tmp_path, 'first.yaml', f'{section}: {definition}\n')
    _file(tmp_path, 'second.yaml', f'{section}: {definition}\n')
    with pytest.raises(TemplateConfigError) as exc:
        merge_sources(load_source(tmp_path / 'templates.yaml', {'include': ['first.yaml', 'second.yaml']}))
    message = str(exc.value)
    assert all(value in message for value in ('shared', 'first.yaml', 'second.yaml'))

    with pytest.raises(TemplateConfigError) as exc:
        merge_sources(load_source(tmp_path / 'templates.yaml', {
            'include': ['first.yaml'], section: root_value,
        }))
    message = str(exc.value)
    assert all(value in message for value in ('shared', 'templates.yaml', 'first.yaml'))


@pytest.mark.parametrize('content', [b'[', b'[]', b'\xff', b'profiles: []', b'2021-99-01'])
def test_malformed_fragment_error_names_file(tmp_path, content):
    (tmp_path / 'broken.yaml').write_bytes(content)
    with pytest.raises(TemplateConfigError, match='broken.yaml'):
        merge_sources(load_source(tmp_path / 'templates.yaml', {'include': ['broken.yaml']}))


@pytest.mark.parametrize('include', [None, 'fragment.yaml', [], [''], [1]])
def test_invalid_include_list_names_root_file(tmp_path, include):
    with pytest.raises(TemplateConfigError, match=r'templates\.yaml.*include'):
        load_source(tmp_path / 'templates.yaml', {'include': include})
