"""Pointers for catalog errors: where a value was written and what was meant."""

from collections.abc import Iterable
from difflib import get_close_matches
from typing import Any, Optional


class LocatedMap(dict):
    """A mapping read from a version 2 catalog file.

    `source` is the file, `line` the mapping's first line and `key_lines`
    the line of each key, all 1-based. Copies and merges are plain dicts.
    """

    source: Optional[str] = None
    line: Optional[int] = None
    key_lines: dict = {}


def did_you_mean(name: Any, known: Iterable[Any]) -> str:
    """' (did you mean 'x'?)' for the closest known name, or ''."""
    if not isinstance(name, str):
        return ''
    match = get_close_matches(name, [str(item) for item in known], n=1, cutoff=0.6)
    return f' (did you mean {match[0]!r}?)' if match else ''


def location(mapping: Any, key: Any = None) -> str:
    """'file, line N' for a key (or the mapping) read from a catalog file, or ''."""
    source = getattr(mapping, 'source', None)
    if source is None:
        return ''
    line = mapping.key_lines.get(key, mapping.line) if key is not None else mapping.line
    return f'{source}, line {line}'


def at(mapping: Any, key: Any = None) -> str:
    """' (file, line N)' to append to a message, or ''."""
    where = location(mapping, key)
    return f' ({where})' if where else ''
