"""Authoring API: ``test``, ``phase``, ``measures``, ``diagnoses``.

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
    repeat_limit: int = 3

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.func(*args, **kwargs)


def _as_phase(obj: Callable[..., Any] | Phase) -> Phase:
    if isinstance(obj, Phase):
        return obj
    p = Phase(func=obj, name=getattr(obj, "__name__", "phase"))
    p.measurements = list(getattr(obj, "_jw_measurements", []))
    p.diagnosers = list(getattr(obj, "_jw_diagnosers", []))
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
class TestDef:
    __test__ = False  # not a pytest class

    name: str
    phases: list[Phase]
    diagnosers: list[Diagnoser] = field(default_factory=list)

    def measurement_decls(self) -> dict[str, Measurement]:
        out: dict[str, Measurement] = {}
        for p in self.phases:
            for m in p.measurements:
                out[m.name] = m
        return out


def test(
    name: str, phases: Sequence[Callable[..., Any] | Phase], diagnosers: Sequence[Diagnoser] = ()
) -> TestDef:
    """Define a test: an ordered list of phases (setup, main, teardown)."""
    ps = [_as_phase(p) for p in phases]
    names = [p.name for p in ps]
    dupes = {n for n in names if names.count(n) > 1}
    if dupes:
        raise ValueError(f"test {name!r}: duplicate phase names {sorted(dupes)}")
    return TestDef(name=name, phases=ps, diagnosers=list(diagnosers))


test.__test__ = False  # type: ignore[attr-defined]


def checkpoint(*_: Any, **__: Any) -> Phase:
    raise NotImplementedError("checkpoint() arrives in Phase 2a")


def subtest(*_: Any, **__: Any) -> Phase:
    raise NotImplementedError("subtest() arrives in Phase 2a")


def monitors(*_: Any, **__: Any) -> Callable[[Any], Any]:
    raise NotImplementedError("@monitors arrives in Phase 2a")
