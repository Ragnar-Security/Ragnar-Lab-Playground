"""The places a lab can run in, in words that people read."""

import importlib
from typing import Optional

from .backend_health import NAMES
from .backends.base import BACKEND_AWS, BACKEND_GCP

_REGIONS = {BACKEND_AWS: 'AWS_REGION', BACKEND_GCP: 'GCP_REGION'}
_ROUTERS = {BACKEND_AWS: 'AWS_ROUTER_INSTANCE_ID', BACKEND_GCP: 'GCP_ROUTER_INSTANCE'}


def _setting(names, backend) -> Optional[str]:
    name = names.get(backend)
    return getattr(importlib.import_module('app.config'), name) or None if name else None


def region_of(backend: str) -> Optional[str]:
    """The region of a cloud, None for Proxmox."""
    return _setting(_REGIONS, backend)


def runs_on(backend: str) -> dict:
    return {'kind': backend, 'name': NAMES[backend], 'region': region_of(backend)}


def router_region(backend: str) -> Optional[str]:
    """The region of the router between people and the labs of this place, None
    without one. Read from the settings, as the backend's has_router() does: to
    ask the backend itself would sign in at the provider to draw a page."""
    return region_of(backend) if _setting(_ROUTERS, backend) else None
