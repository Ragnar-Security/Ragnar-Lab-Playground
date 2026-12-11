"""
Template management module
Handles loading and managing VM templates from YAML configuration
Supports both deployment groups (multiple VMs per assignment) and legacy single templates
"""

import yaml
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import FrozenSet, List
from .backends import enabled_backends
from .backends.base import BACKEND_AWS, BACKEND_GCP
from .config import TEMPLATES_FILE
from .utils import sanitize_name

logger = logging.getLogger(__name__)


class TemplateConfigError(Exception):
    """Raised when the operator-supplied template catalog cannot be used."""


def load_template_config():
    """Load the operator-supplied VM template catalog.

    A missing or unreadable catalog is a deployment error, not an empty site:
    silently returning no groups made a bad bind mount look like a valid app.
    """
    return read_catalog(TEMPLATES_FILE, enabled=enabled_backends())


def read_catalog(path, *, enabled, name=None):
    """Read the catalog at `path` into the v1 structure.

    `catalog_version` selects the format: absent or 1 returns the file as
    parsed; 2 expands profiles, images and includes in memory into the same
    structure, without contacting any provider. `enabled` is the backends a
    machine may land on, which decides the image fields filled in. `name`
    is how errors refer to the root file (default: the path).
    """
    # Lazy: app.catalog imports TemplateConfigError from this module.
    from .catalog.source import parse_root
    name = str(path) if name is None else name
    try:
        with open(path, 'r', encoding='utf-8') as catalog:
            config, strict = parse_root(catalog.read(), name)
        if config is None:
            raise TemplateConfigError(
                f"Template catalog {path} is empty"
            )
        if not isinstance(config, dict):
            raise TemplateConfigError(
                f"Template catalog {path} must contain a YAML mapping"
            )
    except (OSError, yaml.YAMLError) as exc:
        message = f"Unable to load template catalog {path}: {exc}"
        logger.error(message)
        raise TemplateConfigError(message) from exc
    version = config.get('catalog_version', 1)
    # type(): YAML true is a bool, which is an int; 2.0 is not a version.
    if type(version) is not int or version not in (1, 2):
        raise TemplateConfigError(
            f"Template catalog {path}: catalog_version must be 1 or 2, "
            f"got {version!r}")
    if version == 1:
        return config
    if not strict:
        raise TemplateConfigError(
            f"Template catalog {path}: declare catalog_version: 2 directly in the root "
            "mapping (a plain key with the plain value 2, written once), so the "
            "version 2 rules apply to the whole file")
    from .catalog.expand import expand_document
    from .catalog.source import load_source
    try:
        source = load_source(Path(path), config)
        return expand_document(source.root, dict(source.files), enabled=enabled, root_name=name)
    except TemplateConfigError as exc:
        message = f"Unable to load template catalog {path}: {exc}"
        logger.error(message)
        raise TemplateConfigError(message) from exc


def get_enabled_deployment_groups(config):
    """
    Get list of enabled deployment groups
    
    Args:
        config (dict): Full configuration from templates.yaml
        
    Returns:
        list: List of enabled deployment group dictionaries
    """
    deployment_groups = config.get('deployment_groups', [])
    return [g for g in deployment_groups if is_enabled(g)]


def is_enabled(deployment_group) -> bool:
    """Whether students are offered the group: the launch page lists it and
    /create accepts it. One rule for both. A version 2 catalog only ever
    holds a real boolean here; version 1 keeps its YAML meaning."""
    return bool(deployment_group.get('enabled', False))


def get_deployment_group_by_name(config, display_name):
    """
    Find a deployment group by display name

    Args:
        config (dict): Full configuration from templates.yaml
        display_name (str): Display name to search for

    Returns:
        dict: Deployment group configuration or None if not found
    """
    for group in config.get('deployment_groups', []):
        if group.get('display_name') == display_name:
            return group
    return None


def get_template_for_vm(config, template_name):
    """Look up a per-VM template dict by its '<group>/<vm>' template_name.

    template_name follows the format stored on VMRecord, e.g. 'homework1/webserver'.
    Returns None if the format is wrong, the group is missing, or no VM in
    that group has the matching name.
    """
    if not template_name or '/' not in template_name:
        return None
    group_name, vm_name = template_name.split('/', 1)
    group = get_deployment_group_by_name(config, group_name)
    if not group:
        return None
    for tpl in group.get('templates', []) or []:
        if tpl.get('name') == vm_name:
            return tpl
    return None


# Legacy functions for backward compatibility
def get_template_by_name(templates, display_name):
    """
    Find a template by display name (legacy single template format)
    
    Args:
        templates (list): List of template configurations
        display_name (str): Display name to search for
        
    Returns:
        dict: Template configuration or None if not found
    """
    for template in templates:
        if template.get('display_name') == display_name:
            return template
    return None


def get_enabled_templates(templates):
    """
    Filter templates to only enabled ones (legacy single template format)

    Args:
        templates (list): List of template configurations

    Returns:
        list: Filtered list of enabled templates
    """
    return [t for t in templates if t.get('enabled', False)]


# Known top-level keys on a deployment_group. Unknown keys become warnings in
# validate_template_config() so typos don't silently get ignored.
KNOWN_DEPLOYMENT_GROUP_KEYS = {
    'display_name', 'description', 'enabled', 'uptime_minutes',
    'extend_time_minutes', 'load_balancing', 'templates',
    'group_mode', 'backend', 'koth_mode', 'admin_only', 'available',
}

# Cloud admission reserves capacity under these node names, so a Proxmox node
# spelled the same would share (and exhaust) the cloud backend's reservations.
RESERVED_NODE_NAMES = (BACKEND_AWS, BACKEND_GCP)


def _reserved_node_name_errors(group, name):
    """One error per distinct Proxmox node name in `group` that is a cloud
    backend name: load_balancing.fixed_node and the keys of every machine's
    template_locations/storage_locations, top-level or in a nested proxmox:."""
    candidates = []
    load_balancing = group.get('load_balancing')
    if isinstance(load_balancing, Mapping):
        candidates.append(load_balancing.get('fixed_node'))
    for template in group.get('templates') or []:
        nested = template.get('proxmox')
        sources = [template] + ([nested] if isinstance(nested, Mapping) else [])
        for source in sources:
            for key in ('template_locations', 'storage_locations'):
                locations = source.get(key)
                if isinstance(locations, Mapping):
                    candidates.extend(locations)
    errors = []
    for value in candidates:
        if not isinstance(value, str):
            continue
        backend = value.strip().lower()
        if backend in RESERVED_NODE_NAMES:
            message = (f"deployment_group {name!r}: Proxmox node name {value!r} "
                       f"is reserved for the {backend} backend")
            if message not in errors:
                errors.append(message)
    return errors


def get_group_mode(deployment_group):
    """Return True if this deployment_group should be deployed once per student
    group (shared), False otherwise. Defaults to False (individual mode)."""
    return bool(deployment_group.get('group_mode', False))


def is_admin_only(deployment_group) -> bool:
    """True when the group carries an admin_only key whose value is not false.

    A malformed value ('yes', 1, an empty `admin_only:`) is a catalog error,
    and until it is fixed the group is treated as staff-only, so a typo never
    shows it to students or lets it host a KOTH game.
    """
    return ('admin_only' in deployment_group
            and deployment_group['admin_only'] is not False)


def admin_only_group_names(config) -> FrozenSet[str]:
    """Display names of the groups only staff deploy.

    For catalog visibility only. Whether a live deployment may be changed is
    decided by its record's staff_managed bit, which no catalog edit moves.
    """
    return frozenset(
        group.get('display_name')
        for group in config.get('deployment_groups', []) or []
        if is_admin_only(group))


def _machine_names(group):
    """The sanitized machine names a group-mode deploy of `group` creates."""
    return {sanitize_name(str(template.get('name', 'vm')))
            for template in group.get('templates') or []}


def admin_only_errors(config, deployment_group) -> List[str]:
    """The admin_only rules for one group; empty when it has no admin_only key.

    - the value is a boolean;
    - a staff-only group is group-mode, so staff deploy it onto a named
      student group instead of their own networks;
    - it is never a KOTH arena, whose name and boxes are shown to players;
    - its display name has no '/', because records store '<group>/<machine>'
      and split on the first slash;
    - its machine names differ from every other group-mode group's, because
      both deploy as group-<slug>-<machine> into the same student group.
    """
    if 'admin_only' not in deployment_group:
        return []
    name = deployment_group.get('display_name', '<unnamed>')
    value = deployment_group.get('admin_only')
    if not isinstance(value, bool):
        return [f"deployment_group {name!r}: admin_only must be true or false"]
    if not value:
        return []
    errors = []
    # Literally true: /create routes on the truthiness of group_mode, and a
    # quoted value must not decide where a staff lab lands.
    if deployment_group.get('group_mode') is not True:
        errors.append(f"deployment_group {name!r}: admin_only: true requires "
                      "group_mode: true")
    if deployment_group.get('koth_mode'):
        errors.append(f"deployment_group {name!r}: admin_only cannot be "
                      "combined with koth_mode")
    if '/' in str(name):
        errors.append(f"deployment_group {name!r}: the display name of an "
                      "admin_only group cannot contain '/'")
    own = _machine_names(deployment_group)
    for other in config.get('deployment_groups', []) or []:
        if other is deployment_group or not get_group_mode(other):
            continue
        shared = own & _machine_names(other)
        if shared:
            errors.append(
                f"deployment_group {name!r}: machine name(s) "
                f"{', '.join(sorted(shared))} are also used by group-mode "
                f"group {other.get('display_name', '<unnamed>')!r}")
    return errors


def validate_template_config(config):
    """
    Scan a loaded templates.yaml dict for problems.

    Returns (errors, warnings) — both lists of str. Callers decide whether to
    hard-fail on errors. Errors currently include:
        - group_mode: true with no template having entry_point: true
        - backend problems (mixed, unknown, not enabled, koth_mode on cloud,
          incomplete aws/gcp blocks), against ENABLED_BACKENDS read now
        - Proxmox node names that are reserved cloud backend names
        - admin_only rules (admin_only_errors)
        - a malformed available: window (validate_available)

    Warnings currently include:
        - unknown top-level keys on a deployment_group (typo detection)
    """
    from .catalog.hints import did_you_mean
    enabled = enabled_backends()
    errors = []
    warnings = []
    for group in config.get('deployment_groups', []) or []:
        name = group.get('display_name', '<unnamed>')

        unknown = set(group.keys()) - KNOWN_DEPLOYMENT_GROUP_KEYS
        for key in sorted(unknown, key=str):
            warnings.append(f"deployment_group {name!r}: unknown top-level key {key!r}"
                            f"{did_you_mean(key, sorted(KNOWN_DEPLOYMENT_GROUP_KEYS))}")
        errors.extend(group_errors(config, group, enabled=enabled))
    return errors, warnings


def group_errors(config, group, *, enabled=None) -> List[str]:
    """The errors validate_template_config reports for one group.

    `enabled` defaults to ENABLED_BACKENDS read now.
    """
    # Lazy: template_spec and app.catalog import TemplateConfigError from this module.
    from .backends.template_spec import validate_group_backends
    from .catalog.availability import validate_available
    enabled = enabled_backends() if enabled is None else enabled
    name = group.get('display_name', '<unnamed>')
    errors = []
    if get_group_mode(group):
        templates = group.get('templates') or []
        if not any(t.get('entry_point') for t in templates):
            errors.append(
                f"deployment_group {name!r}: group_mode=true requires exactly one "
                "template with entry_point: true"
            )
    errors.extend(validate_group_backends(group, enabled))
    errors.extend(_reserved_node_name_errors(group, name))
    errors.extend(admin_only_errors(config, group))
    errors.extend(validate_available(group))
    return errors


def get_koth_groups(config):
    """Return only deployment_groups marked koth_mode: true and enabled."""
    return [g for g in (config.get('deployment_groups') or [])
            if g.get('koth_mode') is True and g.get('enabled', True)]


def get_koth_services(group, template_name):
    """Return koth_services list for the named template, or []."""
    for tmpl in (group.get('templates') or []):
        if tmpl.get('name') == template_name:
            return list(tmpl.get('koth_services') or [])
    return []


# Default path the KOTH claim poller reads on each box. Linux templates
# inherit this; Windows templates override via templates.yaml.
KOTH_DEFAULT_CLAIM_FILE = '/koth/claim'


def get_koth_claim_file(group, template_name):
    """Return the per-template KOTH claim-file path.

    Falls back to `/koth/claim` when the template doesn't set its own.
    Admins set `koth_claim_file: 'C:\\koth\\claim'` on Windows templates.
    """
    for tmpl in (group.get('templates') or []):
        if tmpl.get('name') == template_name:
            override = tmpl.get('koth_claim_file')
            if override:
                return str(override)
            break
    return KOTH_DEFAULT_CLAIM_FILE

