"""What staff see of a deploy_order at work: every deployment that did not
simply land on the first tier, and an alert when one needs them."""

import json
from datetime import datetime, timedelta
from typing import Mapping, Optional, Sequence

from .alert_outbox import enqueue_alert
from .models import DeployOrderEvent, db

# Landed, after at least one tier was skipped.
PLACED = 'placed'
# Every tier was full or down.
NO_ROOM = 'no_room'
# A tier needs an operator, so no later one was tried.
STOPPED = 'stopped'
# A create was sent and failed; a second machine elsewhere could be a twin.
FAILED = 'failed'

# A tier's state in `skipped`.
FULL = 'full'
DOWN = 'down'

# A class that runs into one mistake raises one alert, not one per student.
_ALERT_INTERVAL = timedelta(hours=1)


def skipped_tier(tier, state: str, reason: str) -> dict:
    return {'tier': tier.number, 'backend': tier.backend, 'state': state, 'reason': reason}


def stage(*, deployment_group_name: str, owner: str, outcome: str, tier=None,
          skipped: Sequence[Mapping] = (), detail: Optional[str] = None,
          deployment_id: Optional[str] = None) -> DeployOrderEvent:
    """Add one event to the caller's transaction; the caller commits."""
    event = DeployOrderEvent(
        created_at=datetime.now(), deployment_group_name=deployment_group_name, owner=owner,
        outcome=outcome, backend=tier.backend if tier is not None else None,
        tier=tier.number if tier is not None else None,
        skipped=json.dumps(list(skipped)), detail=detail, deployment_id=deployment_id)
    db.session.add(event)
    return event


def record_problem(*, alert: bool = True, **fields) -> None:
    """Commit a STOPPED or FAILED event, and alert staff unless the same lab
    met the same outcome on the same backend within the last hour."""
    tier = fields['tier']
    known = DeployOrderEvent.query.filter(
        DeployOrderEvent.outcome == fields['outcome'],
        DeployOrderEvent.backend == tier.backend,
        DeployOrderEvent.deployment_group_name == fields['deployment_group_name'],
        DeployOrderEvent.created_at > datetime.now() - _ALERT_INTERVAL).first()
    stage(**fields)
    if alert and known is None:
        name = fields['deployment_group_name']
        enqueue_alert(
            alert_type='deploy_order_stopped', severity='error',
            title=f'Lab {name} could not be deployed',
            message=(f"Lab {name!r} could not be deployed on {tier.backend} (tier "
                     f"{tier.number}): {fields['detail']}. No other backend was tried, "
                     'because this has to be fixed. Further failures of this lab there '
                     'raise no alert for an hour.'),
            details={'backend': tier.backend, 'tier': tier.number,
                     'deployment_group': name, 'outcome': fields['outcome']})
    db.session.commit()
