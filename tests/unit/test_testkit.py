from __future__ import annotations

from pathlib import Path

import pytest

from jigworks import Measurement, PhaseResult, measures, phase, test, units
from jigworks.plan.models import Limit
from jigworks.records.models import TestRecord
from jigworks.station.drivers.base import ActionLog, DeviceGone, DriverError, ExpectTimeout
from jigworks.station.handle import StationHandle
from jigworks.testkit.context import TestContext
from jigworks.testkit.diagnosers import Diagnosis, status_from
from jigworks.testkit.measurement import evaluate
from jigworks.testkit.runner import run_test


def ctx(tmp_path: Path) -> TestContext:
    return TestContext(
        StationHandle(id="none", nodes={}, actions=ActionLog()),
        None,
        tmp_path / "attachments",
        test_id="t",
    )


def run(tmp_path, *phases, limits=None, diagnosers=()):
    out = run_test(test("t", list(phases), diagnosers=diagnosers), ctx(tmp_path), limits)
    return out, status_from(out.diagnoses, out.any_failure)


@phase(kind="setup")
def ok_setup(t):
    pass


@phase(kind="setup")
def bad_setup(t):
    raise DriverError("flash verify failed", code="flash_failed")


@phase(kind="teardown")
def teardown(t):
    t.attach("td.txt", "ran")


@phase
def boom(t):
    raise AssertionError("value mismatch")


@phase
def after(t):
    pass


def results(out):
    return [(p.name, p.result) for p in out.phases]


def test_teardown_runs_after_main_failure(tmp_path):
    out, status = run(tmp_path, ok_setup, boom, after, teardown)
    assert results(out) == [
        ("ok_setup", "continue"),
        ("boom", "error"),
        ("after", "skip"),
        ("teardown", "continue"),
    ]
    assert status == "failed"
    assert out.diagnoses[0].code == "assertion_failed" and out.diagnoses[0].kind == "code"


def test_no_teardown_when_setup_fails(tmp_path):
    out, status = run(tmp_path, bad_setup, boom, teardown)
    assert results(out) == [("bad_setup", "error"), ("boom", "skip"), ("teardown", "skip")]
    assert status == "broken" and out.diagnoses[0].code == "flash_failed"


@pytest.mark.parametrize(
    ("err", "kind_", "code", "status"),
    [
        (DeviceGone("gone"), "main", "device_gone", "broken"),
        (ExpectTimeout("x", 1, False, ""), "setup", "console_silent", "broken"),
        (ExpectTimeout("x", 1, True, "junk"), "setup", "boot_banner_missing", "broken"),
        (ExpectTimeout("x", 1, True, "junk"), "main", "expect_timeout", "failed"),
        (KeyError("oops"), "main", "test_error", "broken"),
        (DriverError("nope", code="not_supported"), "main", "unsupported_driver_call", "broken"),
    ],
)
def test_builtin_diagnoses(tmp_path, err, kind_, code, status):
    def f(t):
        raise err

    p = phase(kind=kind_, name="p")(f)
    out, st = run(tmp_path, p)
    assert out.diagnoses[0].code == code and st == status


def test_repeat_is_bounded(tmp_path):
    calls = []

    @phase(repeat_limit=3)
    def flaky(t):
        calls.append(1)
        return PhaseResult.REPEAT

    out, status = run(tmp_path, flaky)
    assert len(calls) == 3 and out.phases[0].result == "fail" and status == "failed"


def test_repeat_then_continue(tmp_path):
    calls = []

    @phase
    def second_time(t):
        calls.append(1)
        return PhaseResult.REPEAT if len(calls) < 2 else None

    _out, status = run(tmp_path, second_time)
    assert status == "passed" and len(calls) == 2


def test_skip_and_stop(tmp_path):
    @phase
    def skipper(t):
        return PhaseResult.SKIP

    @phase
    def stopper(t):
        return PhaseResult.STOP

    out, status = run(tmp_path, skipper, stopper, after, teardown)
    assert results(out) == [
        ("skipper", "skip"),
        ("stopper", "stop"),
        ("after", "skip"),
        ("teardown", "continue"),
    ]
    assert status == "passed"


def test_measurements_and_limits(tmp_path):
    @phase
    @measures(
        Measurement("current")
        .with_unit(units.MICROAMP)
        .in_range(maximum="15uA", marginal_max="12uA")
    )
    def measure(t):
        t.measure("current", 13e-6)

    out, status = run(tmp_path, measure)
    m = out.phases[0].measurements[0]
    assert status == "passed" and m.outcome == "pass" and m.is_marginal and out.marginal
    assert m.unit == "A" and m.display_unit == "uA" and m.limit_source == "test"

    out, status = run(tmp_path, measure, limits={"current": Limit(max="10uA")})
    m = out.phases[0].measurements[0]
    assert status == "failed" and m.outcome == "fail" and m.limit_source == "plan"


def test_unset_measurement_fails(tmp_path):
    @phase
    @measures(Measurement("x"))
    def forgot(t):
        pass

    out, status = run(tmp_path, forgot)
    assert status == "failed" and "not set" in (out.phases[0].message or "")


def test_undeclared_measurement_is_test_error(tmp_path):
    @phase
    def sneaky(t):
        t.measure("nope", 1)

    out, status = run(tmp_path, sneaky)
    assert status == "broken" and out.diagnoses[0].code == "test_error"


def test_limit_unit_mismatch_is_test_defect(tmp_path):
    @phase
    @measures(Measurement("t").with_unit(units.SECOND).in_range(maximum="5uA"))
    def p(t):
        t.measure("t", 1)

    out, status = run(tmp_path, p)
    assert status == "broken" and out.diagnoses[0].code == "invalid_limit"


def test_project_diagnoser_reclassifies(tmp_path):
    def hardfault(t, rec, err):
        if err is not None and "HardFault" in str(err):
            return Diagnosis("hardfault_in_ble_stack", "code", "fault dump shows BLE stack")
        return None

    @phase
    def crash(t):
        raise RuntimeError("HardFault at 0x1234")

    out, _status = run(tmp_path, crash, diagnosers=[hardfault])
    codes = {d.code for d in out.diagnoses}
    assert "hardfault_in_ble_stack" in codes


def test_validators_misc():
    m = Measurement("v").equals("1.2.3")
    assert evaluate(m, "1.2.3", m.validators, "test").outcome == "pass"
    m = Measurement("v").matches(r"^ok")
    assert evaluate(m, "nope", m.validators, "test").outcome == "fail"
    m = Measurement("v").with_unit("V").within_pct("3.3V", 5)
    assert evaluate(m, 3.4, m.validators, "test").outcome == "pass"
    assert evaluate(m, 3.0, m.validators, "test").outcome == "fail"
    m = Measurement("v").with_validator(lambda v: v % 2 == 0, "even")
    assert evaluate(m, 4, m.validators, "test").outcome == "pass"


def test_attach_and_record_shape(tmp_path):
    out, status = run(tmp_path, ok_setup, teardown)
    assert out.phases[-1].attachments == ["attachments/teardown/td.txt"]
    rec = TestRecord(
        test_id="x/t", job_id="j", run_id="r", status=status, started_at="now", phases=out.phases
    )
    assert rec.model_dump()["phases"][1]["attachments"]


def test_duplicate_phase_names_rejected():
    with pytest.raises(ValueError):
        test("t", [after, after])
