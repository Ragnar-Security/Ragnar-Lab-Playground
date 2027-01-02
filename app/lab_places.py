"""The places a lab can run in, in words that people read, and what students are
told about a lab that may run in several."""

import importlib
from typing import List, Mapping, Optional, Sequence

from .backend_health import NAMES
from .backends.base import BACKEND_AWS, BACKEND_GCP, BACKEND_PROXMOX
from .lab_order import machine_block
from .lab_topology import common_networks

_REGIONS = {BACKEND_AWS: 'AWS_REGION', BACKEND_GCP: 'GCP_REGION'}
_ROUTERS = {BACKEND_AWS: 'AWS_ROUTER_INSTANCE_ID', BACKEND_GCP: 'GCP_ROUTER_INSTANCE'}


def _setting(names, backend) -> Optional[str]:
    name = names.get(backend)
    return getattr(importlib.import_module('app.config'), name) or None if name else None


def region_of(backend: str) -> Optional[str]:
    """The region of a cloud, None for Proxmox."""
    return _setting(_REGIONS, backend)


# ---- A lab with a deploy_order -----------------------------------------------
#
# Students are not told where such a lab runs. On Proxmox a nested block can
# change each key of a machine, so a name or a network that only one of the
# places has would tell it. They read what is the same in every place.

def _blocks(template: Mapping, places: Sequence[str]) -> List[Mapping]:
    return [machine_block(template) if place == BACKEND_PROXMOX else template
            for place in places]


def same_everywhere(template: Mapping, places: Sequence[str]) -> dict:
    """{name, networks, entry} of a machine of the catalog. The name is the one
    the catalog gives it; networks are None and entry is False if that depends
    on the place."""
    networks = common_networks(template, places)
    return {'name': str(template.get('name', 'vm')), 'networks': list(networks) if networks else None,
            'entry': all(bool(block.get('entry_point')) for block in _blocks(template, places))}


def logins_differ(template: Mapping, places: Sequence[str]) -> bool:
    """Whether the login of a machine depends on the place. Then nothing is said
    about it before the lab runs."""
    first, *others = [block.get('connect') for block in _blocks(template, places)]
    return any(other != first for other in others)


# ---- Words -------------------------------------------------------------------

def runs_on(backend: str) -> dict:
    return {'kind': backend, 'name': NAMES[backend], 'region': region_of(backend)}


def router_region(backend: str) -> Optional[str]:
    """The region of the router between people and the labs of this place, None
    without one. Read from the settings, as the backend's has_router() does: to
    ask the backend itself would sign in at the provider to draw a page."""
    return region_of(backend) if _setting(_ROUTERS, backend) else None
