"""Station health: canaries, quarantine notifications and requalification.

* **Before a lease:** a station idle longer than ``health.canary_idle`` runs its canary first.
* **Suspect stations:** a background canary runs as soon as the station is free; pass -> ready,
  fail -> quarantined.
* **Quarantine:** two consecutive canary failures or a station-diagnosis rate above the threshold.
  The lab maintainer is notified (station event, plus ``health.notify_command`` if set).
* **Requalification:** repeated power-cycle + canary cycles that must all pass.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from jigworks.home import HealthConfig, Home
from jigworks.sched.stations import StationBook
from jigworks.station.canary import CanaryResult, run_canary
from jigworks.station.inventory import Inventory
from jigworks.util.timefmt import parse_duration

log = logging.getLogger("jigworks.health")

CANARY_OWNER = "canary"


@dataclass
class RequalifyResult:
    ok: bool
    cycles: list[CanaryResult]


class HealthKeeper:
    def __init__(
        self,
        book: StationBook,
        inventory: Inventory | None,
        home: Home,
        config: HealthConfig,
        on_quarantine: Callable[[str, str], None] | None = None,
        reachable: Callable[[str], bool] | None = None,
    ):
        self.on_quarantine = on_quarantine
        # False for a station whose agent is lost: no canary until it's back (a canary would
        # fail on the network, not the board, and quarantine it).
        self.reachable = reachable or (lambda sid: True)
        self.book = book
        self.inventory = inventory
        self.home = home
        self.config = config
        self.idle_s = None if config.canary_idle is None else parse_duration(config.canary_idle)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        book.on_state_change = self._on_change

    # ------------------------------------------------------------------ background
    def start(self) -> HealthKeeper:
        if self._thread is None and self.inventory is not None:
            self._thread = threading.Thread(target=self._loop, name="health", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=60)

    def _loop(self) -> None:
        while not self._stop.wait(0.2):
            for sid, info in list(self.book.info.items()):
                if info.state == "suspect" and info.owner is None and self.reachable(sid):
                    self.background_canary(sid)

    def background_canary(self, sid: str) -> CanaryResult | None:
        if not self.book.acquire(sid, CANARY_OWNER, allow_states={"suspect"}, lease=False):
            return None
        try:
            res = self._canary(sid, "suspect")
            self.book.report_canary(sid, res.ok, res.message)
            return res
        finally:
            self.book.release(sid)

    # ------------------------------------------------------------------ before a lease
    def needs_canary(self, sid: str) -> bool:
        assert self.inventory is not None
        st = self.inventory.get(sid)
        if st.canary is None or self.idle_s is None:
            return False
        i = self.book.info[sid]
        last = max(i.last_used, i.last_canary)
        return time.time() - last > self.idle_s

    def pre_lease_canary(self, sid: str) -> CanaryResult:
        """Run the canary on a station the caller already owns."""
        res = self._canary(sid, "idle")
        self.book.report_canary(sid, res.ok, res.message)
        return res

    def teardown_reflash(self, sid: str, why: str = "teardown") -> CanaryResult:
        """After a job or lease: put the station's canary back on the board, so the next job
        starts from known firmware (and the station proves it still works). Caller owns it."""
        res = self._canary(sid, why)
        self.book.report_canary(sid, res.ok, res.message)
        return res

    # ------------------------------------------------------------------ requalify
    def requalify(self, sid: str, cycles: int | None = None) -> RequalifyResult:
        """Every cycle must pass; the station returns to ``ready`` only then. Caller owns the station."""
        n = cycles or self.config.requalify_cycles
        results = []
        for k in range(n):
            res = self._canary(sid, f"requalify-{k + 1}")
            results.append(res)
            if not res.ok:
                break
        ok = len(results) == n and all(r.ok for r in results)
        if ok:
            self.book.set_state(sid, "requalify_pass", f"{n} canary cycles passed")
        else:
            self.book.set_state(
                sid, "requalify_fail", results[-1].message if results else "no cycles ran"
            )
        return RequalifyResult(ok, results)

    # ------------------------------------------------------------------ internals
    def _canary(self, sid: str, why: str) -> CanaryResult:
        assert self.inventory is not None
        st = self.inventory.get(sid)
        workdir = self.home.work / "canary" / sid.replace("/", "__") / f"{int(time.time())}-{why}"
        res = run_canary(st, workdir)
        log.info("canary %s (%s): %s", sid, why, "ok" if res.ok else res.message)
        try:
            # station teardown after a canary, as after any lease
            from jigworks.sched.executor import station_teardown

            station_teardown(st, workdir)
        except Exception:  # pragma: no cover - teardown issues show up in the next canary
            pass
        return res

    def _on_change(self, sid: str, old: str, new: str, detail: str) -> None:
        if new == "quarantined" and old != "quarantined":
            self.notify(sid, "quarantined", detail)
            if self.on_quarantine is not None:
                try:
                    self.on_quarantine(sid, detail)
                except Exception as e:  # chat is best effort
                    log.error("quarantine notification failed: %s", e)

    def notify(self, sid: str, event: str, detail: str) -> None:
        log.warning("station %s %s: %s", sid, event, detail)
        cmd = self.config.notify_command
        if not cmd:
            return
        env = {
            **os.environ,
            "JIGWORKS_STATION": sid,
            "JIGWORKS_EVENT": event,
            "JIGWORKS_DETAIL": detail,
        }
        try:
            subprocess.run(
                cmd, shell=True, env=env, timeout=30, check=False, cwd=Path(self.home.root)
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            log.error("notify_command failed: %s", e)
