from __future__ import annotations

import re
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


# ------------------------------------------------------------------- subtests and checkpoints
@phase
def wifi_connect(t):
    raise AssertionError("no AP")


@phase
def wifi_throughput(t):
    pass


@phase
def ble_adv(t):
    pass


def test_a_failing_subtest_does_not_stop_the_rest(tmp_path):
    from jigworks import subtest

    out, status = run(
        tmp_path,
        ok_setup,
        subtest("wifi", [wifi_connect, wifi_throughput]),
        subtest("ble", [ble_adv]),
        after,
        teardown,
    )
    assert status == "failed"
    got = [(p.subtest, p.name, p.result) for p in out.phases]
    assert got == [
        (None, "ok_setup", "continue"),
        ("wifi", "wifi_connect", "error"),
        ("wifi", "wifi_throughput", "skip"),  # the rest of its own subtest
        ("ble", "ble_adv", "continue"),  # the next subtest still runs
        (None, "after", "continue"),
        (None, "teardown", "continue"),
    ]
    assert "subtest 'wifi'" in (out.phases[2].message or "")
    wifi, ble = out.cases
    assert (wifi.name, [(c.name, c.status) for c in wifi.children]) == (
        "wifi",
        [("wifi_connect", "failed"), ("wifi_throughput", "skipped")],
    )
    assert [(c.name, c.status) for c in ble.children] == [("ble_adv", "passed")]


def test_checkpoint_stops_after_a_failed_subtest(tmp_path):
    from jigworks import checkpoint, subtest

    out, status = run(
        tmp_path,
        subtest("wifi", [wifi_connect]),
        checkpoint("radios_up"),
        after,
        teardown,
    )
    assert status == "failed"
    assert results(out) == [
        ("wifi_connect", "error"),
        ("after", "skip"),
        ("teardown", "continue"),  # teardown still runs
    ]
    assert "checkpoint 'radios_up'" in (out.phases[1].message or "")


def test_checkpoint_passes_when_nothing_failed(tmp_path):
    from jigworks import checkpoint, subtest

    out, status = run(tmp_path, subtest("ble", [ble_adv]), checkpoint(), after)
    assert status == "passed" and results(out) == [("ble_adv", "continue"), ("after", "continue")]


def test_nested_subtests_and_stop(tmp_path):
    from jigworks import subtest

    @phase
    def halt(t):
        return PhaseResult.STOP

    out, _ = run(
        tmp_path,
        subtest("radio", [subtest("wifi", [wifi_throughput, halt]), subtest("ble", [ble_adv])]),
        after,
    )
    assert [(p.subtest, p.name, p.result) for p in out.phases] == [
        ("radio/wifi", "wifi_throughput", "continue"),
        ("radio/wifi", "halt", "stop"),
        ("radio/ble", "ble_adv", "skip"),  # stop ends the whole test
        (None, "after", "skip"),
    ]
    (radio,) = out.cases
    assert [g.name for g in radio.children] == ["wifi", "ble"]


def test_subtests_hold_main_phases_only():
    from jigworks import subtest

    with pytest.raises(ValueError, match="inside subtest"):
        test("t", [subtest("s", [teardown])])
    with pytest.raises(ValueError, match="duplicate phase names"):
        test("t", [after, subtest("s", [after])])


# ---------------------------------------------------------------------------------- monitors
def volts(values):
    it = iter(values)
    last = [values[-1]]

    def read(t):
        last[0] = next(it, last[0])
        return last[0]

    return read


def vbus(*a, **kw):
    return Measurement("vbus").with_unit(units.VOLT).in_range("4.75V", "5.25V", **kw)


def test_monitor_samples_during_the_phase(tmp_path):
    import time

    from jigworks import monitors

    @phase
    @monitors(vbus(), volts([5.0, 5.1, 4.9]), period="20ms")
    def soak(t):
        time.sleep(0.2)

    out, status = run(tmp_path, soak)
    m = out.phases[0].measurements[0]
    assert status == "passed" and m.outcome == "pass" and m.value is None
    # about one sample per period while the phase ran: never more, and several (a loaded CI
    # runner can starve the sampler thread, so the floor is loose: 6 of 10 on a macOS runner)
    ran = out.phases[0].duration_ms / 20
    assert m.samples is not None and 3 <= m.samples <= ran + 2, (m.samples, ran)
    assert m.summary["min"] == 4.9 and m.summary["max"] == 5.1 and m.unit == "V"
    assert m.series is not None and m.series in out.phases[0].attachments
    lines = (tmp_path / m.series).read_text().splitlines()
    assert lines[0] == "t_s,vbus_V" and len(lines) == m.samples + 1


def test_one_bad_sample_fails_the_phase(tmp_path):
    import time

    from jigworks import monitors

    @phase
    @monitors(vbus(), volts([5.0, 5.0, 4.5, 5.0]), period="10ms")
    def soak(t):
        time.sleep(0.1)

    out, status = run(tmp_path, soak)
    assert status == "failed" and out.phases[0].result == "fail"
    (d,) = [d for d in out.diagnoses if d.code == "limit_exceeded"]
    # when the bad sample was taken depends on the runner's speed (0.02s here, 0.1s on a slow CI
    # runner); the value and the limits don't
    assert d.kind == "code" and re.search(r"vbus=4\.5V at [\d.]+s outside limits", d.message)


def test_marginal_samples_and_plan_limits(tmp_path):
    import time

    from jigworks import monitors

    @phase
    # marginal first (a slow runner may take one sample in 50 ms) and last (the second run
    # continues the same reader)
    @monitors(vbus(marginal_min="4.85V"), volts([4.8, 5.0, 4.8]), period="10ms")
    def soak(t):
        time.sleep(0.05)

    out, status = run(tmp_path, soak)
    assert status == "passed" and out.marginal and out.phases[0].measurements[0].is_marginal
    # the plan's limits replace the test's, as for measurements
    out, status = run(tmp_path, soak, limits={"vbus": Limit(min="4.9V")})
    assert status == "failed" and out.phases[0].measurements[0].limit_source == "plan"


@pytest.mark.parametrize(
    ("err", "kind_", "status_"),
    [
        (DriverError("meter unplugged", code="device_gone"), "station", "broken"),
        (ValueError("bad parse"), "test", "broken"),
    ],
)
def test_a_sampling_error_is_diagnosed(tmp_path, err, kind_, status_):
    import time

    from jigworks import monitors

    calls = []

    def read(t):
        calls.append(1)
        if len(calls) > 2:
            raise err
        return 5.0

    @phase
    @monitors(vbus(), read, period="10ms")
    def soak(t):
        time.sleep(0.1)

    out, status = run(tmp_path, soak)
    assert status == status_ and len(calls) == 3  # the monitor stopped at the error
    (d,) = [d for d in out.diagnoses if d.message.startswith("monitor vbus")]
    assert d.kind == kind_


def test_monitors_stop_when_the_phase_fails(tmp_path):
    import threading
    import time

    from jigworks import monitors

    calls = []

    @phase
    @monitors(vbus(), lambda t: calls.append(1) or 5.0, period="10ms")
    def soak(t):
        time.sleep(0.05)
        raise AssertionError("firmware said no")

    out, status = run(tmp_path, soak)
    n = len(calls)
    time.sleep(0.1)
    assert status == "failed" and len(calls) == n  # no sampling after the phase
    assert not [th for th in threading.enumerate() if th.name.startswith("monitor-")]
    assert out.phases[0].measurements[0].samples == n  # what it saw is still recorded


def test_a_name_both_measured_and_monitored_is_rejected():
    from jigworks import monitors

    with pytest.raises(ValueError, match="both measures and monitors"):

        @phase
        @measures(Measurement("vbus"))
        @monitors("vbus", lambda t: 5.0)
        def soak(t):
            pass

        test("t", [soak])


def test_monitors_count_as_declared_for_plan_limits():
    from jigworks import monitors

    @phase
    @monitors(vbus(), lambda t: 5.0)
    def soak(t):
        pass

    assert test("t", [soak]).measurement_decls()["vbus"].unit.base == "V"
