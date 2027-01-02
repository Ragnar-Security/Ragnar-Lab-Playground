"""Deterministic circular layout for KOTH network map nodes.

The map of this release is drawn from the networks of the hosts and does not
use the positions. They are still stored with each host, because the release
before 3.0.0 draws its map from them, and an operator can go back to it.
"""

from math import cos, pi, sin
from typing import Dict, Iterable


def compute_layout(boxes: Iterable[dict], radius: float = 300.0) -> Dict[str, Dict[str, float]]:
    """Place boxes evenly around a circle, sorted by name for determinism."""
    boxes = sorted(boxes, key=lambda b: b['name'])
    n = len(boxes)
    if n == 0:
        return {}
    out = {}
    for i, b in enumerate(boxes):
        angle = 2 * pi * i / n
        out[b['name']] = {
            'x': round(radius * cos(angle), 2),
            'y': round(radius * sin(angle), 2),
        }
    return out
