"""Matching jobs to stations.

1. Filter stations by state ``ready`` and by every label in the job's selector.
2. A multi-node topology on the lab: one station per role, each matching that role's selector
   (``role_candidates``), leased together or not at all (the engine).
3. Prefer the best recent health score, then least recently used.
4. If no station in inventory could ever match, the job is ``unschedulable``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from jigworks.plan.selectors import Selector, parse_requires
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
            if target is not None and not st.runs(d, target):
                continue
            if sel.matches(st.device_labels(d)):
                out.append(Candidate(st, d))
                break
    return out


def role_selectors(requires: object, roles: list[str]) -> dict[str, Selector]:
    """Each topology role's selector: a ``requires`` list names roles (a role it doesn't name
    takes any device); a map applies to every role."""
    selectors = parse_requires(requires)
    if isinstance(requires, list):
        by_role = {s.role: s for s in selectors}
        return {r: by_role.get(r, Selector((), role=r)) for r in roles}
    return {r: selectors[0] for r in roles}


def role_candidates(
    inventory: Inventory, requires: object, target: str | None, roles: list[str]
) -> dict[str, list[Candidate]]:
    """For each role, every station/device that could ever take it (one device per station)."""
    out: dict[str, list[Candidate]] = {}
    for role, sel in role_selectors(requires, roles).items():
        cands = []
        for st in inventory.stations:
            for d in st.devices:
                if target is not None and not st.runs(d, target):
                    continue
                if sel.matches(st.device_labels(d)):
                    cands.append(Candidate(st, d))
                    break
        out[role] = cands
    return out


def assign(by_role: dict[str, list[Candidate]]) -> dict[str, Candidate] | None:
    """A distinct station for every role (bipartite matching; each role's candidates in order
    of preference), or None if there's no such assignment."""
    match: dict[str, tuple[str, Candidate]] = {}  # station -> (role, candidate)

    def take(role: str, seen: set[str]) -> bool:
        for c in by_role[role]:
            sid = c.station.qualified_id
            if sid in seen:
                continue
            seen.add(sid)
            if sid not in match or take(match[sid][0], seen):
                match[sid] = (role, c)
                return True
        return False

    if not all(take(r, set()) for r in by_role):
        return None
    return {role: c for role, c in match.values()}


def assignable(by_role: dict[str, list[Candidate]]) -> bool:
    """Can every role get a station of its own (ignoring state)?"""
    return assign(by_role) is not None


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
