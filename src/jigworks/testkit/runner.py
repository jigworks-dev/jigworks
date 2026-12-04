"""Phase execution: results, repeats, teardown rules, measurements, diagnoses.

Rules:

* Phases run in order: setup, main, teardown (by ``kind``; order within a kind is kept).
* A phase returns ``None``/``continue``, ``stop``, ``repeat`` (bounded), ``skip`` or ``fail``.
* An exception is diagnosed (built-in diagnosers, then the phase's and the test's own).
* A declared measurement left unset fails the phase.
* After any failure, remaining main phases are skipped.
* Teardown phases run whenever every setup phase completed, even after failures or timeouts.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from jigworks.plan.models import Limit
from jigworks.records.models import DiagnosisRecord, PhaseRecord
from jigworks.testkit.api import Phase, PhaseResult, TestDef
from jigworks.testkit.context import TestContext
from jigworks.testkit.diagnosers import Diagnosis, diagnose_exception
from jigworks.testkit.measurement import (
    Measurement,
    ValidatorError,
    evaluate,
    to_si,
    validators_from_limit,
)
from jigworks.util.timefmt import iso


class TestTimeout(TimeoutError):
    """Raised in the test process when the parent asks it to stop (SIGTERM)."""


@dataclass
class TestOutcome:
    __test__ = False

    phases: list[PhaseRecord] = field(default_factory=list)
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
    main = [p for p in testdef.phases if p.kind == "main"]
    teardown = [p for p in testdef.phases if p.kind == "teardown"]
    console_spoke = [False]

    def console_ever_spoke() -> bool:
        for n in t.station.nodes.values():
            if n.has_console and n._console is not None and n._console.received_any:
                console_spoke[0] = True
        return console_spoke[0]

    def run_phase(p: Phase) -> str:
        declared = {m.name: m for m in p.measurements}
        attempts = 0
        while True:
            attempts += 1
            rec = PhaseRecord(name=p.name, kind=p.kind, started_at=iso())
            t._begin_phase(p.name, declared)
            t0 = time.monotonic()
            err: BaseException | None = None
            result: str = PhaseResult.CONTINUE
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
            rec.duration_ms = int((time.monotonic() - t0) * 1000)
            rec.attachments = list(t._attachments)

            if result == PhaseResult.REPEAT:
                if attempts < p.repeat_limit:
                    continue
                result = "fail"
                rec.message = f"repeat limit ({p.repeat_limit}) reached"

            if result in ("continue", "stop"):
                failed_measurement = _record_measurements(p, declared, t, rec, plan_limits, outcome)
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
    if setup_ok:
        stopped = False
        for p in main:
            if stopped:
                outcome.phases.append(
                    PhaseRecord(
                        name=p.name,
                        kind="main",
                        result="skip",
                        message="not run: an earlier phase failed or stopped",
                    )
                )
                continue
            r = run_phase(p)
            if r in ("fail", "error", "stop"):
                stopped = True
        for p in teardown:
            run_phase(p)
    else:
        for p in [*main, *teardown]:
            outcome.phases.append(
                PhaseRecord(
                    name=p.name,
                    kind=p.kind,
                    result="skip",
                    message="not run: setup did not complete",
                )
            )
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
            shown = mrec.value
            failure = failure or f"{name}={shown} outside limits"
            # A code diagnosis keeps the status failed, and names what was out of limits.
            outcome.diagnoses.append(
                DiagnosisRecord(
                    code="limit_exceeded",
                    kind="code",
                    message=f"{name}={shown}{mrec.unit} outside limits ({mrec.limit_source})",
                    phase=p.name,
                )
            )
        if mrec.is_marginal:
            outcome.marginal = True
    return failure
