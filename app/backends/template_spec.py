"""Which backend a deployment group runs on, and that backend's machine spec.

A machine's `backend` overrides its group's, which defaults to Proxmox, but
one deployment is one provider: every machine in a group must resolve to the
same backend. Existing flat Proxmox templates are the Proxmox spec unchanged;
a nested `proxmox:` mapping overlays those top-level keys. Cloud machines
carry their spec in an `aws:` or `gcp:` mapping.

Everything here is side-effect free. resolve_group_backend() and
backend_block() raise TemplateConfigError for a selection a caller cannot
use; validate_group_backends() collects every problem for the admin instead.
"""

from typing import Any, List, Mapping, Optional, Sequence

from app.backends.base import BACKEND_AWS, BACKEND_GCP, BACKEND_PROXMOX, KNOWN_BACKENDS
from app.template_manager import TemplateConfigError

CLOUD_REQUIRED_KEYS = {
    BACKEND_AWS: ('image_id', 'instance_type'),
    BACKEND_GCP: ('image', 'machine_type'),
}
CLOUD_DEFAULT_DISK_GB = 20
# The key of a cloud block that names the machine's size.
MACHINE_TYPE_KEYS = {BACKEND_AWS: 'instance_type', BACKEND_GCP: 'machine_type'}


def _group_name(group: Mapping) -> str:
    return group.get('display_name', '<unnamed>')


def _templates(group: Mapping) -> list:
    return list(group.get('templates') or [])


def _selected(mapping: Mapping, default: Any) -> Any:
    """The `backend` selector, or `default` when it is absent. YAML null
    (`backend:` with no value) counts as absent; any other value, falsey or
    not (false, "", []), is the operator's choice and is validated as given."""
    value = mapping.get('backend')
    return default if value is None else value


def _group_backend(group: Mapping) -> Any:
    return _selected(group, BACKEND_PROXMOX)


def _machine_backends(group: Mapping) -> List[Any]:
    """Each machine's backend, machine override first, in template order."""
    group_backend = _group_backend(group)
    return [_selected(template, group_backend) for template in _templates(group)]


def _distinct(values: Sequence[Any]) -> List[Any]:
    # Not a set: a malformed (unhashable) YAML value must still be reported.
    distinct = []
    for value in values:
        if value not in distinct:
            distinct.append(value)
    return distinct


def _unknown_backend_message(backend: Any) -> str:
    return f"unknown backend {backend!r} (known: {', '.join(KNOWN_BACKENDS)})"


def _mixed_message(backends: Sequence[Any]) -> str:
    return (f"mixed backends ({', '.join(map(str, backends))}); every machine "
            "in a deployment group must use the same backend")


def resolve_group_backend(group: Mapping) -> str:
    name = _group_name(group)
    group_backend = _group_backend(group)
    # Checked on its own: machines that all override it would otherwise hide it.
    if group_backend not in KNOWN_BACKENDS:
        raise TemplateConfigError(
            f"deployment_group {name!r}: {_unknown_backend_message(group_backend)}")
    backends = _distinct(_machine_backends(group)) or [group_backend]
    if len(backends) > 1:
        raise TemplateConfigError(f"deployment_group {name!r}: {_mixed_message(backends)}")
    backend = backends[0]
    if backend not in KNOWN_BACKENDS:
        raise TemplateConfigError(f"deployment_group {name!r}: {_unknown_backend_message(backend)}")
    return backend


def backend_block(template: Mapping, backend: str) -> Mapping:
    name = template.get('name', '<unnamed>')
    if backend == BACKEND_PROXMOX:
        nested = template.get(BACKEND_PROXMOX)
        if nested is None:
            return dict(template)
        if not isinstance(nested, Mapping):
            raise TemplateConfigError(f"machine {name!r}: the 'proxmox' block must be a mapping")
        resolved = {key: value for key, value in template.items() if key != BACKEND_PROXMOX}
        resolved.update(nested)
        return resolved

    required = CLOUD_REQUIRED_KEYS.get(backend)
    if required is None:
        raise TemplateConfigError(f"machine {name!r}: {_unknown_backend_message(backend)}")
    block = template.get(backend)
    if not isinstance(block, Mapping):
        raise TemplateConfigError(
            f"machine {name!r}: backend {backend!r} requires its {backend!r} block "
            f"with {' and '.join(required)}")
    missing = [key for key in required if not block.get(key)]
    if missing:
        raise TemplateConfigError(
            f"machine {name!r}: the {backend!r} block is missing {', '.join(missing)}")
    resolved = dict(block)
    resolved.setdefault('disk_gb', CLOUD_DEFAULT_DISK_GB)
    disk_gb = resolved['disk_gb']
    # type() rather than isinstance(): YAML `true` is a bool, which is an int.
    if type(disk_gb) is not int or disk_gb <= 0:
        raise TemplateConfigError(
            f"machine {name!r}: {backend!r} disk_gb must be a positive integer, got {disk_gb!r}")
    return resolved


def displayed_spec(template: Mapping, backend: Optional[str]) -> dict:
    """The type and size of a catalog machine on `backend`, for people to
    read. A value the catalog does not hold is None: `memory` and `cores`
    describe the Proxmox machine only, and a cloud machine has the
    provider's `machine_type` instead. Never raises: a malformed block is the
    backend check's error, and so is a group without a usable backend (None).
    """
    if backend == BACKEND_PROXMOX:
        nested = template.get(BACKEND_PROXMOX)
        block = {**template, **nested} if isinstance(nested, Mapping) else template
        return {'type': block.get('type', 'lxc'),
                **{key: block.get(key) for key in ('memory', 'cores', 'storage')}}
    spec = {'type': backend, 'memory': None, 'cores': None, 'storage': None}
    if backend is not None:
        block = template.get(backend)
        spec['machine_type'] = (block.get(MACHINE_TYPE_KEYS[backend])
                                if isinstance(block, Mapping) else None)
    return spec


def machine_name(template: Mapping, backend: str) -> Any:
    """The name `backend` creates this machine under: a nested `proxmox:`
    block may rename it, a cloud block never does. A malformed block is the
    backend check's error; the top-level name stands in for it here."""
    nested = template.get(BACKEND_PROXMOX) if backend == BACKEND_PROXMOX else None
    if isinstance(nested, Mapping) and 'name' in nested:
        return nested['name']
    return template.get('name', 'vm')


def validate_group_backends(group: Mapping, enabled: Sequence[str]) -> List[str]:
    prefix = f"deployment_group {_group_name(group)!r}: "
    errors = []
    group_backend = _group_backend(group)
    machine_backends = _machine_backends(group)
    backends = _distinct(machine_backends) or [group_backend]

    # The group selector too, even when every machine overrides it.
    unknown = [backend for backend in _distinct([group_backend] + backends)
               if backend not in KNOWN_BACKENDS]
    known = [backend for backend in backends if backend in KNOWN_BACKENDS]
    errors.extend(prefix + _unknown_backend_message(backend) for backend in unknown)
    if len(backends) > 1:
        errors.append(prefix + _mixed_message(backends))
    for backend in known:
        if backend not in enabled:
            errors.append(prefix + f"backend {backend!r} is not enabled "
                          f"(ENABLED_BACKENDS: {', '.join(enabled) or 'none'})")
    cloud = [backend for backend in known if backend != BACKEND_PROXMOX]
    if group.get('koth_mode') and cloud:
        errors.append(prefix + f"koth_mode requires the proxmox backend, not "
                      f"{', '.join(cloud)}")

    for template, backend in zip(_templates(group), machine_backends):
        if backend not in KNOWN_BACKENDS:
            continue
        try:
            backend_block(template, backend)
        except TemplateConfigError as exc:
            errors.append(prefix + str(exc))
    return errors
