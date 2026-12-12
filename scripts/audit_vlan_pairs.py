#!/usr/bin/env python3
"""Check that every student's VLAN pair fits the per-student bands.

Reads the output of scripts/export_network_slots.py (a file, or "-" for
stdin) and reports every user whose pair is not in the entry band of the
layout with internal = entry + (internal.first - entry.first), and every
VLAN tag held by more than one owner across users, groups and KOTH games.
Prints each problem and exits 1, or prints a one-line summary and exits 0.
Exits 2 when the layout is missing, invalid or contradicts the export.
Standard library only: it runs on the operator's workstation.

The layout is the export's VLAN_BANDS:

    docker exec <PORTAL_APP_CONTAINER> python scripts/export_network_slots.py \\
        | python3 scripts/audit_vlan_pairs.py -

A portal from before VLAN_BANDS (1.1.0) exports no layout, so before an
upgrade --bands gives the VLAN_BANDS value the upgrade will set; the pairs
are checked against the layout the upgraded portal will accept. --bands
must agree with an export that carries a layout.

    docker exec <PORTAL_APP_CONTAINER> python scripts/export_network_slots.py \\
        | python3 scripts/audit_vlan_pairs.py --bands "$NEW_VLAN_BANDS" -
"""

import argparse
import importlib.util
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, List, Mapping, Optional


def _load_network_slots():
    # By path, not `import app...`: the app package needs Flask and its
    # configuration, which the workstation does not have.
    name = "_lab_network_slots"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parent.parent / "app" / "backends" / "network_slots.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


def _layout(slots: Mapping[str, Any], bands: Optional[str]):
    parse = _load_network_slots().parse_vlan_layout
    config = slots.get("config")
    if not isinstance(config, Mapping):
        raise ValueError("the export has no config object; is it export_network_slots.py output?")
    # Only an absent key is a portal from before VLAN_BANDS; any other
    # non-string value is a broken export, never overridden by --bands.
    exported = config.get("vlan_bands")
    if "vlan_bands" in config and not isinstance(exported, str):
        raise ValueError(f"the export's config.vlan_bands is not a string: {exported!r}")
    if bands is None:
        if exported is None:
            raise ValueError("the export has no config.vlan_bands (a portal from before "
                             "VLAN_BANDS exports none); give the VLAN_BANDS value the upgrade "
                             "sets with --bands '<VLAN_BANDS value>'")
        return parse(exported)
    try:
        layout = parse(bands)
    except ValueError as error:
        raise ValueError(f"--bands: {error}") from None
    if exported is not None and parse(exported).canonical != layout.canonical:
        raise ValueError(f"--bands {layout.canonical!r} differs from the export's "
                         f"config.vlan_bands {exported!r}")
    return layout


def audit(slots: Mapping[str, Any], bands: Optional[str] = None) -> List[str]:
    """Return the sorted problem lines for one export_network_slots.py export,
    judged by `bands` (a VLAN_BANDS value) or else the exported layout."""
    if not isinstance(slots, Mapping):
        raise ValueError("the export is not a JSON object; is it export_network_slots.py output?")
    for key in ("users", "groups", "koth"):
        if not isinstance(slots.get(key), list):
            raise ValueError(f"the export has no {key} array; is it export_network_slots.py output?")
    layout = _layout(slots, bands)
    entry_band, offset = layout.entry, layout.pair_offset

    problems: List[str] = []
    holders = defaultdict(list)

    def hold(owner: str, *tags: Any) -> None:
        for tag in tags:
            if tag is not None:
                holders[tag].append(owner)

    for user in slots["users"]:
        login, entry, internal = user["login"], user["entry_vlan"], user["internal_vlan"]
        if not (entry in entry_band and isinstance(internal, int) and internal == entry + offset):
            problems.append(
                f"{login}: pair {entry}/{internal} is outside entry "
                f"{entry_band.first}-{entry_band.last} with internal = entry + {offset}")
        hold(login, entry, internal)
    for group in slots["groups"]:
        hold(f"group {group['slug']}", group["entry_vlan"], group["internal_vlan"])
    for game in slots["koth"]:
        hold(f"KOTH game {game['game_id']}", game["entry_vlan"], game["internal_vlan"])

    for tag, owners in holders.items():
        if len(owners) > 1:
            names = sorted(owners)
            problems.append(f"VLAN {tag} is held by {', '.join(names[:-1])} and {names[-1]}")
    return sorted(problems)


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bands", help="the VLAN_BANDS value to judge the pairs by; required "
                        "for an export without config.vlan_bands")
    parser.add_argument("slots", metavar="SLOTS.json|-")
    args = parser.parse_args(argv[1:])
    if args.slots == "-":
        slots = json.load(sys.stdin)
    else:
        with open(args.slots, "r", encoding="utf-8") as handle:
            slots = json.load(handle)
    try:
        problems = audit(slots, args.bands)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    for problem in problems:
        print(problem)
    if problems:
        return 1
    print(f"ok: {len(slots['users'])} users, {len(slots['groups'])} groups, "
          f"{len(slots['koth'])} KOTH games")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
