"""The work of a job that destroys machines.

The job names its machines once and for all. For each of them the record, its
launch and the right of the person are checked again under the lock of its
number, before every try and right before the delete is sent: the lab may be
gone by then, a new one may have the number, and the person may have lost the
right. The provider then proves once more by itself what it deletes; a right
that is lost in those seconds does not stop it.

A machine is gone when its provider says so, and its record goes with it. A
provider that gives no answer is asked again a few times; after that the record
stays, and the lab stays listed.
"""

import json
import logging
import time
from dataclasses import dataclass
from typing import Callable, Optional, Sequence, Tuple

from . import backend_health, tasks, vm_provisioning
from .backends import backend_for
from .backends.base import (
    BACKEND_PROXMOX, GUEST_ABSENT, GUEST_MATCH, GUEST_MISMATCH, DestroyPolicy, VMRef,
)
from .lab_jobs import (
    DESTROY, DONE, FAILED, UNCONFIRMED, Ended, NewJob, Progress, classify,
    jobs_of_app,
)
from .lab_view import lab_and_host, owner_of, plan_destroy
from .models import MachineIdentity, User, VMRecord, db, launch_key
from .proxmox_service import staff_reason, vm_lifecycle_lock

logger = logging.getLogger(__name__)

# Seconds to wait before each further try.
RETRY_AFTER = (5, 15, 30)


@dataclass(frozen=True)
class _Outcome:
    """What one try made of one machine. `reason` None: it is gone. `ref` is set
    if this try has deleted its record. `was_sent`: the delete went out, and
    nobody knows what became of it."""
    reason: Optional[str] = None
    detail: str = ''
    ref: Optional[VMRef] = None
    is_final: bool = True
    was_sent: bool = False


_GONE = _Outcome()
# Waiting a minute does not bring a place back that is known to be down.
_KNOWN_TO_BE_DOWN = _Outcome('unreachable', 'its place cannot be reached; try again when it is '
                             'back', is_final=False)
_SENT_BEFORE = _Outcome('not_known', 'a delete was sent before, and nobody knows what became of it',
                        is_final=False, was_sent=True)


def start(records: Sequence[VMRecord], user_id: int, policy: DestroyPolicy, *, is_bulk: bool
          ) -> str:
    """Start the job that destroys `records`, and return its id. Raises what
    LabJobs.start() does. `is_bulk`: chosen from several labs by staff."""
    machines, steps = plan_destroy(records, is_bulk=is_bulk)
    first = records[0]
    number = len(records)
    job = NewJob(
        kind=DESTROY, user_id=user_id, machines=machines, steps=steps, policy=policy.value,
        **(dict(lab_name='1 machine' if number == 1 else f'{number} machines', owner_name='',
                staff_only=True) if is_bulk else
           dict(lab_name=lab_and_host(first)[0], owner_name=owner_of(first),
                owner_group_id=first.owner_group_id, launch_key=launch_key(first),
                lab_user_id=first.created_by_user_id,
                backend=first.backend,
                # Also of a game, and what a failed launch has left.
                staff_only=first.staff_managed or first.koth_game_id is not None)))
    work = _work(machines, user_id, policy, is_bulk=is_bulk, on_cloud=(
        not is_bulk and first.backend != BACKEND_PROXMOX))
    # Nothing of this request may hold a connection while the job works.
    db.session.rollback()
    return jobs_of_app().start(job, work)


def work_of(job) -> Callable[[Progress], Ended]:
    """The same work for a job that the last process had begun."""
    return _work(json.loads(job.machines), job.created_by_user_id, DestroyPolicy(job.policy),
                 is_bulk=job.launch_key is None,
                 on_cloud=job.launch_key is not None and job.backend != BACKEND_PROXMOX)


def _work(machines, user_id, policy, *, is_bulk, on_cloud):
    def work(progress: Progress) -> Ended:
        problems, deleted = [], []
        for machine in machines:
            step = ('delete', str(machine['record_id']))
            progress.begin(*step)
            outcome = _destroy(progress, machine, user_id, policy, is_bulk=is_bulk)
            if outcome.reason is None:
                progress.done(*step)
                if outcome.ref is not None:
                    deleted.append(outcome.ref)
                continue
            progress.fail(*step, outcome.reason)
            problems.append(outcome)
            progress.note(f"VM {machine['vmid']}: {outcome.detail}")
        if problems or not on_cloud:
            for ref in deleted:
                vm_provisioning.after_record_retired(ref)
        else:
            progress.begin('release')
            # Of machines that were gone before, nobody knows the network here.
            is_released = [vm_provisioning.after_record_retired(ref) for ref in deleted]
            progress.done('release', reason=(
                None if len(deleted) == len(machines) and all(is_released) else 'later'))
        if not problems:
            return Ended(DONE)
        open_ones = [problem for problem in problems if not problem.is_final]
        return (Ended(UNCONFIRMED, open_ones[0].reason) if open_ones
                else Ended(FAILED, problems[-1].reason))
    return work


def _destroy(progress, machine, user_id, policy, *, is_bulk) -> _Outcome:
    # What is known of an earlier delete, also of another process or job.
    unknown = _SENT_BEFORE if progress.may_be_sent(MachineIdentity.in_job(machine)) else None
    for pause in (*RETRY_AFTER, None):
        try:
            outcome = _try(progress, machine, user_id, policy, is_bulk=is_bulk)
        except Exception as error:
            logger.warning('VM %s could not be destroyed: %s', machine['vmid'], error)
            outcome = _Outcome(classify(error), staff_reason(error), is_final=False)
        finally:
            # Neither this transaction nor its connection outlives a try.
            db.session.remove()
        if outcome.reason == 'not_allowed' and unknown is not None:
            # An earlier try has sent the delete, so nobody may say that the
            # machine was left alone.
            return unknown
        if outcome.was_sent:
            unknown = outcome
        if outcome.is_final or outcome is _KNOWN_TO_BE_DOWN or pause is None:
            return outcome
        time.sleep(pause)


def _try(progress, machine, user_id, policy, *, is_bulk) -> _Outcome:
    vmid = machine['vmid']
    with vm_lifecycle_lock(vmid):
        ref, outcome = _look_up(machine, user_id, is_bulk=is_bulk)
        if outcome is not None:
            return outcome
        if backend_health.known_unreachable(ref.backend):
            return _KNOWN_TO_BE_DOWN
        backend = backend_for(ref)
        with vm_provisioning.provider_session(backend):
            identity = backend.inspect(ref)
            if identity == GUEST_MATCH:
                # The provider may have taken its time to say so.
                ref, outcome = _look_up(machine, user_id, is_bulk=is_bulk)
                if outcome is not None:
                    return outcome
                progress.sending(MachineIdentity.in_job(machine))
                try:
                    vm_provisioning.destroy_vm(ref, policy)
                except Exception as error:
                    logger.warning('VM %s could not be destroyed: %s', vmid, error)
                    return _Outcome(classify(error), staff_reason(error), is_final=False,
                                    was_sent=True)
            elif identity == GUEST_MISMATCH:
                return _Outcome('not_ours', 'what is there now is not the machine of this record')
            elif identity != GUEST_ABSENT:
                return _Outcome('unreachable', 'nobody could tell whether it is still there',
                                is_final=False)
        db.session.rollback()
        record = MachineIdentity.in_job(machine).live_record()
        if record is not None:
            tasks._retire_vm_record(record)
            db.session.commit()
        tasks._forget_vm_caches(ref.location, ref.vmid)
    return _Outcome(ref=ref)


def _look_up(machine, user_id, *, is_bulk) -> Tuple[Optional[VMRef], Optional[_Outcome]]:
    """(the machine at its provider, None) if the person may still destroy it,
    or else (None, why not). Under the lock of its number."""
    # End MySQL's REPEATABLE READ snapshot, so that these reads see whatever has
    # been committed by now.
    db.session.rollback()
    record = MachineIdentity.in_job(machine).live_record()
    if record is None:
        return None, _GONE
    refusal = _refusal(user_id, record, is_bulk=is_bulk)
    if refusal is not None:
        return None, _Outcome('not_allowed', refusal)
    # The record's own backend, never the catalog's: an operator who edits it
    # must not send the destroy of a running machine somewhere else.
    ref = VMRef.from_record(record)
    # No transaction stays open while the provider works.
    db.session.rollback()
    return ref, None


def _refusal(user_id, record, *, is_bulk) -> Optional[str]:
    """Why the person may not do this any more, or None."""
    # Lazy: app.routes imports this module.
    from .routes.utils import user_can_modify_vm
    actor = db.session.get(User, user_id)
    if actor is None or actor.disabled:
        return 'the account is gone or disabled'
    if is_bulk and not actor.is_admin:
        return f'{actor.login_id} is not an administrator any more'
    return None if user_can_modify_vm(actor, record) else (
        f'{actor.login_id} may not change this machine any more')
