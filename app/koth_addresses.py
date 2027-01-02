"""Which machines of a game players may see the addresses of.

The one place that decides it, for the state of the game, its stream and the
details of a single machine. The answer always follows the catalog file as it
is now: a machine with `mask_ip: true` is hidden as soon as the file says so.
Whatever the catalog does not say for sure counts as hidden: a machine it does
not have, and every machine while it cannot be read.
"""

import os
from typing import Dict, FrozenSet, Optional, Tuple

from . import template_manager
from .lab_order import machine_block

_NONE: FrozenSet[str] = frozenset()

# The state of the catalog file that was read last, and what it said:
# {name of the lab: names of its open machines}
_read: Tuple[Optional[tuple], Dict[str, FrozenSet[str]]] = (None, {})


def open_machines(lab_name: str) -> FrozenSet[str]:
    """The machines of this lab whose addresses players may see. Costs one look
    at the file's date, unless the file has changed."""
    global _read
    revision = _revision()
    if revision is None:
        return _NONE
    known = _read
    if known[0] != revision:
        try:
            known = (revision, _open_by_lab(template_manager.load_template_config()))
        except (template_manager.TemplateConfigError, AttributeError, TypeError) as error:
            # Already logged. A broken file stays broken until it changes; one
            # that could not be opened may open the next time.
            if isinstance(error.__cause__, OSError):
                return _NONE
            known = (revision, {})
        _read = known
    return known[1].get(lab_name, _NONE)


def is_hidden(record) -> bool:
    """Whether the addresses of this game machine, a VMRecord, are for staff only."""
    lab_name, _, machine = record.template_name.partition('/')
    return machine not in open_machines(lab_name)


def _revision() -> Optional[tuple]:
    path = template_manager.TEMPLATES_FILE
    try:
        stat = os.stat(path)
    except (OSError, TypeError):
        return None
    # The change time as well: it also moves with the permissions of the file.
    return path, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _open_by_lab(config) -> Dict[str, FrozenSet[str]]:
    labs = {}
    for group in config.get('deployment_groups') or []:
        known, hidden = set(), set()
        for template in group.get('templates') or []:
            block = machine_block(template)
            # A box has the name of the catalog entry; a record has the name of
            # the clone, which the nested proxmox block may change.
            names = {template.get('name'), block.get('name')}
            known |= names
            if template.get('mask_ip') or block.get('mask_ip'):
                hidden |= names
        labs.setdefault(group.get('display_name'), frozenset(known - hidden))
    return labs
