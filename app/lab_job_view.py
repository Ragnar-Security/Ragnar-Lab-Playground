"""What people read about jobs: who sees which, and in which words.

A browser asks for this every two seconds while a job runs, so the answer needs
the same few queries for one job as for many, and no catalog except for the one
rule that is about access to a lab.

Students read only the sentences below. The raw error, the places that had no
room and the login of whoever started a job are for administrators. A lab that
may run in several places reads the same for a student in each of them: see
same_in_every_place().
"""

import functools
import json
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import List, Optional

from flask import current_app, jsonify
from sqlalchemy import and_, bindparam, or_, select
from sqlalchemy.orm import aliased, selectinload

from . import launch_claims
from .auth import get_authenticated_user
from .lab_access import LabAccess
from .lab_jobs import (
    DESTROY, DONE, FAILED, LAUNCH, REASONS, RUNNING, SKIPPED, UNCONFIRMED, WAITING, jobs_of_app)
from .lab_places import router_region
from .lab_topology import path_of
from .models import (
    LabJob, LabTerminal, LabTerminalHide, StudentGroup, StudentGroupMember, User, _iso_local, db)
from .template_manager import TemplateConfigError, load_template_config

logger = logging.getLogger(__name__)

SHOW_DONE = timedelta(minutes=10)
# What failed, and the terminal of a lab that is gone
SHOW_ENDED = timedelta(hours=24)

STEPS = {
    'check': 'check the lab',
    'clear': 'remove what an earlier try left',
    'reserve': 'reserve a place for {machines}',
    'network': 'prepare the network',
    'create': 'create {host} and start it',
    'create_all': 'create {machines}',
    'start': 'start {host}',
    'ready': 'wait until {host} answers',
    'record': 'save the lab and start its clock',
    'cleanup': 'remove what was created',
    'recheck': 'find out what was created',
    'delete': 'delete {host}',
    'release': 'remove the network',
}
# The steps that only clouds have
_OF_A_CLOUD = ('network', 'release')
# The steps of a start in the order of start_after, which only Proxmox has
_OF_AN_ORDER = ('create_all', 'start', 'ready')
# The steps that leave everything as it was
_CHANGE_NOTHING = ('check', 'reserve')

# Reasons that leave nothing to add: another lab of the person is there.
_SAY_IT_ALL = ('old_lab_back', 'in_the_way', 'runs_already', 'copy_incomplete')


def count_machines(number: int) -> str:
    return '1 machine' if number == 1 else f'{number} machines'


# ---- Who sees what -----------------------------------------------------------
#
# The queries are built once for students and once for administrators, because
# building one takes longer than running it. moments() has their parameters.

def moments(user) -> dict:
    now = datetime.now()
    return {'user_id': user.id, 'done_after': now - SHOW_DONE, 'ended_after': now - SHOW_ENDED}


@dataclass(frozen=True)
class SeenJob:
    """A job with the names that its row only has numbers for."""
    job: LabJob
    group: Optional[str]
    starter: str
    seconds: float
    # When a launch that is not settled is looked at next; None: within minutes.
    next_look: Optional[datetime]


def is_mine(is_admin: bool, model):
    """Which jobs (LabJob) or terminals (LabTerminal) are of this person or of one
    of their groups, as a condition."""
    user_id = bindparam('user_id')
    groups = select(StudentGroupMember.group_id).where(StudentGroupMember.user_id == user_id)
    started = model.created_by_user_id == user_id
    if is_admin:
        return or_(started, model.owner_group_id.in_(groups))
    # After leaving a group, its jobs are no longer theirs.
    return and_(or_(and_(started, model.owner_group_id.is_(None)),
                    model.owner_group_id.in_(groups)),
                model.staff_only.is_(False))


def is_shown():
    """Whether the terminal of a lab is on the pages of a person, as a condition: as
    long as the lab is there, and then for SHOW_ENDED, or until they hide it or its
    owner launches again."""
    newer = aliased(LabTerminal)
    launched_again = select(newer.id).where(
        newer.owner_name == LabTerminal.owner_name, LabTerminal.owner_name != '',
        newer.owner_group_id.is_not_distinct_from(LabTerminal.owner_group_id),
        newer.staff_only == LabTerminal.staff_only, newer.id != LabTerminal.id,
        newer.created_at >= LabTerminal.ended_at).exists()
    is_hidden = select(LabTerminalHide.user_id).where(
        LabTerminalHide.terminal_id == LabTerminal.id,
        LabTerminalHide.user_id == bindparam('user_id')).exists()
    return and_(~is_hidden, or_(LabTerminal.ended_at.is_(None), and_(
        LabTerminal.ended_at > bindparam('ended_after'), ~launched_again)))


def _query(is_admin, everyone):
    """The jobs that `user` may see, except for the one rule that needs the
    catalog (_hides_its_lab)."""
    query = (select(LabJob, StudentGroup.display_name, User.login_id)
             .join(User, User.id == LabJob.created_by_user_id)
             .outerjoin(StudentGroup, StudentGroup.id == LabJob.owner_group_id)
             .options(selectinload(LabJob.steps)))
    return query if everyone else query.where(is_mine(is_admin, LabJob))


def _hides_its_lab(user, job: LabJob) -> bool:
    """Whether the launch says of a group that somebody tried a lab, which may
    be hidden from another member. What runs, or ran, they all know."""
    return (job.owner_group_id is not None and job.kind == LAUNCH and job.recorded_at is None
            and job.created_by_user_id != user.id)


def _seen(user, rows) -> List[SeenJob]:
    rows = list(rows)
    seconds = jobs_of_app().seconds_of([row[0] for row in rows])
    open_launches = [job.launch_key for job, *_names in rows
                     if (job.kind, job.state) == (LAUNCH, UNCONFIRMED)]
    looks = launch_claims.next_looks(open_launches) if open_launches else {}
    found = [SeenJob(*row, seconds=seconds[row[0].id], next_look=looks.get(row[0].launch_key))
             for row in rows]
    if user.is_admin or not any(_hides_its_lab(user, seen.job) for seen in found):
        return found
    try:
        access = LabAccess(user, load_template_config())
    except TemplateConfigError:
        access = None
    return [seen for seen in found if not _hides_its_lab(user, seen.job)
            or (access is not None and access.resolve(seen.job.lab_name) is not None)]


@functools.lru_cache(maxsize=None)
def _listed(is_admin, everyone):
    newer = aliased(LabJob)
    is_last = ~select(newer.id).where(newer.terminal_id == LabJob.terminal_id,
                                      newer.created_at > LabJob.created_at).exists()
    # A destroy is listed as long as the terminal of its lab, so that people can
    # read how it went. Staff would get those of everybody.
    shown_long = LabJob.state == FAILED
    if not everyone:
        shown_long = or_(shown_long, and_(LabJob.kind == DESTROY, is_mine(is_admin, LabTerminal)))
    return (
        _query(is_admin, everyone)
        .join(LabTerminal, LabTerminal.id == LabJob.terminal_id).where(or_(
            LabJob.state.in_((RUNNING, UNCONFIRMED)),
            and_(is_shown(), is_last, or_(
                LabJob.finished_at > bindparam('done_after'),
                and_(LabJob.finished_at > bindparam('ended_after'), shown_long)))))
        .order_by(LabJob.created_at.desc(), LabJob.id))


def jobs_for(user, *, everyone: bool) -> List[SeenJob]:
    """What the pages list, the newest first: what goes on, and how the last thing
    that was done with a lab ended. `everyone` is for administrators."""
    return _seen(user, db.session.execute(
        _listed(bool(user.is_admin), everyone), moments(user)))


@functools.lru_cache(maxsize=None)
def _one(is_admin):
    return _query(is_admin, is_admin).where(LabJob.id == bindparam('job_id'))


def job_for(user, job_id: Optional[str]) -> Optional[SeenJob]:
    """This job if `user` may see it; None for an unknown one just the same."""
    if job_id is None:
        return None
    rows = db.session.execute(
        _one(bool(user.is_admin)), {'user_id': user.id, 'job_id': job_id})
    return next(iter(_seen(user, rows)), None)


def shown_job(user, job_id: Optional[str]) -> Optional[dict]:
    """This job as `user` reads it, None if they may not."""
    seen = job_for(user, job_id)
    return job_json(seen, user) if seen is not None else None


def answer_for(user, job_id: str):
    """The answer to the request that started this job, or that found it there
    already; None if `user` may not see it. A job that has ended by now is the
    result of the request."""
    job = shown_job(user, job_id)
    if job is None:
        return None
    if job['state'] in (FAILED, UNCONFIRMED):
        return jsonify({'success': False, 'error': job['message'], 'job': job}), 200
    return jsonify({'success': True, 'job': job}), 202 if job['state'] == RUNNING else 200


BEGUN = 'This has begun, but how it stands cannot be shown right now. See GET /api/jobs.'


def answer_to_start(job_id: str):
    """The answer to a request whose work has begun as this job. Whatever goes
    wrong from here on must not read like a refusal, or the person would start
    the same again: it has no `error` and a status that settles nothing, so the
    pages take it for a lost answer and look for the job."""
    try:
        # What was read before the job began does not know of it.
        db.session.rollback()
        user = get_authenticated_user()
        answer = answer_for(user, job_id) if user is not None else None
    except Exception:
        logger.exception('How job %s stands could not be answered', job_id)
        answer = None
    return answer or (jsonify({'job_id': job_id, 'message': BEGUN}), 500)


# ---- A lab that may run in several places ------------------------------------

@dataclass
class _Told:
    """A step as it is told."""
    code: str
    host: Optional[str]
    state: str
    reason: Optional[str]
    began_after: Optional[float]
    ended_after: Optional[float]


def reason_everywhere(reason):
    # Only Proxmox waits until a machine answers.
    return 'not_started' if reason == 'not_ready' else reason


def _started_in_order(steps, name) -> _Told:
    """What the steps of an ordered start mean for the one machine `name`: it is
    created and started, as everywhere else."""
    first = steps[0]
    own = [first] + [step for step in steps[1:] if step.host == name]
    failed = next((step for step in own if step.state == FAILED), None)
    states = {step.state for step in own}
    if failed is not None:
        state = FAILED
    elif states == {DONE} or first.state in (WAITING, SKIPPED):
        state = first.state
    else:
        state = SKIPPED if SKIPPED in states else RUNNING
    return _Told('create', name, state, failed and reason_everywhere(failed.reason),
                 first.began_after if state not in (WAITING, SKIPPED) else None,
                 failed.ended_after if failed is not None
                 else max(step.ended_after for step in own) if state == DONE else None)


def same_in_every_place(job, machines):
    """(steps, machines) of a job as a student reads them, whose lab may run in
    several places: names, networks and steps that are the same wherever it does,
    or else the place could be told from them."""
    names, told_machines = {}, []
    for machine in machines:
        told = machine['told']
        for name in told['names']:
            names.setdefault(name, told['name'])
        told_machines.append({**machine, **told})
    # The name a machine has now counts more than one it has elsewhere.
    names.update({machine['name']: machine['told']['name'] for machine in machines})

    told_steps, in_order = [], []
    for step in job.steps:
        if step.code in _OF_A_CLOUD:
            continue
        if step.code not in _OF_AN_ORDER:
            # A step of a destroy has the number of a record here, not a name.
            host = names.get(step.host, step.host) if job.kind == LAUNCH else step.host
            told_steps.append(_Told(step.code, host, step.state, reason_everywhere(step.reason),
                                    step.began_after, step.ended_after))
            continue
        if step.code == 'create_all':
            in_order = [step for step in job.steps if step.code in _OF_AN_ORDER]
            told_steps += [replace(_started_in_order(in_order, machine['name']),
                                   host=machine['told']['name']) for machine in machines]
    if job.kind == LAUNCH:
        busy = {step.host for step in told_steps if step.code == 'create' and step.state == RUNNING}
        for machine in told_machines:
            if machine['state'] == 'up':
                machine['state'] = 'started'
            elif machine['state'] == WAITING and machine['name'] in busy:
                machine['state'] = 'starting'
    return told_steps, told_machines


# ---- In which words ----------------------------------------------------------

def _machine_of(step, machines):
    """The machine that a step of a destroy is about."""
    return next((machine for machine in machines if str(machine['record_id']) == step.host), None)


def step_text(step, machines, words=STEPS):
    host = step.host
    if step.code == 'delete':
        machine = _machine_of(step, machines)
        if machine is not None:
            host = machine['name']
            if 'lab' in machine:
                host += f" of {machine['lab']}, {machine['owner']}"
    return words[step.code].format(host=host, machines=count_machines(len(machines)))


def _why(code, steps):
    """The reason of a job as a part of a sentence, with the host it is about."""
    reason = REASONS[code]
    if reason.startswith('it '):
        host = next((step.host for step in steps
                     if step.state == FAILED and step.reason == code and step.host),
                    'a machine')
        return f'{host} {reason[3:]}'
    return reason


def launch_message(job, reason, steps, can_retry):
    lab = job.lab_name
    if job.state == UNCONFIRMED:
        if job.reason == 'restarted':
            return (f'The portal restarted while {lab} was being created. It finds out what was '
                    'created and removes it, which can take up to 30 minutes.')
        if job.reason == 'not_recorded':
            return (f'{lab} was created, but the portal does not know yet whether it was saved. '
                    'It finds out by itself, which can take up to 30 minutes.')
        return (f'{lab} did not start: {_why(reason, steps)}. The portal finds out what was '
                'created and removes it, which can take up to 30 minutes.')
    if job.reason == 'not_begun':
        return 'The portal could not start this; nothing was changed. You can try again.'
    if job.reason == 'cleared':
        return 'Staff checked this launch and closed it. You can launch again.'
    message = f'{lab} did not start: {_why(reason, steps)}.'
    if job.reason in _SAY_IT_ALL:
        return message
    if any(step.reason == 'left' for step in job.steps):
        return f'{message} A machine could not be removed yet; the portal keeps trying.'
    if all(step.code in _CHANGE_NOTHING for step in job.steps if step.began_after is not None):
        return (f'{message} Nothing was changed.'
                + (' Try again later.' if job.reason == 'no_place' else ''))
    return f'{message} Nothing is left running' + (', so you can try again.' if can_retry else '.')


def destroy_message(job):
    if job.reason == 'not_begun':
        return 'The portal could not start this; nothing was changed. You can try again.'
    why = _why(job.reason, job.steps)
    steps = [step for step in job.steps if step.code == 'delete']
    left = [step for step in steps if step.state in (FAILED, SKIPPED)]
    is_bulk = job.launch_key is None
    if job.state == UNCONFIRMED:
        what = f'{len(left)} of {count_machines(len(steps))}' if is_bulk else job.lab_name
        is_one = not is_bulk or len(left) == 1
        return (f"The portal could not confirm that {what} {'is' if is_one else 'are'} gone: "
                f"{why}. {'It is' if is_one else 'They are'} still listed.")
    if is_bulk:
        return (f"{len(left)} of {count_machines(len(steps))} "
                f"{'was' if len(left) == 1 else 'were'} not removed.")
    removed = 'not removed' if len(left) == len(steps) else 'not removed completely'
    return f'{job.lab_name} was {removed}: {why}.'


def _retry(job, user):
    """The form fields of POST /create that start the same launch again."""
    if (job.kind, job.state) != (LAUNCH, FAILED) or job.created_by_user_id != user.id:
        return None
    fields = {'deployment_group': job.lab_name}
    if job.choice is not None:
        fields['deploy_for'] = job.choice
        if job.choice == 'group':
            fields['group_slug'] = job.owner_name
    return fields


def _hosts(job, machines):
    """The state of each machine, as long as the words are true."""
    if job.kind != LAUNCH or job.state not in (RUNNING, DONE):
        return []
    if job.state == DONE and all(machine['state'] == 'waiting' for machine in machines):
        return []  # The lab was there already.
    return [{'name': machine['name'], 'state': machine['state']} for machine in machines]


def job_json(seen: SeenJob, user) -> dict:
    job, staff = seen.job, bool(user.is_admin)
    steps, machines, reason = job.steps, json.loads(job.machines), job.reason
    hides_place = not staff and any('told' in machine for machine in machines)
    if hides_place:
        steps, machines = same_in_every_place(job, machines)
        reason = reason_everywhere(reason)
    retry = _retry(job, user)
    path = []
    if not (job.kind == DESTROY and job.launch_key is None):
        path = path_of(
            machines,
            router=None if hides_place or job.backend is None else router_region(job.backend),
            vpn_mode=current_app.config['VPN_MODE'])
    message = None
    if job.state in (FAILED, UNCONFIRMED):
        message = (launch_message(job, reason, steps, retry is not None) if job.kind == LAUNCH
                   else destroy_message(job))
    answer = {
        'id': job.id, 'kind': job.kind, 'state': job.state, 'lab': job.lab_name,
        'group': seen.group,
        'launch': job.launch_key if job.kind == DESTROY or job.recorded_at is not None else None,
        'terminal': job.terminal_id,
        'started_at': _iso_local(job.created_at),
        'seconds': int(seen.seconds),
        'path': path, 'hosts': _hosts(job, machines),
        'steps': [{'text': step_text(step, machines), 'state': step.state,
                   'at': None if step.began_after is None else int(step.began_after),
                   'reason': REASONS.get(step.reason)} for step in steps],
        'message': message, 'next_look': _iso_local(seen.next_look) if seen.next_look else None,
        'retry': retry,
        'request_key': job.request_key if job.created_by_user_id == user.id else None,
    }
    if staff:
        answer['staff'] = {'owner': job.owner_name, 'starter': seen.starter,
                           'detail': job.detail or None}
    return answer
