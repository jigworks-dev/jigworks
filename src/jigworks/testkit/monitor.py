"""Monitors: a value sampled in the background while a phase runs (``@monitors``).

::

    @phase
    @monitors(Measurement("vbus").with_unit(units.VOLT).in_range("4.75V", "5.25V"),
              lambda t: t.node("supply").meter.voltage(), period="100ms")
    def soak(t): ...

The limits apply to every sample: one out of range fails the phase, one inside a marginal band
makes it marginal. The record keeps a summary (``samples``, ``min``, ``max``, ``mean``, ``p99``)
and the whole series as a CSV attachment; ``value`` stays empty, since no single number is the
measurement.

The sampling function runs on its own thread, alongside the phase. It should read something the
phase isn't using at the same moment (a meter, a gpio, a sysfs file), not the console the phase
is talking to. If it raises, the monitor stops and the error is diagnosed like a phase's: a driver
error is the station's, anything else the test's.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from jigworks.records.models import DiagnosisRecord, MeasurementRecord
from jigworks.testkit.measurement import Measurement, Validator, evaluate, shown, to_si
from jigworks.util.timefmt import parse_duration

JOIN_GRACE_S = 2.0  # a sampling call still running when the phase ends


@dataclass
class Monitor:
    measurement: Measurement
    fn: Callable[[Any], Any]
    period_s: float


@dataclass
class MonitorRun:
    """One monitor during one phase: the sampling thread and what it collected."""

    monitor: Monitor
    t: Any
    samples: list[tuple[float, Any]] = field(default_factory=list)
    error: BaseException | None = None
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    def start(self) -> MonitorRun:
        self._thread = threading.Thread(
            target=self._loop, name=f"monitor-{self.monitor.measurement.name}", daemon=True
        )
        self._thread.start()
        return self

    def _loop(self) -> None:
        m = self.monitor
        t0 = time.monotonic()
        next_at = t0
        while not self._stop.is_set():
            try:
                raw = m.fn(self.t)
                self.samples.append((time.monotonic() - t0, to_si(raw, m.measurement.unit)))
            except BaseException as e:
                self.error = e
                return
            next_at += m.period_s
            self._stop.wait(max(0.0, next_at - time.monotonic()))

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(self.monitor.period_s + JOIN_GRACE_S)

    def csv(self) -> str:
        unit = self.monitor.measurement.unit.base
        head = f"t_s,{self.monitor.measurement.name}{f'_{unit}' if unit else ''}\n"
        return head + "".join(f"{ts:.6f},{v}\n" for ts, v in self.samples)

    def record(
        self, validators: list[Validator], source: str
    ) -> tuple[MeasurementRecord, str | None]:
        """The measurement record and, if a sample broke a limit, a message naming the first."""
        m = self.monitor.measurement
        rec = evaluate(m, None, validators, source)  # bounds, unit, limit source
        rec.samples = len(self.samples)
        nums = [
            v for _, v in self.samples if isinstance(v, int | float) and not isinstance(v, bool)
        ]
        if nums:
            s = sorted(nums)
            rec.summary = {
                "min": s[0],
                "max": s[-1],
                "mean": sum(s) / len(s),
                "p99": s[min(len(s) - 1, math.ceil(0.99 * len(s)) - 1)],
            }
        if not self.samples:
            return rec, None  # "unset": the phase fails on it unless an error explains it
        first_bad: str | None = None
        marginal_any = False
        for ts, v in self.samples:
            ok_all, marg = True, False
            for val in validators:
                ok, mg = val.resolve(m.unit).check(v)
                ok_all &= ok
                marg |= mg
            if not ok_all and first_bad is None:
                first_bad = f"{m.name}={shown(v, m.unit)} at {ts:.3f}s outside limits"
            marginal_any |= ok_all and marg
        rec.outcome = "fail" if first_bad else "pass"
        rec.is_marginal = first_bad is None and marginal_any
        return rec, first_bad


def monitor_error(err: BaseException, name: str, phase: str) -> DiagnosisRecord:
    """A sampling function that raised: the station's if it was a driver, else the test's."""
    from jigworks.station.drivers.base import DriverError
    from jigworks.testkit.diagnosers import diagnose_exception

    if isinstance(err, DriverError):
        d = diagnose_exception(err, phase, "main", True)
        d.message = f"monitor {name}: {d.message}"
        return d
    return DiagnosisRecord(
        code="monitor_error",
        kind="test",
        message=f"monitor {name}: {type(err).__name__}: {err}",
        phase=phase,
    )


def as_monitor(measurement: Measurement | str, fn: Callable[[Any], Any], period: Any) -> Monitor:
    m = Measurement(measurement) if isinstance(measurement, str) else measurement
    period_s = parse_duration(period)
    if period_s <= 0:
        raise ValueError(f"monitor {m.name}: period must be positive (got {period!r})")
    return Monitor(m, fn, period_s)
