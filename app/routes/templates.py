"""
Template and deployment group configuration routes.

Which groups each user sees is decided by LabAccess (app/lab_access.py), the
same rule /create enforces: a student is never offered a lab /create refuses,
and /create never deploys a lab hidden from them here.
"""

import logging

from flask import Blueprint, jsonify
from ..auth import get_authenticated_user
from ..lab_access import LabAccess
from ..template_manager import (
    load_template_config, get_enabled_deployment_groups, get_group_mode,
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
        access = LabAccess(user)
        enabled_groups = [g for g in get_enabled_deployment_groups(config)
                          if access.allows(g)]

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
                            'name': t.get('name', f'vm{i+1}'),
                            'type': t.get('type', 'lxc'),
                            'memory': t.get('memory'),
                            'cores': t.get('cores'),
                            'storage': t.get('storage'),
                            'connect': t.get('connect')
                        }
                        for i, t in enumerate(g.get('templates', []))
                    ]
                }
                for g in enabled_groups
            ]
        }
        # Only admins can fix the YAML; students keep the unchanged listing.
        if user is not None and user.is_admin:
            response['config_errors'] = _config_errors(config)
        return jsonify(response)
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"Error loading templates: {e}")
        return jsonify({'success': False, 'error': 'An unexpected error occurred'})
