"""The images registry: the IDs a build produced, per backend.

An entry holds IDs, never names to look up: a catalog load must not wait on
any provider. A Proxmox entry may also carry the template's name, which the
expanded machine keeps as `template_names` so a clone re-checks it.
"""

from collections.abc import Mapping, Sequence
from difflib import get_close_matches
from typing import Any, List

from app.backends.base import BACKEND_AWS, BACKEND_GCP, BACKEND_PROXMOX

# The cloud field each backend's machine block takes the image from. Azure is
# accepted and checked before that backend exists, so a registry written by
# the image builder validates unchanged once it does.
CLOUD_IMAGE_KEYS = {BACKEND_AWS: 'image_id', BACKEND_GCP: 'image', 'azure': 'image'}
IMAGE_BACKENDS = (BACKEND_PROXMOX, *CLOUD_IMAGE_KEYS)
_PROXMOX_NODE_KEYS = ('vmid', 'name')


def did_you_mean(name: Any, known: Sequence[str]) -> str:
    """' (did you mean 'x'?)' for the closest known name, or ''."""
    if not isinstance(name, str):
        return ''
    match = get_close_matches(name, [str(item) for item in known], n=1, cutoff=0.6)
    return f' (did you mean {match[0]!r}?)' if match else ''


def _positive_int(value: Any) -> bool:
    # type() rather than isinstance(): YAML true is a bool, which is an int.
    return type(value) is int and value > 0


def _proxmox_errors(prefix: str, block: Any) -> List[str]:
    if not isinstance(block, Mapping) or not block:
        return [f'{prefix}proxmox must be a nonempty mapping of node names to a VMID '
                'or to {vmid, name}']
    errors = []
    for node, entry in block.items():
        where = f'{prefix}proxmox.{node}'
        if not isinstance(node, str) or not node:
            errors.append(f'{where}: node names must be strings')
            continue
        if isinstance(entry, Mapping):
            for key in entry:
                if key not in _PROXMOX_NODE_KEYS:
                    errors.append(f'{where}: unknown key {key!r}{did_you_mean(key, _PROXMOX_NODE_KEYS)}')
            vmid = entry.get('vmid')
            name = entry.get('name')
            if 'name' in entry and (not isinstance(name, str) or not name):
                errors.append(f'{where}.name must be a nonempty string')
        else:
            vmid = entry
        if not _positive_int(vmid):
            errors.append(f'{where}: the VMID must be a positive integer, got {vmid!r}')
    return errors


def validate_image_entry(name: str, entry: Any, *, active_backends: Sequence[str]) -> List[str]:
    """Every problem with one registry entry; empty when it is usable.

    A block for a backend the portal does not run (yet) is checked the same
    way and simply never used.
    """
    prefix = f'image {name!r}: '
    if not isinstance(entry, Mapping):
        return [f'{prefix}an image entry must be a mapping of backends']
    known = tuple(dict.fromkeys((*IMAGE_BACKENDS, *active_backends)))
    errors = []
    for backend, block in entry.items():
        if backend == BACKEND_PROXMOX:
            errors.extend(_proxmox_errors(prefix, block))
            continue
        key = CLOUD_IMAGE_KEYS.get(backend)
        if key is None:
            errors.append(f'{prefix}unknown backend {backend!r}{did_you_mean(backend, known)}')
            continue
        if not isinstance(block, Mapping):
            errors.append(f'{prefix}{backend} must be a mapping with {key}')
            continue
        for extra in block:
            if extra != key:
                errors.append(f'{prefix}{backend}: unknown key {extra!r}{did_you_mean(extra, (key,))}')
        value = block.get(key)
        if not isinstance(value, str) or not value:
            errors.append(f'{prefix}{backend}.{key} must be a nonempty string, got {value!r}')
    return errors
