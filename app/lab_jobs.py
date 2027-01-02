"""Launches and destroys that the portal carries out after it has answered.

A request stores a job and hands the work to a thread. The thread says what it
does through a Progress, and the pages read the job from the database, so a
reload, a second device, a lost connection and a restart are all the same case.

A job is a display. What may exist at a provider is known from LaunchClaim and
VMRecord, and how a job ended is read from them too, never from its last step.

- One job at a time per owner of a launch and per launch that is destroyed, and
  MAX_JOBS altogether.
- The work begins with a commit that says so (begun_at). A job without it has
  changed nothing and is never gone on with.
- Before the delete of a machine goes out, a commit says that it may have. From
  then on the destroy is not confirmed until the record of the machine is gone,
  whoever asks, and a record goes only when the provider has proved it.
- Steps are kept in memory. One thread writes them, through an engine of its
  own, so a database that hangs holds up neither a launch nor the connections
  that requests use. Whatever could not be written is written later.
- What people read of a job is written with its steps, as lines of text that never
  change: see lab_terminal.py.
- A thread that ends gives back its locks first. If the database is away then,
  the writer stores later how it ended.
- After a start, the supervisor takes over what the last process was working
  on. Until then nothing may change a lab (lab_change).

All of this is state of one process, like the deploy locks: see "Things that
will bite you" in CONTRIBUTING.md, rule 10.
"""

import copy
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import wraps
from types import SimpleNamespace
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from uuid import uuid4

from flask import current_app, jsonify
from sqlalchemy import create_engine, delete, insert, select, update
from sqlalchemy.exc import IntegrityError

from . import coordination, lab_order
from .backends.base import (
    BACKEND_PROXMOX, AdmissionRefused, CapacityExhausted, InventoryUnavailable,
    PlacementUndecided,
)
from .backends.template_spec import machine_name
from .lab_places import same_everywhere
from .lab_readiness import StartOrderFailed
from .lab_topology import common_networks, networks_of
from .models import (
    LabJob, LabJobStep, LaunchClaim, MachineIdentity, VMIDReservation, VMRecord, db,
)
from .proxmox_service import ProxmoxConnectionError, gave_no_answer

logger = logging.getLogger(__name__)

# The process that works on a job. After a restart it is another one.
RUNNER = uuid4().hex
# A whole class that launches at the same moment fits. How many machines are
# created at once is decided by admission and the clone limits, as ever.
MAX_JOBS = 100

LAUNCH, DESTROY = 'launch', 'destroy'
RUNNING, DONE, FAILED, UNCONFIRMED = 'running', 'done', 'failed', 'unconfirmed'
# States of a step only. UNKNOWN: it began, and nobody knows whether it ended.
WAITING, SKIPPED, UNKNOWN = 'waiting', 'skipped', 'unknown'

# Why a job or a step failed: the code that is stored, and the sentence that
# people read.
REASONS = {
    'no_place': 'all lab capacity is in use right now',
    'undecided': 'the portal could not work out in time whether there is room; try again',
    'needs_staff': 'staff have to fix a problem first; they have been told',
    'tell_staff': 'staff have to fix a problem first; please tell them',
    'not_protected': 'the network of your group is not ready; please tell your instructor',
    'unreachable': 'no answer from the server it runs on',
    'not_started': 'it did not start',
    'not_ready': 'it did not become ready in time',
    'name_taken': 'another lab already uses the same machine names',
    'address_taken': 'another lab on your network uses the same address',
    'network_busy': ('another lab is just being started on the same network; try again when it '
                     'has started'),
    'in_the_way': ('a machine from an earlier try could not be removed yet; try again in a few '
                   'minutes'),
    'runs_already': 'this lab already runs; destroy it before you launch it again',
    'copy_incomplete': ('part of your copy of this lab is still there; destroy it first, then launch '
                        'the lab again'),
    'old_lab_back': ('your old lab can be reached again, so it was kept and no new one was '
                     'started'),
    'restarted': 'the portal restarted',
    'not_begun': 'the portal could not start this; nothing was changed',
    'not_recorded': ('the lab was created, but the portal does not know yet whether it was '
                     'saved'),
    'cleared': 'staff checked this launch and closed it',
    'left': 'could not be removed yet; the portal keeps trying',
    'later': 'still in use or not answering; the portal removes it later',
    'not_allowed': 'whoever started this may not change the lab any more',
    'not_ours': ('the machine there is not the one that was launched, so it was left alone'),
    'not_known': 'the portal does not know whether this was finished',
    'error': 'an error the portal did not expect',
}

# The pool for steps, ends and recovery
LAB_JOB_CONNECTIONS = 3

# How long a job whose insert got no answer is looked for: it may be stored
# after all.
UNSURE_SECONDS = 60
# Steps are written at most this often, because pages ask every two seconds,
# and again after this long if the database did not take them.
WRITE_SECONDS = 0.5
# People read that a step began only if it takes at least this long.
TELL_AFTER_SECONDS = 1.0
RETRY_SECONDS = 5
SETTLE_SECONDS = 30
# Raw errors are for staff to read. MySQL refuses more than 65,535 bytes.
TEXT_BYTES = 8_000
DETAIL_BYTES = 60_000
KEEP_DAYS = 30

JUST_STARTED = ('The portal has just started and is checking what was running. '
                'Try again in a minute.')
NOT_STORED = 'The portal could not start this. Reload the page to see whether it did.'
TOO_MANY = 'The portal is busy, so nothing was started. Try again in a minute.'

_JOBS = LabJob.__table__
_STEPS = LabJobStep.__table__
_CLAIMS = LaunchClaim.__table__
_RECORDS = VMRecord.__table__


class NotStored(Exception):
    """The database did not confirm what it was given, so nothing may begin."""


class TooManyJobs(Exception):
    """MAX_JOBS are running."""


class SameRequest(Exception):
    """This request of this person has a job already; see same_launch()."""

    def __init__(self, job_id):
        super().__init__(f'job {job_id} was made by this request')
        self.job_id = job_id


class AlreadyRunning(Exception):
    """A job for the same owner, or for the same launch, is running."""

    def __init__(self, job_id):
        super().__init__(f'job {job_id} is running')
        self.job_id = job_id


# ---- What a job consists of --------------------------------------------------

@dataclass(frozen=True)
class Step:
    """One line of the log. With `arrivals` it takes that many done() to end."""
    code: str
    host: Optional[str] = None
    arrivals: int = 1


@dataclass(frozen=True)
class Ended:
    """How the work ended. For a launch this is only what the thread thinks:
    see _verdict(). `launch` names the lab that was there already."""
    state: str
    reason: Optional[str] = None
    detail: str = ''
    launch: Optional[str] = None


class LaunchPlan:
    """The machines and the steps of a launch, for each place it may run in."""

    def __init__(self, templates: Sequence[Mapping], backends: Sequence[str], *,
                 has_order: bool = False):
        self.templates = list(templates)
        self.backends = list(backends)
        self.has_order = has_order

    def machines(self, backend: Optional[str] = None) -> List[dict]:
        """`backend` None: the place is not decided. `told` is there for a lab
        with a deploy_order only: what students read instead, and every name the
        machine has in one of the places."""
        found = []
        for template in self.templates:
            common = common_networks(template, self.backends)
            networks = networks_of(template, backend) if backend else common
            block = (lab_order.machine_block(template)
                     if (backend or self.backends[0]) == BACKEND_PROXMOX else template)
            machine = {'name': str(machine_name(template, backend or self.backends[0])),
                       'networks': list(networks) if networks else None,
                       'entry': bool(block.get('entry_point')), 'state': WAITING}
            if self.has_order:
                names = {str(machine_name(template, place)) for place in self.backends}
                machine['told'] = {**same_everywhere(template, self.backends),
                                   'names': sorted(names)}
            found.append(machine)
        return found

    def steps(self, backend: str) -> List[Step]:
        names = [machine['name'] for machine in self.machines(backend)]
        steps = [Step('check'), Step('reserve')]
        if backend != BACKEND_PROXMOX:
            steps.append(Step('network', arrivals=len(names)))
        waves = lab_order.plan_start_order(self.templates) if backend == BACKEND_PROXMOX else None
        if waves is None:
            steps += [Step('create', name) for name in names]
        else:
            steps.append(Step('create_all', arrivals=len(names)))
            waited_for = set(lab_order.named_machines(self.templates))
            # The order has a name of its own for a machine without one.
            labels = [lab_order.machine_label(lab_order.machine_block(template))
                      for template in self.templates]
            for wave in sorted(set(waves.values())):
                members = [(name, label) for name, label in zip(names, labels)
                           if waves[label] == wave]
                steps += [Step('start', name) for name, _label in members]
                steps += [Step('ready', name) for name, label in members if label in waited_for]
        return steps + [Step('record')]


@dataclass(frozen=True)
class NewJob:
    kind: str
    lab_name: str
    user_id: int
    # Login or group slug; '' for machines of several owners.
    owner_name: str
    machines: List[dict]
    steps: List[Step]
    owner_group_id: Optional[int] = None
    staff_only: bool = False
    launch_key: Optional[str] = None
    backend: Optional[str] = None
    policy: Optional[str] = None
    choice: Optional[str] = None
    plan: Optional[LaunchPlan] = None
    request_key: Optional[str] = None
    # Of a destroy: whose lab it is, which need not be who destroys it
    lab_user_id: Optional[int] = None
    # Of a launch: it takes the place of a lab that cannot be reached
    is_replacement: bool = False

    @property
    def key(self) -> Optional[tuple]:
        """What only one job at a time may work on; None for several launches."""
        return _key(self.kind, self.owner_group_id, self.owner_name, self.launch_key)


def _key(kind, owner_group_id, owner_name, launch_key):
    if kind == LAUNCH:
        return LAUNCH, owner_group_id, owner_name
    return (DESTROY, launch_key) if launch_key is not None else None


def classify(error: BaseException) -> str:
    """The reason that people read for an error; the error itself is for staff."""
    error = getattr(error, 'refusal', None) or error
    if isinstance(error, StartOrderFailed):
        return {'start': 'not_started', 'lease': 'error'}.get(error.reason, 'not_ready')
    if getattr(error, 'reason', None) in REASONS:
        return error.reason
    if isinstance(error, CapacityExhausted):
        return 'no_place'
    if isinstance(error, PlacementUndecided):
        return 'undecided'
    # The backends wrap the error of their client library.
    if isinstance(error, InventoryUnavailable) or any(
            cause is not None and gave_no_answer(cause) for cause in (error, error.__cause__)):
        return 'unreachable'
    # A server that answers and refuses the portal needs an operator.
    return ('tell_staff' if isinstance(error, (AdmissionRefused, ProxmoxConnectionError))
            else 'error')


# ---- Steps in memory ---------------------------------------------------------

@dataclass
class _Line:
    """A step as it is stored."""
    position: int
    code: str
    host: Optional[str]
    state: str = WAITING
    reason: Optional[str] = None
    began_after: Optional[float] = None
    ended_after: Optional[float] = None
    arrivals: int = field(default=1, compare=False)

    def values(self) -> dict:
        return {name: getattr(self, name) for name in _LINE_COLUMNS}

    def begin(self, now):
        self.state, self.began_after = RUNNING, now

    def end(self, state, now, reason=None):
        if self.began_after is None:
            self.began_after = now
        self.state, self.reason, self.ended_after = state, reason, now


_LINE_COLUMNS = ('position', 'code', 'host', 'state', 'reason', 'began_after', 'ended_after')


def _numbered(steps: Iterable[Step], first: int = 10) -> List[_Line]:
    # In tens: add() puts a step between two others.
    return [_Line(first + 10 * index, step.code, step.host, arrivals=step.arrivals)
            for index, step in enumerate(steps)]


def _add(lines: List[_Line], code: str, now: float) -> _Line:
    """A step nobody could foresee. It begins now, after those that have begun."""
    begun = max((line.position for line in lines if line.began_after is not None), default=0)
    taken = {line.position for line in lines}
    line = _Line(next(number for number in range(begun + 1, begun + 1000)
                      if number not in taken), code, None)
    line.begin(now)
    lines.append(line)
    lines.sort(key=lambda each: each.position)
    return line


def _cut(text: str, size: int) -> str:
    """`text` as at most `size` bytes that a database takes."""
    data = text.encode('utf-8', 'replace')
    if len(data) <= size:
        return data.decode('utf-8')
    return data[:size - 3].decode('utf-8', 'ignore') + '…'


def _fail_the_rest(lines: List[_Line], reason: str, now: float) -> None:
    for line in lines:
        if line.state == RUNNING and line.code == 'release':
            # Nothing that is stored tells what became of a network.
            line.end(UNKNOWN, now, 'not_known')
        elif line.state == RUNNING:
            line.end(FAILED, now, reason)
        elif line.state == WAITING:
            line.state = SKIPPED


class NoProgress:
    """Takes what a Progress takes and does nothing with it: for a game, and for
    everything else that nobody follows."""

    def plan_for(self, backend: str) -> None:
        """The lab is tried on `backend` now: the steps that have not begun are
        those of this place."""

    def begin(self, code: str, host: Optional[str] = None) -> None:
        """Beginning any other step ends 'check'."""

    def done(self, code: str, host: Optional[str] = None, *, started: bool = True,
             reason: Optional[str] = None) -> None:
        """`started` False: the start of this machine was requested, not seen."""

    def fail(self, code: str, host: Optional[str] = None, reason: str = 'error', *,
             error: Optional[BaseException] = None) -> None:
        """`error` instead of `reason`: see classify()."""

    def extra(self, code: str) -> None:
        """A step nobody could foresee begins."""

    def cleanup(self) -> None:
        """What was created is being removed: nothing else goes on."""

    def note(self, text: str) -> None:
        """One more line of detail, for staff only."""

    def deployment(self, deployment_id: str, backend: str) -> None:
        """Raises NotStored: then nothing may be sent to a provider, because
        after a restart nobody would know which launch this job is."""

    def stage_recorded(self, session) -> None:
        """In the transaction that commits the lab's records, and right before
        the commit: until then it holds the row of the job."""


NO_PROGRESS = NoProgress()


class Progress(NoProgress):
    """The steps of one job. Every method may be called from any thread. Only
    begin_work(), deployment() and stage_recorded() use the database and raise;
    the others change what is in memory, which LabJobs.keep_writing() stores.
    Whatever goes wrong there must not fail a launch."""

    def __init__(self, jobs: 'LabJobs', job_id: str, *, kind: str, lines: List[_Line],
                 machines: List[dict], plan: Optional[LaunchPlan] = None,
                 launch_key: Optional[str] = None, elapsed: float = 0.0, detail: str = ''):
        self.job_id, self.kind, self.launch_key = job_id, kind, launch_key
        self._jobs, self._plan = jobs, plan
        self._began = time.monotonic() - elapsed
        self._lock = threading.Lock()
        self._lines, self._machines = lines, machines
        self._detail = [detail] if detail else []
        self._ended: Optional[Ended] = None
        self._ended_after = 0.0
        # One at a time, or an older state could be stored after a newer one.
        self._is_writing = self._has_changed = False
        # When a step that runs is to be told although nothing changes
        self._tell_at: Optional[float] = None
        self.is_stored = False

    def now(self) -> float:
        """Seconds since the job began. Not from the clock, which can change."""
        return round(time.monotonic() - self._began, 1)

    def seconds(self) -> float:
        """How long the work has gone on, or went on."""
        with self._lock:
            return self.now() if self._ended is None else self._ended_after

    # What the work calls

    def begin_work(self) -> None:
        """Commit that the work begins. Raises NotStored: then nothing may be
        changed, because after a restart only a job with this mark is gone on
        with."""
        # Kept for the second attempt: if the first one has landed, the earlier
        # try is closed, and nothing in the database leads to it from here.
        sent = set()

        def mark(conn):
            if conn.execute(update(_JOBS).where(
                    _JOBS.c.id == self.job_id, _JOBS.c.state == RUNNING).values(
                    begun_at=coordination.database_clock(conn))).rowcount != 1:
                return None
            if self.kind == DESTROY and self.launch_key is not None:
                sent.update(self._take_over_unconfirmed(conn))
            return self._mark_sent(conn, sent) if sent else self._machines
        self._machines = self._commit(
            mark, 'the start could not be noted in the database, so nothing was changed')

    def _take_over_unconfirmed(self, conn) -> Set[MachineIdentity]:
        """This destroy takes the place of a try that nobody could confirm.
        Returns the machines whose delete that one may have sent: from now on
        this job answers for them."""
        sent = set()
        # Looked for first: on MySQL an UPDATE that finds no row locks the gap.
        for job_id in conn.execute(select(_JOBS.c.id).where(
                _JOBS.c.launch_key == self.launch_key, _JOBS.c.kind == DESTROY,
                _JOBS.c.state == UNCONFIRMED)).scalars().all():
            before = _read_job(conn, job_id, lock=True)
            if before is None or before.state != UNCONFIRMED:
                continue
            sent |= {MachineIdentity.in_job(machine) for machine in json.loads(before.machines)
                     if machine.get('sent')}
            conn.execute(update(_JOBS).where(_JOBS.c.id == job_id).values(
                state=FAILED))
        return sent

    def _mark_sent(self, conn, sent: Set[MachineIdentity]) -> Optional[List[dict]]:
        """Note in the row of this job that the deletes of `sent` may have gone
        out. Returns its machines, None if the job is gone."""
        job = _read_job(conn, self.job_id, lock=True)
        if job is None:
            return None
        machines = [{**machine, 'sent': True} if MachineIdentity.in_job(machine) in sent
                    else machine for machine in json.loads(job.machines)]
        conn.execute(update(_JOBS).where(_JOBS.c.id == self.job_id).values(
            machines=json.dumps(machines)))
        return machines

    def sending(self, machine: MachineIdentity) -> None:
        """Commit that the delete of this machine may have been sent, before it
        is. Raises NotStored: then it must not be, because after a restart
        nobody would know."""
        if not self.may_be_sent(machine):
            self._machines = self._commit(
                lambda conn: self._mark_sent(conn, {machine}),
                'the delete could not be noted in the database, so it was not sent',
                # Like a launch claim through the pool of the app: a class that
                # destroys its labs would queue for the few connections for steps.
                engine=db.engine)

    def may_be_sent(self, machine: MachineIdentity) -> bool:
        """Whether this job, or one whose place it took, may have sent the delete
        of this machine already."""
        return any(one.get('sent') and MachineIdentity.in_job(one) == machine
                   for one in self._machines)

    def _commit(self, change, refusal, *, engine=None):
        """Returns what `change` returns; None says that the job is not there."""
        for attempt in (1, 2):
            try:
                with (engine or self._jobs.engine()).begin() as conn:
                    result = change(conn)
            except Exception:
                logger.exception('Job %s: %s (attempt %d)', self.job_id, refusal, attempt)
            else:
                if result is not None:
                    return result
                break  # The account or the group is gone, and the job with it.
        raise NotStored(refusal)

    def plan_for(self, backend):
        def change(now):
            begun = [line for line in self._lines if line.state != WAITING]
            first = 10 + max((line.position // 10 * 10 for line in begun), default=0)
            known = {(line.code, line.host) for line in begun}
            self._lines = begun + _numbered(
                [step for step in self._plan.steps(backend)
                 if (step.code, step.host) not in known], first)
            self._machines = self._plan.machines(backend)
        self._change(change)

    def begin(self, code, host=None):
        self._on(code, host, lambda line, now: self._begin(line, now))

    def done(self, code, host=None, *, started=True, reason=None):
        def change(line, now):
            self._begin(line, now)
            line.arrivals -= 1
            if line.arrivals <= 0:
                line.end(DONE, now, reason)
                self._host(line, {'create': 'started' if started else 'start_requested',
                                  'start': 'started', 'ready': 'up'}.get(code))
        self._on(code, host, change)

    def fail(self, code, host=None, reason='error', *, error=None):
        if error is not None:
            reason = classify(error)

        def change(line, now):
            self._begin(line, now)
            line.end(FAILED, now, reason)
            self._host(line, FAILED)
        self._on(code, host, change)

    def extra(self, code):
        def change(now):
            self._end_check(now)
            _add(self._lines, code, now)
        self._change(change)

    def cleanup(self):
        def change(now):
            self._end_check(now)
            failed = [line.reason for line in self._lines if line.state == FAILED]
            for line in self._lines:
                if line.code == 'network' and line.state == RUNNING and not failed:
                    line.end(DONE, now)
            _fail_the_rest(self._lines, failed[0] if failed else 'error', now)
            _add(self._lines, 'cleanup', now)
        self._change(change)

    def note(self, text):
        self._change(lambda now: self._detail.append(_cut(text, TEXT_BYTES)))

    def deployment(self, deployment_id, backend):
        with self._lock:
            if self._plan is not None:
                known = {machine['name']: machine['state'] for machine in self._machines}
                self._machines = [{**machine, 'state': known.get(machine['name'], WAITING)}
                                  for machine in self._plan.machines(backend)]
            values = {'launch_key': deployment_id, 'backend': backend,
                      'machines': json.dumps(self._machines)}
            # A writer that is under way may store the machines as they were.
            self._has_changed = True

        def note(conn):
            return conn.execute(update(_JOBS).where(
                _JOBS.c.id == self.job_id, _JOBS.c.state == RUNNING).values(
                **values)).rowcount or None
        self._commit(note, 'the launch could not be noted in the database, so nothing was sent')
        self.launch_key = deployment_id
        self._jobs.wake_writer()

    def stage_recorded(self, session):
        # Lazy: it takes its words from lab_job_view, which imports this module.
        from . import lab_terminal
        session.execute(update(_JOBS).where(_JOBS.c.id == self.job_id)
                        .values(recorded_at=datetime.now()))
        lab_terminal.now_about(session, self.job_id, self.launch_key)

    # Changing and storing

    def _end_check(self, now):
        for line in self._lines:
            if line.code == 'check' and line.state == RUNNING:
                line.end(DONE, now)

    def _begin(self, line, now):
        if line.state == WAITING:
            if line.code != 'check':
                self._end_check(now)
            line.begin(now)
            if line.code in ('create', 'start'):
                self._host(line, 'starting')

    def _host(self, line, state):
        for machine in self._machines:
            if state and self.kind == LAUNCH and machine['name'] == line.host:
                machine['state'] = state

    def _on(self, code, host, change):
        def find(now):
            line = next((line for line in self._lines if (line.code, line.host) == (code, host)
                         and line.state in (WAITING, RUNNING)), None)
            if line is not None:
                change(line, now)
            elif not any((line.code, line.host) == (code, host) for line in self._lines):
                logger.error('Job %s has no step %s %s', self.job_id, code, host or '')
        self._change(find)

    def _change(self, change):
        try:
            with self._lock:
                if self._ended is not None:
                    return
                change(self.now())
                self._has_changed = True
        except Exception:
            logger.exception('Job %s: a step could not be noted', self.job_id)
            return
        self._jobs.wake_writer()

    def close(self, ended: Ended) -> None:
        """The work is over. Keeps how it ended until write() has stored it."""
        with self._lock:
            self._ended, self._ended_after = ended, self.now()
            self._has_changed = True
        self._jobs.wake_writer()

    def write(self) -> None:
        """Store what has changed, unless another thread is doing so. What the
        database does not take is there for the next call. Raises nothing but
        what ends the thread."""
        with self._lock:
            is_due = self._tell_at is not None and self.now() >= self._tell_at
            if self._is_writing or not (self._has_changed or is_due):
                return
            self._is_writing, self._has_changed = True, False
            lines, machines = copy.deepcopy((self._lines, self._machines))
            now = self.now()
            ended, ended_after = self._ended, self._ended_after
            detail = '\n'.join(self._detail)
        is_stored = False
        try:
            with self._jobs.engine().begin() as conn:
                job = _read_job(conn, self.job_id, lock=ended is not None)
                if job is not None and ended is None:
                    # Those of a destroy are changed by _mark_sent() only.
                    _store(conn, job, lines, now, detail=detail or None,
                           machines=machines if self.kind == LAUNCH else None)
                elif job is not None:
                    _store_end(conn, job, lines, machines, ended, detail, ended_after)
            is_stored = True
        except Exception:
            logger.exception('Job %s: its steps could not be stored now', self.job_id)
        finally:
            with self._lock:
                self._is_writing = False
                self._tell_at = min((
                    line.began_after + TELL_AFTER_SECONDS for line in lines
                    if line.state == RUNNING and now - line.began_after < TELL_AFTER_SECONDS),
                    default=None) if ended is None else None
                self._has_changed = self._has_changed or not is_stored
                self.is_stored = is_stored and ended is not None


# ---- Jobs in the database ----------------------------------------------------

def _read_job(conn, job_id, *, lock=False):
    """The row of a job, or None when it went with its account or group. With
    `lock`, a commit that is still marking this job as recorded is waited for."""
    if conn.dialect.name == 'sqlite':
        # No row locks there: a write first, so that a later one cannot fail.
        conn.execute(update(_JOBS).where(_JOBS.c.id == job_id).values(id=_JOBS.c.id))
    query = select(_JOBS).where(_JOBS.c.id == job_id)
    return conn.execute(query.with_for_update() if lock else query).first()


def _store(conn, job, lines: List[_Line], now: float, *, machines=None, **values) -> None:
    """Make the steps in the database those in `lines`, and tell what is new.
    Rows are compared by their position and changed in place, whatever an earlier
    write left. `now`: how long the job has run."""
    # Lazy: it takes its words from lab_job_view, which imports this module.
    from . import lab_terminal
    stored = {row.position: row for row in conn.execute(
        select(_STEPS).where(_STEPS.c.job_id == job.id))}
    for line in lines:
        row, wanted = stored.pop(line.position, None), line.values()
        if row is None:
            conn.execute(insert(_STEPS).values(job_id=job.id, **wanted))
        elif any(getattr(row, name) != value for name, value in wanted.items()):
            conn.execute(update(_STEPS).where(_STEPS.c.id == row.id).values(**wanted))
    for row in stored.values():
        conn.execute(delete(_STEPS).where(_STEPS.c.id == row.id))
    if machines is not None:
        values['machines'] = json.dumps(machines)
    if values.get('detail'):
        values['detail'] = _cut(values['detail'], DETAIL_BYTES)
    values = {name: value for name, value in values.items() if getattr(job, name) != value}
    if values:
        conn.execute(update(_JOBS).where(_JOBS.c.id == job.id).values(**values))
    lab_terminal.tell_job(
        conn, SimpleNamespace(**{**job._mapping, **values, 'steps': lines}), now)


def _lines_of(conn, job_id) -> List[_Line]:
    return [_Line(*(getattr(row, name) for name in _LINE_COLUMNS)) for row in conn.execute(
        select(_STEPS).where(_STEPS.c.job_id == job_id).order_by(_STEPS.c.position))]


def _has_claims(conn, deployment_id) -> bool:
    return conn.execute(select(_CLAIMS.c.vmid).where(
        _CLAIMS.c.deployment_id == deployment_id)).first() is not None


def _verdict(conn, job) -> Tuple[str, bool]:
    """(how a launch ended, whether a machine of it is still being removed).

    From what the launch left behind and nothing else. A claim is written before
    anything is sent and goes in the commit of the records, so a launch without
    records and without a claim has created nothing, or what it created is gone.
    """
    # Lazy: these import app.routes, which imports this module.
    from .routes.vm_creation import FAILED_DEPLOY_MARKER
    from .untracked_survivors import pending_survivors
    if job.recorded_at is not None:
        return DONE, False
    if job.launch_key is None:
        return FAILED, False
    records = conn.execute(select(_RECORDS.c.template_name).where(
        _RECORDS.c.deployment_id == job.launch_key,
        _RECORDS.c.destroyed.is_(False))).scalars().all()
    if any(not name.startswith(f'{FAILED_DEPLOY_MARKER}/') for name in records):
        return DONE, False
    if _has_claims(conn, job.launch_key):
        return UNCONFIRMED, False
    return FAILED, bool(records) or any(
        entry.get('deployment_id') == job.launch_key for entry in pending_survivors())


# Why a machine was left alone for good, so that nothing about it is uncertain,
# unless its delete may have been sent before the person lost the right
_LEFT_ALONE = ('not_ours', 'not_allowed')


def _end_deleted(conn, job, lines: List[_Line], now: float, reason: Optional[str]
                 ) -> Tuple[str, Optional[str]]:
    """End the steps of a destroy whose machine has no record any more: it went,
    if later than somebody could wait. What became of the network, no record
    tells. Returns (how the job stands, why): not confirmed as long as nobody
    knows about one of its machines, and then failed if one was left alone.
    `reason` is the one for a machine whose step has none."""
    machines = json.loads(job.machines)
    chosen = {MachineIdentity.in_job(machine) for machine in machines}
    sent = {str(machine['record_id']) for machine in machines if machine.get('sent')}
    there = {str(row.id) for row in conn.execute(
        select(_RECORDS.c.id, _RECORDS.c.vmid, _RECORDS.c.deployment_id).where(
            _RECORDS.c.id.in_([machine.record_id for machine in chosen]),
            _RECORDS.c.destroyed.is_(False))) if MachineIdentity.of(row) in chosen}
    targets = [line for line in lines if line.code == 'delete']
    for line in targets:
        if line.host not in there and line.state != DONE and line.reason != 'not_ours':
            line.end(DONE, now)
    refused = [line for line in targets if line.reason in _LEFT_ALONE]
    uncertain = [line for line in targets if line.host in there and (
        line.reason != 'not_ours' if line.host in sent
        else line not in refused and line.state not in (WAITING, SKIPPED))]
    if uncertain:
        reasons = [line.reason for line in uncertain if line not in refused] + [reason]
        return UNCONFIRMED, next(
            (known for known in reasons if known and known not in _LEFT_ALONE), 'not_known')
    if all(line.state == DONE for line in targets):
        return DONE, None
    return FAILED, refused[0].reason if refused else reason


def _end_values(job, now: float) -> dict:
    """`now`: how long the job ran. When it ended is another question, because
    the clock may have been set meanwhile."""
    return {'finished_at': max(datetime.now(), job.created_at), 'ran_for': now}


# The steps of a launch that the records of its lab prove, although one of them
# seemed to fail: the answer to a commit got lost.
_LED_TO_RECORDS = ('check', 'reserve', 'network', 'create', 'create_all', 'start', 'ready',
                   'record', 'recheck')


def _succeed(lines: List[_Line], now: float) -> None:
    """The job is done, which proves some of its steps. Any other one stays as it
    ended, and is not known if nobody said that it did."""
    for line in lines:
        if line.state in (RUNNING, FAILED) and line.code in _LED_TO_RECORDS:
            line.end(DONE, now)
        elif line.state == RUNNING:
            line.end(UNKNOWN, now, 'not_known')
        elif line.state == WAITING:
            line.state = SKIPPED


def _tell_what_is_left(lines: List[_Line], left: bool, now: float) -> None:
    """Make the steps of a launch that failed say whether a machine of it is
    still there."""
    found = [line for line in lines if line.code in ('cleanup', 'recheck')]
    if left and not found:
        found = [_add(lines, 'cleanup', now)]
    state, reason = (FAILED, 'left') if left else (DONE, None)
    for line in found:
        if (line.state, line.reason) != (state, reason):
            line.end(state, now, reason)


def _store_end(conn, job, lines, machines, ended: Ended, detail, now) -> None:
    """Store how a job ended, as far as that is known."""
    state, reason, left = ended.state, ended.reason, False
    values = {}
    if job.kind == DESTROY:
        if reason != 'not_begun':
            state, reason = _end_deleted(conn, job, lines, now, reason)
    elif ended.launch is not None:
        # The lab was there already, recorded by the launch that made it.
        state, values = DONE, {'launch_key': ended.launch, 'recorded_at': datetime.now()}
    else:
        state, left = _verdict(conn, job)
    if state == DONE:
        reason = None
        if job.kind == LAUNCH and ended.launch is None:
            _tell_starts(machines)
        _succeed(lines, now)
    elif reason == 'not_begun':
        _take_back(lines)
    else:
        reason = reason or 'error'
        if state == FAILED and reason == 'not_recorded':
            reason = 'error'  # It is known by now: it was not.
        _fail_the_rest(lines, reason, now)
        if job.kind == LAUNCH:
            # As long as a claim is open, something may be there.
            is_open = state == UNCONFIRMED and any(
                line.code == 'cleanup' and line.state == DONE for line in lines)
            if state == FAILED or is_open:
                _tell_what_is_left(lines, left or is_open, now)
    _store(conn, job, lines, now, machines=machines if job.kind == LAUNCH else None,
           state=state, reason=reason, **_end_values(job, now), **values,
           detail='\n'.join(part for part in (detail, _cut(ended.detail, TEXT_BYTES))
                            if part) or None)


def _take_back(lines: List[_Line]) -> None:
    for line in lines:
        line.state, line.began_after = SKIPPED, None


def _store_not_begun(conn, job) -> None:
    """End a job whose work never began, so that it changed nothing."""
    lines = _lines_of(conn, job.id)
    _take_back(lines)
    _store(conn, job, lines, 0.0, state=FAILED, reason='not_begun', **_end_values(job, 0.0))


def _tell_starts(machines):
    """The lab is recorded, so each of its machines was at least told to start."""
    for machine in machines:
        if machine['state'] in (WAITING, 'starting'):
            machine['state'] = 'start_requested'


def _elapsed(clock: float, job, steps) -> float:
    """Seconds since the work of a job began, for a process that did not see it
    begin. `clock` is the database's, which both have asked, and the steps say
    what it has to be at least."""
    known = [after for step in steps for after in (step.began_after, step.ended_after)
             if after is not None]
    since = clock - job.begun_at if job.begun_at is not None else 0.0
    return round(max(0.0, since, *known), 1)


def _elapsed_now(conn, job, steps) -> float:
    return _elapsed(coordination.database_clock(conn), job, steps)


# ---- The same request twice --------------------------------------------------

def is_request_key(text: str) -> bool:
    return re.fullmatch(r'[0-9a-f]{32}', text) is not None


def job_of_request(user_id: int, request_key: Optional[str]) -> Optional[LabJob]:
    """The job that an earlier request with this key has started."""
    if not request_key:
        return None
    return LabJob.query.filter_by(created_by_user_id=user_id, request_key=request_key).first()


def same_launch(job: LabJob, lab_name: str, choice: Optional[str], group_slug: Optional[str]
                ) -> bool:
    """Whether a request with the key of `job` asks for the same as the first
    one did. If not, it must be refused, not answered with that job."""
    return job.lab_name == lab_name and (job.choice is None or (
        job.choice == choice and (choice != 'group' or job.owner_name == group_slug)))


def _refuse_same_request(job: NewJob) -> None:
    with db.engine.connect() as conn:
        known = job.request_key and conn.execute(select(_JOBS.c.id).where(
            _JOBS.c.created_by_user_id == job.user_id,
            _JOBS.c.request_key == job.request_key)).scalar()
    if known:
        raise SameRequest(known)


# ---- The jobs of this process ------------------------------------------------

class LabJobs:
    """One per app, in app.extensions['lab_jobs']."""

    def __init__(self, app):
        self._app = app
        self._guard = threading.Lock()
        self._engine = None
        self._busy = {}  # what a running job works on -> its id
        self._running = set()
        # Jobs whose end the database has not confirmed, by id.
        self._live = {}
        # Jobs whose insert got no answer -> when that was, by time.monotonic().
        self._unsure = {}
        # Destroys of the last process whose work has not begun again yet, and
        # whether a thread is there that goes on with them.
        self._resumed = {}
        self._is_resuming = False
        self._has_changes = threading.Event()
        # False until the supervisor has looked at what the last process left,
        # and a thread goes on with it.
        self.recovered = False
        # Gives the work that carries out a stored destroy: job -> work(progress).
        self.destroy_work: Optional[Callable] = None

    def engine(self):
        """Steps, ends and recovery have connections of their own: when the
        database hangs they run into short limits, and the pool that requests
        use is not touched. Threads that create machines have no app context."""
        if self._engine is None:
            with self._app.app_context():
                engine = db.engine
            if engine.dialect.name != 'sqlite':
                engine = create_engine(
                    engine.url, pool_size=LAB_JOB_CONNECTIONS, max_overflow=0, pool_timeout=3,
                    pool_pre_ping=True, pool_recycle=3600, hide_parameters=True, connect_args={
                        'connect_timeout': 5, 'read_timeout': 10, 'write_timeout': 10,
                        'init_command': 'SET SESSION innodb_lock_wait_timeout = 5'})
            self._engine = engine
        return self._engine

    # Starting

    def running_job(self, kind, *, owner_group_id=None, owner_name='', launch_key=None
                    ) -> Optional[str]:
        """The id of the job that works on the same thing now."""
        with self._guard:
            return self._busy.get(_key(kind, owner_group_id, owner_name, launch_key))

    def works_on(self, deployment_id: str) -> bool:
        """Whether a thread of this process still has this launch in its hands."""
        with self._guard:
            return any(progress.launch_key == deployment_id for progress in self._live.values())

    def seconds_of(self, jobs: Sequence[LabJob]) -> Dict[str, float]:
        """How long each of these jobs has run, or ran."""
        with self._guard:
            live = dict(self._live)
        clock, found = None, {}
        for job in jobs:
            if job.id in live:
                found[job.id] = live[job.id].seconds()
            elif job.ran_for is not None:
                found[job.id] = job.ran_for
            else:
                if clock is None:
                    clock = coordination.database_clock(db.session.connection())
                found[job.id] = _elapsed(clock, job, job.steps)
        return found

    def start(self, job: NewJob, work: Callable[[Progress], Ended], *,
              release: Sequence[Callable[[], None]] = ()) -> str:
        """Store `job`, have a thread do `work`, and return the job's id.

        From then on the job calls each of `release` when the work is over,
        whatever happened. When this raises (SameRequest, AlreadyRunning,
        TooManyJobs, NotStored), nothing runs and they are still the caller's.
        """
        job_id = uuid4().hex
        _refuse_same_request(job)
        with self._guard:
            if job.key is not None and job.key in self._busy:
                raise AlreadyRunning(self._busy[job.key])
            if len(self._running) >= MAX_JOBS:
                raise TooManyJobs()
            self._running.add(job_id)
            if job.key is not None:
                self._busy[job.key] = job_id
        try:
            progress = self._insert(job_id, job)
        except Exception as error:
            logger.exception('A %s of %r could not be stored', job.kind, job.lab_name)
            self._forget(job_id, job.key)
            if isinstance(error, IntegrityError):
                # The same request at the same moment was faster.
                _refuse_same_request(job)
            else:
                with self._guard:
                    self._unsure[job_id] = time.monotonic()
            raise NotStored(str(error)) from None
        with self._guard:
            self._live[job_id] = progress
        try:
            self._app.extensions['lab_job_spawn'](
                lambda: self._run(progress, work, job.key, release))
        except Exception as error:
            logger.exception('The thread of job %s could not start', job_id)
            progress.close(Ended(FAILED, 'not_begun', detail=str(error)))
            self._forget(job_id, job.key)
            self._store_end_of(progress)
            raise NotStored(str(error)) from None
        return job_id

    def _insert(self, job_id, job: NewJob) -> Progress:
        # Lazy: it takes its words from lab_job_view, which imports this module.
        from . import lab_terminal
        lines = _numbered(job.steps)
        lines[0].begin(0.0)
        now = datetime.now()
        progress = Progress(self, job_id, kind=job.kind, lines=lines,
                            machines=copy.deepcopy(job.machines), plan=job.plan,
                            launch_key=job.launch_key)
        with db.engine.begin() as conn:
            terminal_id = lab_terminal.begin_job(conn, job_id, job, now)
            conn.execute(insert(_JOBS).values(
                id=job_id, kind=job.kind, state=RUNNING, lab_name=job.lab_name,
                launch_key=job.launch_key, terminal_id=terminal_id, backend=job.backend,
                created_by_user_id=job.user_id,
                owner_group_id=job.owner_group_id, owner_name=job.owner_name,
                staff_only=job.staff_only, policy=job.policy, machines=json.dumps(job.machines),
                choice=job.choice, runner=RUNNER, created_at=now,
                request_key=job.request_key))
            conn.execute(insert(_STEPS), [{'job_id': job_id, **line.values()} for line in lines])
        return progress

    def _run(self, progress, work, key, release, *, goes_on=False):
        """`goes_on`: the last process has begun this work."""
        ended, has_begun = Ended(FAILED, 'error'), goes_on
        try:
            # A context and so a database session of its own.
            with self._app.app_context():
                if not has_begun:
                    progress.begin_work()
                    has_begun = True
                ended = work(progress)
        except Exception as error:
            logger.exception('Job %s failed', progress.job_id)
            ended = Ended(FAILED, classify(error) if has_begun else 'not_begun',
                          detail=str(error))
        finally:
            progress.close(ended)
            # First, or whoever gets a lock next would still find this job.
            self._forget(progress.job_id, key)
            for give_back in release:
                try:
                    give_back()
                except Exception:
                    logger.exception('Job %s could not give back a lock', progress.job_id)
        with self._app.app_context():
            self._store_end_of(progress)

    def _forget(self, job_id, key):
        with self._guard:
            self._running.discard(job_id)
            if key is not None and self._busy.get(key) == job_id:
                del self._busy[key]

    def _store_end_of(self, progress):
        progress.write()
        if progress.is_stored:
            with self._guard:
                self._live.pop(progress.job_id, None)

    # The writer

    def wake_writer(self) -> None:
        self._has_changes.set()

    def keep_writing(self) -> None:
        """Runs for as long as the process does, in a thread of its own."""
        while True:
            # Not only for changes: see Progress._tell_at.
            self._has_changes.wait(TELL_AFTER_SECONDS)
            self._has_changes.clear()
            try:
                with self._app.app_context():
                    self.write_changes()
            except Exception:
                logger.exception('The steps of jobs were not stored; trying again')
            time.sleep(WRITE_SECONDS)

    def write_changes(self) -> None:
        """Store what the database has not got yet."""
        with self._guard:
            waiting, unsure = list(self._live.values()), dict(self._unsure)
        for progress in waiting:
            self._store_end_of(progress)
        for job_id, since in unsure.items():
            # Whoever asked for it was told that it could not be started.
            try:
                with self.engine().begin() as conn:
                    job = _read_job(conn, job_id, lock=True)
                    if job is not None and job.state == RUNNING:
                        _store_not_begun(conn, job)
            except Exception:
                logger.exception('Whether job %s was stored is not known yet', job_id)
                continue
            if job is not None or time.monotonic() - since >= UNSURE_SECONDS:
                with self._guard:
                    self._unsure.pop(job_id, None)

    # The supervisor

    def supervise(self) -> None:
        """Runs for as long as the process does."""
        waits = iter((1, 2, 5, 10))
        while not self.recovered:
            try:
                with self._app.app_context():
                    self.take_over()
            except Exception:
                logger.exception('What was running before the start is not known yet')
                time.sleep(next(waits, 30))
        while True:
            time.sleep(SETTLE_SECONDS)
            for check in (self.go_on_with_destroys, self.settle):
                try:
                    with self._app.app_context():
                        check()
                except Exception:
                    logger.exception('The jobs were not checked; trying again')

    def take_over(self) -> None:
        """Say what became of the jobs of the process before this one, and go on
        with its destroys. Raises while that cannot be done; what has been
        decided stays so."""
        with self.engine().connect() as conn:
            rows = conn.execute(select(_JOBS.c.id, _JOBS.c.kind).where(
                _JOBS.c.state == RUNNING, _JOBS.c.runner != RUNNER)
                .order_by(_JOBS.c.created_at)).all()
        for job_id, kind in rows:
            if kind == LAUNCH:
                self._end_dead_launch(job_id)
            else:
                self._resume_destroy(job_id)
        self.go_on_with_destroys()
        self.recovered = True

    def go_on_with_destroys(self) -> None:
        """Have a thread do what is left of the last process's destroys, unless
        one is at it. Raises if no thread can start; they wait for the next call."""
        with self._guard:
            if self._is_resuming or not self._resumed:
                return
            self._is_resuming = True
        try:
            self._app.extensions['lab_job_spawn'](self._run_resumed)
        except Exception:
            self._is_resuming = False
            raise

    def _run_resumed(self):
        # One after the other: nobody is waiting for an answer. Each is taken
        # out right before its work, so if this thread is stopped, the next one
        # finds all that have not begun, and none that may have.
        try:
            while True:
                with self._guard:
                    if not self._resumed:
                        return
                    arguments = self._resumed.pop(next(iter(self._resumed)))
                self._run(*arguments, goes_on=True)
        finally:
            self._is_resuming = False

    def _end_dead_launch(self, job_id):
        with self.engine().begin() as conn:
            job = _read_job(conn, job_id, lock=True)
            if job is None or job.state != RUNNING:
                return
            if job.begun_at is None:
                _store_not_begun(conn, job)
                return
            lines, machines = _lines_of(conn, job_id), json.loads(job.machines)
            now = _elapsed_now(conn, job, lines)
            state, left = _verdict(conn, job)
            if state == DONE:
                _tell_starts(machines)
                _succeed(lines, now)
                _store(conn, job, lines, now, machines=machines, state=DONE,
                       **_end_values(job, now))
                return
            _fail_the_rest(lines, 'restarted', now)
            line = _add(lines, 'recheck', now)
            detail = [job.detail, 'The portal restarted.']
            if state == UNCONFIRMED:
                count = len(conn.execute(select(_CLAIMS.c.vmid).where(
                    _CLAIMS.c.deployment_id == job.launch_key)).all())
                detail.append(f'Machines that are not accounted for: {count}.')
            else:
                line.end(FAILED if left else DONE, now, 'left' if left else None)
            _store(conn, job, lines, now, state=state, reason='restarted',
                   detail=' '.join(filter(None, detail)),
                   **({} if state == UNCONFIRMED else _end_values(job, now)))
        if job.launch_key is not None:
            # The dead launch holds its numbers until the lease runs out, and
            # nobody settles its claims before. The claims protect the numbers.
            coordination.release_lease(VMIDReservation.__table__, job.launch_key)

    def _resume_destroy(self, job_id):
        with self.engine().begin() as conn:
            job = _read_job(conn, job_id, lock=True)
            if job is None or job.state != RUNNING:
                return
            if job.begun_at is None:
                _store_not_begun(conn, job)
                return
            lines = _lines_of(conn, job_id)
            now = _elapsed_now(conn, job, lines)
            progress = Progress(self, job_id, kind=DESTROY, lines=lines,
                                machines=json.loads(job.machines), launch_key=job.launch_key,
                                elapsed=now, detail=job.detail or '')
            work, key = self.destroy_work(job), _key(DESTROY, None, '', job.launch_key)
            # Before the commit, whose answer can get lost: the row may then
            # already say that this process has the job.
            with self._guard:
                self._live[job_id] = progress
                if key is not None:
                    self._busy[key] = job_id
            self._resumed[job_id] = (progress, work, key, ())
            _store(conn, job, lines, now, runner=RUNNER)

    def settle(self) -> None:
        """Look again at the jobs whose end was not known, and say of labs that
        are gone that they are."""
        # Lazy: it takes its words from lab_job_view, which imports this module.
        from . import lab_terminal
        # Nobody reads an older one.
        yesterday = datetime.now() - timedelta(days=1)
        with self.engine().connect() as conn:
            left = select(_STEPS.c.job_id).where(_STEPS.c.reason == 'left')
            rows = conn.execute(select(_JOBS.c.id).where(
                (_JOBS.c.state == UNCONFIRMED)
                | ((_JOBS.c.state == FAILED) & (_JOBS.c.finished_at > yesterday)
                   & _JOBS.c.id.in_(left)))).scalars().all()
        for job_id in rows:
            try:
                with self.engine().begin() as conn:
                    _settle(conn, _read_job(conn, job_id, lock=True))
            except Exception:
                logger.exception('Job %s is not settled yet', job_id)
        lab_terminal.end_those_of_gone_labs(self.engine())


def _settle(conn, job) -> None:
    if job is None or job.state not in (UNCONFIRMED, FAILED):
        return
    lines = _lines_of(conn, job.id)
    now = _elapsed_now(conn, job, lines)
    if job.kind == DESTROY:
        if job.state != UNCONFIRMED:
            return
        state, reason = _end_deleted(conn, job, lines, now, job.reason)
        if state == UNCONFIRMED:
            _store(conn, job, lines, now)
            return
        if state == DONE:
            _succeed(lines, now)
        _store(conn, job, lines, now, state=state, reason=reason, **_end_values(job, now))
        return
    state, left = _verdict(conn, job)
    if state == UNCONFIRMED:
        return
    if state == DONE:
        machines = json.loads(job.machines)
        _tell_starts(machines)
        _succeed(lines, now)
        _store(conn, job, lines, now, machines=machines, state=DONE, reason=None,
               **_end_values(job, now))
        return
    reason = 'error' if job.reason == 'not_recorded' else job.reason
    for line in lines:
        if line.reason == 'not_recorded':
            line.reason = reason
    _tell_what_is_left(lines, left, now)
    _store(conn, job, lines, now, state=FAILED, reason=reason,
           **(_end_values(job, now) if job.state == UNCONFIRMED else {}))


def close_cleared(conn, deployment_id: str) -> None:
    """In the transaction that drops the claims of a launch, because staff have
    looked: end its job."""
    for job in conn.execute(select(_JOBS).where(
            _JOBS.c.launch_key == deployment_id, _JOBS.c.kind == LAUNCH,
            _JOBS.c.state == UNCONFIRMED)).all():
        lines = _lines_of(conn, job.id)
        now = _elapsed_now(conn, job, lines)
        _fail_the_rest(lines, 'cleared', now)
        _store(conn, job, lines, now, state=FAILED, reason='cleared',
               **_end_values(job, now))


def forget_old() -> int:
    """Delete the jobs that ended more than KEEP_DAYS ago, and what people read
    about labs that have been gone for so long. What still runs or is not
    confirmed stays."""
    # Lazy: it takes its words from lab_job_view, which imports this module.
    from . import lab_terminal
    before = datetime.now() - timedelta(days=KEEP_DAYS)
    lab_terminal.forget_ended(before)
    old = select(_JOBS.c.id).where(_JOBS.c.state.in_((DONE, FAILED)),
                                   _JOBS.c.finished_at < before)
    with db.engine.begin() as conn:
        numbers = conn.execute(old).scalars().all()
        if numbers:
            conn.execute(delete(_STEPS).where(_STEPS.c.job_id.in_(numbers)))
            conn.execute(delete(_JOBS).where(_JOBS.c.id.in_(numbers)))
    return len(numbers)


# ---- The app -----------------------------------------------------------------

def init_app(app, *, testing: bool) -> None:
    """With `testing` the work is done before start() returns, and there is
    nothing to recover."""
    def spawn(target):
        threading.Thread(target=target, name='lab-job', daemon=True).start()

    app.extensions['lab_jobs'] = jobs = LabJobs(app)
    app.extensions['lab_job_spawn'] = (lambda target: target()) if testing else spawn
    jobs.recovered = testing


def jobs_of_app() -> LabJobs:
    return current_app.extensions['lab_jobs']


def start_supervisor(app) -> None:
    """Call it once, in the process that runs the background tasks."""
    jobs = app.extensions['lab_jobs']
    for name, target in (('lab-job-writer', jobs.keep_writing),
                         ('lab-job-supervisor', jobs.supervise)):
        threading.Thread(target=target, name=name, daemon=True).start()


def lab_change(view):
    """For every request that changes a lab: refused until it is known what the
    last process was working on, or two could work on the same lab."""
    @wraps(view)
    def checked(*args, **kwargs):
        if not jobs_of_app().recovered:
            return jsonify({'success': False, 'error': JUST_STARTED}), 503
        return view(*args, **kwargs)
    return checked
