"""The staff view of every deploy_order: live use against each threshold, the
state of each backend, and which labs went past the first tier."""

import importlib
import json
import logging
from collections import Counter
from datetime import datetime, timedelta

from . import backend_health, deploy_order, proxmox_service
from .backends import enabled_backends
from .backends.base import BACKEND_PROXMOX, PROBE_TIMEOUT_SECONDS
from .models import DeployOrderEvent, LaunchClaim, VMRecord, _iso_local

logger = logging.getLogger(__name__)

RECENT_EVENTS = 50


def _node_memory(state):
    """{node: percent of its memory in use or promised}, or None when unread."""
    if BACKEND_PROXMOX not in enabled_backends() or (
            state is not None and not state.reachable):
        return None
    try:
        return proxmox_service.promised_memory_percent(
            proxmox_service.get_proxmox_connection(timeout=PROBE_TIMEOUT_SECONDS))
    except Exception as error:
        logger.warning("Deploy order view: node memory unread: %s",
                       proxmox_service.describe_error(error))
        return None


def _uses(tier, machines, nodes):
    """'72 of 80 %' and '3 of 30' style pairs for one tier's limits."""
    uses = []
    percent = tier.limits.max_memory_percent
    if percent is not None:
        # The emptiest node decides: the tier has room while one node has.
        uses.append({'unit': 'percent of the memory of the emptiest node',
                     'used': min(nodes.values()) if nodes else None, 'limit': percent})
    cap = getattr(importlib.import_module('app.config'), f'{tier.backend.upper()}_MAX_VMS', None)
    limits = [limit for limit in (tier.limits.max_vms, cap) if limit is not None]
    if limits:
        uses.append({'unit': 'machines', 'used': machines[tier.backend], 'limit': min(limits)})
    return uses


def _order(name, order, states, machines, nodes):
    return {
        'name': name, 'on_unavailable': order.on_unavailable,
        'tiers': [{
            'tier': tier.number, 'backend': backend_health.NAMES[tier.backend],
            'state': states[tier.backend].state if states.get(tier.backend) else 'not checked yet',
            'uses': _uses(tier, machines, nodes),
        } for tier in order.tiers],
    }


def snapshot(config, days):
    """The JSON of GET /admin/deploy-order."""
    enabled = enabled_backends()
    states = {name: backend_health.last_known(name) for name in enabled}
    orders = []
    site, on_unavailable, site_errors = deploy_order.parse_site(config, enabled)
    groups = [(group.get('display_name'), deploy_order.evaluate(config, group, enabled)[0])
              for group in config.get('deployment_groups') or []
              if deploy_order.ORDER_KEY in group]
    groups = [(name, order) for name, order in groups if order is not None]
    if groups or (site and not site_errors):
        machines = proxmox_service.machines_in_use(enabled)
        nodes = _node_memory(states.get(BACKEND_PROXMOX))
        if site and not site_errors:
            orders.append(_order(None, deploy_order.DeployOrder(site, on_unavailable),
                                 states, machines, nodes))
        orders += [_order(name, order, states, machines, nodes) for name, order in groups]
    else:
        nodes = None

    events = DeployOrderEvent.query.filter(
        DeployOrderEvent.created_at > datetime.now() - timedelta(days=days)
    ).order_by(DeployOrderEvent.id.desc()).all()
    counts = Counter((event.deployment_group_name, event.outcome, event.backend)
                     for event in events)
    beyond = VMRecord.query.filter(
        VMRecord.destroyed == False,  # noqa: E712
        (VMRecord.deploy_tier > 1) | VMRecord.replaced_at.isnot(None)).all()
    labs = Counter((record.deployment_id, record.student_name,
                    record.template_name.rsplit('/', 1)[0], record.backend,
                    record.deploy_tier, record.replaced_at is not None) for record in beyond)
    return {
        'orders': orders,
        'nodes': nodes,
        'backends': [{
            'backend': backend_health.NAMES[name], 'state': state.state,
            'reason': state.reason, 'since': _iso_local(state.since),
        } for name, state in states.items() if state is not None],
        'catalog_errors': deploy_order.site_order_errors(config, enabled),
        'catalog_notes': (deploy_order.warnings(config, enabled)
                          + deploy_order.notes(config, enabled)),
        'days': days,
        'counts': [{'deployment_group': group, 'outcome': outcome, 'backend': backend,
                    'count': count}
                   for (group, outcome, backend), count in sorted(
                       counts.items(), key=lambda item: tuple(map(str, item[0])))],
        'live': [{'owner': owner, 'deployment_group': group, 'backend': backend, 'tier': tier,
                  'replaced': replaced, 'machines': count}
                 for (_id, owner, group, backend, tier, replaced), count in sorted(
                     labs.items(), key=lambda item: tuple(map(str, item[0])))],
        'unsettled': [{
            'vmid': claim.vmid, 'backend': claim.backend, 'owner': claim.student_name,
            'lab': claim.template_name, 'since': _iso_local(datetime.fromtimestamp(claim.sent_at)),
        } for claim in LaunchClaim.query.order_by(LaunchClaim.sent_at)],
        'events': [{
            'at': _iso_local(event.created_at), 'owner': event.owner,
            'deployment_group': event.deployment_group_name, 'outcome': event.outcome,
            'backend': event.backend, 'tier': event.tier, 'detail': event.detail,
            'skipped': json.loads(event.skipped),
        } for event in events[:RECENT_EVENTS]],
    }
