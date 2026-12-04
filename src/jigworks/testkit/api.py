"""Authoring API: ``test``, ``phase``, ``measures``, ``diagnoses``, ``subtest``, ``checkpoint``.

::

    @phase(kind="setup")
    def flash_and_boot(t):
        t.dut.power.cycle()
        t.dut.flash(t.artifact)
        t.dut.console.expect(r"\\*\\*\\* Booting Zephyr", timeout="5s")

    @phase
    @measures(Measurement("pair_time").with_unit(units.SECOND).in_range(maximum="2s"))
    def pair(t): ...

    ble_power = test("ble-power", phases=[flash_and_boot, pair])
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, overload

from jigworks.testkit.measurement import Measurement
from jigworks.testkit.monitor import Monitor, as_monitor

PhaseKind = Literal["setup", "main", "teardown"]


class PhaseResult:
    """Return one of these from a phase (``None`` means CONTINUE)."""

    CONTINUE = "continue"
    STOP = "stop"
    REPEAT = "repeat"
    SKIP = "skip"
    FAIL = "fail"


Diagnoser = Callable[..., Any]


@dataclass
class Phase:
    func: Callable[..., Any]
    name: str
    kind: PhaseKind = "main"
    measurements: list[Measurement] = field(default_factory=list)
    diagnosers: list[Diagnoser] = field(default_factory=list)
    monitors: list[Monitor] = field(default_factory=list)
    repeat_limit: int = 3

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.func(*args, **kwargs)


def _as_phase(obj: Callable[..., Any] | Phase) -> Phase:
    if isinstance(obj, Phase):
        return obj
    p = Phase(func=obj, name=getattr(obj, "__name__", "phase"))
    p.measurements = list(getattr(obj, "_jw_measurements", []))
    p.diagnosers = list(getattr(obj, "_jw_diagnosers", []))
    p.monitors = list(getattr(obj, "_jw_monitors", []))
    return p


@overload
def phase(func: Callable[..., Any], /) -> Phase: ...
@overload
def phase(
    *, kind: PhaseKind = "main", name: str | None = None, repeat_limit: int = 3
) -> Callable[[Callable[..., Any]], Phase]: ...


def phase(
    func: Callable[..., Any] | None = None,
    /,
    *,
    kind: PhaseKind = "main",
    name: str | None = None,
    repeat_limit: int = 3,
) -> Phase | Callable[[Callable[..., Any]], Phase]:
    """Mark a function as a phase. Usable bare (``@phase``) or with arguments."""

    def wrap(f: Callable[..., Any]) -> Phase:
        p = _as_phase(f)
        p.kind = kind
        p.repeat_limit = repeat_limit
        if name:
            p.name = name
        return p

    if func is not None:
        return wrap(func)
    return wrap


def measures(*measurements: Measurement) -> Callable[[Any], Any]:
    """Declare the measurements a phase records. Works above or below ``@phase``."""

    def wrap(f: Any) -> Any:
        if isinstance(f, Phase):
            f.measurements.extend(measurements)
            return f
        existing = list(getattr(f, "_jw_measurements", []))
        f._jw_measurements = [*measurements, *existing]
        return f

    return wrap


def diagnoses(*fns: Diagnoser) -> Callable[[Any], Any]:
    """Attach diagnosers to a phase. Each is ``fn(t, phase_record, error) -> Diagnosis | list | None``."""

    def wrap(f: Any) -> Any:
        if isinstance(f, Phase):
            f.diagnosers.extend(fns)
            return f
        f._jw_diagnosers = [*getattr(f, "_jw_diagnosers", []), *fns]
        return f

    return wrap


@dataclass
class Checkpoint:
    """Stops its scope (the test, or the subtest it's in) if anything earlier in it failed,
    including subtests, whose failures otherwise don't stop what follows them."""

    name: str = "checkpoint"


@dataclass
class Subtest:
    """A named group of main phases that reports on its own: a failure inside stops the rest
    of the subtest, not the test."""

    name: str
    items: list[Phase | Subtest | Checkpoint]


Item = Phase | Subtest | Checkpoint


def checkpoint(name: str = "checkpoint") -> Checkpoint:
    """A point in the phase list that stops the test (or subtest) if an earlier phase failed."""
    return Checkpoint(name)


def subtest(
    name: str, phases: Sequence[Callable[..., Any] | Phase | Subtest | Checkpoint]
) -> Subtest:
    """``subtest("wifi", [connect, throughput])``: reports independently; its failure doesn't
    stop the phases and subtests after it (put a ``checkpoint()`` after it for that)."""
    if not name or "/" in name:
        raise ValueError(f"subtest name {name!r}: must be non-empty, without '/'")
    return Subtest(name, [_as_item(p) for p in phases])


def _as_item(obj: Any) -> Item:
    if isinstance(obj, Subtest | Checkpoint):
        return obj
    return _as_phase(obj)


def _phases_in(items: Sequence[Item]) -> list[Phase]:
    out: list[Phase] = []
    for it in items:
        if isinstance(it, Phase):
            out.append(it)
        elif isinstance(it, Subtest):
            out += _phases_in(it.items)
    return out


@dataclass
class TestDef:
    __test__ = False  # not a pytest class

    name: str
    phases: list[Phase]  # every phase, subtests' included, in order
    diagnosers: list[Diagnoser] = field(default_factory=list)
    # the main part as written: phases, subtests and checkpoints (None: ``phases``' main ones)
    main: list[Item] | None = None

    def main_items(self) -> list[Item]:
        if self.main is not None:
            return self.main
        return [p for p in self.phases if p.kind == "main"]

    def measurement_decls(self) -> dict[str, Measurement]:
        out: dict[str, Measurement] = {}
        for p in self.phases:
            for m in p.measurements:
                out[m.name] = m
            for mon in p.monitors:  # plan limits apply to monitors too
                out[mon.measurement.name] = mon.measurement
        return out


def test(
    name: str,
    phases: Sequence[Callable[..., Any] | Phase | Subtest | Checkpoint],
    diagnosers: Sequence[Diagnoser] = (),
) -> TestDef:
    """Define a test: an ordered list of phases (setup, main, teardown), with subtests and
    checkpoints among the main ones."""
    items = [_as_item(p) for p in phases]
    main = [it for it in items if not (isinstance(it, Phase) and it.kind != "main")]
    ps = _phases_in(items)
    for st in (it for it in items if isinstance(it, Subtest)):
        for inner in _phases_in(st.items):
            if inner.kind != "main":
                raise ValueError(
                    f"test {name!r}: {inner.kind} phase {inner.name!r} inside subtest "
                    f"{st.name!r}; setup and teardown belong to the test"
                )
    for p in ps:
        declared = {m.name for m in p.measurements}
        clash = sorted(declared & {mon.measurement.name for mon in p.monitors})
        if clash:
            raise ValueError(f"test {name!r}: phase {p.name!r} both measures and monitors {clash}")
    names = [p.name for p in ps]
    dupes = {n for n in names if names.count(n) > 1}
    if dupes:
        raise ValueError(f"test {name!r}: duplicate phase names {sorted(dupes)}")
    return TestDef(name=name, phases=ps, diagnosers=list(diagnosers), main=main)


test.__test__ = False  # type: ignore[attr-defined]


def monitors(
    measurement: Measurement | str, fn: Callable[[Any], Any], period: str | float = "100ms"
) -> Callable[[Any], Any]:
    """Sample ``fn(t)`` every ``period`` while the phase runs, into a time-series measurement
    whose limits apply to every sample (see ``jigworks.testkit.monitor``). Above or below
    ``@phase``."""
    mon = as_monitor(measurement, fn, period)

    def wrap(f: Any) -> Any:
        if isinstance(f, Phase):
            f.monitors.append(mon)
            return f
        f._jw_monitors = [mon, *getattr(f, "_jw_monitors", [])]
        return f

    return wrap
