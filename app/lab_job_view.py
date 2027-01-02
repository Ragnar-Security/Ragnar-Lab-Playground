"""What people read about jobs: who sees which, and in which words.

A browser asks for this every two seconds while a job runs, so the answer needs
the same few queries for one job as for many, and no catalog except for the one
rule that is about access to a lab.

Students read only the sentences below. The raw error, the places that had no
room and the login of whoever started a job are for administrators. A lab that
may run in several places tells a student nothing about the place.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import List, Optional

from flask import current_app
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import aliased, selectinload

from .lab_access import LabAccess
from .lab_jobs import DESTROY, DONE, FAILED, LAUNCH, REASONS, RUNNING, SKIPPED, UNCONFIRMED
from .lab_places import router_region
from .lab_topology import path_of
from .models import LabJob, StudentGroup, StudentGroupMember, User, _iso_local, db
from .template_manager import TemplateConfigError, load_template_config

SHOW_DONE = timedelta(minutes=10)
SHOW_FAILED = timedelta(hours=24)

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
# The steps that only some places have
_TELL_THE_PLACE = ('network', 'release')
# The steps that leave everything as it was
_CHANGE_NOTHING = ('check', 'reserve')

def count_machines(number: int) -> str:
    return '1 machine' if number == 1 else f'{number} machines'


# ---- Who sees what -----------------------------------------------------------

@dataclass(frozen=True)
class SeenJob:
    """A job with the names that its row only has numbers for."""
    job: LabJob
    group: Optional[str]
    starter: str


def _query(user, *, everyone):
    """The jobs that `user` may see, except for the one rule that needs the
    catalog (_hides_its_lab)."""
    query = (select(LabJob, StudentGroup.display_name, User.login_id)
             .join(User, User.id == LabJob.created_by_user_id)
             .outerjoin(StudentGroup, StudentGroup.id == LabJob.owner_group_id)
             .options(selectinload(LabJob.steps)))
    if everyone:
        return query
    groups = select(StudentGroupMember.group_id).where(StudentGroupMember.user_id == user.id)
    started = LabJob.created_by_user_id == user.id
    if not user.is_admin:
        # After leaving a group, its jobs are no longer theirs.
        started = and_(started, LabJob.owner_group_id.is_(None))
        query = query.where(LabJob.staff_only.is_(False))
    return query.where(or_(started, LabJob.owner_group_id.in_(groups)))


def _hides_its_lab(job: LabJob) -> bool:
    """Whether the launch says of a group that somebody tried a lab, which may
    be hidden from another member. What runs, or ran, they all know."""
    return (job.owner_group_id is not None and job.kind == LAUNCH and job.recorded_at is None)


def _seen(user, rows) -> List[SeenJob]:
    found = [SeenJob(*row) for row in rows]
    if user.is_admin or not any(_hides_its_lab(seen.job) for seen in found):
        return found
    try:
        access = LabAccess(user, load_template_config())
    except TemplateConfigError:
        access = None
    return [seen for seen in found if not _hides_its_lab(seen.job)
            or (access is not None and access.resolve(seen.job.lab_name) is not None)]


def jobs_for(user, *, everyone: bool) -> List[SeenJob]:
    """What the pages list, the newest first. `everyone` is for administrators."""
    now = datetime.now()
    newer = aliased(LabJob)
    launched_again = select(newer.id).where(
        newer.kind == LAUNCH, newer.owner_name == LabJob.owner_name, LabJob.owner_name != '',
        newer.owner_group_id.is_not_distinct_from(LabJob.owner_group_id),
        newer.staff_only == LabJob.staff_only, newer.created_at > LabJob.created_at).exists()
    return _seen(user, db.session.execute(
        _query(user, everyone=everyone).where(or_(
            LabJob.state.in_((RUNNING, UNCONFIRMED)),
            and_(LabJob.state == DONE, LabJob.finished_at > now - SHOW_DONE),
            and_(LabJob.state == FAILED, LabJob.finished_at > now - SHOW_FAILED,
                 LabJob.dismissed_at.is_(None), ~launched_again)))
        .order_by(LabJob.created_at.desc(), LabJob.id)))


def job_for(user, job_id: Optional[str]) -> Optional[SeenJob]:
    """This job if `user` may see it; None for an unknown one just the same."""
    if job_id is None:
        return None
    rows = db.session.execute(
        _query(user, everyone=user.is_admin).where(LabJob.id == job_id))
    return next(iter(_seen(user, rows)), None)


def may_dismiss(user, job: LabJob) -> bool:
    return job.state == FAILED and job.created_by_user_id == user.id and job.dismissed_at is None


# ---- In which words ----------------------------------------------------------

def _machine_of(step, machines):
    """The machine that a step of a destroy is about."""
    return next((machine for machine in machines if str(machine['record_id']) == step.host), None)


def _step_text(step, machines):
    host = step.host
    if step.code == 'delete':
        machine = _machine_of(step, machines)
        if machine is not None:
            host = machine['name']
            if 'lab' in machine:
                host += f" of {machine['lab']}, {machine['owner']}"
    return STEPS[step.code].format(host=host, machines=count_machines(len(machines)))


def _why(job):
    """The reason of a job as a part of a sentence, with the host it is about."""
    reason = REASONS[job.reason]
    if reason.startswith('it '):
        host = next((step.host for step in job.steps
                     if step.state == FAILED and step.reason == job.reason and step.host),
                    'a machine')
        return f'{host} {reason[3:]}'
    return reason


def _launch_message(job, can_retry):
    lab = job.lab_name
    if job.state == UNCONFIRMED:
        if job.reason == 'restarted':
            return (f'The portal restarted while {lab} was being created. It finds out what was '
                    'created and removes it.')
        if job.reason == 'not_recorded':
            return (f'{lab} was created, but the portal does not know yet whether it was saved. '
                    'It finds out by itself.')
        return (f'{lab} did not start: {_why(job)}. The portal finds out what was created and '
                'removes it.')
    if job.reason == 'not_begun':
        return 'The portal could not start this; nothing was changed. You can try again.'
    if job.reason == 'cleared':
        return 'Staff checked this launch and closed it. You can launch again.'
    message = f'{lab} did not start: {_why(job)}.'
    if job.reason == 'old_lab_back':
        return message
    if any(step.reason == 'left' for step in job.steps):
        return f'{message} A machine could not be removed yet; the portal keeps trying.'
    if all(step.code in _CHANGE_NOTHING for step in job.steps if step.began_after is not None):
        return (f'{message} Nothing was changed.'
                + (' Try again later.' if job.reason == 'no_place' else ''))
    return f'{message} Nothing is left running' + (', so you can try again.' if can_retry else '.')


def _destroy_message(job, machines):
    if job.reason == 'not_begun':
        return 'The portal could not start this; nothing was changed. You can try again.'
    steps = [step for step in job.steps if step.code == 'delete']
    left = [step for step in steps if step.state in (FAILED, SKIPPED)]
    is_bulk = job.launch_key is None
    if job.state == UNCONFIRMED:
        what = f'{len(left)} of {count_machines(len(steps))}' if is_bulk else job.lab_name
        is_one = not is_bulk or len(left) == 1
        return (f"The portal could not confirm that {what} {'is' if is_one else 'are'} gone: "
                f"{_why(job)}. {'It is' if is_one else 'They are'} still listed.")
    if is_bulk:
        return (f"{len(left)} of {count_machines(len(steps))} "
                f"{'was' if len(left) == 1 else 'were'} not removed.")
    removed = 'not removed' if len(left) == len(steps) else 'not removed completely'
    return f'{job.lab_name} was {removed}: {_why(job)}.'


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
    machines = json.loads(job.machines)
    hides_place = not staff and any('common' in machine for machine in machines)
    steps = [step for step in job.steps
             if not (hides_place and step.code in _TELL_THE_PLACE)]
    retry = _retry(job, user)
    ends = job.finished_at or datetime.now()
    began = [step.began_after for step in job.steps if step.began_after is not None]
    path = []
    if not (job.kind == DESTROY and job.launch_key is None):
        path = path_of(
            [{**machine, 'networks': machine['common'] if hides_place else machine['networks']}
             for machine in machines],
            router=None if hides_place or job.backend is None else router_region(job.backend),
            vpn_mode=current_app.config['VPN_MODE'])
    message = None
    if job.state in (FAILED, UNCONFIRMED):
        message = (_launch_message(job, retry is not None) if job.kind == LAUNCH
                   else _destroy_message(job, machines))
    answer = {
        'id': job.id, 'kind': job.kind, 'state': job.state, 'lab': job.lab_name,
        'group': seen.group,
        'launch': job.launch_key if job.kind == DESTROY or job.recorded_at is not None else None,
        'started_at': _iso_local(job.created_at),
        # Never before the last step, whatever became of the clock.
        'seconds': int(max([(ends - job.created_at).total_seconds(), 0, *began])),
        'path': path, 'hosts': _hosts(job, machines),
        'steps': [{'text': _step_text(step, machines), 'state': step.state,
                   'at': None if step.began_after is None else int(step.began_after),
                   'reason': REASONS.get(step.reason)} for step in steps],
        'message': message, 'retry': retry, 'can_dismiss': may_dismiss(user, job),
        'request_key': job.request_key if job.created_by_user_id == user.id else None,
    }
    if staff:
        answer['staff'] = {'owner': job.owner_name, 'starter': seen.starter,
                           'detail': job.detail or None}
    return answer
