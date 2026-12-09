"""Station book: state, health, use and ownership of every station the engine can lease.

State and events are persisted through the index when one is attached; without one they live in
memory for the duration of a run.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jigworks.records.models import TestRecord
from jigworks.records.writer import ResultsTree
from jigworks.station.inventory import Inventory
from jigworks.station.lock import StationBusy, StationLock
from jigworks.station.states import StationState, transition
from jigworks.util.timefmt import iso

SCHEDULABLE = {"ready"}


@dataclass
class StationInfo:
    state: StationState = "ready"
    health: float = 0.0
    jobs_seen: int = 0
    last_used: float = 0.0
    last_canary: float = 0.0
    canary_failures: int = 0
    last_canary_ok: float = 0.0
    owner: str | None = None
    lock: StationLock | None = None
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    drain_pending: str | None = None  # drain once the current job or lease ends


class StationBook:
    def __init__(
        self,
        inventory: Inventory | None,
        locks_dir: Path,
        results: ResultsTree | None = None,
        *,
        ewma_alpha: float = 0.3,
        quarantine_threshold: float = 0.5,
        quarantine_min_jobs: int = 4,
        persist: Callable[[str, StationInfo], None] | None = None,
        record_event: Callable[[str, str, str | None, str], None] | None = None,
        initial: dict[str, dict[str, Any]] | None = None,
    ):
        self.inventory = inventory
        self.locks_dir = locks_dir
        self.results = results
        self.alpha = ewma_alpha
        self.q_threshold = quarantine_threshold
        self.q_min_jobs = quarantine_min_jobs
        self._persist = persist
        self._record_event = record_event
        self.on_state_change: Callable[[str, str, str, str], None] | None = None
        # False while a remote station's agent is lost (D19): it can't become ready then.
        self.reachable: Callable[[str], bool] = lambda sid: True
        # False while another host's process holds a remote station (its agent says so).
        self.free_elsewhere: Callable[[str], bool] = lambda sid: True
        self._lock = threading.RLock()
        self._waiters: dict[str, dict[str, tuple[int, float]]] = {}
        self.info: dict[str, StationInfo] = {}
        for st in inventory.stations if inventory else []:
            init = (initial or {}).get(st.qualified_id, {})
            self.info[st.qualified_id] = StationInfo(
                state=init.get("state", "ready"),
                health=float(init.get("health", 0.0)),
                jobs_seen=int(init.get("jobs_seen", 0)),
                last_used=float(init.get("last_used", 0.0)),
                last_canary=float(init.get("last_canary", 0.0)),
                canary_failures=int(init.get("canary_failures", 0)),
            )

    def add(self, sid: str) -> None:
        """A station that joined after start (an agent registered)."""
        with self._lock:
            self.info.setdefault(sid, StationInfo())

    def record(self, sid: str, event: str, detail: str) -> None:
        """Log an event that doesn't change the state."""
        if self._record_event is not None:
            self._record_event(sid, event, None, detail)

    # queries ------------------------------------------------------------------------------------
    def state(self, sid: str) -> StationState:
        return self.info[sid].state

    def health(self, sid: str) -> float:
        return self.info[sid].health

    def last_used(self, sid: str) -> float:
        return self.info[sid].last_used

    def available(self, sid: str) -> bool:
        with self._lock:
            i = self.info.get(sid)
            return i is not None and i.state in SCHEDULABLE and i.owner is None

    # priority arbitration -----------------------------------------------------------------------
    def want(self, owner: str, sids: list[str], priority: int, since: float) -> None:
        """Register a waiting job so higher-priority (then older) jobs get a free station first."""
        with self._lock:
            for sid in sids:
                self._waiters.setdefault(sid, {})[owner] = (priority, -since)

    def unwant(self, owner: str) -> None:
        with self._lock:
            for w in self._waiters.values():
                w.pop(owner, None)

    def _outranked(self, sid: str, owner: str) -> bool:
        waiters = self._waiters.get(sid, {})
        mine = waiters.get(owner)
        if mine is None:
            return False
        return any(k > mine for o, k in waiters.items() if o != owner)

    # ownership ----------------------------------------------------------------------------------
    def acquire(
        self, sid: str, owner: str, *, allow_states: set[str] | None = None, lease: bool = True
    ) -> bool:
        """Take a station for ``owner``: state, priority and the per-station OS lock.

        ``lease=False`` is for maintenance (canaries, requalification): the station is held but
        not moved to ``leased``, since no job will end the lease.
        """
        with self._lock:
            i = self.info[sid]
            if i.owner is not None or i.state not in (allow_states or SCHEDULABLE):
                return False
            if self._outranked(sid, owner):
                return False
            if not self.free_elsewhere(sid):
                i.detail = "in use on its agent's host"
                return False
            lock = StationLock(self.locks_dir, sid)
            try:
                lock.acquire()
            except StationBusy as e:
                i.detail = str(e)
                return False
            i.owner, i.lock = owner, lock
            self.unwant(owner)
            if lease and i.state == "ready":
                self._set(sid, "lease", owner, f"leased to {owner}")
            return True

    def mark_leased(self, sid: str, owner: str) -> None:
        """Lease a station held with ``acquire(lease=False)`` (a multi-station job, once it
        holds every station it needs)."""
        with self._lock:
            i = self.info[sid]
            if i.owner == owner and i.state == "ready":
                self._set(sid, "lease", owner, f"leased to {owner}")

    def release(self, sid: str) -> None:
        with self._lock:
            i = self.info[sid]
            if i.lock is not None:
                i.lock.release()
            i.owner, i.lock = None, None
            i.last_used = time.time()
            if i.drain_pending is not None and i.state in ("ready", "suspect", "quarantined"):
                pending, i.drain_pending = i.drain_pending, None
                self._set(sid, "drain", None, pending)
            self._save(sid)

    # outcomes -----------------------------------------------------------------------------------
    def report_job(self, sid: str, record: TestRecord, teardown_ok: bool) -> StationState:
        """Update health and state after a job's station teardown."""
        with self._lock:
            i = self.info[sid]
            station_diag = any(d.kind == "station" for d in record.diagnoses)
            i.jobs_seen += 1
            i.health = self.alpha * (1.0 if station_diag else 0.0) + (1 - self.alpha) * i.health
            if i.state == "leased":
                self._set(sid, "end_lease", record.job_id, "teardown running")
            if not teardown_ok:
                self._set(sid, "reset_failed", record.job_id, "station teardown failed")
            elif station_diag:
                codes = ",".join(sorted({d.code for d in record.diagnoses if d.kind == "station"}))
                if i.jobs_seen >= self.q_min_jobs and i.health > self.q_threshold:
                    self._set(
                        sid,
                        "health_threshold",
                        record.job_id,
                        f"station-diagnosis rate {i.health:.2f}: {codes}",
                    )
                else:
                    self._set(sid, "station_diagnosis", record.job_id, codes)
            elif i.state == "resetting":
                self._set(sid, "reset_ok", record.job_id, "")
            self._save(sid)
            return i.state

    def report_canary(self, sid: str, ok: bool, detail: str) -> StationState:
        with self._lock:
            i = self.info[sid]
            i.last_canary = time.time()
            if ok:
                i.canary_failures = 0
                i.last_canary_ok = time.time()
                if i.state != "ready":
                    self._set(sid, "canary_pass", None, detail)
            else:
                i.canary_failures += 1
                if i.canary_failures >= 2:
                    self._set(sid, "canary_fail_twice", None, detail)
                else:
                    self._set(sid, "canary_fail", None, detail)
            self._save(sid)
            return i.state

    def drain(self, sid: str, detail: str) -> StationState:
        """Take a station out of scheduling. A busy one finishes its job (or lease), then drains."""
        with self._lock:
            i = self.info[sid]
            if i.state in ("leased", "resetting") or i.owner is not None:
                i.drain_pending = detail or "drain requested"
            else:
                self._set(sid, "drain", None, detail)
            self._save(sid)
            return i.state

    def undrain(self, sid: str, detail: str) -> StationState:
        with self._lock:
            i = self.info[sid]
            i.drain_pending = None
            self._set(sid, "undrain", None, detail)
            self._save(sid)
            return i.state

    def set_state(self, sid: str, event: str, detail: str = "") -> StationState:
        with self._lock:
            self._set(sid, event, None, detail)
            self._save(sid)
            return self.info[sid].state

    # internals ----------------------------------------------------------------------------------
    def _set(self, sid: str, event: str, job_id: str | None, detail: str) -> None:
        i = self.info[sid]
        new = transition(i.state, event)
        if new == "ready" and i.state != "ready" and not self.reachable(sid):
            # e.g. a lease ending while the agent is unreachable: suspect, and the health
            # loop's canary returns it once the agent is back
            new = "suspect"
            detail = (detail + "; " if detail else "") + "its agent is unreachable"
        if new != i.state or event in ("lease", "canary_fail", "canary_pass", "requalify_fail"):
            entry = {
                "at": iso(),
                "kind": event,
                "from": i.state,
                "to": new,
                "job_id": job_id,
                "detail": detail,
            }
            old = i.state
            i.state = new
            if self.on_state_change is not None and old != new:
                self.on_state_change(sid, old, new, detail)
            if self.results is not None:
                self.results.append_station_event(sid, entry)
            if self._record_event is not None:
                self._record_event(
                    sid, event if new == entry["from"] else f"{event}->{new}", job_id, detail
                )
        if i.state == "ready" and i.drain_pending is not None:
            # drained while busy: now that it's free, take it out
            pending, i.drain_pending = i.drain_pending, None
            self._set(sid, "drain", job_id, pending)

    def _save(self, sid: str) -> None:
        if self._persist is not None:
            self._persist(sid, self.info[sid])
