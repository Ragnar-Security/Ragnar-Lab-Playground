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
import importlib
import json
import logging
import os
import re
import stat
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

import yaml

from app.backends.base import BACKEND_PROXMOX
from app.backends.template_spec import backend_block
from app.template_manager import TemplateConfigError, is_enabled, read_catalog, validate_template_config

from . import availability as catalog_availability
from .expand import DELETED, _merge_documents, _without_extends, expand_document, named_layers
from .hints import did_you_mean
from .images import CLOUD_IMAGE_KEYS, IMAGE_BACKENDS, validate_image_entry
from .source import CatalogSource, StrictLoader, include_reads, load_source, parse_root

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
    errors += _clone_source_errors(config)
    for warning in warnings:
        print(f'warning: {warning}', file=sys.stderr)
    if errors:
        raise Refused('\n'.join(errors))
    return config


def _clone_source_errors(config: dict) -> list[str]:
    """Proxmox machines the portal would create as containers without an image.

    `type` defaults to lxc, which is created from `ostemplate` rather than
    cloned, so a machine that names template VMIDs but no type would fail at
    deploy. The portal's own check is lenient here; the tooling is not.
    """
    errors = []
    for group in config.get('deployment_groups') or []:
        group_backend = group.get('backend')
        group_backend = BACKEND_PROXMOX if group_backend is None else group_backend
        for machine in group.get('templates') or []:
            if not isinstance(machine, Mapping):
                continue
            backend = machine.get('backend')
            if (group_backend if backend is None else backend) != BACKEND_PROXMOX:
                continue
            try:
                block = backend_block(machine, BACKEND_PROXMOX)
            except TemplateConfigError:
                # validate_template_config already reports a malformed block.
                continue
            if block.get('type', 'lxc') == 'lxc' and not block.get('ostemplate'):
                errors.append(
                    f"deployment_group {group.get('display_name', '<unnamed>')!r}: machine "
                    f"{machine.get('name', '<unnamed>')!r} would be created as an LXC container "
                    "(type defaults to lxc) without an ostemplate; set type: qemu to clone its "
                    "template, or give an ostemplate")
    return errors


def _read_v2(root_file: Path) -> tuple[Mapping, CatalogSource]:
    """The parsed root and its included fragments, for commands that edit them."""
    try:
        root, strict = parse_root(root_file.read_text(encoding='utf-8'), root_file.name)
    except (OSError, yaml.YAMLError) as exc:
        raise Refused(f'Unable to load template catalog {root_file}: {exc}') from exc
    if not strict:
        raise Refused(f'{root_file} is not a version 2 catalog: declare catalog_version: 2 '
                      'directly in the root mapping')
    return root, load_source(root_file, root)


def _confined_target(root_file: Path, relative: str) -> Path:
    """The file a command derives from the catalog (images.d/, catalog.d/),
    resolved and confined to the catalog directory, and never a symlink."""
    root = root_file.parent.resolve(strict=True)
    candidate = root / relative
    existing = candidate.parent
    while not existing.exists():
        existing = existing.parent
    resolved = existing.resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise Refused(f'{relative} resolves outside the catalog directory {root}')
    target = resolved / candidate.parent.relative_to(existing) / candidate.name
    if target.is_symlink():
        raise Refused(f'{relative} is a symlink; replace it with the file it points to before '
                      'writing to it, so the catalog never holds two copies')
    if target.exists() and not target.is_file():
        raise Refused(f'{relative} exists and is not a regular file')
    return target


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


def _check_with(root_file: Path, root: Mapping, source: CatalogSource, relative: str, target: Path,
                document: Mapping, enabled) -> dict:
    """Validate the catalog as the loader will read it with `document` at `target`."""
    if not include_reads(root_file, root, relative):
        raise Refused(f'{root_file.name}: no include pattern reads {relative}')
    # Whatever name the loader read the target's file under, it now holds `document`.
    files = {name: fragment for (name, fragment), path in zip(source.files, source.paths)
             if path != target and name != relative}
    files[relative] = document
    return _checked(expand_document(root, files, enabled=enabled, root_name=root_file.name))


def _write_atomically(target: Path, text: str) -> None:
    """Write a sibling temporary file, then rename it over the target.

    A replaced file keeps its mode and owner; a new one is 0644, so the
    portal container (UID 1000) can read it whoever runs the command.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        current = os.stat(target)
    except FileNotFoundError:
        current = None
    handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=f'.{target.name}.', suffix='.tmp')
    try:
        with os.fdopen(handle, 'w', encoding='utf-8', newline='\n') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if current is None:
            os.chmod(temporary, 0o644)
        else:
            os.chmod(temporary, stat.S_IMODE(current.st_mode))
            written = os.stat(temporary)
            if hasattr(os, 'chown') and (written.st_uid, written.st_gid) != (current.st_uid, current.st_gid):
                os.chown(temporary, current.st_uid, current.st_gid)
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
    relative = f'images.d/{pending.stem}.yaml'
    target = _confined_target(root_file, relative)
    root, source = _read_v2(root_file)
    _check_with(root_file, root, source, relative, target, document, enabled)
    _write_atomically(target, text)
    print(f'promoted {pending} to {relative}')
    return 0


def _rollback_snapshot(args) -> int:
    root_file = _root_file(args.catalog)
    config = _load(root_file, _enabled(args))
    now = catalog_availability._now()
    kept, removed = [], []
    for group in config.get('deployment_groups') or []:
        if not is_enabled(group):
            # An older portal lets a student launch a disabled lab by naming it.
            removed.append(f"{group.get('display_name')} (disabled)")
            continue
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
              '# `python -m app.catalog rollback-snapshot`. A version 1 catalog: disabled groups\n'
              '# and groups whose availability window was not open then are left out.\n')
    if removed:
        header += f"# Left out: {', '.join(removed)}.\n"
    _write_atomically(Path(args.out), header + _dump(snapshot))
    print(f'wrote {args.out}: {len(kept)} deployment group(s)')
    if removed:
        print(f"left out: {', '.join(removed)}", file=sys.stderr)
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


def _traced_merge(layers):
    """Merge (label, layer) pairs as expansion does, recording which layer's
    decision each value (or deletion) in the result comes from."""
    merged, sources = {}, {}

    def merge_into(result, origin, layer, label):
        for key, value in layer.items():
            if value is None:
                result[key] = DELETED
                origin[key] = label
            elif isinstance(value, Mapping):
                if not isinstance(result.get(key), dict):
                    result[key] = {}
                    origin[key] = {}
                merge_into(result[key], origin[key], value, label)
            else:
                result[key] = value
                origin[key] = label

    for label, layer in layers:
        merge_into(merged, sources, layer, label)
    return merged, sources


def _origin(sources, path):
    found, label = _lookup(sources, path)
    return label if found and isinstance(label, str) else None


def _deleted_paths(merged, path=()):
    for key, value in merged.items():
        if value is DELETED:
            yield (*path, key)
        elif isinstance(value, Mapping):
            yield from _deleted_paths(value, (*path, key))


def _explain_lines(indent, output, merged, sources, defaults, fill_source):
    lines = []
    for path, value in _leaves(output):
        dotted = '.'.join(map(str, path))
        source = _origin(sources, path)
        if source is None:
            source = fill_source(path)
        elif _lookup(merged, path)[1] is DELETED:
            # A null that won but is kept as a mask over a flat key.
            source = f'deleted with null by {source}'
        lines.append(f'{indent}{dotted}: {_value(value)}  <- {source}')
    for path in _deleted_paths(merged):
        found, _ = _lookup(output, path)
        if found or path == ('image',):
            continue
        dotted = '.'.join(map(str, path))
        deleted = f'deleted with null by {_origin(sources, path)}'
        if len(path) == 1 and path[0] in defaults:
            lines.append(f'{indent}{dotted}: {_value(defaults[path[0]])}  <- portal default ({deleted})')
        else:
            lines.append(f'{indent}{dotted}: (not set)  <- {deleted}')
    return lines


def _explain(args) -> int:
    root_file = _root_file(args.catalog)
    enabled = _enabled(args)
    root, source = _read_v2(root_file)
    files = dict(source.files)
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
    merged_group, group_sources = _traced_merge(group_layers)

    lines = [f'{args.name}  ({group_file})']
    shown = {key: value for key, value in output.items() if key != 'templates'}
    lines += _explain_lines('  ', shown,
                            {key: value for key, value in merged_group.items() if key != 'templates'},
                            group_sources, PORTAL_DEFAULTS['group'], lambda path: 'the catalog')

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
        merged, machine_sources = _traced_merge(layers)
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
        lines += _explain_lines('    ', machine, merged, machine_sources, PORTAL_DEFAULTS['machine'],
                                fill_source)
    print('\n'.join(lines))
    return 0


def _slug(text: str) -> str:
    return re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')


def _new_lab_text(display: str, image: str, profile, group_mode: bool, clone: bool) -> str:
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
    elif clone:
        # Without a profile the type would default to lxc, which is never cloned.
        lines.append('        type: qemu')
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
    target = _confined_target(root_file, relative)
    if target.exists():
        raise Refused(f'{relative} exists; edit it, or choose another display name')
    root, source = _read_v2(root_file)
    images = _merge_documents(root, source.files, root_name=root_file.name)[0].get('images', {})
    registered = images.get(args.image)
    clone = isinstance(registered, Mapping) and bool(registered.get(BACKEND_PROXMOX))
    text = _new_lab_text(args.name, args.image, args.profile, args.group_mode, clone)
    _check_with(root_file, root, source, relative, target, _parse_fragment(text, relative), enabled)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        # O_EXCL: a file created since the check above is never overwritten.
        handle = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError as exc:
        raise Refused(f'{relative} exists; edit it, or choose another display name') from exc
    with os.fdopen(handle, 'w', encoding='utf-8', newline='\n') as stream:
        stream.write(text)
    # Readable by the portal container (UID 1000) whatever the umask.
    os.chmod(target, 0o644)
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
    except (Refused, TemplateConfigError, OSError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 1
