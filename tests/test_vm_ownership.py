"""Who may change or destroy a guest when requests overlap.

Owner and machine names may both hold hyphens, so two owners can build the
same VM name, and a clone has no record until its deploy commits. These tests
overlap requests at a chosen point, with events or with a second request made
from inside the first, never with sleeps.

Every route runs through production code; only the Proxmox API is a fake.
"""

import hashlib
import io
import os
import threading
from contextlib import contextmanager
from datetime import timedelta

import pytest
import yaml
from sqlalchemy import event

from app.models import (
    KothGame, KothTeam, StudentGroup, User, VMRecord, db,
)
from app.proxmox_service import get_next_available_vmid, release_vmid_reservation
from app.routes import vm_lifecycle
from tests.test_admin_only_groups import (
    _post, _preflight, _sweep, _write_survivor, catalog, machine, ordinary_lab,
    portal, solo_lab,  # noqa: F401 - portal is a fixture
)


@contextmanager
def _deploy_held(portal, hook, login, lab):
    """Run `login`'s /create in a thread, held at the fake's `hook`
    (before_clone or on_start) until the block ends; yields the response
    holder, filled once the block has ended."""
    reached, release = threading.Event(), threading.Event()
    result = {}

    def hold(_vmid):
        if not reached.is_set():
            reached.set()
            assert release.wait(10)

    def deploy():
        result['answer'] = _post(portal.client(login), '/create', deployment_group=lab)

    setattr(portal.fake, hook, hold)
    worker = threading.Thread(target=deploy)
    worker.start()
    try:
        assert reached.wait(10)
        yield result
    finally:
        release.set()
        worker.join(10)


# --- a nested proxmox name -----------------------------------------------------

RENAMED = dict(machine('entry', entry_point=True), proxmox={'name': 'web'})


# Catches the pre-flight looking for a machine under a name its clone never
# gets: its straggler survives, and an unrelated guest blocks the lab.
def test_preflight_uses_the_name_the_clone_gets(portal):
    portal.set_catalog(catalog(ordinary_lab(machines=[RENAMED])))
    portal.fake.add_guest(820, 'group-team-a-web', node='node1')
    status, body = _post(portal.client('member'), '/create',
                         deployment_group='Ordinary Lab')
    assert body['success'] is True, body
    assert 820 not in portal.fake.guests
    assert [vm['vm_name'] for vm in body['vms']] == ['group-team-a-web']


def test_preflight_ignores_a_guest_under_the_overridden_name(portal):
    portal.add_record(vmid=821, vm_name='group-team-a-entry',
                      template_name='Other Lab/entry', created_by='member',
                      student_name='team-a', owner_group='team-a')
    assert _preflight(portal, [RENAMED], lab='Ordinary Lab') == ('fresh', [])


def test_a_failed_deploys_sweep_uses_the_name_the_clone_gets(portal):
    portal.fake.add_guest(822, 'group-team-a-web', node='node1')
    assert _sweep(portal, [RENAMED]) == ({822}, [822])
