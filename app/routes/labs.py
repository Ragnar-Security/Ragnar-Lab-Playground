"""
The labs that run and the jobs that launch or destroy them.

The pages ask these routes again and again, and nothing in the answers may be
kept: they depend on who asks and on what that person may see now.
"""

import logging
from datetime import datetime

from flask import Blueprint, jsonify, request

from .. import coordination, lab_jobs, lab_job_view, lab_view
from ..alert_outbox import enqueue_alert
from ..auth import admin_required, get_authenticated_user, login_required
from ..models import LaunchClaim, VMIDReservation, db
from ..template_manager import TemplateConfigError

labs_bp = Blueprint('labs', __name__)
logger = logging.getLogger(__name__)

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


@labs_bp.route('/admin/unsettled/<deployment_id>/clear', methods=['POST'])
@login_required
@admin_required
@lab_jobs.lab_change
def clear_unsettled(deployment_id):
    """An administrator has looked and says that a launch has left no machine:
    the portal stops looking, and the owner can launch again."""
    user = get_authenticated_user()
    login = user.login_id
    # As launch_claims reads them: the lease before the claims, because a
    # launch holds its lease until its records are committed.
    is_held = VMIDReservation.query.filter(
        VMIDReservation.reservation_id == deployment_id,
        VMIDReservation.expires_at > coordination.lease_clock()).first() is not None
    if is_held or lab_jobs.jobs_of_app().works_on(deployment_id):
        return jsonify({'success': False, 'error': STILL_WORKED_ON}), 409
    try:
        claims = LaunchClaim.query.filter_by(deployment_id=deployment_id).with_for_update().all()
        if not claims:
            db.session.rollback()
            return jsonify({'success': False, 'error': ALREADY_SETTLED}), 404
        machines = ', '.join(f'{claim.vmid} on {claim.backend}' for claim in claims)
        owner, lab = claims[0].student_name, claims[0].template_name
        for claim in claims:
            db.session.delete(claim)
        lab_jobs.close_cleared(db.session.connection(), deployment_id)
        enqueue_alert(
            alert_type='launch_cleared', severity='warning',
            title='An unsettled launch was closed by hand',
            message=(f'{login} closed a launch of {owner} ({lab}) that nobody could confirm: VM '
                     f'{machines}. The portal does not look for these machines any more.'),
            details={'deployment_id': deployment_id, 'closed_by': login})
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception('The launch %s could not be closed', deployment_id)
        raise
    return jsonify({'success': True})
