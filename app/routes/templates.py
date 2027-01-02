"""
Template and deployment group configuration routes.

Which groups each user sees is decided by LabAccess (app/lab_access.py), the
same rule /create enforces: a student is never offered a lab /create refuses,
and /create never deploys a lab hidden from them here. A lab that may run in
several places tells a student neither the places nor the sizes, which differ
between them.
"""

import logging

from flask import Blueprint, current_app, jsonify
from .. import deploy_order, lab_order
from ..auth import get_authenticated_user, login_required
from ..backends import enabled_backends
from ..backends.base import BACKEND_PROXMOX
from ..backends.template_spec import displayed_spec, machine_name, resolve_group_backend
from ..lab_access import LabAccess
from ..lab_places import router_region, runs_on
from ..lab_start import login_of
from ..lab_topology import common_networks, path_of
from ..template_manager import (
    TemplateConfigError, load_template_config, get_group_mode, is_admin_only,
    needs_student_group, validate_template_config,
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


def _config_notes(config):
    """Tiers of the site's deploy_order that a lab cannot use."""
    try:
        return deploy_order.notes(config, enabled_backends())
    except Exception:
        logger.exception("Deploy order notes failed")
        return []


def _group_backends(config, group):
    """(the group's deploy_order or None, the backends it may land on, first
    choice first). The one entry is None while the catalog names no usable one
    (the admin's config_errors say why)."""
    order, errors = deploy_order.evaluate(config, group, enabled_backends())
    if order is not None:
        return order, [tier.backend for tier in order.tiers]
    if errors:
        return None, [None]
    try:
        return None, [resolve_group_backend(group)]
    except TemplateConfigError:
        return None, [None]


def _machine_specs(template, backends, *, hides_place):
    """What the launch page shows about one machine. `alternatives` holds the
    later backends of a deploy_order and is absent without any."""
    first, *others = [{'name': machine_name(template, backend),
                       **displayed_spec(template, backend)} for backend in backends]
    if hides_place:
        return {'name': first['name'], **displayed_spec({}, None)}
    return {**first, 'alternatives': others} if others else first


def _offered(config, group, *, for_staff):
    """One lab, as the launch page shows it."""
    order, backends = _group_backends(config, group)
    # The one place it runs in, if there is one.
    place = backends[0] if order is None else None
    templates = [{'name': f'vm{i+1}', **t} for i, t in enumerate(group.get('templates', []))]
    blocks = [lab_order.machine_block(t) if backends[0] == BACKEND_PROXMOX else t
              for t in templates]
    hosts = []
    for template, block in zip(templates, blocks):
        networks = common_networks(template, backends) if backends[0] else None
        hosts.append({'name': machine_name(template, backends[0]),
                      'networks': list(networks) if networks else None,
                      'entry': bool(block.get('entry_point'))})
    listed = {
        'display_name': group.get('display_name'),
        'description': group.get('description', ''),
        'template_count': len(templates),
        'uptime_minutes': group.get('uptime_minutes', 4320),
        'extend_time_minutes': group.get('extend_time_minutes', 1440),
        'group_mode': get_group_mode(group),
        'koth_mode': bool(group.get('koth_mode')),
        'templates': [
            {**_machine_specs(template, backends,
                              hides_place=order is not None and not for_staff),
             'connect': template.get('connect')} for template in templates],
        'hosts': hosts,
        'path': path_of(hosts, router=router_region(place) if place else None,
                        vpn_mode=current_app.config['VPN_MODE']),
        'runs_on': runs_on(place) if place else None,
        'login': login_of(blocks),
    }
    # Only administrators get what is about the others.
    if for_staff:
        listed['admin_only'] = is_admin_only(group)
        if get_group_mode(group) and not needs_student_group(group):
            listed['self_launch'] = True
    return listed


@templates_bp.route('/templates', methods=['GET'])
@login_required
def get_templates_list():
    """
    Get list of enabled deployment groups available for VM creation.

    Admins see every enabled group; everyone else sees the groups LabAccess
    lets them deploy.
    """
    try:
        config = load_template_config()
        user = get_authenticated_user()
        offered = [g for g in LabAccess(user, config).groups() if g.get('enabled', False)]
        response = {'success': True, 'deployment_groups': [
            _offered(config, group, for_staff=user.is_admin) for group in offered]}
        # Only admins can fix the YAML; students keep the unchanged listing.
        if user.is_admin:
            response['config_errors'] = _config_errors(config)
            notes = _config_notes(config)
            if notes:
                response['config_notes'] = notes
        return jsonify(response)
    except Exception as e:
        logger.error("Error loading templates: %s", e)
        return jsonify({'success': False, 'error': 'An unexpected error occurred'})
