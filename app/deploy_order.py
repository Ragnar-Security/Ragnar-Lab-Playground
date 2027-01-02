"""The `deploy_order` catalog key: which backends a lab may land on, in order.

    deploy_order:              # top level: every group without its own
      - backend: proxmox
        max_memory_percent: 80
      - backend: aws
        max_vms: 30
    on_unavailable: next       # what a tier that is down does: next | stop

A deployment lands as a whole on the first tier with room. A group's own
`deploy_order` replaces the site's, `on_unavailable` included. A group (or a
machine) with `backend:` is pinned to that backend and follows no order, and
so does a KoTH arena, whose scoring needs Proxmox.

A tier fits a group only when every machine has a spec for its backend and
the group uses nothing that backend lacks. A tier of the site order that does
not fit is left out, with a note for staff; in a group's own order it is an
error, because there it was written for exactly that group. A spec that is
there but wrong is an error in both: leaving the tier out would send the lab
to a later one because of a typing mistake.

Everything here reads the catalog and settings only. Whether a tier is full
or down is decided at deploy time.
"""

import importlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

from app.backends.base import BACKEND_PROXMOX, KNOWN_BACKENDS, TierLimits
from app.backends.template_spec import backend_block
from app.lab_network import lab_catalog_errors
from app.template_manager import TemplateConfigError, get_group_mode

ORDER_KEY = 'deploy_order'
UNAVAILABLE_KEY = 'on_unavailable'
NEXT = 'next'
STOP = 'stop'
_TIER_KEYS = ('backend', 'max_memory_percent', 'max_vms')


@dataclass(frozen=True)
class Tier:
    # The position in the order as written, so a tier keeps its number for a
    # group that another tier does not fit.
    number: int
    backend: str
    limits: TierLimits


@dataclass(frozen=True)
class OmittedTier:
    number: int
    backend: str
    reason: str


@dataclass(frozen=True)
class DeployOrder:
    tiers: Tuple[Tier, ...]
    on_unavailable: str = NEXT
    omitted: Tuple[OmittedTier, ...] = ()


def _config():
    return importlib.import_module('app.config')


def _group_prefix(group: Mapping) -> str:
    return f"deployment_group {group.get('display_name', '<unnamed>')!r}: "


def _percent(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 < value <= 100)


def _parse_tier(entry: Any, number: int, enabled: Sequence[str]):
    """(Tier or None, errors) of one list entry."""
    where = f'{ORDER_KEY} entry {number}'
    if not isinstance(entry, Mapping):
        return None, [f'{where} must be a mapping with a backend']
    errors = []
    unknown = sorted(str(key) for key in entry if key not in _TIER_KEYS)
    if unknown:
        # A misspelled threshold must not silently mean "no threshold".
        errors.append(f"{where}: unknown key {', '.join(unknown)} "
                      f"(known: {', '.join(_TIER_KEYS)})")
    backend = entry.get('backend')
    if backend not in KNOWN_BACKENDS:
        errors.append(f"{where}: unknown backend {backend!r} "
                      f"(known: {', '.join(KNOWN_BACKENDS)})")
    elif backend not in enabled:
        errors.append(f"{where}: backend {backend!r} is not enabled "
                      f"(ENABLED_BACKENDS: {', '.join(enabled) or 'none'})")
    percent = entry.get('max_memory_percent')
    if 'max_memory_percent' in entry:
        if backend != BACKEND_PROXMOX:
            errors.append(f'{where}: max_memory_percent applies to proxmox only; '
                          'use max_vms')
        elif not _percent(percent):
            errors.append(f'{where}: max_memory_percent must be a number above 0 '
                          f'and at most 100, got {percent!r}')
    max_vms = entry.get('max_vms')
    # type(): YAML `true` is a bool, which is an int.
    if 'max_vms' in entry and (type(max_vms) is not int or max_vms < 1):
        errors.append(f'{where}: max_vms must be a positive integer, got {max_vms!r}')
    if errors:
        return None, errors
    return Tier(number, backend, TierLimits(max_memory_percent=percent, max_vms=max_vms)), []


def _parse(source: Mapping, enabled: Sequence[str]):
    """(tiers, on_unavailable, errors) of the mapping that holds the key."""
    entries = source.get(ORDER_KEY)
    if not isinstance(entries, list) or not entries:
        return (), NEXT, [f'{ORDER_KEY} must be a list of at least one backend entry']
    tiers, errors = [], []
    for number, entry in enumerate(entries, start=1):
        tier, problems = _parse_tier(entry, number, enabled)
        errors.extend(problems)
        if tier is None:
            continue
        if tier.backend in [known.backend for known in tiers]:
            errors.append(f'{ORDER_KEY} entry {number}: backend {tier.backend!r} is '
                          'listed twice')
            continue
        tiers.append(tier)
    on_unavailable = source.get(UNAVAILABLE_KEY, NEXT)
    if on_unavailable not in (NEXT, STOP):
        errors.append(f'{UNAVAILABLE_KEY} must be {NEXT} or {STOP}, got {on_unavailable!r}')
    return tuple(tiers), on_unavailable, errors


def parse_site(config: Mapping, enabled: Sequence[str]):
    """(tiers, on_unavailable, errors) of the site's own order; no tiers and
    no errors when it has none."""
    return _parse(config, enabled) if ORDER_KEY in config else ((), NEXT, [])


def _templates(group: Mapping) -> List[Mapping]:
    return [t for t in group.get('templates') or [] if isinstance(t, Mapping)]


def _pinned_machines(group: Mapping) -> bool:
    return any(template.get('backend') is not None for template in _templates(group))


# Keys that only a machine meant for Proxmox has.
_PROXMOX_IMAGE_KEYS = ('ostemplate', 'source_vmid', 'template_locations')


def _spec_problem(template: Mapping, backend: str) -> Tuple[Optional[str], bool]:
    """(why the machine has no usable spec for `backend` or None, whether the
    operator wrote one and it is wrong)."""
    name = template.get('name', '<unnamed>')
    if backend != BACKEND_PROXMOX:
        if backend not in template:
            return f'machine {name!r} has no {backend!r} block', False
        try:
            backend_block(template, backend)
        except TemplateConfigError as error:
            return str(error), True
        return None, False
    try:
        block = backend_block(template, BACKEND_PROXMOX)
    except TemplateConfigError as error:
        return str(error), True
    # Flat keys are a Proxmox spec, so a machine that only runs on a cloud is
    # told apart by the image: without one Proxmox has nothing to create.
    keys = _PROXMOX_IMAGE_KEYS[:1] if block.get('type', 'lxc') == 'lxc' else (
        _PROXMOX_IMAGE_KEYS[1:])
    if any(block.get(key) for key in keys):
        return None, False
    written = template.get(BACKEND_PROXMOX) is not None or any(
        key in block for key in _PROXMOX_IMAGE_KEYS)
    return f"machine {name!r} has no proxmox image ({' or '.join(keys)})", written


def _broken_specs(group: Mapping, backend: str) -> List[str]:
    problems = [_spec_problem(template, backend) for template in _templates(group)]
    return [problem for problem, written in problems if written]


def _misfits(group: Mapping, backend: str) -> List[str]:
    """Why `group` cannot run on `backend`; empty when it can."""
    problems = [_spec_problem(template, backend) for template in _templates(group)]
    reasons = [problem for problem, _written in problems if problem is not None]
    if backend == BACKEND_PROXMOX:
        return reasons
    if get_group_mode(group):
        # The network that is reachable only through the entry point exists
        # on Proxmox alone.
        reasons.append('group_mode labs run on proxmox only')
    vpn_mode = _config().VPN_MODE
    if vpn_mode != 'headscale':
        # Under another VPN a lab's firewall admits every VPN client, so
        # students could reach each other's machines.
        reasons.append(f'a cloud tier needs VPN_MODE=headscale, not {vpn_mode}')
    if not reasons:
        prefix = _group_prefix(group)
        reasons.extend(error.removeprefix(prefix)
                       for error in lab_catalog_errors(group, backend=backend, koth=False))
    return reasons


def site_order_errors(config: Mapping, enabled: Sequence[str]) -> List[str]:
    """Problems of the top-level keys, which every group that follows them has."""
    if ORDER_KEY in config:
        return _parse(config, enabled)[2]
    if UNAVAILABLE_KEY in config:
        return [f'{UNAVAILABLE_KEY} needs a {ORDER_KEY} beside it']
    return []


def _order_source(config: Mapping, group: Mapping) -> Optional[Mapping]:
    """The mapping whose order `group` follows, or None when it follows none."""
    if ORDER_KEY in group:
        return group
    if (group.get('koth_mode') or group.get('backend') is not None
            or _pinned_machines(group) or ORDER_KEY not in config):
        return None
    return config


def follows_order(config: Mapping, group: Mapping) -> bool:
    return _order_source(config, group) is not None


def evaluate(config: Mapping, group: Mapping, enabled: Sequence[str]
             ) -> Tuple[Optional[DeployOrder], List[str]]:
    """(order, errors) of one group. The order is None for a group that
    follows none, and whenever there are errors."""
    prefix = _group_prefix(group)
    source = _order_source(config, group)
    if source is None:
        if UNAVAILABLE_KEY in group:
            return None, [prefix + f'{UNAVAILABLE_KEY} needs a {ORDER_KEY} beside it']
        return None, []
    own = source is group
    tiers, on_unavailable, errors = _parse(source, enabled)
    if own:
        if group.get('koth_mode'):
            errors.append(f'{ORDER_KEY} cannot be combined with koth_mode; '
                          'a KoTH arena runs on proxmox')
        if group.get('backend') is not None:
            errors.append(f'backend and {ORDER_KEY} cannot be combined: backend pins the '
                          'group to one backend')
        if _pinned_machines(group):
            errors.append(f'a machine cannot set backend in a group with {ORDER_KEY}; the '
                          'whole deployment lands on one tier')
    elif UNAVAILABLE_KEY in group:
        errors.append(f'{UNAVAILABLE_KEY} needs a {ORDER_KEY} beside it')
    if errors:
        return None, [prefix + error for error in errors]

    broken = [f'{ORDER_KEY} entry {tier.number} ({tier.backend}): {problem}'
              for tier in tiers for problem in _broken_specs(group, tier.backend)]
    if broken:
        return None, [prefix + problem for problem in broken]

    fitting, omitted = [], []
    for tier in tiers:
        reasons = _misfits(group, tier.backend)
        if reasons:
            omitted.append(OmittedTier(tier.number, tier.backend, '; '.join(reasons)))
        else:
            fitting.append(tier)
    if own:
        errors = [f'{ORDER_KEY} entry {tier.number} ({tier.backend}): {tier.reason}'
                  for tier in omitted]
    elif not fitting:
        errors = [f"no tier of the site's {ORDER_KEY} can run this group: "
                  + '; '.join(f'{tier.backend}: {tier.reason}' for tier in omitted)]
    if any(tier.backend == BACKEND_PROXMOX for tier in fitting):
        # Already prefixed: the rules of the keys only Proxmox labs may use.
        lab_errors = lab_catalog_errors(group, backend=BACKEND_PROXMOX, koth=False)
    else:
        lab_errors = []
    if errors or lab_errors:
        return None, [prefix + error for error in errors] + lab_errors
    return DeployOrder(tuple(fitting), on_unavailable, tuple(omitted)), []


def _limit_warnings(tiers: Sequence[Tier], memory_threshold: float) -> List[str]:
    config = _config()
    warnings = []
    for tier in tiers:
        cap = getattr(config, f'{tier.backend.upper()}_MAX_VMS', None)
        if cap is not None and tier.limits.max_vms is not None and tier.limits.max_vms > cap:
            warnings.append(f'{ORDER_KEY} entry {tier.number}: max_vms {tier.limits.max_vms} '
                            f'has no effect above {tier.backend.upper()}_MAX_VMS={cap}')
        percent = tier.limits.max_memory_percent
        if percent is not None and percent > memory_threshold:
            warnings.append(f'{ORDER_KEY} entry {tier.number}: max_memory_percent {percent:g} '
                            f'has no effect above the memory threshold {memory_threshold:g}')
    return warnings


def warnings(config: Mapping, enabled: Sequence[str]) -> List[str]:
    """Thresholds a stricter setting makes meaningless. Not errors: lowering a
    cap in an emergency must not stop deploys until the catalog follows."""
    threshold = _config().MEMORY_THRESHOLD
    found = []
    if ORDER_KEY in config:
        found.extend(_limit_warnings(_parse(config, enabled)[0], threshold))
    for group in config.get('deployment_groups') or []:
        if ORDER_KEY in group:
            balancing = group.get('load_balancing')
            own = balancing.get('memory_threshold', threshold) if isinstance(
                balancing, Mapping) else threshold
            found.extend(_group_prefix(group) + warning for warning in
                         _limit_warnings(_parse(group, enabled)[0], own))
    return found


def notes(config: Mapping, enabled: Sequence[str]) -> List[str]:
    """One line per site tier a group cannot use, for staff."""
    found = []
    for group in config.get('deployment_groups') or []:
        order, _errors = evaluate(config, group, enabled)
        for tier in order.omitted if order is not None else ():
            found.append(_group_prefix(group)
                         + f'tier {tier.number} ({tier.backend}) is left out: {tier.reason}')
    return found


def backends_in_use(config: Mapping, enabled: Sequence[str]) -> Tuple[str, ...]:
    """The backends some group may land on through an order, in ENABLED order."""
    used = set()
    for group in config.get('deployment_groups') or []:
        order, _errors = evaluate(config, group, enabled)
        if order is not None:
            used.update(tier.backend for tier in order.tiers)
    return tuple(name for name in enabled if name in used)
