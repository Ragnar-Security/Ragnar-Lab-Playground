"""
Template management module
Handles loading and managing VM templates from YAML configuration
Supports both deployment groups (multiple VMs per assignment) and legacy single templates
"""

import copy
import unicodedata
import yaml
import logging
from collections.abc import Mapping
from typing import FrozenSet, List
from .backends import enabled_backends
from .backends.base import BACKEND_AWS, BACKEND_GCP, BACKEND_PROXMOX
from .config import TEMPLATES_FILE
from .utils import sanitize_name

logger = logging.getLogger(__name__)


class TemplateConfigError(Exception):
    """Raised when the operator-supplied template catalog cannot be used.

    Routes return its text to students, so a message must never quote the
    catalog's path or contents. Log those instead (_catalog_unusable)."""


def _catalog_unusable(detail):
    """Log `detail` for operators and return the error to raise. Scripts show
    the log line too: without logging configured, Python prints it on stderr."""
    logger.error("Template catalog %s %s", TEMPLATES_FILE, detail)
    return TemplateConfigError(
        'The lab catalog could not be loaded. Ask an administrator to check '
        'the portal log.')


class _CatalogLoader(yaml.SafeLoader):
    """safe_load that refuses a key written twice in one mapping. YAML keeps
    the last one, so an operator's earlier max_vms, on_unavailable or backend
    would be dropped without a word."""

    def compose_mapping_node(self, anchor):
        node = super().compose_mapping_node(anchor)
        seen = {}
        for key, _value in node.value:
            # Written here, not merged in with `<<`, which may be overridden.
            if not isinstance(key, yaml.ScalarNode) or key.tag == 'tag:yaml.org,2002:merge':
                continue
            name = (key.tag, key.value)
            if name in seen:
                raise yaml.constructor.ConstructorError(
                    f'the key {key.value!r} is written twice in one mapping, first here',
                    seen[name], 'and again here', key.start_mark)
            seen[name] = key.start_mark
        return node


# The text of the catalog that was read last, and what it says. Pages ask for it
# every few seconds, and reading YAML takes far longer than comparing the text.
_last_read = (None, None)


def load_template_config():
    """Load the operator-supplied VM template catalog. The caller may change
    what it gets.

    A missing or unreadable catalog is a deployment error, not an empty site:
    silently returning no groups made a bad bind mount look like a valid app.
    """
    global _last_read
    try:
        with open(TEMPLATES_FILE, 'r', encoding='utf-8') as catalog:
            text = catalog.read()
        known_text, known = _last_read
        if text == known_text:
            return copy.deepcopy(known)
        config = yaml.load(text, Loader=_CatalogLoader)
        if config is None:
            raise _catalog_unusable("is empty")
        if not isinstance(config, dict):
            raise _catalog_unusable("must contain a YAML mapping")
        _last_read = (text, copy.deepcopy(config))
        return config
    except (OSError, ValueError, yaml.YAMLError) as exc:
        # ValueError: bytes that are not UTF-8, or an impossible date.
        raise _catalog_unusable(f"could not be loaded: {exc}") from exc


def get_enabled_deployment_groups(config):
    """
    Get list of enabled deployment groups
    
    Args:
        config (dict): Full configuration from templates.yaml
        
    Returns:
        list: List of enabled deployment group dictionaries
    """
    deployment_groups = config.get('deployment_groups', [])
    return [g for g in deployment_groups if g.get('enabled', False)]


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
    'group_mode', 'backend', 'koth_mode', 'admin_only', 'dns',
    'deploy_order', 'on_unavailable', 'requires_group',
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


def needs_student_group(deployment_group) -> bool:
    """True when a group-mode lab makes no sense for one person, so an
    administrator cannot launch it just for themselves: a KOTH arena, or a
    lab whose `requires_group` is not false. A malformed value counts as true
    until it is fixed, as with admin_only."""
    return (bool(deployment_group.get('koth_mode'))
            or deployment_group.get('requires_group', False) is not False)


def requires_group_errors(deployment_group) -> List[str]:
    """The requires_group rules for one group."""
    value = deployment_group.get('requires_group', False)
    name = deployment_group.get('display_name', '<unnamed>')
    if not isinstance(value, bool):
        return [f"deployment_group {name!r}: requires_group must be true or false"]
    # Literally true, as for admin_only: a quoted "false" is truthy.
    if value and deployment_group.get('group_mode') is not True:
        return [f"deployment_group {name!r}: requires_group: true requires "
                "group_mode: true"]
    return []


def launch_policy(deployment_group) -> tuple:
    """The values of the keys that decide who the lab may be launched for. A
    missing key counts as false, so writing out the default changes nothing.
    Each comes with its type: 0 equals False, but is a malformed value."""
    values = [deployment_group.get(key, False) for key in
              ('group_mode', 'admin_only', 'requires_group', 'koth_mode')]
    return tuple((type(value), value) for value in values)


def admin_only_group_names(config) -> FrozenSet[str]:
    """Display names of the groups only staff deploy.

    For catalog visibility only. Whether a live deployment may be changed is
    decided by its record's staff_managed bit, which no catalog edit moves.
    """
    return frozenset(
        group.get('display_name')
        for group in config.get('deployment_groups', []) or []
        if is_admin_only(group))


def _display_name_key(group):
    """The name lab assignments match, or None for a group without one.

    MySQL compares assignment names ignoring case, and its unique key on
    (user, name) cannot hold two names that differ only in case.
    """
    name = group.get('display_name')
    return name.casefold() if isinstance(name, str) else None


def display_name_errors(config) -> List[str]:
    """One error for each group whose display name repeats an earlier one,
    ignoring case."""
    errors = []
    first = {}
    for group in config.get('deployment_groups', []) or []:
        key = _display_name_key(group)
        if key is None:
            continue
        if key in first:
            errors.append(
                f"deployment_group {group['display_name']!r}: display name "
                f"collides with {first[key]!r} (display names must be unique, "
                "ignoring case)")
        else:
            first[key] = group['display_name']
    return errors


def _has_control_character(value) -> bool:
    return isinstance(value, str) and any(
        unicodedata.category(character) in ('Cc', 'Zl', 'Zp') for character in value)


def name_errors(config) -> List[str]:
    """One error for each name of a lab or of a machine that holds a control
    character or a line break. Names go into commands, files and reports that
    people copy, where one could look like something else."""
    errors = []
    for index, group in enumerate(config.get('deployment_groups', []) or [], start=1):
        name = group.get('display_name', '<unnamed>')
        if _has_control_character(name):
            errors.append(f'deployment_group {index} ({name!r}): display_name contains a '
                          'control character')
        for number, machine in enumerate(group.get('templates') or [], start=1):
            nested = machine.get(BACKEND_PROXMOX)
            names = [machine.get('name'),
                     nested.get('name') if isinstance(nested, Mapping) else None]
            errors += [f'deployment_group {name!r}: machine {number} ({bad!r}): name contains a '
                       'control character' for bad in names if _has_control_character(bad)]
    return errors


def ambiguous_display_names(config) -> FrozenSet[str]:
    """Casefolded display names that more than one group uses.

    Until the catalog is fixed, no request acts on any of these groups, so a
    name never picks one of two labs it could mean.
    """
    seen = set()
    repeated = set()
    for group in config.get('deployment_groups', []) or []:
        key = _display_name_key(group)
        if key in seen:
            repeated.add(key)
        seen.add(key)
    repeated.discard(None)
    return frozenset(repeated)


def is_ambiguous(group, ambiguous) -> bool:
    """True when `group`'s display name is in `ambiguous_display_names()`."""
    return _display_name_key(group) in ambiguous


def _machine_names(group):
    """The sanitized machine names a group-mode deploy of `group` creates. On
    Proxmox, a name in a machine's nested proxmox: block overrides its own."""
    # Lazy: template_spec imports TemplateConfigError from this module.
    from .backends.template_spec import resolve_group_backend
    from .lab_order import machine_block
    machines = group.get('templates') or []
    try:
        if resolve_group_backend(group) == BACKEND_PROXMOX:
            machines = [machine_block(machine) for machine in machines]
    except TemplateConfigError:
        pass  # Reported by the backend check, and the group cannot deploy.
    return {sanitize_name(str(machine.get('name', 'vm'))) for machine in machines}


def admin_only_errors(config, deployment_group) -> List[str]:
    """The admin_only rules for one group; empty when it has no admin_only key.

    - the value is a boolean;
    - a staff-only group is group-mode, so a launch always says where the lab
      lands: on a named student group, or, when the administrator asks for it
      in so many words, on their own networks. An individual lab would land on
      the networks of whoever pressed the button;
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
        - deploy_order problems (app/deploy_order.py), the site's own once
        - Proxmox node names that are reserved cloud backend names
        - admin_only and requires_group rules, which /create checks too
        - multi-machine lab keys (address, dns, start_after, ready), checked
          with the group's resolved backend and KOTH context
        - connect and start_here of a machine (app/lab_start.py)
        - display names that repeat, ignoring case (display_name_errors)
        - names with control characters (name_errors)

    Warnings currently include:
        - unknown top-level keys on a deployment_group (typo detection)
        - deploy_order thresholds a stricter setting makes meaningless
    """
    # Lazy: these import TemplateConfigError from this module.
    from . import deploy_order
    from .backends.template_spec import resolve_group_backend, validate_group_backends
    from .lab_network import lab_catalog_errors
    from .lab_start import login_errors
    enabled = enabled_backends()
    site_order_errors = deploy_order.site_order_errors(config, enabled)
    errors = list(site_order_errors)
    warnings = deploy_order.warnings(config, enabled)
    for group in config.get('deployment_groups', []) or []:
        name = group.get('display_name', '<unnamed>')

        unknown = set(group.keys()) - KNOWN_DEPLOYMENT_GROUP_KEYS
        for key in sorted(unknown):
            warnings.append(f"deployment_group {name!r}: unknown top-level key {key!r}")

        if get_group_mode(group):
            templates = group.get('templates') or []
            if not any(t.get('entry_point') for t in templates):
                errors.append(
                    f"deployment_group {name!r}: group_mode=true requires exactly one "
                    "template with entry_point: true"
                )

        ordered = deploy_order.follows_order(config, group)
        # The site order's own problems are listed once, above.
        backend_errors = ([] if ordered and site_order_errors
                          and deploy_order.ORDER_KEY not in group
                          else deploy_order.evaluate(config, group, enabled)[1])
        if not ordered:
            backend_errors = backend_errors + validate_group_backends(group, enabled)
        errors.extend(backend_errors)
        errors.extend(_reserved_node_name_errors(group, name))
        errors.extend(admin_only_errors(config, group))
        errors.extend(requires_group_errors(group))
        errors.extend(login_errors(group))
        if ordered:
            continue  # evaluate() checked the lab keys for each tier.
        backend = None if backend_errors else resolve_group_backend(group)
        errors.extend(lab_catalog_errors(group, backend=backend,
                                         koth=group.get('koth_mode') is True))
    errors.extend(display_name_errors(config))
    errors.extend(name_errors(config))
    return errors, warnings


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

