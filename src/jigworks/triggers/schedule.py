"""Scheduled runs: plan events with ``cron`` (e.g. ``events.nightly: {cron: "0 2 * * *"}``).

The daemon reads each configured repo's plan from its default branch (or the event's first
literal ``branches`` entry) and starts a run of that event, on that branch's head, whenever a
cron time passes. Times are the bench host's local time. Fire times missed while the daemon was
down are not caught up.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from croniter import croniter

from jigworks.plan.models import Plan

log = logging.getLogger("jigworks.schedule")


@dataclass
class Due:
    event: str
    branch: str | None  # None: the repo's default branch
    at: datetime


def scheduled_events(plan: Plan) -> dict[str, tuple[str, str | None]]:
    """event name -> (cron expression, branch) for every valid cron event."""
    out: dict[str, tuple[str, str | None]] = {}
    for name, ev in plan.events.items():
        if not ev.cron:
            continue
        if not croniter.is_valid(ev.cron):
            log.warning("event %s: invalid cron %r", name, ev.cron)
            continue
        literal = [b for b in ev.branches or [] if not any(c in b for c in "*?[")]
        out[name] = (ev.cron, literal[0] if literal else None)
    return out


def due(plan: Plan, since: datetime, now: datetime) -> list[Due]:
    """Cron events with a fire time in (since, now]; at most one run per event."""
    fired: list[Due] = []
    for name, (expr, branch) in scheduled_events(plan).items():
        nxt = croniter(expr, since).get_next(datetime)
        if nxt <= now:
            fired.append(Due(name, branch, nxt))
    return fired
