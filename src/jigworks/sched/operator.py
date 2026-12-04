"""Operator commands on stations (M4): drain, undrain and interactive leases.

Shared by the daemon (over its API) and the CLI when no daemon runs. An interactive lease
takes a station out of scheduling for a person at a Python shell; when it ends (or its time
runs out, or the shell stops sending heartbeats) the station is reflashed with its canary,
like after any job, before it returns to ``ready``.
"""

from __future__ import annotations

from dataclasses import dataclass

from jigworks.sched.health import HealthKeeper
from jigworks.sched.matcher import could_match
from jigworks.sched.stations import StationBook
from jigworks.station.inventory import Inventory, Station


class OperatorError(Exception):
    pass


def stations_for(inventory: Inventory, selector: str) -> list[Station]:
    """A station id (``nrf-a`` or ``lab/nrf-a``), or labels: ``board=nrf52840dk,dut=nrf52840``."""
    selector = selector.strip()
    if "=" not in selector:
        try:
            return [inventory.get(selector)]
        except KeyError as e:
            raise OperatorError(f"no station {selector!r}") from e
    labels: dict[str, str] = {}
    for part in selector.split(","):
        k, sep, v = part.partition("=")
        if not sep or not k.strip():
            raise OperatorError(f"bad selector {selector!r}: use key=value[,key=value]")
        labels[k.strip()] = v.strip()
    found = [c.station for c in could_match(inventory, labels, None)]
    if not found:
        raise OperatorError(f"no station matches {selector!r}")
    return found


@dataclass
class Taken:
    station: Station
    sid: str


def take(book: StationBook, inventory: Inventory, selector: str, owner: str) -> Taken:
    """Lease the healthiest ready station matching ``selector`` (moves it to ``leased``)."""
    cands = stations_for(inventory, selector)
    ready = sorted(
        (s for s in cands if book.state(s.qualified_id) == "ready"),
        key=lambda s: (book.health(s.qualified_id), book.last_used(s.qualified_id)),
    )
    for st in ready:
        if book.acquire(st.qualified_id, owner):
            return Taken(st, st.qualified_id)
    states = ", ".join(f"{s.qualified_id}: {book.state(s.qualified_id)}" for s in cands)
    raise OperatorError(f"no matching station is free ({states})")


def give_back(
    book: StationBook,
    health: HealthKeeper | None,
    station: Station,
    *,
    reflash: bool,
    why: str,
) -> str:
    """End an interactive lease: canary reflash (if any), then ``ready``; returns the state."""
    sid = station.qualified_id
    try:
        book.set_state(sid, "end_lease", why)
        if reflash and station.canary is not None and health is not None:
            res = health.teardown_reflash(sid, "lease-end")
            if not res.ok:
                book.set_state(sid, "reset_failed", f"canary after the lease: {res.message}")
        if book.state(sid) == "resetting":
            book.set_state(sid, "reset_ok", why)
    finally:
        book.release(sid)
    return book.state(sid)
