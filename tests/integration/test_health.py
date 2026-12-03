from __future__ import annotations

from typer.testing import CliRunner

from jigworks.cli import app
from jigworks.home import Config, HealthConfig
from jigworks.plan.compile import Filters
from jigworks.records.index import Index
from jigworks.records.writer import ResultsTree
from jigworks.sched.engine import Engine, RunRequest
from jigworks.station.drivers.fake import FakeBoard
from tests.conftest import FIXTURES


def run(project, home, fake_lab, config=None, **kw):
    engine = Engine(home, config or Config(), inventory=fake_lab, index=Index(home.index_location))
    return engine.execute(engine.prepare(RunRequest(plan_root=project, **kw))), engine


def job(record, prefix):
    return next(j for j in record.jobs if j.key.startswith(prefix))


def test_idle_canary_catches_bad_station_before_the_job(project, home, fake_lab):
    FakeBoard("nrf-a").update(plugged=False)
    record, engine = run(project, home, fake_lab, filters=Filters(kinds=["hardware"]))
    hw = job(record, "test:smoke:hw")
    # the job never ran on nrf-a: its only attempt was on nrf-b
    assert hw.status == "passed" and hw.attempts == 1 and hw.station_id == "fake-bench/nrf-b"
    assert engine.stations.state("fake-bench/nrf-a") in ("suspect", "quarantined")


def test_image_that_never_boots_is_a_code_failure(project, home, fake_lab):
    # the app image prints garbage instead of the banner on every board; canaries still pass
    for b in ("nrf-a", "nrf-b"):
        FakeBoard(b).update(banner="\x00garbage", boot_lines=[])
    cfg = Config(health=HealthConfig(canary_idle=None))
    record, engine = run(project, home, fake_lab, config=cfg, filters=Filters(kinds=["hardware"]))
    hw = job(record, "test:smoke:hw")
    assert hw.status == "failed", (hw.status, hw.reason, hw.diagnoses)
    assert "boot_failure_confirmed" in hw.diagnoses
    assert record.outcome == "failed"
    assert {engine.stations.state(s) for s in ("fake-bench/nrf-a", "fake-bench/nrf-b")} == {"ready"}


def test_quarantine_notifies_and_requalify_restores(project, home, fake_lab, tmp_path):
    marker = tmp_path / "notified"
    home.config_path.write_text(
        f"health:\n  canary_idle: null\n  notify_command: 'echo $JIGWORKS_STATION $JIGWORKS_EVENT >> {marker}'\n"
    )
    FakeBoard("nrf-a").update(plugged=False)
    record, engine = run(
        project,
        home,
        fake_lab,
        config=home.config(),
        filters=Filters(kinds=["hardware"]),
        station="nrf-a",
    )
    assert job(record, "test:smoke:hw").status == "broken"
    assert engine.stations.state("fake-bench/nrf-a") == "quarantined"
    assert "fake-bench/nrf-a quarantined" in marker.read_text()

    runner = CliRunner()
    inv = str(FIXTURES / "fake_lab")
    r = runner.invoke(app, ["lab", "requalify", "nrf-a", "-i", inv, "--home", str(home.root)])
    assert r.exit_code == 1 and "still quarantined" in r.output
    FakeBoard("nrf-a").update(plugged=True)
    r = runner.invoke(app, ["lab", "requalify", "nrf-a", "-i", inv, "--home", str(home.root)])
    assert r.exit_code == 0, r.output
    assert Index(home.index_location).station_states()["fake-bench/nrf-a"]["state"] == "ready"


def test_health_threshold_quarantines(tmp_path, fake_lab):
    from jigworks.records.models import DiagnosisRecord, TestRecord
    from jigworks.sched.stations import StationBook

    book = StationBook(
        fake_lab,
        tmp_path / "locks",
        quarantine_min_jobs=3,
        quarantine_threshold=0.5,
        ewma_alpha=0.5,
    )
    sid = "fake-bench/nrf-a"
    bad = TestRecord(
        test_id="x",
        job_id="j",
        run_id="r",
        status="broken",
        started_at="t",
        diagnoses=[DiagnosisRecord(code="device_gone", kind="station")],
    )
    states = []
    for _ in range(3):
        assert book.acquire(sid, "j", allow_states={"ready", "suspect"})
        states.append(book.report_job(sid, bad, teardown_ok=True))
        book.release(sid)
    assert states[-1] == "quarantined"


def test_daemon_requalify_endpoint(home, fake_lab):
    from jigworks.sched.client import DaemonClient
    from jigworks.sched.daemon import Daemon

    d = Daemon(home, Config(), fake_lab, poll=False)
    d.start()
    try:
        d.stations.set_state("fake-bench/nrf-b", "canary_fail_twice", "test")
        res = DaemonClient(home).post("/stations/fake-bench~nrf-b/requalify", {})
        assert res["ok"] and res["state"] == "ready"
    finally:
        d.stop()


def test_requalify_leaves_a_ready_station_ready(home, fake_lab):
    runner = CliRunner()
    inv = str(FIXTURES / "fake_lab")
    r = runner.invoke(app, ["lab", "requalify", "nrf-a", "-i", inv, "--home", str(home.root)])
    assert r.exit_code == 0, r.output
    assert "now ready" in r.output
    assert Index(home.index_location).station_states()["fake-bench/nrf-a"]["state"] == "ready"


def test_board_that_goes_silent_mid_test_is_retried_on_the_sibling(project, home, fake_lab):
    """Bench finding: an nRF target went silent mid-test while its J-Link stayed connected, and
    the job was reported failed. Silence is ambiguous, so it's a station problem first."""
    FakeBoard("nrf-a").update(responses={})  # nrf-a stops answering; nrf-b is fine
    cfg = Config(health=HealthConfig(canary_idle=None))
    record, _ = run(project, home, fake_lab, config=cfg, filters=Filters(kinds=["hardware"]))
    hw = job(record, "test:smoke:hw")
    assert hw.status == "passed" and hw.station_id == "fake-bench/nrf-b", (hw.status, hw.diagnoses)
    assert record.outcome == "passed"
    tree = ResultsTree(home.results)
    attempts = [
        tree.read_record(p) for p in home.results.glob("runs/*/jobs/*/attempts/*/record.json")
    ]
    on_a = [
        a for a in attempts if a.station_id == "fake-bench/nrf-a" and a.test_id.endswith("/smoke")
    ]
    assert on_a, "the engine picks nrf-a first (by id); the scenario needs that"
    for a in on_a:  # the attempt on the silent board was a station problem, not the code
        assert a.status == "broken"
        assert [(d.code, d.kind) for d in a.diagnoses] == [("console_went_silent", "station")]


def test_firmware_that_hangs_everywhere_is_a_code_failure(project, home, fake_lab):
    for b in ("nrf-a", "nrf-b"):
        FakeBoard(b).update(responses={})  # the app never answers ping; canaries still pass
    cfg = Config(health=HealthConfig(canary_idle=None))
    record, engine = run(project, home, fake_lab, config=cfg, filters=Filters(kinds=["hardware"]))
    hw = job(record, "test:smoke:hw")
    assert hw.status == "failed", (hw.status, hw.reason, hw.diagnoses)
    assert "hang_confirmed" in hw.diagnoses
    assert {engine.stations.state(s) for s in ("fake-bench/nrf-a", "fake-bench/nrf-b")} == {"ready"}


def test_firmware_that_answers_wrongly_fails_at_once(project, home, fake_lab):
    for b in ("nrf-a", "nrf-b"):
        FakeBoard(b).update(responses={"ping": "error: unknown command"})
    record, _ = run(project, home, fake_lab, filters=Filters(kinds=["hardware"]))
    hw = job(record, "test:smoke:hw")
    assert hw.status == "failed" and hw.attempts == 1 and "expect_timeout" in hw.diagnoses
