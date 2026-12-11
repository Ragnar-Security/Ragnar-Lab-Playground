"""Expand catalog shorthand using only already-parsed mappings."""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Optional

from app.backends.base import BACKEND_PROXMOX
from app.backends.template_spec import backend_block
from app.template_manager import TemplateConfigError

from .hints import at, did_you_mean, location
from .images import CLOUD_IMAGE_KEYS, validate_image_entry

DELETED = object()

_GROUP_DEFAULT_KEYS = frozenset({'uptime_minutes', 'extend_time_minutes', 'load_balancing', 'backend'})
# Flags the portal reads by truthiness: in version 2 each must be a real
# boolean, so text such as `off` can never switch one on.
_GROUP_FLAGS = ('enabled', 'group_mode', 'koth_mode', 'admin_only')
_MACHINE_FLAGS = ('internal_nic', 'entry_point', 'full_clone')
_GROUPS = 'deployment_groups'
_NAMED_MAPS = ('images', 'profiles', 'group_profiles')
_FRAGMENT_KEYS = frozenset((*_NAMED_MAPS, _GROUPS))
_ROOT_ONLY_KEYS = frozenset({'catalog_version', 'defaults', 'include', 'nodes'})
_CATALOG_KEYS = _FRAGMENT_KEYS | _ROOT_ONLY_KEYS


def _merge_layers(layers: Iterable[Mapping]) -> dict:
    result = {}
    for layer in layers:
        _merge_into(result, layer, {})
    return result


def _merge_into(result: dict, layer: Mapping, memo: dict) -> None:
    for key, value in layer.items():
        if value is None:
            result[key] = DELETED
        elif isinstance(value, Mapping):
            prior = result.get(key)
            prior = prior if isinstance(prior, dict) else None
            pair = id(prior), id(value)
            if pair not in memo:
                merged = {} if prior is None else prior.copy()
                _merge_into(merged, value, memo)
                # Keep the previous object alive while its identity is cached.
                memo[pair] = prior, merged
            result[key] = memo[pair][1]
        else:
            result[key] = value


def deep_merge(base: Mapping, override: Mapping) -> dict:
    """Merge two layers, retaining tombstones until explicitly overridden."""
    return _merge_layers((base, override))


def named_layers(item: Mapping, profiles: Mapping, *, kind: str) -> list[tuple[Optional[str], Mapping]]:
    """(profile name, or None for the item itself; the layer as written), in merge order."""
    layers = []
    chain: list[str] = []
    active: set[str] = set()

    def visit(layer: Mapping, label: Optional[str]) -> None:
        names = layer.get('extends')
        if names is None or names is DELETED:
            names = []
        elif isinstance(names, str):
            names = [names]
        if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
            where = f" ({' -> '.join(chain)})" if chain else ''
            raise TemplateConfigError(f"{kind}{where}: 'extends' must be a profile name or list of "
                                      f"names{at(layer, 'extends')}")
        for name in names:
            if name in active:
                path = ' -> '.join((*chain, name))
                raise TemplateConfigError(f"{kind}: profile cycle: {path}{at(layer, 'extends')}")
            if name not in profiles:
                path = ' -> '.join((*chain, name))
                raise TemplateConfigError(
                    f"{kind}: unknown profile {name!r}{did_you_mean(name, profiles)}: {path}"
                    f"{at(layer, 'extends')}")
            chain.append(name)
            active.add(name)
            visit(profiles[name], name)
            active.remove(name)
            chain.pop()
        layers.append((label, layer))

    visit(item, None)
    return layers


def _without_extends(layer: Mapping) -> dict:
    return {key: value for key, value in layer.items() if key != 'extends'}


def collect_layers(item: Mapping, profiles: Mapping, *, kind: str) -> list[Mapping]:
    """Collect ancestor layers left to right, reapplying shared ancestors on each path."""
    return [_without_extends(layer) for _, layer in named_layers(item, profiles, kind=kind)]


def effective_proxmox_block(machine: Mapping) -> Mapping:
    """Read the v1 whole-key overlay without discarding deletion intent."""
    if machine.get(BACKEND_PROXMOX) is DELETED:
        return {key: value for key, value in machine.items() if key != BACKEND_PROXMOX}
    return backend_block(machine, BACKEND_PROXMOX)


def _fill_proxmox(machine: dict, image: Mapping, nodes: Mapping) -> None:
    nested = machine.get(BACKEND_PROXMOX)
    effective = effective_proxmox_block(machine)
    updates = {}
    image_nodes = image.get(BACKEND_PROXMOX, {})
    if not isinstance(image_nodes, Mapping):
        raise TemplateConfigError("'proxmox' image block must be a mapping")
    locations = effective.get('template_locations')
    if 'template_locations' not in effective and image_nodes:
        locations = {}
        for node, entry in image_nodes.items():
            if isinstance(entry, Mapping):
                if 'vmid' not in entry:
                    raise TemplateConfigError(f"Proxmox image node {node!r} is missing 'vmid'")
                entry = entry['vmid']
            locations[node] = entry
        updates['template_locations'] = locations
    if not isinstance(locations, Mapping):
        return
    # A registered name identifies a particular VMID, not any template on that node.
    names = {}
    for node, vmid in locations.items():
        entry = image_nodes.get(node)
        if isinstance(entry, Mapping) and entry.get('vmid') == vmid and 'name' in entry:
            names[node] = entry['name']
    if names:
        # A machine may replace a node's expected name, never drop the check.
        explicit = effective.get('template_names')
        if explicit is DELETED or (isinstance(explicit, Mapping) and any(
                explicit.get(node) is DELETED for node in names)):
            raise TemplateConfigError(
                "template_names: null would turn off the image's name check on "
                f"{', '.join(sorted(names))}; give the expected name instead, or use an "
                "image entry without names")
        if explicit is None:
            updates['template_names'] = names
        elif isinstance(explicit, Mapping):
            combined = {**names, **explicit}
            if combined != dict(explicit):
                updates['template_names'] = combined
    if 'storage_locations' not in effective and nodes:
        storage = {}
        for node, vmid in locations.items():
            if vmid is DELETED:
                continue
            pool = nodes.get(node, {}).get('storage')
            if pool is not None and pool is not DELETED:
                storage[node] = pool
        if storage:
            updates['storage_locations'] = storage
    if updates:
        if nested is None or nested is DELETED:
            machine.update(updates)
        else:
            machine[BACKEND_PROXMOX] = {**nested, **updates}


def fill_from_image(machine: dict, image: Mapping, *, candidates: Sequence[str], nodes: Mapping) -> dict:
    """Fill absent backend fields on an owned, merged machine mapping."""
    for backend in candidates:
        if backend == BACKEND_PROXMOX:
            _fill_proxmox(machine, image, nodes)
            continue
        key = CLOUD_IMAGE_KEYS.get(backend)
        if key is None:
            continue
        registered = image.get(backend, {})
        if not isinstance(registered, Mapping):
            raise TemplateConfigError(f'{backend!r} image block must be a mapping')
        if key not in registered:
            continue
        if backend not in machine:
            machine[backend] = {key: registered[key]}
        elif isinstance(block := machine[backend], Mapping) and key not in block:
            machine[backend] = {**block, key: registered[key]}
    return machine


def strip_deleted(value: Any) -> Any:
    """Remove tombstones after all merge and automatic fill work is done."""
    memo = {}

    def clean(item):
        if not isinstance(item, (Mapping, list)):
            return item
        identity = id(item)
        if identity not in memo:
            if isinstance(item, Mapping):
                memo[identity] = {key: clean(child) for key, child in item.items() if child is not DELETED}
            else:
                memo[identity] = [clean(child) for child in item if child is not DELETED]
        return memo[identity]

    return clean(value)


def _validate_fragment(doc: Mapping, filename: str) -> None:
    for key in doc:
        if key not in _FRAGMENT_KEYS:
            hint = ('; it belongs in the root catalog file' if key in _ROOT_ONLY_KEYS
                    else did_you_mean(key, sorted(_FRAGMENT_KEYS)))
            raise TemplateConfigError(
                f'{location(doc, key) or filename}: {key!r} is not allowed in a catalog fragment{hint}')


def _merge_documents(root: Mapping, files: Iterable[tuple[str, Mapping]], *,
                     root_name: str = 'root catalog') -> tuple[dict, list[str], dict[tuple[str, str], str]]:
    """Combine named sections without merging individual definitions."""
    merged = {key: value for key, value in root.items() if key not in _FRAGMENT_KEYS}
    owners = {}
    group_sources = []

    def define(section: str, name: str, filename: str) -> None:
        key = section, name
        if key in owners:
            raise TemplateConfigError(
                f"{section}: duplicate name {name!r} in {owners[key]} and {filename}")
        owners[key] = filename

    def add(filename: str, doc: Mapping, *, fragment: bool) -> None:
        if not isinstance(doc, Mapping):
            raise TemplateConfigError(f'{filename}: catalog document must be a mapping')
        if fragment:
            _validate_fragment(doc, filename)
        for section in _NAMED_MAPS:
            if section not in doc:
                continue
            definitions = doc[section]
            if not isinstance(definitions, Mapping):
                raise TemplateConfigError(f'{filename}: {section} must be a mapping')
            entries = merged.setdefault(section, {})
            for name, entry in definitions.items():
                if not isinstance(name, str) or not isinstance(entry, Mapping):
                    raise TemplateConfigError(f'{filename}: {section} requires names and mapping values')
                define(section, name, filename)
                entries[name] = entry
        if _GROUPS not in doc:
            return
        groups = doc[_GROUPS]
        if not isinstance(groups, list):
            raise TemplateConfigError(f'{filename}: {_GROUPS} must be a list')
        entries = merged.setdefault(_GROUPS, [])
        for group in groups:
            if not isinstance(group, Mapping):
                raise TemplateConfigError(f'{filename}: {_GROUPS} entries must be mappings')
            if isinstance(name := group.get('display_name'), str):
                define(_GROUPS, name, filename)
            entries.append(group)
            group_sources.append(filename)

    add(root_name, root, fragment=False)
    for filename, doc in files:
        add(filename, doc, fragment=True)
    return merged, group_sources, owners


def _check_flags(mapping: Mapping, keys: Sequence[str], where: str) -> None:
    for key in keys:
        value = mapping.get(key, DELETED)
        if value is not DELETED and value is not None and type(value) is not bool:
            raise TemplateConfigError(f'{where}: {key} must be true or false, got {value!r}')


def _expand_group(group: Mapping, document: Mapping, defaults: Mapping,
                  nodes: Mapping, enabled: Sequence[str], owners: Mapping) -> dict:
    group_name = group.get('display_name', '<unnamed>')
    layers = collect_layers(group, document.get('group_profiles', {}), kind=f'group {group_name!r}')
    expanded = _merge_layers((defaults, *layers))
    _check_flags(expanded, _GROUP_FLAGS, f'group {group_name!r}')
    templates = expanded.get('templates', DELETED)
    if templates is DELETED:
        return expanded
    if not isinstance(templates, list):
        raise TemplateConfigError(f"group {group_name!r}: 'templates' must be a list")
    primary = expanded.get('backend', BACKEND_PROXMOX)
    if primary is DELETED:
        primary = BACKEND_PROXMOX
    overflow = expanded.get('overflow')
    overflow = overflow if isinstance(overflow, list) else ()
    profiles = document.get('profiles', {})
    images = document.get('images', {})
    machines = []
    for template in templates:
        if not isinstance(template, Mapping):
            raise TemplateConfigError(f'group {group_name!r}: templates must contain mappings')
        name = template.get('name', '<unnamed>')
        layers = named_layers(template, profiles, kind=f'machine {name!r}')
        machine = _merge_layers(_without_extends(layer) for _, layer in layers)
        image_name = machine.pop('image', DELETED)
        image = {}
        if image_name is not DELETED:
            if not isinstance(image_name, str) or image_name not in images:
                written = next((layer for _, layer in reversed(layers) if 'image' in layer), template)
                raise TemplateConfigError(
                    f"machine {name!r}: unknown image {image_name!r}{did_you_mean(image_name, images)}"
                    f"{at(written, 'image')}")
            image = images[image_name]
        selected = machine.get('backend', primary)
        if selected is DELETED:
            selected = primary
        candidates = [backend for backend in (selected, *overflow) if backend in enabled]
        try:
            fill_from_image(machine, image, candidates=candidates, nodes=nodes)
        except TemplateConfigError as exc:
            if image_name is DELETED:
                raise
            source = owners['images', image_name]
            raise TemplateConfigError(f'{source}: image {image_name!r} on machine {name!r}: {exc}') from exc
        nested = machine.get(BACKEND_PROXMOX)
        if isinstance(nested, Mapping):
            # Keep flat keys for other backends while leaving the Proxmox masks in place.
            masks = {key: None for key, value in nested.items()
                     if value is DELETED and key in machine and machine[key] is not DELETED}
            if masks:
                machine[BACKEND_PROXMOX] = {**nested, **masks}
        _check_flags(machine, _MACHINE_FLAGS, f'machine {name!r}')
        if isinstance(nested, Mapping):
            _check_flags(nested, _MACHINE_FLAGS, f'machine {name!r}: proxmox')
        machines.append(machine)
    expanded['templates'] = machines
    return expanded


def expand_document(root: Mapping, files: Mapping[str, Mapping], *, enabled: Sequence[str],
                    root_name: str = 'root catalog') -> dict:
    """Expand the root and ordered fragments to the v1 catalog structure."""
    if 'include' in root and not files:
        raise TemplateConfigError(f'{root_name}: include requires preloaded catalog fragments')
    document, sources, owners = _merge_documents(root, files.items(), root_name=root_name)
    image_errors = [f"{location(entry) or owners['images', name]}: {error}"
                    for name, entry in document.get('images', {}).items()
                    for error in validate_image_entry(name, entry, active_backends=enabled)]
    if image_errors:
        raise TemplateConfigError('; '.join(image_errors))
    defaults = document.get('defaults', {})
    if not isinstance(defaults, Mapping):
        raise TemplateConfigError(f"{root_name}: 'defaults' must be a mapping")
    for key in defaults:
        if key not in _GROUP_DEFAULT_KEYS:
            raise TemplateConfigError(
                f'{location(defaults, key) or root_name}: {key!r} is not allowed in group '
                f'defaults{did_you_mean(key, sorted(_GROUP_DEFAULT_KEYS))} '
                f"(allowed: {', '.join(sorted(_GROUP_DEFAULT_KEYS))})")
    nodes = document.get('nodes', {})
    if not isinstance(nodes, Mapping) or any(not isinstance(node, Mapping) for node in nodes.values()):
        raise TemplateConfigError(f"{root_name}: 'nodes' must map node names to mappings")

    expanded = {key: value for key, value in document.items() if key not in _CATALOG_KEYS}
    if _GROUPS in document:
        groups = []
        for group, filename in zip(document[_GROUPS], sources, strict=True):
            try:
                groups.append(_expand_group(group, document, defaults, nodes, enabled, owners))
            except (TemplateConfigError, RecursionError) as exc:
                raise TemplateConfigError(f'{filename}: {exc}') from exc
        expanded[_GROUPS] = groups
    return strip_deleted(expanded)
