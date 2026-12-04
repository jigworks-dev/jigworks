from __future__ import annotations

import json
from pathlib import Path

import pytest

from jigworks.home import Config, HealthConfig, Home
from jigworks.plan.compile import Filters
from jigworks.records.writer import ResultsTree
from jigworks.sched.engine import Engine, RunRequest
from jigworks.station.drivers.fake import FakeBoard
from tests.conftest import FIXTURES


def no_idle_canary() -> Config:
    return Config(health=HealthConfig(canary_idle=None))


def run(project: Path, home: Home, fake_lab, config: Config | None = None, **kw):
    engine = Engine(home, config or no_idle_canary(), inventory=fake_lab)
    events: list[tuple[str, dict]] = []
    engine.listener = lambda k, d: events.append((k, d))
    prepared = engine.prepare(RunRequest(plan_root=project, **kw))
    record = engine.execute(prepared)
    return record, engine, events


def records(home: Home, run_id: str):
    tree = ResultsTree(home.results)
    return [tree.read_record(p) for p in tree.records(run_id)]


def job(record, key_prefix):
    return next(j for j in record.jobs if j.key.startswith(key_prefix))


def test_full_run_passes(project, home, fake_lab):
    record, _, _ = run(project, home, fake_lab)
    assert record.outcome == "passed", [(j.key, j.status, j.reason) for j in record.jobs]
    statuses = {j.key: j.status for j in record.jobs}
    assert statuses["test:smoke:hw:nrf52840dk/nrf52840"] == "passed"
    assert statuses["test:smoke:emu:qemu_cortex_m3"] == "passed"
    assert statuses["test:unit:host:native_sim"] == "passed"
    recs = {r.job_id: r for r in records(home, record.run_id)}
    hw = recs[job(record, "test:smoke:hw").job_id]
    assert hw.station_id in ("fake-bench/nrf-a", "fake-bench/nrf-b")
    assert hw.dut_id and hw.dut_id.startswith("fake:")
    m = hw.measurement("ready", "boot_to_ready")
    assert (
        m.outcome == "pass"
        and m.unit == "s"
        and m.display_unit == "ms"
        and m.limit_source == "test"
    )
    assert any(a.endswith("teardown.txt") for a in hw.attachments)
    assert any("console-dut.log" in a for a in hw.attachments)
    assert any("driver-actions.log" in a for a in hw.attachments)
    build = recs[job(record, "build:app:nrf52840dk").job_id]
    assert build.measurement("build", "rom_bytes").value == 19876
    unit = recs[job(record, "test:unit").job_id]
    assert [c.name for c in unit.cases[0].children] == ["sem", "mutex"]
    run_dir = home.results / "runs" / record.run_id
    assert (run_dir / "provenance.json").exists()
    repro = (run_dir / "jobs" / hw.job_id / "repro.sh").read_text()
    assert "--test smoke --variant hw" in repro
    # station teardown powered the board off
    assert FakeBoard(hw.station_id.split("/")[1]).read()["powered"] is False


def test_unplugged_board_is_broken_then_retried_on_sibling(project, home, fake_lab):
    FakeBoard("nrf-a").update(plugged=False)
    record, engine, events = run(
        project, home, fake_lab, filters=Filters(kinds=["hardware"]), station=None
    )
    hw = job(record, "test:smoke:hw")
    assert hw.status == "passed" and hw.attempts == 2 and hw.station_id == "fake-bench/nrf-b"
    attempts = [r for r in records(home, record.run_id) if r.job_id == hw.job_id]
    first = next(r for r in attempts if r.attempt == 1)
    assert first.status == "broken" and first.station_id == "fake-bench/nrf-a"
    assert any(d.kind == "station" for d in first.diagnoses)
    assert engine.stations.state("fake-bench/nrf-a") in ("suspect", "quarantined")
    assert FakeBoard("nrf-a").read()["powered"] is False  # port off after teardown
    assert any(k == "job_retry" for k, _ in events)


def test_all_stations_down_is_incomplete_not_failed(project, home, fake_lab):
    FakeBoard("nrf-a").update(plugged=False)
    FakeBoard("nrf-b").update(plugged=False)
    record, _, _ = run(project, home, fake_lab, filters=Filters(kinds=["hardware"]))
    hw = job(record, "test:smoke:hw")
    assert hw.status == "broken"
    assert record.outcome == "incomplete"


def test_flash_failure_is_broken_with_station_diagnosis(project, home, fake_lab):
    FakeBoard("nrf-a").update(flash_failures=5)
    record, _, _ = run(
        project, home, fake_lab, filters=Filters(kinds=["hardware"]), station="nrf-a"
    )
    hw = job(record, "test:smoke:hw")
    assert hw.status == "broken" and "flash_failed" in hw.diagnoses


def test_measurement_limit_from_plan_fails_the_test(project, home, fake_lab):
    plan = project / "jigworks.yaml"
    plan.write_text(
        plan.read_text().replace(
            "    timeout: 30s\n",
            "    timeout: 30s\n    limits:\n      boot_to_ready: { max: 0s }\n",
        )
    )
    record, _, _ = run(project, home, fake_lab, filters=Filters(kinds=["emulated"]))
    emu = job(record, "test:smoke:emu")
    assert emu.status == "failed" and record.outcome == "failed"
    rec = next(r for r in records(home, record.run_id) if r.job_id == emu.job_id)
    m = rec.measurement("ready", "boot_to_ready")
    assert m.outcome == "fail" and m.limit_source == "plan"
    assert [p.result for p in rec.phases] == ["continue", "fail", "skip", "skip", "continue"]
    [d] = [d for d in rec.diagnoses if d.code == "limit_exceeded"]
    assert d.kind == "code" and d.phase == "ready" and d.message.startswith("boot_to_ready=")
    assert emu.diagnoses == ["limit_exceeded"]  # reports and chat group failures by it


def test_timeout_still_runs_teardown(project, home, fake_lab, monkeypatch):
    monkeypatch.setenv("FAKE_HANG", "1")
    plan = project / "jigworks.yaml"
    plan.write_text(plan.read_text().replace("timeout: 30s", "timeout: 3s"))
    record, _, _ = run(project, home, fake_lab, filters=Filters(kinds=["emulated"]))
    emu = job(record, "test:smoke:emu")
    assert emu.status == "failed" and "timeout" in emu.diagnoses
    rec = next(r for r in records(home, record.run_id) if r.job_id == emu.job_id)
    assert rec.phases[-1].name == "power_off" and rec.phases[-1].result == "continue"


def test_failing_build_skips_dependents(project, home, fake_lab, monkeypatch):
    monkeypatch.setenv("FAKE_BUILD_RC", "2")
    record, _, _ = run(project, home, fake_lab)
    assert job(record, "build:app:qemu").status == "failed"
    smoke = job(record, "test:smoke:emu")
    assert smoke.status == "skipped" and smoke.reason == "build_failed"
    assert job(record, "test:unit").status == "passed"
    assert record.outcome == "failed"


def test_needs_not_met_skips(project, home, fake_lab, monkeypatch):
    plan = project / "jigworks.yaml"
    plan.write_text(
        plan.read_text()
        + "  - id: after\n    build: app\n    entry: tests/smoke.py:test\n    needs: [unit]\n    variants:\n      emu: { provider: qemu }\n"
    )
    monkeypatch.setenv("FAKE_UNIT_FAIL", "1")
    record, _, _ = run(project, home, fake_lab)
    assert job(record, "test:unit").status == "failed"
    after = job(record, "test:after")
    assert after.status == "skipped" and after.reason == "needs_not_met"


def test_flaky_on_retry(project, home, fake_lab, tmp_path, monkeypatch):
    marker = tmp_path / "first-run-done"
    unit = project / "unit.py"
    unit.write_text(
        unit.read_text().replace(
            'fail = os.environ.get("FAKE_UNIT_FAIL")',
            f"fail = not Path({str(marker)!r}).exists()\nPath({str(marker)!r}).touch()",
        )
    )
    plan = project / "jigworks.yaml"
    plan.write_text(plan.read_text().replace('args: ["', 'retries: 1\n    args: ["', 1))
    record, _, _ = run(project, home, fake_lab, filters=Filters(tests=["unit"]))
    u = job(record, "test:unit")
    assert u.status == "passed" and u.flaky and u.attempts == 2


def test_run_cli_json(project, tmp_path, fake_lab):
    from typer.testing import CliRunner

    from jigworks.cli import app

    r = CliRunner().invoke(
        app,
        [
            "run",
            str(project),
            "--only",
            "host",
            "--json",
            "--local",
            "--home",
            str(tmp_path / "h"),
            "-i",
            str(FIXTURES / "fake_lab"),
        ],
    )
    assert r.exit_code == 0, r.output
    data = json.loads(r.output)
    assert data["schema"] == "jigworks.cli.run/1" and data["data"]["outcome"] == "passed"


@pytest.mark.parametrize("bad_event", ["nope"])
def test_unknown_event(project, home, fake_lab, bad_event):
    from jigworks.sched.engine import RunError

    with pytest.raises(RunError):
        run(project, home, fake_lab, event=bad_event)


def test_killed_test_process_is_broken_and_station_torn_down(
    project, home, fake_lab, tmp_path, monkeypatch
):
    monkeypatch.setenv("FAKE_DIE_ONCE", str(tmp_path / "died"))
    record, _, _ = run(project, home, fake_lab, filters=Filters(kinds=["hardware"]))
    hw = job(record, "test:smoke:hw")
    attempts = sorted(
        (r for r in records(home, record.run_id) if r.job_id == hw.job_id), key=lambda r: r.attempt
    )
    first = attempts[0]
    assert first.status == "broken" and [d.code for d in first.diagnoses] == ["executor_lost"]
    assert FakeBoard(first.station_id.split("/")[1]).read()["powered"] is False
    assert hw.status == "passed" and hw.attempts == 2 and attempts[1].station_id != first.station_id


def test_missing_hardware_blocks_only_runs_that_select_it(project, home, fake_lab):
    from jigworks.sched.engine import RunError

    plan = project / "jigworks.yaml"
    plan.write_text(
        plan.read_text()
        + "  - id: needs-jumper\n    build: app\n    entry: tests/smoke.py:test\n    variants:\n      hw: { provider: lab, requires: { board: nrf52840dk, loopback: true } }\n"
    )
    record, _, _ = run(project, home, fake_lab, filters=Filters(tests=["unit"]))
    assert record.outcome == "passed"
    with pytest.raises(RunError, match="needs-jumper:hw"):
        run(project, home, fake_lab, filters=Filters(tests=["needs-jumper"]))


def test_interrupt_stops_running_tests_and_runs_teardown(project, home, fake_lab, monkeypatch):
    """Ctrl-C on a run stops a running hardware test promptly (not after it finishes), still
    runs its teardown phases and station teardown, and doesn't retry or leave the station busy.
    Bench finding: an interrupted guided drill left its run going for a minute, holding the
    writer lock and the station."""
    import threading
    import time

    monkeypatch.setenv("FAKE_HANG", "1")  # the test would sleep 60 s in maybe_hang
    engine = Engine(home, no_idle_canary(), inventory=fake_lab)
    prepared = engine.prepare(RunRequest(plan_root=project, filters=Filters(kinds=["hardware"])))

    def cancel_once_the_test_runs() -> None:  # like Ctrl-C while the hardware test is going
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            specs = list(home.results.glob("runs/*/jobs/*/attempts/1/attempt-spec.json"))
            if any('"provider":"lab"' in p.read_text().replace(" ", "") for p in specs):
                time.sleep(2)  # into the test's phases
                break
            time.sleep(0.1)
        engine.cancel()

    threading.Thread(target=cancel_once_the_test_runs, daemon=True).start()
    t0 = time.monotonic()
    record = engine.execute(prepared)
    assert time.monotonic() - t0 < 30
    hw = job(record, "test:smoke:hw")
    assert hw.status == "skipped" and hw.attempts == 1, (hw.status, hw.reason, hw.diagnoses)
    assert "cancelled" in hw.diagnoses
    rec = next(r for r in records(home, record.run_id) if r.job_id == hw.job_id)
    assert rec.phases[-1].name == "power_off" and rec.phases[-1].result == "continue"
    assert FakeBoard(hw.station_id.split("/")[-1]).read()["powered"] is False
    assert engine.stations.state(hw.station_id) == "ready"
