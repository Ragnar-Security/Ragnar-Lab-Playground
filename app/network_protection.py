"""Gate Proxmox group and KOTH deploys on recently checked jumpbox protection.

Keep the last applied tags even if verification fails: they can still be
filtered on the jumpbox, so they are not safe to reuse as reachable networks.
"""

from datetime import datetime
from math import isfinite
from typing import Iterable, Optional, Set
from uuid import uuid4

from .coordination import lease_clock
from .models import ProtectedVlan, ProtectedVlanVerification, db

MAX_VERIFICATION_AGE = 7 * 60
APPLY_HINT = ("the operator must run scripts/apply_headscale_policy.sh --apply, which installs "
              "and verifies the jumpbox drop and the Headscale policy for it")
REFUSALS = {
    'applying': 'the Headscale policy apply is in progress',
    'unreachable': 'the watchdog could not read the live jumpbox protection',
    'file_changed': 'the jumpbox tailnet-protection.json differs from the last successful apply',
    'table_changed': 'the loaded jumpbox nftables table (including tailnet_internal) is missing, inactive, or differs from the last successful apply',
    'both_changed': 'the jumpbox tailnet-protection.json and the loaded nftables table (including tailnet_internal) differ from the last successful apply',
}


def protected_tags() -> Set[int]:
    return {tag for (tag,) in db.session.query(ProtectedVlan.tag).all()}


def _verification():
    return ProtectedVlanVerification.query.filter_by(id=1)


def snapshot():
    """Timestamp the start of a remote observation with the portal's own clock."""
    state = _verification().one_or_none()
    return dict(revision=state.revision if state else None,
                status=state.status if state else 'unverified', observed_at=lease_clock())


def invalidate(*, applying=False) -> str:
    """Close admission and fence off any observations already in flight."""
    state = _verification().one_or_none()
    if applying and state and state.status == 'applying':
        raise ValueError('another apply is in progress; if it stopped, use --invalidate-protection before retrying')
    revision = uuid4().hex
    values = dict(revision=revision, status='applying' if applying else 'unverified',
                  file_sha256=None, table_sha256=None, observed_at=None)
    if state is None:
        db.session.add(ProtectedVlanVerification(id=1, **values))
    elif not _verification().filter_by(revision=state.revision).update(values):
        raise ValueError('protection changed concurrently; retry')
    db.session.commit()
    return revision


def cancel_apply(revision: str) -> None:
    _verification().filter_by(revision=revision, status='applying').update({'status': 'unverified'})
    db.session.commit()


def _fresh(observed_at) -> bool:
    return (type(observed_at) in (int, float) and isfinite(observed_at)
            and 0 <= lease_clock() - observed_at < MAX_VERIFICATION_AGE)


def record(tags: Iterable[int], *, revision: str, observed_at: float,
           file_sha256: str, table_sha256: str) -> None:
    """Publish the checked baseline and its tags in one transaction."""
    tags = list(tags)
    for tag in tags:
        if type(tag) is not int or not 2 <= tag <= 4094:
            raise ValueError(f'VLAN tag {tag!r} must be an integer 2-4094')
    if not _fresh(observed_at):
        raise ValueError('the jumpbox observation expired or has an invalid time')
    updated = _verification().filter_by(revision=revision, status='applying').update(dict(
        revision=uuid4().hex, status='verified', observed_at=observed_at,
        file_sha256=file_sha256, table_sha256=table_sha256))
    if not updated:
        raise ValueError('protection apply was interrupted or superseded; re-run --apply')
    ProtectedVlan.query.delete()
    now = datetime.now()
    db.session.add_all(ProtectedVlan(tag=tag, verified_at=now) for tag in sorted(set(tags)))
    db.session.commit()


def refresh(revision: str, observed_at: float, file_sha256, table_sha256, *, readable: bool):
    """Renew the current baseline, or keep admission closed until a new apply."""
    current = _verification().filter_by(revision=revision, status='verified')
    state = current.one_or_none()
    if state is None:
        return None  # Apply, rollback or an earlier failed check superseded this observation.
    if not readable or not _fresh(observed_at):
        status = 'unreachable'
    else:
        file_changed = state.file_sha256 != file_sha256
        table_changed = state.table_sha256 != table_sha256
        if file_changed and table_changed:
            status = 'both_changed'
        elif file_changed:
            status = 'file_changed'
        elif table_changed:
            status = 'table_changed'
        else:
            status = 'verified'
    updates = dict(status=status)
    if status == 'verified':
        # A delayed successful check must not undo a later check or extend the
        # lifetime beyond the instant at which the observation began.
        current = current.filter(ProtectedVlanVerification.observed_at <= observed_at)
        updates['observed_at'] = observed_at
    written = current.update(updates)
    db.session.commit()
    return REFUSALS.get(status) if written else None


def _verification_problem(status, observed_at) -> Optional[str]:
    if status != 'verified':
        return REFUSALS.get(status, 'the portal has no verified jumpbox protection')
    if not _fresh(observed_at):
        return 'the live jumpbox protection check is too old (check the Headscale watchdog)'
    return None


def verification_problem() -> Optional[str]:
    state = _verification().with_entities(ProtectedVlanVerification.status,
                                          ProtectedVlanVerification.observed_at).one_or_none()
    return _verification_problem(*(state or (None, None)))


def deployment_refusal(entry: Optional[int], internal: Optional[int]) -> Optional[str]:
    """Why a Proxmox group or KOTH deployment on this pair may not start yet, or None."""
    # One statement binds the VLAN set to its verification even on a database
    # that gives separate reads separate snapshots.
    rows = (db.session.query(ProtectedVlan.tag, ProtectedVlanVerification.status,
                             ProtectedVlanVerification.observed_at)
            .outerjoin(ProtectedVlanVerification, ProtectedVlanVerification.id == 1)
            .filter(ProtectedVlan.tag.in_((entry, internal))).all())
    tags = {row.tag: row for row in rows}
    if internal not in tags:
        return (f"Internal VLAN {internal} is not protected yet: players would reach it "
                f"straight from the VPN. {APPLY_HINT[0].upper()}{APPLY_HINT[1:]}.")
    if entry in tags:
        return (f"Entry VLAN {entry} is still protected (the jumpbox drops it): "
                f"{APPLY_HINT}.")
    if problem := _verification_problem(tags[internal].status, tags[internal].observed_at):
        return f"Cannot verify protection for internal VLAN {internal}: {problem}; {APPLY_HINT}."
    return None


def reuse_refusal(tag: int, role: str) -> Optional[str]:
    """Why `tag` may not become a directly reachable `role` network yet, or None."""
    if tag in protected_tags():
        return (f"VLAN {tag} is still protected (the jumpbox drops it to and from the VPN), "
                f"so it cannot be {role} yet: {APPLY_HINT}.")
    return None
