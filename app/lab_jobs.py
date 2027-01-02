"""Launches and destroys that the portal carries out after it has answered.

A request stores a job and hands the work to a thread. The thread says what it
does through a Progress, and the pages read the job from the database, so a
reload, a second device, a lost connection and a restart are all the same case.

A job is a display. What may exist at a provider is known from LaunchClaim and
VMRecord, and how a job ended is read from them too, never from its last step.

- One job at a time per owner of a launch and per launch that is destroyed, and
  MAX_JOBS altogether.
- Steps are kept in memory and written through an engine of their own, so a
  database that hangs holds up neither a launch nor the connections that
  requests use. Whatever could not be written is written later.
- A thread that ends gives back its locks first. Storing how it ended is the
  supervisor's business if the database is away.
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
from typing import Callable, Iterable, List, Mapping, Optional, Sequence, Tuple
from uuid import uuid4

from flask import current_app, jsonify
from sqlalchemy import create_engine, delete, insert, select, update
from sqlalchemy.exc import IntegrityError

from . import coordination, lab_order
from .backends.base import (
    BACKEND_PROXMOX, AdmissionRefused, CapacityExhausted, InventoryUnavailable,
    PlacementUndecided, is_unreachable,
)
from .backends.template_spec import machine_name
from .lab_readiness import StartOrderFailed
from .lab_topology import common_networks, networks_of
from .models import LabJob, LabJobStep, LaunchClaim, VMIDReservation, VMRecord, db

logger = logging.getLogger(__name__)

# The process that works on a job. After a restart it is another one.
RUNNER = uuid4().hex
# A whole class that launches at the same moment fits. How many machines are
# created at once is decided by admission and the clone limits, as ever.
MAX_JOBS = 100

LAUNCH, DESTROY = 'launch', 'destroy'
RUNNING, DONE, FAILED, UNCONFIRMED = 'running', 'done', 'failed', 'unconfirmed'
WAITING, SKIPPED = 'waiting', 'skipped'  # states of a step only

# Why a job or a step failed: the code that is stored, and the sentence that
# people read.
REASONS = {
    'no_place': 'all lab capacity is in use right now',
    'undecided': 'the portal could not work out in time whether there is room; try again',
    'needs_staff': 'staff have to fix a problem first; they have been told',
    'unreachable': 'no answer from the server it runs on',
    'not_started': 'it did not start',
    'not_ready': 'it did not become ready in time',
    'name_taken': 'another lab already uses the same machine names',
    'address_taken': 'another lab on your network uses the same address',
    'old_lab_back': ('your old lab can be reached again, so it was kept and no new one was '
                     'started'),
    'restarted': 'the portal restarted',
    'not_begun': 'the portal could not start this; nothing was changed',
    'not_recorded': ('the lab was created, but the portal does not know yet whether it was '
                     'saved'),
    'cleared': 'staff checked this launch and closed it',
    'left': 'could not be removed yet; the portal keeps trying',
    'later': 'still in use or not answering; the portal removes it later',
    'not_ours': ('the machine there is not the one that was launched, so it was left alone'),
    'error': 'an error the portal did not expect',
}

# The pool for steps, ends and recovery
LAB_JOB_CONNECTIONS = 3

# How long a job of this process may have no thread before it counts as one
# that never began: its insert was stored, but the answer got lost.
NOT_BEGUN_SECONDS = 60
# After a write that failed, steps wait this long for the next one.
RETRY_SECONDS = 5
SETTLE_SECONDS = 30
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
        """`backend` None: the place is not decided. `common` is there for a lab
        with a deploy_order only: the networks that do not tell the place."""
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
                machine['common'] = list(common) if common else None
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
            for wave in sorted(set(waves.values())):
                members = [name for name in names if waves[name] == wave]
                steps += [Step('start', name) for name in members]
                steps += [Step('ready', name) for name in members if name in waited_for]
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
    if isinstance(error, InventoryUnavailable) or is_unreachable(error):
        return 'unreachable'
    return 'needs_staff' if isinstance(error, AdmissionRefused) else 'error'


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


def _fail_the_rest(lines: List[_Line], reason: str, now: float) -> None:
    for line in lines:
        if line.state == RUNNING:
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

    def fail(self, code: str, host: Optional[str] = None, reason: str = 'error') -> None:
        pass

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
    deployment() and stage_recorded() raise; whatever else goes wrong here must
    not fail a launch."""

    def __init__(self, jobs: 'LabJobs', job_id: str, *, kind: str, created_at: datetime,
                 lines: List[_Line], machines: List[dict], plan: Optional[LaunchPlan] = None,
                 launch_key: Optional[str] = None, elapsed: float = 0.0, detail: str = ''):
        self.job_id, self.kind, self.created_at = job_id, kind, created_at
        self.launch_key = launch_key
        self._jobs, self._plan = jobs, plan
        self._began = time.monotonic() - elapsed
        self._lock = threading.Lock()
        self._lines, self._machines = lines, machines
        self._detail = [detail] if detail else []
        self._ended: Optional[Ended] = None
        self._ended_after = 0.0
        # One writer at a time; a change that comes meanwhile sends it round
        # once more, so nobody waits for somebody else's write.
        self._is_writing = self._has_changed = False
        self._next_try = 0.0
        self.is_stored = False

    def now(self) -> float:
        """Seconds since the job began. Not from the clock, which can change."""
        return round(time.monotonic() - self._began, 1)

    # What the work calls

    def plan_for(self, backend):
        def change(now):
            begun = [line for line in self._lines if line.state != WAITING]
            first = 10 + max((line.position // 10 * 10 for line in begun), default=0)
            known = {(line.code, line.host) for line in begun}
            self._lines = begun + _numbered(
                [step for step in self._plan.steps(backend)
                 if (step.code, step.host) not in known], first)
            self._machines = self._plan.machines(None if self._plan.has_order else backend)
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

    def fail(self, code, host=None, reason='error'):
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
        self._change(lambda now: self._detail.append(text))

    def deployment(self, deployment_id, backend):
        with self._lock:
            if self._plan is not None:
                known = {machine['name']: machine['state'] for machine in self._machines}
                self._machines = [{**machine, 'state': known.get(machine['name'], WAITING)}
                                  for machine in self._plan.machines(backend)]
            values = {'launch_key': deployment_id, 'backend': backend,
                      'machines': json.dumps(self._machines)}
        for attempt in (1, 2):
            try:
                with self._jobs.engine().begin() as conn:
                    stored = conn.execute(update(_JOBS).where(
                        _JOBS.c.id == self.job_id, _JOBS.c.state == RUNNING).values(**values))
                if stored.rowcount == 1:
                    self.launch_key = deployment_id
                    return
                break  # The account or the group is gone, and the job with it.
            except Exception:
                logger.exception('Job %s: attempt %d to store its launch failed',
                                 self.job_id, attempt)
        raise NotStored('the launch could not be noted in the database, so nothing was sent')

    def stage_recorded(self, session):
        session.execute(update(_JOBS).where(_JOBS.c.id == self.job_id)
                        .values(recorded_at=datetime.now()))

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
        self.write()

    def close(self, ended: Ended) -> None:
        """The work is over. Keeps how it ended until write() has stored it."""
        with self._lock:
            self._ended, self._ended_after = ended, self.now()
            self._has_changed = True
            self._next_try = 0.0

    def write(self, *, now: bool = False) -> None:
        """Store what has changed. Never raises. `now` also when the last write
        failed a moment ago."""
        with self._lock:
            if self._is_writing or not self._has_changed or (
                    not now and time.monotonic() < self._next_try):
                return
            self._is_writing = True
        try:
            while True:
                with self._lock:
                    if not self._has_changed:
                        self._is_writing = False
                        return
                    self._has_changed = False
                    lines, machines = copy.deepcopy((self._lines, self._machines))
                    ended, detail = self._ended, '\n'.join(self._detail)
                with self._jobs.engine().begin() as conn:
                    if ended is None:
                        job = _read_job(conn, self.job_id)
                        if job is not None:
                            _store(conn, job, lines, machines=machines, detail=detail or None)
                    else:
                        job = _read_job(conn, self.job_id, lock=True)
                        if job is not None:
                            _store_end(conn, job, lines, machines, ended, detail,
                                       self._ended_after)
                self.is_stored = ended is not None
        except Exception:
            logger.exception('Job %s: its steps could not be stored now', self.job_id)
            with self._lock:
                self._has_changed, self._is_writing = True, False
                self._next_try = time.monotonic() + RETRY_SECONDS


# ---- Jobs in the database ----------------------------------------------------

def _read_job(conn, job_id, *, lock=False):
    """The row of a job, or None when it went with its account or group. With
    `lock`, a commit that is still marking this job as recorded is waited for."""
    if conn.dialect.name == 'sqlite':
        # No row locks there: a write first, so that a later one cannot fail.
        conn.execute(update(_JOBS).where(_JOBS.c.id == job_id).values(id=_JOBS.c.id))
    query = select(_JOBS).where(_JOBS.c.id == job_id)
    return conn.execute(query.with_for_update() if lock else query).first()


def _store(conn, job, lines: List[_Line], *, machines=None, **values) -> None:
    """Make the steps in the database those in `lines`. Rows are compared by
    their position and changed in place, whatever an earlier write left."""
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
    values = {name: value for name, value in values.items() if getattr(job, name) != value}
    if values:
        conn.execute(update(_JOBS).where(_JOBS.c.id == job.id).values(**values))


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


def _machines_left(conn, job) -> bool:
    """Whether a machine that a destroy was for still has its record."""
    numbers = [machine['record_id'] for machine in json.loads(job.machines)]
    return conn.execute(select(_RECORDS.c.id).where(
        _RECORDS.c.id.in_(numbers), _RECORDS.c.destroyed.is_(False))).first() is not None


def _finish(job, seconds: float) -> datetime:
    return job.created_at + timedelta(seconds=seconds)


def _succeed(lines: List[_Line], now: float) -> None:
    """Also for a step that seemed to fail: the answer to a commit got lost, or a
    machine went later than its destroy could wait."""
    for line in lines:
        if line.state in (RUNNING, FAILED):
            line.end(DONE, now)
        elif line.state == WAITING:
            line.state = SKIPPED


def _store_end(conn, job, lines, machines, ended: Ended, detail, now) -> None:
    """Store how a job ended, as far as that is known."""
    state, reason = ended.state, ended.reason
    values = {}
    if job.kind == LAUNCH and ended.launch is not None:
        # The lab was there already, recorded by the launch that made it.
        state, values = DONE, {'launch_key': ended.launch, 'recorded_at': datetime.now()}
    elif job.kind == LAUNCH:
        state, _left = _verdict(conn, job)
    elif state == DONE and _machines_left(conn, job):
        state = UNCONFIRMED
    if state == DONE:
        reason = None
        if job.kind == LAUNCH and ended.launch is None:
            _tell_starts(machines)
        _succeed(lines, now)
    else:
        reason = reason or 'error'
        if state == FAILED and reason == 'not_recorded':
            reason = 'error'  # It is known by now: it was not.
        _fail_the_rest(lines, reason, now)
    _store(conn, job, lines, machines=machines if job.kind == LAUNCH else None,
           state=state, reason=reason, finished_at=_finish(job, now),
           detail='\n'.join(part for part in (detail, ended.detail) if part) or None, **values)


def _tell_starts(machines):
    """The lab is recorded, so each of its machines was at least told to start."""
    for machine in machines:
        if machine['state'] in (WAITING, 'starting'):
            machine['state'] = 'start_requested'


def _elapsed(job) -> float:
    return max(0.0, round((datetime.now() - job.created_at).total_seconds(), 1))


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
    return (job.lab_name == lab_name and job.choice == choice
            and (choice != 'group' or job.owner_name == group_slug))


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
        self._resumed = {}
        # False until the supervisor has looked at what the last process left.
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
            # Perhaps it was stored. The supervisor ends such a row.
            logger.exception('A %s of %r could not be stored', job.kind, job.lab_name)
            self._forget(job_id, job.key)
            if isinstance(error, IntegrityError):
                # The same request at the same moment was faster.
                _refuse_same_request(job)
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
        created_at = datetime.now()
        lines = _numbered(job.steps)
        lines[0].begin(0.0)
        progress = Progress(self, job_id, kind=job.kind, created_at=created_at, lines=lines,
                            machines=copy.deepcopy(job.machines), plan=job.plan,
                            launch_key=job.launch_key)
        with db.engine.begin() as conn:
            if job.kind == DESTROY and job.launch_key is not None:
                # This one takes the place of a try that nobody could confirm.
                # Looked for first: on MySQL an UPDATE that finds no row locks
                # the gap, and two of them would deadlock on their inserts.
                for before in conn.execute(select(_JOBS.c.id).where(
                        _JOBS.c.launch_key == job.launch_key, _JOBS.c.kind == DESTROY,
                        _JOBS.c.state == UNCONFIRMED)).scalars().all():
                    conn.execute(update(_JOBS).where(_JOBS.c.id == before).values(
                        state=FAILED, dismissed_at=created_at))
            conn.execute(insert(_JOBS).values(
                id=job_id, kind=job.kind, state=RUNNING, lab_name=job.lab_name,
                launch_key=job.launch_key, backend=job.backend, created_by_user_id=job.user_id,
                owner_group_id=job.owner_group_id, owner_name=job.owner_name,
                staff_only=job.staff_only, policy=job.policy, machines=json.dumps(job.machines),
                choice=job.choice, runner=RUNNER, created_at=created_at,
                request_key=job.request_key))
            conn.execute(insert(_STEPS), [{'job_id': job_id, **line.values()} for line in lines])
        return progress

    def _run(self, progress, work, key, release):
        ended = Ended(FAILED, 'error')
        try:
            # A context and so a database session of its own.
            with self._app.app_context():
                ended = work(progress)
        except Exception as error:
            logger.exception('Job %s failed', progress.job_id)
            ended = Ended(FAILED, classify(error), detail=str(error))
        finally:
            progress.close(ended)
            for give_back in release:
                try:
                    give_back()
                except Exception:
                    logger.exception('Job %s could not give back a lock', progress.job_id)
            self._forget(progress.job_id, key)
        with self._app.app_context():
            self._store_end_of(progress)

    def _forget(self, job_id, key):
        with self._guard:
            self._running.discard(job_id)
            if key is not None and self._busy.get(key) == job_id:
                del self._busy[key]

    def _store_end_of(self, progress):
        progress.write(now=True)
        if progress.is_stored:
            with self._guard:
                self._live.pop(progress.job_id, None)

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
        settled_at = time.monotonic()
        while True:
            time.sleep(RETRY_SECONDS)
            try:
                with self._app.app_context():
                    self.write_changes()
                    if time.monotonic() - settled_at >= SETTLE_SECONDS:
                        settled_at = time.monotonic()
                        self.settle()
            except Exception:
                logger.exception('The jobs were not checked; trying again')

    def take_over(self) -> None:
        """Say what became of the jobs of the process before this one, and go on
        with its destroys. Raises while that cannot be decided; what has been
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
        self.recovered = True
        resumed, self._resumed = list(self._resumed.values()), {}
        if resumed:
            # One after the other: nobody is waiting for an answer.
            self._app.extensions['lab_job_spawn'](
                lambda: [self._run(*arguments) for arguments in resumed])

    def _end_dead_launch(self, job_id):
        with self.engine().begin() as conn:
            job = _read_job(conn, job_id, lock=True)
            if job is None or job.state != RUNNING:
                return
            now, lines = _elapsed(job), _lines_of(conn, job_id)
            machines = json.loads(job.machines)
            state, left = _verdict(conn, job)
            if state == DONE:
                _tell_starts(machines)
                _succeed(lines, now)
                _store(conn, job, lines, machines=machines, state=DONE,
                       finished_at=_finish(job, now))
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
            _store(conn, job, lines, state=state, reason='restarted',
                   detail=' '.join(filter(None, detail)),
                   finished_at=None if state == UNCONFIRMED else _finish(job, now))
        if job.launch_key is not None:
            # The dead launch holds its numbers until the lease runs out, and
            # nobody settles its claims before. The claims protect the numbers.
            coordination.release_lease(VMIDReservation.__table__, job.launch_key)

    def _resume_destroy(self, job_id):
        with self.engine().begin() as conn:
            job = _read_job(conn, job_id, lock=True)
            if job is None or job.state != RUNNING:
                return
            progress = Progress(self, job_id, kind=DESTROY, created_at=job.created_at,
                                lines=_lines_of(conn, job_id), machines=json.loads(job.machines),
                                launch_key=job.launch_key, elapsed=_elapsed(job),
                                detail=job.detail or '')
            work, key = self.destroy_work(job), _key(DESTROY, None, '', job.launch_key)
            # Before the commit, whose answer can get lost: the row may then
            # already say that this process has the job.
            with self._guard:
                self._live[job_id] = progress
                if key is not None:
                    self._busy[key] = job_id
            self._resumed[job_id] = (progress, work, key, ())
            _store(conn, job, _lines_of(conn, job_id), runner=RUNNER)

    def write_changes(self) -> None:
        """Store what the database has not taken yet."""
        with self._guard:
            waiting = list(self._live.values())
        for progress in waiting:
            self._store_end_of(progress)

    def settle(self) -> None:
        """Look again at the jobs whose end was not known, and end those that
        never began."""
        with self._guard:
            # Also those whose insert takes its time.
            live = self._running | set(self._live)
        long_ago = datetime.now() - timedelta(seconds=NOT_BEGUN_SECONDS)
        # Nobody reads an older one.
        yesterday = datetime.now() - timedelta(days=1)
        with self.engine().connect() as conn:
            left = select(_STEPS.c.job_id).where(_STEPS.c.reason == 'left')
            rows = conn.execute(select(_JOBS.c.id).where(
                (_JOBS.c.state == UNCONFIRMED)
                | ((_JOBS.c.state == FAILED) & (_JOBS.c.finished_at > yesterday)
                   & _JOBS.c.dismissed_at.is_(None) & _JOBS.c.id.in_(left))
                | ((_JOBS.c.state == RUNNING) & (_JOBS.c.runner == RUNNER)
                   & (_JOBS.c.created_at < long_ago)))).scalars().all()
        for job_id in rows:
            if job_id not in live:
                try:
                    with self.engine().begin() as conn:
                        _settle(conn, _read_job(conn, job_id, lock=True))
                except Exception:
                    logger.exception('Job %s is not settled yet', job_id)


def _settle(conn, job) -> None:
    if job is None or job.state == DONE:
        return
    now, lines = _elapsed(job), _lines_of(conn, job.id)
    if job.state == RUNNING:
        for line in lines:
            line.state, line.began_after = SKIPPED, None
        _store(conn, job, lines, state=FAILED, reason='not_begun', finished_at=_finish(job, now))
        return
    if job.kind == DESTROY:
        if not _machines_left(conn, job):
            _succeed(lines, now)
            _store(conn, job, lines, state=DONE, reason=None, finished_at=_finish(job, now))
        return
    state, left = _verdict(conn, job)
    if state == UNCONFIRMED:
        return
    if state == DONE:
        machines = json.loads(job.machines)
        _tell_starts(machines)
        _succeed(lines, now)
        _store(conn, job, lines, machines=machines, state=DONE, reason=None,
               finished_at=_finish(job, now))
        return
    reason = 'error' if job.reason == 'not_recorded' else job.reason
    for line in lines:
        if line.code in ('cleanup', 'recheck'):
            line.end(FAILED if left else DONE, now, 'left' if left else None)
        elif line.reason == 'not_recorded':
            line.reason = reason
    finished_at = _finish(job, now) if job.state == UNCONFIRMED else job.finished_at
    _store(conn, job, lines, state=FAILED, reason=reason, finished_at=finished_at)


def close_cleared(conn, deployment_id: str) -> None:
    """In the transaction that drops the claims of a launch, because staff have
    looked: end its job."""
    for job in conn.execute(select(_JOBS).where(
            _JOBS.c.launch_key == deployment_id, _JOBS.c.kind == LAUNCH,
            _JOBS.c.state == UNCONFIRMED)).all():
        now, lines = _elapsed(job), _lines_of(conn, job.id)
        _fail_the_rest(lines, 'cleared', now)
        _store(conn, job, lines, state=FAILED, reason='cleared', finished_at=_finish(job, now))


def forget_old() -> int:
    """Delete the jobs that ended more than KEEP_DAYS ago. What still runs or is
    not confirmed stays."""
    old = select(_JOBS.c.id).where(_JOBS.c.state.in_((DONE, FAILED)),
                                   _JOBS.c.finished_at < datetime.now() - timedelta(days=KEEP_DAYS))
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
    threading.Thread(target=app.extensions['lab_jobs'].supervise, name='lab-job-supervisor',
                     daemon=True).start()


def lab_change(view):
    """For every request that changes a lab: refused until it is known what the
    last process was working on, or two could work on the same lab."""
    @wraps(view)
    def checked(*args, **kwargs):
        if not jobs_of_app().recovered:
            return jsonify({'success': False, 'error': JUST_STARTED}), 503
        return view(*args, **kwargs)
    return checked
