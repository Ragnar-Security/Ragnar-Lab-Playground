"""Capped admission for the cloud backends: one reservation per machine.

A cloud has no node memory to weigh, only a per-backend machine cap. The
reservations ride the same node_memory_reservations ledger and
NODE_ADMISSION lock as Proxmox admission, keyed by the backend name with
memory_bytes=1, so renewal, release and TTL expiry are the existing ones and
every worker counts against one ledger.
"""

from typing import List, Optional, Sequence

from sqlalchemy import insert, select

from app import coordination
from app.backends.base import AdmissionRefused, CapacityExhausted
from app.models import NodeMemoryReservation
from app.vlan_allocator import VlanLayoutStale, check_layout_current

_RESERVATIONS = NodeMemoryReservation.__table__


def reserve_cloud_capacity(backend: str, location: str, max_vms: Optional[int],
                           reservation_ids: Sequence[str],
                           tier_max_vms: Optional[int] = None) -> List[str]:
    """Reserve one of `backend`'s machines per id, or none; return `location`
    for each.

    `max_vms` is the operator's hard cap; `tier_max_vms`, from the catalog,
    can only lower it. Live VMRecords, unexpired reservations and launches
    whose outcome is unknown all count, read inside the admission transaction,
    so concurrent deploys in any worker can never exceed the cap. Raises
    CapacityExhausted at the cap.
    """
    # Lazy: app.proxmox_service imports app.config at module load.
    from app.launch_claims import uncounted
    from app.proxmox_service import (
        RESERVATION_TTL_SECONDS, live_machine_count, open_reservations)

    # A missing cap must never read as "unlimited".
    if not isinstance(max_vms, int) or max_vms < 1:
        raise AdmissionRefused(f'{backend} has no positive machine cap configured')
    cap = max_vms if tier_max_vms is None else min(max_vms, tier_max_vms)
    engine = coordination.current_engine()

    def admit(conn):
        # A process left on an older VLAN layout must not place labs.
        try:
            check_layout_current(conn)
        except VlanLayoutStale as error:
            raise AdmissionRefused(str(error)) from None
        now = coordination.lease_clock()
        if conn.execute(
                select(_RESERVATIONS.c.reservation_id)
                .where(_RESERVATIONS.c.reservation_id.in_(reservation_ids),
                       _RESERVATIONS.c.expires_at > now)
        ).first():
            raise ValueError(
                f'Duplicate node reservation identifier in {list(reservation_ids)}')
        reservations = open_reservations(conn, now)
        in_use = (live_machine_count(conn, backend)
                  + sum(row.node == backend for row in reservations)
                  + len(uncounted(conn, backend, reservations)))
        if in_use + len(reservation_ids) > cap:
            raise CapacityExhausted(
                f'{backend} is at its cap of {cap} machines ({in_use} in use)'
                if in_use >= cap else
                f'{backend} has room for {cap - in_use} of the {len(reservation_ids)} '
                f'machines (cap {cap}, {in_use} in use)')
        conn.execute(insert(_RESERVATIONS), [
            {'reservation_id': reservation_id, 'node': backend, 'memory_bytes': 1,
             'expires_at': now + RESERVATION_TTL_SECONDS}
            for reservation_id in reservation_ids])

    coordination.run_locked(engine, coordination.NODE_ADMISSION, admit)
    for reservation_id in reservation_ids:
        coordination.remember_lease_engine(_RESERVATIONS, reservation_id, engine)
    return [location] * len(reservation_ids)
