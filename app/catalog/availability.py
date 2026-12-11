"""The `available:` window: when students may launch a lab.

A window is half-open, [from, until), and compared as UTC instants. Either
bound may be omitted. Every value must carry a UTC offset: a naive time is
refused rather than guessed, so a window never opens in the wrong zone.
Admins are exempt; existing deployments are unaffected.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import List, Optional, Tuple

from .hints import did_you_mean

WINDOW_KEYS = ('from', 'until')
OPEN = 'open'
NOT_YET = 'not_yet'
CLOSED = 'closed'


@dataclass(frozen=True)
class Availability:
    state: str
    opens_at: Optional[datetime]
    closes_at: Optional[datetime]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _instant(value, key: str) -> datetime:
    if isinstance(value, datetime):
        instant = value
    elif isinstance(value, date):
        raise ValueError(f'available.{key} {value.isoformat()!r} needs a time and a UTC offset, '
                         'for example 2027-02-01T08:00:00-05:00')
    elif isinstance(value, str):
        try:
            instant = datetime.fromisoformat(value)
        except ValueError:
            raise ValueError(f'available.{key} {value!r} is not an ISO 8601 date and time '
                             'with a UTC offset, for example 2027-02-01T08:00:00-05:00') from None
    else:
        raise ValueError(f'available.{key} must be a date and time with a UTC offset, got {value!r}')
    if instant.utcoffset() is None:
        raise ValueError(f'available.{key} {str(value)!r} needs a UTC offset (Z or +HH:MM); '
                         'a time without one is never guessed')
    try:
        return instant.astimezone(timezone.utc)
    except OverflowError:
        raise ValueError(f'available.{key} {str(value)!r} is out of the supported date range '
                         'once converted to UTC') from None


def parse_window(value) -> Tuple[Optional[datetime], Optional[datetime]]:
    """(opens_at, closes_at) in UTC; ValueError names the problem."""
    if not isinstance(value, Mapping):
        raise ValueError("available must be a mapping with 'from' and/or 'until'")
    for key in value:
        if key not in WINDOW_KEYS:
            raise ValueError(f'available: unknown key {key!r}{did_you_mean(key, WINDOW_KEYS)} '
                             "(use 'from' and/or 'until')")
    bounds = [_instant(value[key], key) if value.get(key) is not None else None
              for key in WINDOW_KEYS]
    opens_at, closes_at = bounds
    if opens_at is None and closes_at is None:
        raise ValueError("available needs 'from', 'until' or both")
    if opens_at is not None and closes_at is not None and opens_at >= closes_at:
        raise ValueError('available: from must be before until')
    return opens_at, closes_at


def validate_available(group: Mapping) -> List[str]:
    if 'available' not in group:
        return []
    try:
        parse_window(group['available'])
    except ValueError as exc:
        return [f"deployment_group {group.get('display_name', '<unnamed>')!r}: {exc}"]
    return []


def availability(group: Mapping, now_utc: datetime) -> Availability:
    """The group's window state at `now_utc`; a group without one is open."""
    if 'available' not in group:
        return Availability(OPEN, None, None)
    opens_at, closes_at = parse_window(group['available'])
    if opens_at is not None and now_utc < opens_at:
        state = NOT_YET
    elif closes_at is not None and now_utc >= closes_at:
        state = CLOSED
    else:
        state = OPEN
    return Availability(state, opens_at, closes_at)
