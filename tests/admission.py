"""Admission of a single machine, for tests about one machine's place."""

from app import proxmox_service
from app.backends.base import NO_LIMITS, MachineNeed


def need_of(spec):
    return MachineNeed(spec.memory_mb, spec.cores,
                       tuple(spec.template.get('template_locations') or ()))


def admit_one(backend, spec, *, reservation_id, limits=NO_LIMITS):
    """The location `backend` admits `spec` to; AdmissionRefused otherwise."""
    [location] = backend.admit_bundle(
        [need_of(spec)], reservation_ids=[reservation_id],
        load_balancing_config=None, limits=limits)
    return location


def place_one(proxmox, required_memory_mb=2048, required_cores=2,
              load_balancing_config=None, available_nodes=None,
              reservation_id=None, limits=NO_LIMITS):
    """The Proxmox node one machine is placed on, or None."""
    result = proxmox_service.plan_bundle_placement(
        proxmox,
        [MachineNeed(required_memory_mb, required_cores, tuple(available_nodes or ()))],
        reservation_ids=[reservation_id] if reservation_id else (),
        load_balancing_config=load_balancing_config, limits=limits)
    return result.placements[0] if result.placements else None


def place_all_on(node):
    """A stand-in for plan_bundle_placement that puts every machine on `node`."""
    def plan(_proxmox, needs, **_options):
        return proxmox_service.PlacementResult([node] * len(needs), proxmox_service.PLACED)
    return plan
