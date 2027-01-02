"""
The labs that run and the jobs that launch or destroy them.

The pages ask these routes again and again, and nothing in the answers may be
kept: they depend on who asks and on what that person may see now.
"""

import json
from contextlib import ExitStack
from datetime import datetime

from flask import Blueprint, jsonify, request
from sqlalchemy import select

from .. import coordination, lab_jobs, lab_job_view, lab_view
from ..alert_outbox import enqueue_alert
from ..auth import admin_required, get_authenticated_user, login_required
from ..models import LaunchClaim, VMIDReservation, db
from ..proxmox_service import vm_lifecycle_lock
from ..template_manager import TemplateConfigError

labs_bp = Blueprint('labs', __name__)

ENTRY_GONE = 'This entry is already gone.'
STILL_WORKED_ON = 'This launch is still being worked on. Try again when it has ended.'
ALREADY_SETTLED = 'This launch is already settled.'


@labs_bp.after_request
def _keep_nothing(response):
    response.headers['Cache-Control'] = 'no-store'
    return response


def _scope(user):
    """(whether everybody's are wanted, refusal or None)"""
    everyone = request.args.get('scope', 'mine') == 'all'
    if everyone and not user.is_admin:
        return True, (jsonify({'success': False, 'error': 'Admin privileges required'}), 403)
    return everyone, None


@labs_bp.route('/api/labs', methods=['GET'])
@login_required
def list_labs():
    """The running labs of this person and of their groups; with ?scope=all,
    for administrators, those of everybody."""
    user = get_authenticated_user()
    everyone, refusal = _scope(user)
    if refusal is not None:
        return refusal
    try:
        return jsonify({'success': True, 'labs': lab_view.labs_for(user, everyone=everyone)})
    except TemplateConfigError as error:
        return jsonify({'success': False, 'error': str(error)}), 503


@labs_bp.route('/api/jobs', methods=['GET'])
@login_required
def list_jobs():
    """What the portal is doing for this person, or has done lately. With
    ?scope=all, for administrators, for everybody, and the launches that are not
    settled."""
    user = get_authenticated_user()
    everyone, refusal = _scope(user)
    if refusal is not None:
        return refusal
    answer = {'success': True, 'jobs': [lab_job_view.job_json(seen, user) for seen in
                                        lab_job_view.jobs_for(user, everyone=everyone)]}
    if everyone:
        answer['unsettled'] = lab_view.unsettled_launches()
    return jsonify(answer)


@labs_bp.route('/api/jobs/<job_id>/dismiss', methods=['POST'])
@login_required
def dismiss_job(job_id):
    """Hide a failed job. Only for whoever started it: it is hidden for all."""
    user = get_authenticated_user()
    seen = lab_job_view.job_for(user, job_id)
    if seen is None or not lab_job_view.may_dismiss(user, seen.job):
        return jsonify({'success': False, 'error': ENTRY_GONE}), 404
    seen.job.dismissed_at = datetime.now()
    db.session.commit()
    return jsonify({'success': True})


class StillWorkedOn(RuntimeError):
    """The deployment may still create machines."""


def _clear_claims(deployment_id, also):
    """Staff say that a launch has left no machine: drop its claims, and do
    `also(connection, entries)` in the same commit. Returns the entries of the
    claims, none if recovery has settled the launch meanwhile. Raises
    StillWorkedOn."""
    with ExitStack() as locks:
        try:
            with db.engine.connect() as conn:
                vmids = conn.execute(select(LaunchClaim.vmid).where(
                    LaunchClaim.deployment_id == deployment_id)).scalars().all()
            # Nothing may be read on a snapshot from before these locks, under
            # which recovery decides about each machine.
            db.session.rollback()
            for vmid in sorted(vmids):
                locks.enter_context(vm_lifecycle_lock(vmid))
            claims = [db.session.get(LaunchClaim, vmid, with_for_update=True)
                      for vmid in sorted(vmids)]
            claims = [claim for claim in claims
                      if claim is not None and claim.deployment_id == deployment_id]
            # A launch has its lease before its first claim, so a look that
            # begins now sees the lease of every claim found above.
            with db.engine.connect() as conn:
                is_held = conn.execute(select(VMIDReservation.vmid).where(
                    VMIDReservation.reservation_id == deployment_id,
                    VMIDReservation.expires_at > coordination.lease_clock())).first() is not None
            if is_held:
                raise StillWorkedOn(deployment_id)
            entries = [json.loads(claim.entry) for claim in claims]
            for claim in claims:
                db.session.delete(claim)
            if entries:
                also(db.session.connection(), entries)
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
    return entries


@labs_bp.route('/admin/unsettled/<deployment_id>/clear', methods=['POST'])
@login_required
@admin_required
@lab_jobs.lab_change
def clear_unsettled(deployment_id):
    """An administrator has looked and says that a launch has left no machine:
    the portal stops looking, and the owner can launch again."""
    login = get_authenticated_user().login_id

    def close(conn, entries):
        machines = ', '.join(f"{entry['vmid']} on {entry['backend']}" for entry in entries)
        owner, lab = entries[0]['student_name'], entries[0]['template_name']
        lab_jobs.close_cleared(conn, deployment_id)
        enqueue_alert(
            alert_type='launch_cleared', severity='warning',
            title='An unsettled launch was closed by hand',
            message=(f'{login} closed a launch of {owner} ({lab}) that nobody could confirm: VM '
                     f'{machines}. The portal does not look for these machines any more.'),
            details={'deployment_id': deployment_id, 'closed_by': login})

    try:
        if lab_jobs.jobs_of_app().works_on(deployment_id):
            raise StillWorkedOn(deployment_id)
        cleared = _clear_claims(deployment_id, close)
    except StillWorkedOn:
        return jsonify({'success': False, 'error': STILL_WORKED_ON}), 409
    if not cleared:
        return jsonify({'success': False, 'error': ALREADY_SETTLED}), 404
    return jsonify({'success': True})
