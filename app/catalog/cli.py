"""`python -m app.catalog`: check, render and edit a catalog without the portal.

    validate <catalog>                       check it; exit 1 on any error
    render <catalog> [--out FILE]            the v1 file the portal reads
    schema                                   the JSON Schema for editors and CI
    promote <catalog> <pending-file>         move a built image entry into images.d/
    rollback-snapshot <catalog> --out FILE   a v1 file an older portal can serve
    explain <catalog> <display name>         one lab, each value with its source
    new-lab <catalog> <display name> --image NAME [--profile NAME] [--group-mode]

<catalog> is the root file or the directory holding templates.yaml. No
command opens a database or contacts a provider. Exit status: 0 success,
1 the catalog or the request is refused, 2 usage error.
"""

import argparse
import fnmatch
import importlib
import json
import logging
import os
import re
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

import yaml

from app.template_manager import TemplateConfigError, read_catalog, validate_template_config

from . import availability as catalog_availability
from .expand import DELETED, _merge_documents, _merge_layers, _without_extends, expand_document, named_layers
from .hints import did_you_mean
from .images import CLOUD_IMAGE_KEYS, IMAGE_BACKENDS, validate_image_entry
from .source import StrictLoader, load_source, parse_root

SCHEMA_PATH = Path(__file__).with_name('catalog-v2.schema.json')

# What the portal uses when a key is absent: the listing for the group keys,
# extract_template_config for the machine keys. explain shows these for a
# key deleted with null.
PORTAL_DEFAULTS = {
    'group': {'uptime_minutes': 4320, 'extend_time_minutes': 1440},
    'machine': {'type': 'lxc', 'memory': 2048, 'cores': 2, 'storage': 20,
                'full_clone': True, 'internal_nic': True, 'entry_point': False},
}

RENDER_HEADER = ('# Rendered by `python -m app.catalog render`. Edit the version 2 catalog,\n'
                 '# not this file.\n')


class Refused(Exception):
    """The request cannot be carried out; the message says why."""


def _root_file(catalog: str) -> Path:
    path = Path(catalog)
    return path / 'templates.yaml' if path.is_dir() else path


def _enabled(args) -> tuple:
    config = importlib.import_module('app.config')
    if args.backends:
        # validate_template_config reads the setting too, so set it for this process.
        config.ENABLED_BACKENDS = tuple(name.strip() for name in args.backends.split(',') if name.strip())
    return tuple(config.ENABLED_BACKENDS)


def _load(root_file: Path, enabled) -> dict:
    """The v1 structure, refused unless the portal would accept it."""
    config = read_catalog(root_file, enabled=enabled, name=root_file.name)
    return _checked(config)


def _checked(config: dict) -> dict:
    errors, warnings = validate_template_config(config)
    for warning in warnings:
        print(f'warning: {warning}', file=sys.stderr)
    if errors:
        raise Refused('\n'.join(errors))
    return config


def _read_v2(root_file: Path) -> tuple[Mapping, dict]:
    """The parsed root and its included fragments, for commands that edit them."""
    try:
        root = parse_root(root_file.read_text(encoding='utf-8'), root_file.name)
    except (OSError, yaml.YAMLError) as exc:
        raise Refused(f'Unable to load template catalog {root_file}: {exc}') from exc
    if not isinstance(root, Mapping) or root.get('catalog_version') != 2 or type(root['catalog_version']) is not int:
        raise Refused(f'{root_file} is not a version 2 catalog (catalog_version: 2)')
    source = load_source(root_file, root)
    return root, dict(source.files)


def _included(root: Mapping, relative: str) -> bool:
    parts = PurePosixPath(relative).parts
    for pattern in root.get('include') or ():
        pattern_parts = PurePosixPath(pattern).parts
        if len(pattern_parts) == len(parts) and all(
                fnmatch.fnmatchcase(part, wanted) for part, wanted in zip(parts, pattern_parts)):
            return True
    return False


def _parse_fragment(text: str, name: str) -> Mapping:
    loader = StrictLoader(text, name)
    try:
        document = loader.get_single_data()
    except yaml.YAMLError as exc:
        raise Refused(f'{name}: {exc}') from exc
    finally:
        loader.dispose()
    if not isinstance(document, Mapping):
        raise Refused(f'{name}: a catalog fragment must be a YAML mapping')
    return document


def _check_with(root_file: Path, root: Mapping, files: dict, relative: str, document: Mapping, enabled) -> dict:
    """Validate the catalog as it would be with `document` at `relative`."""
    if not _included(root, relative):
        raise Refused(f'{root_file.name}: no include pattern reads {relative}')
    candidate = dict(files)
    candidate[relative] = document
    return _checked(expand_document(root, candidate, enabled=enabled, root_name=root_file.name))


def _write_atomically(target: Path, text: str) -> None:
    """Write a sibling temporary file, then rename it over the target."""
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=f'.{target.name}.', suffix='.tmp')
    try:
        with os.fdopen(handle, 'w', encoding='utf-8', newline='\n') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


def _dump(config: dict) -> str:
    return yaml.safe_dump(config, sort_keys=False, default_flow_style=False, allow_unicode=True, width=100)


# --- commands ------------------------------------------------------------------------------

def _validate(args) -> int:
    config = _load(_root_file(args.catalog), _enabled(args))
    groups = config.get('deployment_groups') or []
    print(f'ok: {args.catalog}: {len(groups)} deployment group(s)')
    return 0


def _render(args) -> int:
    text = RENDER_HEADER + _dump(_load(_root_file(args.catalog), _enabled(args)))
    if args.out:
        _write_atomically(Path(args.out), text)
    else:
        sys.stdout.write(text)
    return 0


def _schema(args) -> int:
    sys.stdout.write(SCHEMA_PATH.read_text(encoding='utf-8'))
    return 0


def _promote(args) -> int:
    root_file = _root_file(args.catalog)
    enabled = _enabled(args)
    pending = Path(args.pending)
    try:
        text = pending.read_text(encoding='utf-8')
    except OSError as exc:
        raise Refused(f'{pending}: {exc}') from exc
    document = _parse_fragment(text, pending.name)
    images = document.get('images')
    if set(document) != {'images'} or not isinstance(images, Mapping) or not images:
        raise Refused(f'{pending.name}: a pending entry holds only a nonempty images mapping')
    errors = [error for name, entry in images.items()
              for error in validate_image_entry(name, entry, active_backends=IMAGE_BACKENDS)]
    if errors:
        raise Refused('\n'.join(f'{pending.name}: {error}' for error in errors))
    root, files = _read_v2(root_file)
    relative = f'images.d/{pending.stem}.yaml'
    _check_with(root_file, root, files, relative, document, enabled)
    target = root_file.parent / relative
    _write_atomically(target, text)
    print(f'promoted {pending} to {relative}')
    return 0


def _rollback_snapshot(args) -> int:
    root_file = _root_file(args.catalog)
    config = _load(root_file, _enabled(args))
    now = catalog_availability._now()
    kept, removed = [], []
    for group in config.get('deployment_groups') or []:
        if 'available' not in group:
            kept.append(group)
            continue
        try:
            state = catalog_availability.availability(group, now).state
        except ValueError:
            state = 'invalid'
        if state == catalog_availability.OPEN:
            # An older portal ignores the window, so it is left out rather than kept as a promise.
            kept.append({key: value for key, value in group.items() if key != 'available'})
        else:
            removed.append(f"{group.get('display_name')} ({state})")
    snapshot = dict(config, deployment_groups=kept)
    header = (f'# Rollback snapshot of {root_file}, taken {now.isoformat()} by\n'
              '# `python -m app.catalog rollback-snapshot`. A version 1 catalog: groups whose\n'
              '# availability window was not open then are left out.\n')
    if removed:
        header += f"# Left out: {', '.join(removed)}.\n"
    _write_atomically(Path(args.out), header + _dump(snapshot))
    print(f'wrote {args.out}: {len(kept)} deployment group(s)')
    if removed:
        print(f"left out (window not open): {', '.join(removed)}", file=sys.stderr)
    return 0


def _value(value) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


def _leaves(value, path=()):
    if isinstance(value, Mapping) and value:
        for key, child in value.items():
            yield from _leaves(child, (*path, key))
    else:
        yield path, value


def _lookup(layer, path):
    for key in path:
        if not isinstance(layer, Mapping) or key not in layer:
            return False, None
        layer = layer[key]
    return True, layer


def _setter(layers, path):
    for label, layer in reversed(layers):
        found, value = _lookup(layer, path)
        if found and value is not None:
            return label
    return None


def _deleter(layers, path):
    for label, layer in reversed(layers):
        found, value = _lookup(layer, path)
        if found and value is None:
            return label
    return None


def _deleted_paths(merged, path=()):
    for key, value in merged.items():
        if value is DELETED:
            yield (*path, key)
        elif isinstance(value, Mapping):
            yield from _deleted_paths(value, (*path, key))


def _explain_lines(indent, output, layers, merged, defaults, fill_source):
    lines = []
    for path, value in _leaves(output):
        dotted = '.'.join(map(str, path))
        source = _setter(layers, path)
        if source is None and value is None:
            source = f'deleted with null by {_deleter(layers, path)}'
        lines.append(f'{indent}{dotted}: {_value(value)}  <- {source or fill_source(path)}')
    for path in _deleted_paths(merged):
        found, _ = _lookup(output, path)
        if found or path == ('image',):
            continue
        dotted = '.'.join(map(str, path))
        deleted = f'deleted with null by {_deleter(layers, path)}'
        if len(path) == 1 and path[0] in defaults:
            lines.append(f'{indent}{dotted}: {_value(defaults[path[0]])}  <- portal default ({deleted})')
        else:
            lines.append(f'{indent}{dotted}: (not set)  <- {deleted}')
    return lines


def _explain(args) -> int:
    root_file = _root_file(args.catalog)
    enabled = _enabled(args)
    root, files = _read_v2(root_file)
    root_name = root_file.name
    expanded = _checked(expand_document(root, files, enabled=enabled, root_name=root_name))
    document, sources, owners = _merge_documents(root, files.items(), root_name=root_name)
    names = [group.get('display_name') for group in expanded.get('deployment_groups') or []]
    if args.name not in names:
        raise Refused(f'no deployment group {args.name!r}{did_you_mean(args.name, names)}')
    index = names.index(args.name)
    output = expanded['deployment_groups'][index]
    raw = document['deployment_groups'][index]
    group_file = sources[index]

    def owner(section, name):
        return owners.get((section, name), root_name)

    group_layers = [(f'defaults ({root_name})', document.get('defaults', {}))]
    for name, layer in named_layers(raw, document.get('group_profiles', {}), kind=f'group {args.name!r}'):
        label = (f"group profile {name} ({owner('group_profiles', name)})" if name
                 else f'the lab ({group_file})')
        group_layers.append((label, _without_extends(layer)))
    merged_group = _merge_layers(layer for _, layer in group_layers)

    lines = [f'{args.name}  ({group_file})']
    shown = {key: value for key, value in output.items() if key != 'templates'}
    lines += _explain_lines('  ', shown, group_layers,
                            {key: value for key, value in merged_group.items() if key != 'templates'},
                            PORTAL_DEFAULTS['group'], lambda path: 'the catalog')

    profiles = document.get('profiles', {})
    templates = merged_group.get('templates')
    for raw_machine, machine in zip(templates if isinstance(templates, list) else [],
                                    output.get('templates') or []):
        machine_name = machine.get('name', '<unnamed>')
        machine_file = getattr(raw_machine, 'source', None) or group_file
        layers = []
        for name, layer in named_layers(raw_machine, profiles, kind=f'machine {machine_name!r}'):
            label = (f"profile {name} ({owner('profiles', name)})" if name
                     else f'machine {machine_name} ({machine_file})')
            layers.append((label, _without_extends(layer)))
        merged = _merge_layers(layer for _, layer in layers)
        image = merged.get('image')
        image_label = (f"image {image} ({owner('images', image)})" if isinstance(image, str)
                       else 'an image')

        def fill_source(path, image_label=image_label):
            if 'storage_locations' in path:
                return f'nodes.{path[-1]}.storage ({root_name})'
            if 'template_locations' in path or 'template_names' in path:
                return image_label
            if path and path[0] in CLOUD_IMAGE_KEYS and path[-1] == CLOUD_IMAGE_KEYS[path[0]]:
                return image_label
            return 'the catalog'

        order = ' -> '.join(label.split(' (')[0] for label, _ in layers)
        lines.append(f'  machine {machine_name} ({order}):')
        lines += _explain_lines('    ', machine, layers, merged, PORTAL_DEFAULTS['machine'], fill_source)
    print('\n'.join(lines))
    return 0


def _slug(text: str) -> str:
    return re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')


def _new_lab_text(display: str, image: str, profile, group_mode: bool) -> str:
    lines = [
        f'# {display}: written by `python -m app.catalog new-lab`.',
        '# Uncomment and change the optional keys you need; docs/CATALOG.md lists every key.',
        '# See what the lab gets with: python -m app.catalog explain <catalog> "<display name>"',
        'deployment_groups:',
        f'  - display_name: {_value(display)}',
        '    # What students read on the launch page.',
        '    description: ""',
        '    enabled: true',
        ('    group_mode: true' if group_mode else
         '    # group_mode: true           # one shared deployment per student group'),
        '    # uptime_minutes: 240        # default: the root defaults, else 4320',
        '    # extend_time_minutes: 120   # default: the root defaults, else 1440',
        '    # available:                 # when students may launch it; times need a UTC offset',
        '    #   from: "2027-02-01T08:00:00-05:00"',
        '    #   until: "2027-02-15T23:59:00-05:00"',
        '    templates:',
        f'      - name: {_value(_slug(image) or "vm")}',
    ]
    if profile:
        lines.append(f'        extends: {_value(profile)}')
    lines += [
        f'        image: {_value(image)}',
        '        entry_point: true',
        '        # internal_nic: false      # a single-machine lab needs no internal network',
        '        # memory: 4096             # overrides the profile',
        '        # cores: 2',
    ]
    return '\n'.join(lines) + '\n'


def _new_lab(args) -> int:
    root_file = _root_file(args.catalog)
    enabled = _enabled(args)
    slug = _slug(args.name)
    if not slug:
        raise Refused(f'{args.name!r} has no letters or digits to name a file after')
    relative = f'catalog.d/{slug}.yaml'
    target = root_file.parent / relative
    if target.exists():
        raise Refused(f'{relative} exists; edit it, or choose another display name')
    root, files = _read_v2(root_file)
    text = _new_lab_text(args.name, args.image, args.profile, args.group_mode)
    _check_with(root_file, root, files, relative, _parse_fragment(text, relative), enabled)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        # O_EXCL: a file created since the check above is never overwritten.
        handle = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError as exc:
        raise Refused(f'{relative} exists; edit it, or choose another display name') from exc
    with os.fdopen(handle, 'w', encoding='utf-8', newline='\n') as stream:
        stream.write(text)
    print(f'wrote {relative} (validated). Next: python -m app.catalog explain {args.catalog} {_value(args.name)}')
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='python -m app.catalog',
                                     description='Check, render and edit a lab catalog.')
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--backends', help='comma-separated backends a machine may land on '
                                           '(default: ENABLED_BACKENDS)')
    commands = parser.add_subparsers(dest='command', required=True)

    command = commands.add_parser('validate', parents=[common], help='check a catalog')
    command.add_argument('catalog')
    command.set_defaults(run=_validate)

    command = commands.add_parser('render', parents=[common], help='print the v1 catalog')
    command.add_argument('catalog')
    command.add_argument('--out', help='write here (atomically) instead of standard output')
    command.set_defaults(run=_render)

    command = commands.add_parser('schema', help='print the JSON Schema')
    command.set_defaults(run=_schema)

    command = commands.add_parser('promote', parents=[common], help='move a pending image entry into images.d/')
    command.add_argument('catalog')
    command.add_argument('pending')
    command.set_defaults(run=_promote)

    command = commands.add_parser('rollback-snapshot', parents=[common],
                                  help='write a v1 catalog an older portal can serve')
    command.add_argument('catalog')
    command.add_argument('--out', required=True)
    command.set_defaults(run=_rollback_snapshot)

    command = commands.add_parser('explain', parents=[common], help='show where each value of a lab comes from')
    command.add_argument('catalog')
    command.add_argument('name', help='the display name of the lab')
    command.set_defaults(run=_explain)

    command = commands.add_parser('new-lab', parents=[common], help='write catalog.d/<name>.yaml for a new lab')
    command.add_argument('catalog')
    command.add_argument('name', help='the display name of the new lab')
    command.add_argument('--image', required=True)
    command.add_argument('--profile')
    command.add_argument('--group-mode', action='store_true')
    command.set_defaults(run=_new_lab)
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    # Errors are printed once, below. Without any handler the loader's own log
    # lines would reach stderr too; a configured logging setup is left alone.
    app_logger = logging.getLogger('app')
    if not any(isinstance(handler, logging.NullHandler) for handler in app_logger.handlers):
        app_logger.addHandler(logging.NullHandler())
    try:
        return args.run(args)
    except (Refused, TemplateConfigError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 1
