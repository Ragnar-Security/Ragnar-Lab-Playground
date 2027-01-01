"""
Template and deployment group configuration routes.

Which groups each user sees is decided by LabAccess (app/lab_access.py), the
same rule /create enforces: a student is never offered a lab /create refuses,
and /create never deploys a lab hidden from them here.
"""

import logging

from flask import Blueprint, jsonify
from ..auth import get_authenticated_user
from ..backends.template_spec import displayed_spec, machine_name, resolve_group_backend
from ..lab_access import LabAccess
from ..template_manager import (
    TemplateConfigError, load_template_config, get_group_mode, needs_student_group,
    validate_template_config,
)

# Create templates blueprint
templates_bp = Blueprint('templates', __name__)
logger = logging.getLogger(__name__)


def _config_errors(config):
    """The errors half of validate_template_config(); a validator failure is
    reported as one error so it cannot take the admin's listing down."""
    try:
        return validate_template_config(config)[0]
    except Exception as exc:
        logger.exception("Template validation failed")
        return [f'template validation failed: {exc}']


def _group_backend(group):
    """The backend the group runs on, or None while the catalog names no
    usable one (the admin's config_errors say why)."""
    try:
        return resolve_group_backend(group)
    except TemplateConfigError:
        return None


@templates_bp.route('/templates', methods=['GET'])
def get_templates_list():
    """
    Get list of enabled deployment groups available for VM creation.

    Admins see every enabled group; everyone else sees the groups LabAccess
    lets them deploy.
    """
    try:
        config = load_template_config()
        user = get_authenticated_user()
        enabled_groups = [g for g in LabAccess(user, config).groups()
                          if g.get('enabled', False)]

        response = {
            'success': True,
            'deployment_groups': [
                {
                    'display_name': g.get('display_name'),
                    'description': g.get('description', ''),
                    'template_count': len(g.get('templates', [])),
                    'uptime_minutes': g.get('uptime_minutes', 4320),
                    'extend_time_minutes': g.get('extend_time_minutes', 1440),
                    'group_mode': get_group_mode(g),
                    'koth_mode': bool(g.get('koth_mode')),
                    'templates': [
                        {
                            'name': machine_name({'name': f'vm{i+1}', **t}, backend),
                            **displayed_spec(t, backend),
                            'connect': t.get('connect')
                        }
                        for i, t in enumerate(g.get('templates', []))
                    ]
                }
                for g, backend in ((g, _group_backend(g)) for g in enabled_groups)
            ]
        }
        # Only admins can fix the YAML; students keep the unchanged listing.
        if user is not None and user.is_admin:
            for listed, group in zip(response['deployment_groups'], enabled_groups):
                if get_group_mode(group) and not needs_student_group(group):
                    listed['self_launch'] = True
            response['config_errors'] = _config_errors(config)
        return jsonify(response)
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"Error loading templates: {e}")
        return jsonify({'success': False, 'error': 'An unexpected error occurred'})
