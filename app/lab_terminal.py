"""What people read about one lab, as the text of a terminal.

Everything that somebody does with a lab writes into the same box: the launch,
each extension and the destroy. So do the facts that come in between, such as
the address of a machine.

- A line is stored as the text that people read, and never changes, moves or
  goes before its box does. What turns out later is one more line.
- Everybody who adds a line locks the row of the box first and numbers the line
  there. So lines become visible in the order of their numbers, and what a page
  has read is always the beginning of what it reads next.
- A step gets a line when it begins only if it takes TELL_AFTER_SECONDS. That is
  decided from the times of the step, so the text is the same whoever watches.
- Lines are written in the transaction that stores what they tell.
- Where students read something else than staff, each has lines of their own.
  Students never read where a lab with a deploy_order runs, a masked address, or
  that somebody of staff is destroying their lab: only that it was removed.

A lab that was launched before there were terminals gets its box with the first
thing that somebody does with it, and has none until then.

The order of locks: the row of a job, then that of the box.
"""

import functools
import json
import logging
from collections import Counter
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from sqlalchemy import and_, bindparam, delete, exists, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from .lab_job_view import (
    REASONS, destroy_message, is_mine, is_shown, launch_message, moments, reason_everywhere,
    same_in_every_place, step_text)
from .lab_jobs import (
    DESTROY, DONE, FAILED, LAUNCH, RUNNING, SKIPPED, TELL_AFTER_SECONDS, UNCONFIRMED, UNKNOWN)
from .models import (
    LabJob, LabTerminal, LabTerminalHide, LabTerminalLine, StudentGroup, User, VMRecord, _iso_local,
    db, launch_key)

logger = logging.getLogger(__name__)

_BOXES = LabTerminal.__table__
_LINES = LabTerminalLine.__table__
_HIDES = LabTerminalHide.__table__
_JOBS = LabJob.__table__
_RECORDS = VMRecord.__table__

STAFF, STUDENTS = 'staff', 'students'
# The steps of a job, when they are done
DONE_STEPS = {
    'check': 'checked the lab',
    'clear': 'removed what an earlier try left',
    'reserve': 'reserved a place for {machines}',
    'network': 'prepared the network',
    'create': 'created {host} and told it to start',
    'create_all': 'created {machines}',
    'start': 'started {host}',
    'ready': '{host} answers',
    'record': 'saved the lab and started its clock',
    'cleanup': 'removed what was created',
    'recheck': 'found out what was created',
    'delete': 'deleted {host}',
    'release': 'removed the network',
}
# After these, nobody knows what the server did.
_UNCLEAR = ('unreachable', 'restarted', 'not_known', 'not_recorded')


class Line(NamedTuple):
    kind: str
    text: str
    after: float
    step: str
    audience: Optional[str] = None
    until: Optional[datetime] = None
    user_id: Optional[int] = None


# ---- Writing -----------------------------------------------------------------

def _append(conn, terminal_id, action_at: datetime, lines: Sequence[Line], *, job_id=None) -> None:
    """Add `lines`, which belong to what began at `action_at`. Does nothing if the
    box went with its account or its group."""
    number = _lock(conn, terminal_id)
    if number is None or not lines:
        return
    conn.execute(insert(_LINES), [
        {'terminal_id': terminal_id, 'n': n, 'action_at': action_at, 'job_id': job_id,
         **line._asdict()} for n, line in enumerate(lines, start=number + 1)])
    conn.execute(update(_BOXES).where(_BOXES.c.id == terminal_id)
                 .values(line_count=number + len(lines)))


def _lock(conn, terminal_id) -> Optional[int]:
    """Lock the row of the box. Returns how many lines it has, None without it."""
    if conn.dialect.name == 'sqlite':
        # No row locks there: a write first, so that a later one cannot fail.
        conn.execute(update(_BOXES).where(_BOXES.c.id == terminal_id).values(id=_BOXES.c.id))
    return conn.execute(select(_BOXES.c.line_count).where(
        _BOXES.c.id == terminal_id).with_for_update()).scalar()


def _second(moment: datetime) -> datetime:
    # MySQL would round it, perhaps up, and lines would seem to come from the future.
    return moment.replace(microsecond=0)


def _records_of(key: str):
    """The live records of one launch, as a condition."""
    number = key.removeprefix('record-')
    of_key = _RECORDS.c.deployment_id == key
    if number != key and number.isascii() and number.isdigit() and len(number) < 10:
        of_key = and_(_RECORDS.c.id == int(number), _RECORDS.c.deployment_id.is_(None))
    return and_(of_key, _RECORDS.c.destroyed.is_(False))


def until(conn, key: Optional[str]) -> Optional[datetime]:
    """When the lab ends that runs as launch `key`: with the first of its machines."""
    return key and conn.execute(
        select(func.min(_RECORDS.c.expires_at)).where(_records_of(key))).scalar()


def _has_records(conn, key: str) -> bool:
    return conn.execute(select(_RECORDS.c.id).where(_records_of(key)).limit(1)).first() is not None


def _box_of(conn, key: str, **values) -> str:
    """The box of the lab that runs as launch `key`; made of `values` if there is
    none yet."""
    known = conn.execute(select(_BOXES.c.id).where(_BOXES.c.launch_key == key)).scalar()
    if known is not None:
        return known
    try:
        with conn.begin_nested():
            conn.execute(insert(_BOXES).values(id=key, launch_key=key, **values))
    except IntegrityError:
        # Another request was faster. If it was the account that is gone, so is
        # the box, and nothing is written.
        logger.info('The terminal of launch %s is there already', key)
    return key


def _running_lab(conn, job):
    """The record of the lab that a launch will find: of the same owner and name,
    and not on its way out."""
    return conn.execute(select(
        _RECORDS.c.id, _RECORDS.c.deployment_id, _RECORDS.c.created_by_user_id,
        _RECORDS.c.created_at).where(
        _RECORDS.c.student_name == job.owner_name,
        _RECORDS.c.owner_group_id.is_not_distinct_from(job.owner_group_id),
        _RECORDS.c.staff_managed == job.staff_only,
        _RECORDS.c.template_name.startswith(f'{job.lab_name}/', autoescape=True),
        _RECORDS.c.destroyed.is_(False), _RECORDS.c.replaced_at.is_(None),
        _RECORDS.c.koth_game_id.is_(None)).order_by(_RECORDS.c.id.desc()).limit(1)).first()


def begin_job(conn, job_id: str, job, now: datetime) -> str:
    """In the transaction that stores a new job (lab_jobs.NewJob): write what was
    asked for, and return the id of the box it is in."""
    owner = {'lab_name': job.lab_name, 'owner_group_id': job.owner_group_id,
             'owner_name': job.owner_name, 'staff_only': job.staff_only}
    there = (_running_lab(conn, job) if job.kind == LAUNCH and not job.is_replacement else None)
    if there is not None:
        terminal_id = _box_of(conn, launch_key(there), created_at=there.created_at,
                              created_by_user_id=there.created_by_user_id, **owner)
    elif job.kind == DESTROY and job.launch_key is not None:
        terminal_id = _box_of(conn, job.launch_key, created_at=now,
                              created_by_user_id=job.lab_user_id, **owner)
    else:
        terminal_id = job_id
        conn.execute(insert(_BOXES).values(
            id=job_id, created_by_user_id=job.user_id, created_at=now, **owner))
    conn.execute(update(_BOXES).where(
        _BOXES.c.id == terminal_id, _BOXES.c.ended_at.is_not(None)).values(ended_at=None))
    # With a lock, which also sees what was committed since this transaction began.
    box = conn.execute(
        select(_BOXES).where(_BOXES.c.id == terminal_id).with_for_update()).first()
    if box is not None:
        _append(conn, terminal_id, _second(now), [Line(
            'prompt', f'{job.kind} {job.lab_name}', 0.0, 'prompt', user_id=job.user_id,
            audience=None if _is_for_students(box, job.owner_group_id, job.user_id) else STAFF)],
            job_id=job_id)
    return terminal_id


def now_about(session, job_id: str, key: Optional[str]) -> None:
    """In the transaction that commits the records of a launch: its box is that of
    the lab `key` from now on."""
    if key is None:
        return
    terminal_id = session.execute(
        select(_JOBS.c.terminal_id).where(_JOBS.c.id == job_id)).scalar()
    session.execute(update(_BOXES).where(_BOXES.c.id == terminal_id).values(launch_key=key))


def _is_for_students(box, owner_group_id, user_id) -> bool:
    """Whether the people whose lab it is see a job of this owner and starter: as
    in lab_job_view.is_mine()."""
    return owner_group_id is not None or user_id == box.created_by_user_id


def tell_job(conn, job, now: float) -> None:
    """Write what is new about `job`, a row of lab_jobs with its `steps`, in the
    transaction that stores it. `now`: how long it has run."""
    machines = json.loads(job.machines)
    told = {}
    for row in conn.execute(select(
            _LINES.c.step, _LINES.c.audience, _LINES.c.text, _LINES.c.action_at).where(
            _LINES.c.terminal_id == job.terminal_id, _LINES.c.job_id == job.id)
            .order_by(_LINES.c.n)):
        told[row.audience, row.step] = row.text
        action_at = row.action_at
    if not told:
        return  # The box is gone.
    # As the prompt, which was written for the same people.
    is_for_students = (None, 'prompt') in told
    ends_at = (until(conn, job.launch_key)
               if job.state == DONE and job.kind == LAUNCH else None)
    if is_for_students and any('told' in machine for machine in machines):
        steps, students_machines = same_in_every_place(job, machines)
        views = [(STAFF, job, machines), (STUDENTS, SimpleNamespace(
            **{**vars(job), 'steps': steps, 'reason': reason_everywhere(job.reason)}),
            students_machines)]
    else:
        views = [(None if is_for_students else STAFF, job, machines)]
    events = [event for view in views for event in _events(*view, now, ends_at, told)]
    if events:
        # As somebody who watches all the time would have been told.
        events.sort(key=lambda event: event[0])
        _append(conn, job.terminal_id, action_at, [line for _when, line in events], job_id=job.id)
    if job.state in (DONE, FAILED):
        _end_if_over(conn, job)


def _events(audience, job, machines, now, ends_at, told) -> Iterable[Tuple[tuple, Line]]:
    """(when it is told, line) of everything that `audience` has not read yet."""
    is_over, numbers = job.state != RUNNING, Counter()
    for position, step in enumerate(job.steps):
        numbers[step.code, step.host] += 1
        name = f"{step.code}:{step.host or ''}:{numbers[step.code, step.host]}"
        text = told.get((audience, name))
        began, ended = step.began_after, step.ended_after
        if began is None or step.state == SKIPPED:
            if text is not None and is_over and step.state == SKIPPED:
                # One of its parts never began, because something else failed.
                said = f'{step_text(step, machines)}: not finished'
                if said != text:
                    yield (now, 1, position), Line('fail', said, now, name, audience)
            continue
        lasted = (now if step.state == RUNNING or ended is None else ended) - began
        if text is None and (lasted >= TELL_AFTER_SECONDS or (is_over and step.state == RUNNING)):
            yield (began + min(lasted, TELL_AFTER_SECONDS), 0, position), Line(
                'begin', step_text(step, machines), began, name, audience)
        if step.state != RUNNING:
            kind, said = _outcome(step, machines)
            if said != text:
                yield (ended, 1, position), Line(kind, said, ended, name, audience)
    if is_over:
        kind, said = _how_it_ended(job)
        if said != told.get((audience, 'end')):
            yield (now, 2, 0), Line(kind, said, now, 'end', audience, ends_at)


def _outcome(step, machines) -> Tuple[str, str]:
    """(kind, text) of a step that has ended."""
    if step.state == DONE and step.reason is None:
        return 'ok', step_text(step, machines, DONE_STEPS)
    kind = ('note' if step.state == DONE
            else 'unclear' if step.state == UNKNOWN or step.reason in _UNCLEAR else 'fail')
    return kind, f"{step_text(step, machines)}: {REASONS.get(step.reason, REASONS['error'])}"


def _how_it_ended(job) -> Tuple[str, str]:
    """(kind, text) of the last line of a job."""
    lab = job.lab_name
    if job.state == DONE:
        if job.kind == LAUNCH:
            return 'ok', f'{lab} runs'
        are_several = job.launch_key is None and len(job.steps) > 1
        return 'ok', f"{lab} {'are' if are_several else 'is'} gone"
    return 'fail' if job.state == FAILED else 'unclear', (
        launch_message(job, job.reason, job.steps, True) if job.kind == LAUNCH
        else destroy_message(job))


def extend(session, record, lab: str, user_id: int, minutes: int) -> None:
    """In the transaction that gives `lab` more time. `record`: one of its machines."""
    session.flush()
    conn, key, now = session.connection(), launch_key(record), datetime.now()
    terminal_id = _box_of(
        conn, key, lab_name=lab,
        owner_name=record.student_name, owner_group_id=record.owner_group_id,
        created_by_user_id=record.created_by_user_id, created_at=record.created_at,
        staff_only=record.staff_managed)
    _append(conn, terminal_id, _second(now), [
        Line('prompt', f'extend {lab}', 0.0, 'prompt', user_id=user_id),
        Line('ok', f'extended by {_duration(minutes)}, runs', 0.0, 'end',
             until=until(conn, key))])


def _duration(minutes: int) -> str:
    number, unit = (minutes // 60, 'hour') if minutes % 60 == 0 else (minutes, 'minute')
    return f'{number} {unit}' if number == 1 else f'{number} {unit}s'


def _last_action(conn, terminal_id) -> Optional[datetime]:
    """When the last thing was asked for that everybody reads about, None if there
    is no such thing. What comes later by itself counts from there: with the time
    since another one, students would learn of it."""
    return conn.execute(select(_LINES.c.action_at).where(
        _LINES.c.terminal_id == terminal_id, _LINES.c.audience.is_distinct_from(STAFF))
        .order_by(_LINES.c.n.desc()).limit(1)).scalar()


def boxes_of(keys: Iterable[str]) -> Dict[str, str]:
    """{launch key: id of its box}"""
    return dict(db.session.execute(select(_BOXES.c.launch_key, _BOXES.c.id).where(
        _BOXES.c.launch_key.in_(list(keys)))).all())


def tell_addresses(found: Mapping[str, Sequence[Tuple[int, Optional[str], str]]]) -> None:
    """Write the addresses that are new. `found`: by box, (record id, audience,
    text) of each machine that has one now. Never fails: a list of labs must not."""
    if not found:
        return
    try:
        known = _told_addresses(db.session, list(found))
        # Nothing of this session may be open while another connection writes.
        db.session.rollback()
        for terminal_id, addresses in found.items():
            if any(known.get((terminal_id, f'address:{number}', audience)) != text
                   for number, audience, text in addresses):
                with db.engine.begin() as conn:
                    _tell_addresses_of(conn, terminal_id, addresses)
    except Exception:
        db.session.rollback()
        logger.exception('New addresses could not be written; the next list tries again')


def _told_addresses(conn, terminal_ids) -> dict:
    query = select(_LINES.c.terminal_id, _LINES.c.step, _LINES.c.audience, _LINES.c.text).where(
        _LINES.c.terminal_id.in_(terminal_ids), _LINES.c.step.startswith('address:')
    ).order_by(_LINES.c.n)
    return {(row.terminal_id, row.step, row.audience): row.text
            for row in conn.execute(query)}


def _tell_addresses_of(conn, terminal_id, addresses) -> None:
    if _lock(conn, terminal_id) is None:
        return
    # This transaction began with the lock, so everything that was committed before
    # it is seen from here on.
    is_busy = conn.execute(select(_JOBS.c.id).where(
        _JOBS.c.terminal_id == terminal_id, _JOBS.c.state == RUNNING).limit(1)).first()
    last = _last_action(conn, terminal_id)
    ended_at = conn.execute(
        select(_BOXES.c.ended_at).where(_BOXES.c.id == terminal_id)).scalar()
    # The line that says how a job ended is the last one of it.
    if is_busy is not None or last is None or ended_at is not None:
        return
    known = _told_addresses(conn, [terminal_id])
    after = max(0.0, (datetime.now() - last).total_seconds())
    _append(conn, terminal_id, last, [
        Line('ok', text, after, f'address:{number}', audience)
        for number, audience, text in addresses
        if known.get((terminal_id, f'address:{number}', audience)) != text])


# ---- The end of a box --------------------------------------------------------

def _end_if_over(conn, job) -> None:
    """A job has ended: if it has left no lab, its box ends with it."""
    box = conn.execute(select(_BOXES).where(_BOXES.c.id == job.terminal_id)).first()
    if box is None or box.ended_at is not None or (job.kind, job.state) == (LAUNCH, DONE):
        return
    if box.launch_key is None:
        conn.execute(update(_BOXES).where(_BOXES.c.id == box.id).values(ended_at=datetime.now()))
    elif not _has_records(conn, box.launch_key):
        # Whoever could follow the job has read how it ended.
        was_followed = conn.execute(select(_LINES.c.n).where(
            _LINES.c.terminal_id == box.id, _LINES.c.job_id == job.id,
            _LINES.c.audience.is_distinct_from(STAFF)).limit(1)).first()
        _end(conn, box, [] if was_followed else [STUDENTS])


def _end(conn, box, audiences) -> None:
    """The lab of `box` is gone. Tells each of `audiences`, and no more than that:
    who removed it need not be theirs to know."""
    now = datetime.now()
    _lock(conn, box.id)
    last = _last_action(conn, box.id)
    ends_at = conn.execute(select(_LINES.c.until).where(
        _LINES.c.terminal_id == box.id, _LINES.c.until.is_not(None))
        .order_by(_LINES.c.n.desc()).limit(1)).scalar()
    text = f'{box.lab_name} was removed'
    if ends_at is not None and ends_at <= now:
        text = f'the time is up, {text}'
    if last is not None:
        _append(conn, box.id, last, [
            Line('note', text, max(0.0, (now - last).total_seconds()), 'end', audience)
            for audience in audiences])
    conn.execute(update(_BOXES).where(_BOXES.c.id == box.id).values(ended_at=now))


def end_those_of_gone_labs(engine) -> None:
    """Say of each lab whose machines are gone, without a job that could have said
    it, that it is: its time was up, or staff removed it with others."""
    with engine.connect() as conn:
        open_boxes = conn.execute(_open_boxes()).all()
        live = {launch_key(row) for row in conn.execute(
            select(_RECORDS.c.id, _RECORDS.c.deployment_id).where(
                _RECORDS.c.destroyed.is_(False)))} if open_boxes else set()
    for box in open_boxes:
        if box.launch_key in live:
            continue
        try:
            with engine.begin() as conn:
                if _lock(conn, box.id) is None:
                    continue
                # Something may have begun since.
                box = conn.execute(_open_boxes().where(_BOXES.c.id == box.id)).first()
                if box is not None and not _has_records(conn, box.launch_key):
                    _end(conn, box, [None])
        except Exception:
            logger.exception('The terminal of a lab that is gone is still open')


def _open_boxes():
    return select(_BOXES).where(
        _BOXES.c.ended_at.is_(None), _BOXES.c.launch_key.is_not(None),
        ~exists().where(_JOBS.c.terminal_id == _BOXES.c.id,
                        _JOBS.c.state.in_((RUNNING, UNCONFIRMED))))


def forget_ended(before: datetime) -> None:
    """Delete what people read about labs that had gone by then."""
    with db.engine.begin() as conn:
        numbers = conn.execute(select(_BOXES.c.id).where(
            _BOXES.c.ended_at < before)).scalars().all()
        if numbers:
            for table in (_HIDES, _LINES):
                conn.execute(delete(table).where(table.c.terminal_id.in_(numbers)))
            conn.execute(delete(_BOXES).where(_BOXES.c.id.in_(numbers)))


# ---- Reading -----------------------------------------------------------------

def read_positions(values: Iterable[str]) -> Dict[str, int]:
    """What ?after=<id>:<n> says: {id of a box: the last line the page has}."""
    positions = {}
    for value in values:
        terminal_id, _, number = value.rpartition(':')
        if number.isascii() and number.isdigit():
            positions[terminal_id] = int(number[:9])
    return positions


@functools.lru_cache(maxsize=None)
def _boxes_query(is_admin, everyone):
    wanted = LabTerminal.id.in_(bindparam('ids', expanding=True))
    if not everyone:
        # That somebody tried a lab which did not start is not for every member
        # of the group to know; those who may have its job in the list of jobs.
        is_known = or_(LabTerminal.launch_key.is_not(None), LabTerminal.owner_group_id.is_(None),
                       LabTerminal.created_by_user_id == bindparam('user_id'))
        wanted = or_(wanted, and_(is_mine(is_admin, LabTerminal), is_shown(), is_known))
    return (select(*_BOXES.c, StudentGroup.display_name)
            .outerjoin(StudentGroup, StudentGroup.id == LabTerminal.owner_group_id)
            .where(wanted).order_by(LabTerminal.created_at.desc(), LabTerminal.id))


@functools.lru_cache(maxsize=None)
def _lines_query(is_admin):
    return (select(*(_LINES.c[name] for name in (
                'terminal_id', 'kind', 'text', 'action_at', 'after', 'until', 'user_id')),
                   User.login_id)
            .outerjoin(User, User.id == _LINES.c.user_id)
            .where(_LINES.c.terminal_id.in_(bindparam('ids', expanding=True)),
                   or_(_LINES.c.audience.is_(None),
                       _LINES.c.audience == (STAFF if is_admin else STUDENTS)))
            .order_by(_LINES.c.terminal_id, _LINES.c.n))


def terminals_for(user, jobs, *, everyone: bool, after: Mapping[str, int]) -> List[dict]:
    """The boxes of `jobs` (lab_job_view.SeenJob), and unless it is the list of
    `everyone` those of this person's labs; the newest first. The order never
    changes."""
    boxes = db.session.execute(
        _boxes_query(bool(user.is_admin), everyone),
        {**moments(user), 'ids': list({seen.job.terminal_id for seen in jobs})}).all()
    lines = {box.id: [] for box in boxes}
    if boxes:
        for line in db.session.execute(
                _lines_query(bool(user.is_admin)), {'ids': list(lines)}):
            lines[line.terminal_id].append(line)
    # A box without a line for this person says that staff did something.
    return [{
        'id': box.id, 'launch': box.launch_key, 'lab': box.lab_name, 'group': box.display_name,
        'ended': box.ended_at is not None, 'can_hide': box.ended_at is not None,
        # Counted by what this person reads: a gap would say that there is more.
        'lines': [_line_json(number, line, user)
                  for number, line in enumerate(lines[box.id], start=1)
                  if number > after.get(box.id, 0)],
    } for box in boxes if lines[box.id]]


def _line_json(number, line, user) -> dict:
    seconds = int(line.after)
    return {
        'n': number, 'kind': line.kind,
        'at': _iso_local(line.action_at + timedelta(seconds=seconds)), 'seconds': seconds,
        'who': line.login_id if user.is_admin or line.user_id == user.id else None,
        'text': line.text, 'until': _iso_local(line.until)}


def hide(user, terminal_id: str) -> None:
    """For this person only. Asking twice is the same as once."""
    try:
        db.session.add(LabTerminalHide(terminal_id=terminal_id, user_id=user.id))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
