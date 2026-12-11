import os
import stat
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace

import pytest
import yaml

from app.catalog import source as catalog_source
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
    original_path_open = Path.open
    original_os_open = os.open

    def observe_open(path, *args, **kwargs):
        reads.append(path)
        return original_path_open(path, *args, **kwargs)

    def observe_os_open(path, *args, **kwargs):
        if Path(path) == fragment:
            reads.append(fragment)
        return original_os_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', observe_open)
    monkeypatch.setattr(os, 'open', observe_os_open)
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


def test_opened_fragment_is_checked_before_reading(tmp_path, monkeypatch):
    fragment = _file(tmp_path, 'fragment.yaml', '[').resolve()
    actual_open, actual_fstat = os.open, os.fstat
    opened = []

    def track_open(path, flags, *args):
        fd = actual_open(path, flags, *args)
        if Path(path) == fragment:
            assert flags & getattr(os, 'O_NONBLOCK', 0) == getattr(os, 'O_NONBLOCK', 0)
            opened.append(fd)
        return fd

    def fifo_after_open(fd):
        return SimpleNamespace(st_mode=stat.S_IFIFO) if fd in opened else actual_fstat(fd)

    monkeypatch.setattr(os, 'open', track_open)
    monkeypatch.setattr(os, 'fstat', fifo_after_open)
    with pytest.raises(TemplateConfigError, match=r'fragment\.yaml.*regular file'):
        load_source(tmp_path / 'templates.yaml', {'include': ['*.yaml']})


def test_wildcards_skip_hidden_files_and_directories(tmp_path):
    _file(tmp_path, '.lock.yaml', '[')
    _file(tmp_path, '.cache/lock.yaml', '[')
    _file(tmp_path, 'visible.yaml', 'profiles: {small: {cores: 2}}\n')
    _file(tmp_path, '.explicit.yaml', 'profiles: {large: {cores: 4}}\n')
    root = {'include': ['**/*.yaml', '.*explicit.yaml']}
    source = load_source(tmp_path / 'templates.yaml', root)
    assert merge_sources(source)['profiles'] == {'small': {'cores': 2}, 'large': {'cores': 4}}


def test_glob_loads_matching_fragments_but_not_the_root(tmp_path):
    root_path = _file(tmp_path, 'templates.yaml', '[')
    _file(tmp_path, 'part.yaml', 'profiles: {small: {cores: 2}}\n')
    source = load_source(root_path, {'include': ['**/*.yaml']})
    assert source.files == (('part.yaml', {'profiles': {'small': {'cores': 2}}}),)


def test_glob_matching_only_root_counts_as_zero_matches(tmp_path):
    root_path = _file(tmp_path, 'templates.yaml', '[')
    with pytest.raises(TemplateConfigError, match=r'\*\.yaml.*matches no files.*root'):
        load_source(root_path, {'include': ['*.yaml']})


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


@pytest.mark.parametrize('depth', [22, 30])
@pytest.mark.parametrize('merge', [False, True], ids=['alias', 'merge'])
def test_yaml_expansion_budget_names_file_quickly(tmp_path, depth, merge):
    lines = ['profiles:', '  a0: &a0 {cores: 2}']
    for index in range(1, depth + 1):
        parent = f'*a{index - 1}'
        content = f'<<: [{parent}, {parent}]' if merge else f'a: {parent}, b: {parent}'
        lines.append(f'  a{index}: &a{index} {{{content}, key: {index}}}')
    _file(tmp_path, 'too-large.yaml', '\n'.join(lines))
    started = perf_counter()
    with pytest.raises(TemplateConfigError, match=r'(?is)too-large\.yaml.*budget'):
        load_source(tmp_path / 'templates.yaml', {'include': ['*.yaml']})
    assert perf_counter() - started < 2


def test_yaml_merge_pair_budget_precedes_flattening(tmp_path, monkeypatch):
    # A chain of nested merge mappings has a small YAML tree but copies each
    # inherited pair repeatedly as the mappings are flattened.
    monkeypatch.setattr(catalog_source, '_MAX_YAML_WEIGHT', 250, raising=False)
    pairs = ', '.join(f'k{index}: {index}' for index in range(30))
    nested = '{' + pairs + '}'
    for _ in range(10):
        nested = '{<<: ' + nested + '}'
    _file(tmp_path, 'too-many-pairs.yaml', f'profiles: {{large: {nested}}}\n')
    with pytest.raises(TemplateConfigError, match=r'(?is)too-many-pairs\.yaml.*merge.*budget'):
        load_source(tmp_path / 'templates.yaml', {'include': ['*.yaml']})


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
