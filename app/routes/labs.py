"""
The labs that run and the jobs that launch or destroy them.

The pages ask these routes again and again, and nothing in the answers may be
kept: they depend on who asks and on what that person may see now.
"""

from flask import Blueprint, jsonify, request

from .. import lab_jobs, lab_job_view, lab_terminal, lab_view, launch_claims
from ..alert_outbox import enqueue_alert
from ..auth import admin_required, get_authenticated_user, login_required
from ..template_manager import TemplateConfigError

labs_bp = Blueprint('labs', __name__)

ENTRY_GONE = 'This entry is already gone.'
STILL_WORKED_ON = 'This launch is still being worked on. Try again when it has ended.'
ALREADY_SETTLED = 'This launch is already settled.'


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
    settled. `terminals` is the text about each lab; ?after=<id>:<n>, once for
    each of them, leaves out the lines up to n."""
    user = get_authenticated_user()
    everyone, refusal = _scope(user)
    if refusal is not None:
        return refusal
    jobs = lab_job_view.jobs_for(user, everyone=everyone)
    answer = {'success': True, 'jobs': [lab_job_view.job_json(seen, user) for seen in jobs],
              'terminals': lab_terminal.terminals_for(
                  user, jobs, everyone=everyone,
                  after=lab_terminal.read_positions(request.args.getlist('after')))}
    if everyone:
        answer['unsettled'] = lab_view.unsettled_launches()
    return jsonify(answer)


@labs_bp.route('/api/terminals/<terminal_id>/hide', methods=['POST'])
@login_required
def hide_terminal(terminal_id):
    """Hide what is told about a lab that is gone, or that did not start, for
    this person."""
    user = get_authenticated_user()
    if not any(box['id'] == terminal_id and box['can_hide']
               for everyone in ((False, True) if user.is_admin else (False,))
               for box in lab_terminal.terminals_for(
                   user, lab_job_view.jobs_for(user, everyone=everyone), everyone=everyone,
                   after={})):
        return jsonify({'success': False, 'error': ENTRY_GONE}), 404
    lab_terminal.hide(user, terminal_id)
    return jsonify({'success': True})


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
            raise launch_claims.StillWorkedOn(deployment_id)
        cleared = launch_claims.clear(deployment_id, close)
    except launch_claims.StillWorkedOn:
        return jsonify({'success': False, 'error': STILL_WORKED_ON}), 409
    if not cleared:
        return jsonify({'success': False, 'error': ALREADY_SETTLED}), 404
    return jsonify({'success': True})
