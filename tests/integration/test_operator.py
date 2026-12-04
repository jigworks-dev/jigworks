"""Operator commands (M4): drain, interactive leases, canary reflash after jobs, repro."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jigworks.cli import app as cli
from jigworks.home import Config, HealthConfig
from jigworks.plan.compile import Filters
from jigworks.records.index import Index
from jigworks.records.models import TestRecord
from jigworks.records.writer import ResultsTree
from jigworks.sched.client import DaemonClient
from jigworks.sched.daemon import Daemon
from jigworks.sched.engine import Engine, RunRequest
from jigworks.sched.stations import StationBook
from jigworks.station.drivers.fake import FakeBoard
from tests.helpers.project import REPO

LAB = REPO / "tests" / "fixtures" / "fake_lab"
CANARY = "canaries/nrf52840dk.hex"
GIT = ["-c", "user.email=t@example.com", "-c", "user.name=t"]


def image(board: str) -> str:
    return FakeBoard(board).read().get("image", "")


def flashes(board: str) -> int:
    return sum(1 for a in FakeBoard(board).read().get("log", []) if a.startswith("flash"))


def invoke(home, *args: str):
    return CliRunner().invoke(cli, [*args, "--home", str(home.root)])


# ------------------------------------------------------------------ drain
def test_drain_waits_for_a_busy_station(tmp_path: Path, fake_lab):
    book = StationBook(fake_lab, tmp_path / "locks", None)
    sid = "fake-bench/nrf-a"
    assert book.acquire(sid, "job-1")
    assert book.state(sid) == "leased"
    assert book.drain(sid, "hub swap") == "leased"  # not now: a job holds it
    book.report_job(
        sid,
        TestRecord(test_id="t", job_id="job-1", run_id="r", status="passed", started_at="x"),
        True,
    )
    book.release(sid)
    assert book.state(sid) == "drained"
    assert book.undrain(sid, "back") == "ready"
    assert book.drain(sid, "idle") == "drained"  # a free station drains at once


def test_drained_station_gets_no_jobs_until_undrained(project, home, fake_lab):
    lab = ["--inventory", str(LAB)]
    r = invoke(home, "lab", "drain", "nrf-a", "-r", "rewiring", *lab)
    assert r.exit_code == 0, r.output
    assert "drained" in r.output
    engine = Engine(
        home,
        Config(health=HealthConfig(canary_idle=None)),
        inventory=fake_lab,
        index=Index(home.index_location),
    )
    record = engine.execute(
        engine.prepare(RunRequest(plan_root=project, filters=Filters(kinds=["hardware"])))
    )
    assert record.outcome == "passed"
    assert {j.station_id for j in record.jobs if j.kind == "test"} == {"fake-bench/nrf-b"}
    assert flashes("nrf-a") == 0
    r = invoke(home, "lab", "undrain", "nrf-a", *lab)
    assert r.exit_code == 0 and "ready" in r.output, r.output
    assert invoke(home, "lab", "undrain", "nrf-a", *lab).exit_code == 1  # not drained


# ------------------------------------------------------------------ canary reflash
def test_station_is_reflashed_with_its_canary_after_a_job(project, home, fake_lab):
    engine = Engine(home, Config(health=HealthConfig(canary_idle=None)), inventory=fake_lab)
    events: list[tuple[str, dict]] = []
    engine.listener = lambda k, d: events.append((k, d))
    record = engine.execute(
        engine.prepare(
            RunRequest(plan_root=project, filters=Filters(kinds=["hardware"]), station="nrf-a")
        )
    )
    assert record.outcome == "passed"
    assert image("nrf-a").endswith(CANARY)  # not the test's firmware
    assert ("canary", {"station": "fake-bench/nrf-a", "why": "teardown"}) in events

    off = Engine(
        home,
        Config(health=HealthConfig(canary_idle=None, reflash_after_job=False)),
        inventory=fake_lab,
    )
    rec = off.execute(
        off.prepare(
            RunRequest(plan_root=project, filters=Filters(kinds=["hardware"]), station="nrf-b")
        )
    )
    assert rec.outcome == "passed"
    assert not image("nrf-b").endswith(CANARY)


# ------------------------------------------------------------------ leases
@pytest.fixture
def daemon(home, fake_lab):
    d = Daemon(home, Config(health=HealthConfig(canary_idle=None)), fake_lab, poll=False)
    d.lease_sweep_s = 0.2
    d.start()
    yield d
    d.stop()


def test_lease_through_the_daemon_runs_code_then_reflashes(daemon, home, tmp_path: Path):
    out = tmp_path / "seen.txt"
    code = (
        "dut.power.cycle(); flash('" + str(LAB / CANARY) + "'); "
        f"dut.console.expect('canary ok', timeout=5); open({str(out)!r}, 'w').write(station.id)"
    )
    r = invoke(
        home, "lab", "lease", "board=nrf52840dk", "--for", "5m", "-c", code, "--inventory", str(LAB)
    )
    assert r.exit_code == 0, r.output
    sid = out.read_text()
    assert f"{sid}: lease ended, now ready" in r.output
    status = DaemonClient(home).get("/status")
    assert status["stations"][sid]["state"] == "ready" and status["leases"] == []


def test_a_lease_without_heartbeats_is_revoked_and_returned(daemon, home):
    res = daemon.lease_start("nrf-b", by="me", seconds=0.5)
    assert daemon.stations.state("fake-bench/nrf-b") == "leased"
    t0 = time.monotonic()
    while daemon.stations.state("fake-bench/nrf-b") != "ready":
        assert time.monotonic() - t0 < 30, daemon.stations.state("fake-bench/nrf-b")
        time.sleep(0.2)
    assert not daemon.lease_heartbeat(res["lease_id"])
    assert image("nrf-b").endswith(CANARY)


def test_lease_offline_refuses_a_locking_image_and_still_returns_the_station(
    home, tmp_path, fake_lab
):
    bad = tmp_path / "lock.hex"
    # nRF52 UICR APPROTECT = 0x00000000 (enabled)
    bad.write_text(":020000041000EA\n:0412080000000000E2\n:00000001FF\n")
    r = invoke(home, "lab", "lease", "nrf-a", "-c", f"flash({str(bad)!r})", "--inventory", str(LAB))
    assert r.exit_code == 1, r.output
    assert "GuardrailRefused" in r.output and "lease ended, now ready" in r.output
    assert flashes("nrf-a") == 1  # only the canary reflash at the end


# ------------------------------------------------------------------ repro
def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *GIT, *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_repro_reruns_the_job_on_its_station_and_compares(project, home, fake_lab):
    git(project, "init", "-q", "-b", "main")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "one")
    sha = git(project, "rev-parse", "HEAD")
    engine = Engine(
        home,
        Config(health=HealthConfig(canary_idle=None)),
        inventory=fake_lab,
        index=Index(home.index_location),
    )
    original = engine.execute(
        engine.prepare(
            RunRequest(
                plan_root=project,
                filters=Filters(kinds=["hardware"]),
                station="nrf-b",
                repo=str(project),
                commit=sha,
            )
        )
    )
    [job] = [j for j in original.jobs if j.kind == "test"]
    (project / "CHANGE").write_text("later work")  # the checkout must not see this
    git(project, "add", "-A")
    git(project, "commit", "-qm", "two")

    r = invoke(home, "repro", job.job_id, "--inventory", str(LAB))
    assert r.exit_code == 0, r.output
    assert "reproduced" in r.output and "same toolchain" in r.output
    runs = sorted(p.name for p in (home.results / "runs").iterdir())
    rerun = ResultsTree(home.results).read_run(runs[-1])
    assert rerun.commit == sha and rerun.requested_by and "repro of" in rerun.requested_by
    [rj] = [j for j in rerun.jobs if j.kind == "test"]
    assert rj.station_id == "fake-bench/nrf-b"

    assert invoke(home, "repro", "job_nope").exit_code == 2


def test_repro_through_the_daemon(project, home, fake_lab):
    git(project, "init", "-q", "-b", "main")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "one")
    sha = git(project, "rev-parse", "HEAD")
    cfg = Config(health=HealthConfig(canary_idle=None))
    engine = Engine(home, cfg, inventory=fake_lab, index=Index(home.index_location))
    original = engine.execute(
        engine.prepare(
            RunRequest(
                plan_root=project,
                filters=Filters(tests=["unit"]),
                repo=str(project),
                commit=sha,
            )
        )
    )
    [job] = [j for j in original.jobs if j.kind == "test"]
    d = Daemon(home, cfg, fake_lab, poll=False)
    d.start()
    try:
        r = invoke(home, "repro", job.job_id, "--json")
        assert r.exit_code == 0, r.output
        assert '"reproduced": true' in r.output
    finally:
        d.stop()
