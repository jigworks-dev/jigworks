"""Phase execution: results, repeats, teardown rules, measurements, diagnoses.

Rules:

* Phases run in order: setup, main, teardown (by ``kind``; order within a kind is kept).
* A phase returns ``None``/``continue``, ``stop``, ``repeat`` (bounded), ``skip`` or ``fail``.
* An exception is diagnosed (built-in diagnosers, then the phase's and the test's own).
* A declared measurement left unset fails the phase.
* After a failure, the rest of its scope is skipped: the test's remaining main phases, or the
  rest of the subtest it happened in. A subtest's failure doesn't stop what follows it; a
  ``checkpoint()`` stops its scope if anything earlier in it failed. ``stop`` ends the test.
* Teardown phases run whenever every setup phase completed, even after failures or timeouts.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from jigworks.plan.models import Limit
from jigworks.records.models import CaseRecord, DiagnosisRecord, PhaseRecord, Status
from jigworks.testkit.api import Checkpoint, Item, Phase, PhaseResult, Subtest, TestDef
from jigworks.testkit.context import TestContext
from jigworks.testkit.diagnosers import Diagnosis, diagnose_exception
from jigworks.testkit.measurement import (
    Measurement,
    ValidatorError,
    evaluate,
    shown,
    to_si,
    validators_from_limit,
)
from jigworks.testkit.monitor import MonitorRun, monitor_error
from jigworks.util.timefmt import iso


class TestTimeout(TimeoutError):
    """Raised in the test process when the parent asks it to stop (SIGTERM)."""


@dataclass
class TestOutcome:
    __test__ = False

    phases: list[PhaseRecord] = field(default_factory=list)
    cases: list[CaseRecord] = field(default_factory=list)  # one group per subtest
    diagnoses: list[DiagnosisRecord] = field(default_factory=list)
    any_failure: bool = False
    marginal: bool = False
    message: str | None = None


def _run_project_diagnosers(
    fns: list[Any],
    t: TestContext,
    rec: PhaseRecord | None,
    err: BaseException | None,
    phase: str | None,
) -> list[DiagnosisRecord]:
    out: list[DiagnosisRecord] = []
    for fn in fns:
        try:
            res = fn(t, rec, err)
        except Exception as e:  # a broken diagnoser is a test defect
            out.append(
                DiagnosisRecord(
                    code="diagnoser_error",
                    kind="test",
                    message=f"{getattr(fn, '__name__', fn)}: {e}",
                    phase=phase,
                )
            )
            continue
        for d in res if isinstance(res, list | tuple) else [res]:
            if isinstance(d, Diagnosis):
                out.append(d.record(phase))
            elif isinstance(d, DiagnosisRecord):
                out.append(d)
    return out


def run_test(
    testdef: TestDef, t: TestContext, plan_limits: dict[str, Limit] | None = None
) -> TestOutcome:
    plan_limits = plan_limits or {}
    outcome = TestOutcome()
    setup = [p for p in testdef.phases if p.kind == "setup"]
    main = testdef.main_items()
    teardown = [p for p in testdef.phases if p.kind == "teardown"]
    console_spoke = [False]

    def console_ever_spoke() -> bool:
        for n in t.station.nodes.values():
            if n.has_console and n._console is not None and n._console.received_any:
                console_spoke[0] = True
        return console_spoke[0]

    def run_phase(p: Phase, subtest: str | None = None) -> str:
        declared = {m.name: m for m in p.measurements}
        attempts = 0
        while True:
            attempts += 1
            rec = PhaseRecord(name=p.name, kind=p.kind, subtest=subtest, started_at=iso())
            t._begin_phase(p.name, declared)
            t0 = time.monotonic()
            err: BaseException | None = None
            result: str = PhaseResult.CONTINUE
            running = [MonitorRun(mon, t).start() for mon in p.monitors]
            try:
                ret = p.func(t)
                result = ret if isinstance(ret, str) else PhaseResult.CONTINUE
                if result not in ("continue", "stop", "repeat", "skip", "fail"):
                    raise ValueError(f"phase returned unknown result {ret!r}")
            except TestTimeout as e:
                err = e
                result = "error"
            except Exception as e:
                err = e
                result = "error"
            finally:
                for run in running:
                    run.stop()
            rec.duration_ms = int((time.monotonic() - t0) * 1000)
            monitor_failure = _record_monitors(p, running, t, rec, plan_limits, outcome)
            rec.attachments = list(t._attachments)

            if result == PhaseResult.REPEAT:
                if attempts < p.repeat_limit:
                    continue
                result = "fail"
                rec.message = f"repeat limit ({p.repeat_limit}) reached"

            if result in ("continue", "stop"):
                failed_measurement = _record_measurements(p, declared, t, rec, plan_limits, outcome)
                failed_measurement = failed_measurement or monitor_failure
                if failed_measurement:
                    result = "fail"
                    rec.message = rec.message or failed_measurement
            elif result == "skip":
                pass
            else:
                # failed/errored phases still record what they measured
                _record_measurements(p, declared, t, rec, plan_limits, outcome, allow_unset=True)

            if err is not None:
                diag = diagnose_exception(err, p.name, p.kind, console_ever_spoke())
                rec.message = diag.message.splitlines()[0] if diag.message else type(err).__name__
                outcome.diagnoses.append(diag)
                outcome.diagnoses += _run_project_diagnosers(
                    p.diagnosers + testdef.diagnosers, t, rec, err, p.name
                )
            elif result == "fail" or p.diagnosers:
                outcome.diagnoses += _run_project_diagnosers(p.diagnosers, t, rec, None, p.name)

            rec.result = result  # type: ignore[assignment]
            outcome.phases.append(rec)
            if result in ("fail", "error"):
                outcome.any_failure = True
                outcome.message = outcome.message or f"{p.name}: {rec.message or result}"
            return result

    setup_ok = True
    for p in setup:
        r = run_phase(p)
        if r in ("fail", "error"):
            setup_ok = False
            break
        if r == "stop":
            break

    def skip(items: list[Item], path: list[str], why: str) -> None:
        for it in items:
            if isinstance(it, Phase):
                outcome.phases.append(
                    PhaseRecord(
                        name=it.name,
                        kind=it.kind,
                        subtest="/".join(path) or None,
                        result="skip",
                        message=f"not run: {why}",
                    )
                )
            elif isinstance(it, Subtest):
                skip(it.items, [*path, it.name], why)

    ended = [False]  # a phase returned STOP: the whole test ends

    def run_scope(items: list[Item], path: list[str]) -> bool:
        """Run a scope (the test's main part or a subtest); True if anything in it failed."""
        failed = False
        for i, it in enumerate(items):
            if ended[0]:
                skip(items[i:], path, "an earlier phase stopped the test")
                break
            if isinstance(it, Checkpoint):
                if failed:
                    skip(items[i + 1 :], path, f"checkpoint {it.name!r}: an earlier phase failed")
                    break
                continue
            if isinstance(it, Subtest):
                failed |= run_scope(it.items, [*path, it.name])
                continue
            r = run_phase(it, "/".join(path) or None)
            if r == "stop":
                ended[0] = True
            elif r in ("fail", "error"):
                failed = True
                where = f"subtest {path[-1]!r}" if path else "the test"
                skip(items[i + 1 :], path, f"an earlier phase of {where} failed")
                break
        return failed

    if setup_ok:
        run_scope(main, [])
        for p in teardown:
            run_phase(p)
    else:
        skip([*main, *teardown], [], "setup did not complete")
    outcome.cases = _subtest_cases(main, outcome) + list(t._cases)
    outcome.diagnoses += (
        _run_project_diagnosers(testdef.diagnosers, t, None, None, None)
        if not outcome.any_failure and testdef.diagnosers
        else []
    )
    return outcome


def _record_measurements(
    p: Phase,
    declared: dict[str, Measurement],
    t: TestContext,
    rec: PhaseRecord,
    plan_limits: dict[str, Limit],
    outcome: TestOutcome,
    allow_unset: bool = False,
) -> str | None:
    failure: str | None = None
    for name, m in declared.items():
        raw = t._values.get(name)
        try:
            value = None if raw is None else to_si(raw, m.unit)
            if name in plan_limits:
                validators, source = validators_from_limit(plan_limits[name]), "plan"
            else:
                validators, source = m.validators, "test"
            mrec = evaluate(m, value, validators, source)
        except ValidatorError as e:
            outcome.diagnoses.append(
                DiagnosisRecord(
                    code="invalid_limit", kind="test", message=f"{name}: {e}", phase=p.name
                )
            )
            failure = failure or f"{name}: invalid limit"
            continue
        rec.measurements.append(mrec)
        if mrec.outcome == "unset" and not allow_unset:
            failure = failure or f"measurement {name!r} was not set"
        elif mrec.outcome == "fail":
            value_shown = shown(mrec.value, m.unit)
            failure = failure or f"{name}={value_shown} outside limits"
            # A code diagnosis keeps the status failed, and names what was out of limits.
            outcome.diagnoses.append(
                DiagnosisRecord(
                    code="limit_exceeded",
                    kind="code",
                    message=f"{name}={value_shown} outside limits ({mrec.limit_source})",
                    phase=p.name,
                )
            )
        if mrec.is_marginal:
            outcome.marginal = True
    return failure


def _subtest_cases(
    items: list[Item], outcome: TestOutcome, path: tuple[str, ...] = ()
) -> list[CaseRecord]:
    """The results tree (subtest -> phase) for the subtests among ``items``."""
    by_name = {(p.subtest, p.name): p for p in outcome.phases}
    out: list[CaseRecord] = []
    for it in items:
        if not isinstance(it, Subtest):
            continue
        sub = (*path, it.name)
        group = CaseRecord(name=it.name)
        for inner in it.items:
            if isinstance(inner, Phase):
                rec = by_name.get(("/".join(sub), inner.name))
                if rec is None:
                    continue
                group.children.append(
                    CaseRecord(
                        name=inner.name,
                        status=_case_status(rec, outcome),
                        duration_ms=rec.duration_ms,
                        message=rec.message,
                        measurements=rec.measurements,
                        attachments=rec.attachments,
                    )
                )
        group.children += _subtest_cases(it.items, outcome, sub)
        group.duration_ms = sum(c.duration_ms for c in group.children)
        out.append(group)
    return out


def _case_status(rec: PhaseRecord, outcome: TestOutcome) -> Status:
    if rec.result == "skip":
        return "skipped"
    if rec.result in ("continue", "stop"):
        return "passed"
    kinds = {d.kind for d in outcome.diagnoses if d.phase == rec.name}
    return "broken" if kinds & {"station", "test"} else "failed"


def _record_monitors(
    p: Phase,
    running: list[MonitorRun],
    t: TestContext,
    rec: PhaseRecord,
    plan_limits: dict[str, Limit],
    outcome: TestOutcome,
) -> str | None:
    """Add each monitor's measurement (summary, series attachment) to the phase record; the
    first failure, if any, as a message."""
    failure: str | None = None
    for run in running:
        m = run.monitor.measurement
        try:
            if m.name in plan_limits:
                validators, source = validators_from_limit(plan_limits[m.name]), "plan"
            else:
                validators, source = m.validators, "test"
            mrec, bad = run.record(validators, source)
        except ValidatorError as e:
            outcome.diagnoses.append(
                DiagnosisRecord(
                    code="invalid_limit", kind="test", message=f"{m.name}: {e}", phase=p.name
                )
            )
            failure = failure or f"{m.name}: invalid limit"
            continue
        if run.samples:
            mrec.series = t.attach(f"{m.name}.csv", run.csv(), "text/csv")
        rec.measurements.append(mrec)
        if run.error is not None:
            outcome.diagnoses.append(monitor_error(run.error, m.name, p.name))
            failure = failure or f"monitor {m.name} failed: {run.error}"
        elif mrec.outcome == "unset":
            failure = failure or f"monitor {m.name} took no samples"
        if bad:
            failure = failure or bad
            outcome.diagnoses.append(
                DiagnosisRecord(
                    code="limit_exceeded", kind="code", message=f"{bad} ({source})", phase=p.name
                )
            )
        if mrec.is_marginal:
            outcome.marginal = True
    return failure
