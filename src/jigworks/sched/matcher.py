"""Matching jobs to stations.

1. Filter stations by state ``ready`` and by every label in the job's selector.
2. (Multi-DUT arrives in Phase 2a.)
3. Prefer the best recent health score, then least recently used.
4. If no station in inventory could ever match, the job is ``unschedulable``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from jigworks.plan.selectors import Selector, parse_requires, target_matches
from jigworks.station.inventory import Device, Inventory, Station


@dataclass(frozen=True)
class Candidate:
    station: Station
    device: Device


def could_match(inventory: Inventory, requires: object, target: str | None) -> list[Candidate]:
    """Every station/device that could ever run this job, regardless of state."""
    selectors = parse_requires(requires)
    sel: Selector = selectors[0]  # single-node in the POC
    out = []
    for st in inventory.stations:
        for d in st.devices:
            if target is not None and not target_matches(target, d.target):
                continue
            if sel.matches(st.device_labels(d)):
                out.append(Candidate(st, d))
                break
    return out


def choose(
    candidates: Iterable[Candidate],
    *,
    is_available: Callable[[str], bool],
    health: Callable[[str], float],
    last_used: Callable[[str], float],
    exclude: set[str] | None = None,
) -> Candidate | None:
    """Best available candidate: lowest station-diagnosis rate, then least recently used."""
    exclude = exclude or set()
    avail = [
        c
        for c in candidates
        if c.station.qualified_id not in exclude and is_available(c.station.qualified_id)
    ]
    if not avail:
        return None
    avail.sort(
        key=lambda c: (
            health(c.station.qualified_id),
            last_used(c.station.qualified_id),
            c.station.qualified_id,
        )
    )
    return avail[0]
