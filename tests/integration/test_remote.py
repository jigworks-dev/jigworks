"""M5: stations behind `jigworks agent` (D18-D20), network faults, local/remote equivalence."""

from __future__ import annotations

import itertools
import threading
import time
from pathlib import Path

import pytest

from jigworks.home import Config, HealthConfig
from jigworks.plan.compile import Filters
from jigworks.records.writer import ResultsTree
from jigworks.remote import protocol
from jigworks.remote.agent import station_json
from jigworks.sched.daemon import Daemon
from jigworks.sched.engine import Engine, RunRequest
from jigworks.station.drivers.base import DriverError
from jigworks.station.drivers.fake import FakeBoard
from jigworks.station.handle import open_station
from jigworks.station.inventory import Inventory
from tests.conftest import FIXTURES
from tests.helpers.agent import loopback_agent

LOST = 3.0  # seconds without heartbeats before either side gives up (15 s in production)


@pytest.fixture
def short_lost(monkeypatch):
    monkeypatch.setenv("JIGWORKS_AGENT_LOST_S", str(LOST))  # the test child process
    monkeypatch.setattr(protocol, "LOST_S", LOST)
    monkeypatch.setattr(protocol, "HEARTBEAT_S", LOST / 3)


@pytest.fixture
def local_lab(fake_lab):
    return Inventory.load(FIXTURES / "fake_lab")


def no_idle_canary() -> Config:
    return Config(health=HealthConfig(canary_idle=None))


def run_hw(project: Path, home, inventory: Inventory, tests: list[str] | None = None, **kw):
    engine = Engine(home, no_idle_canary(), inventory=inventory)
    filters = Filters(kinds=["hardware"], tests=tests)
    rec = engine.execute(engine.prepare(RunRequest(plan_root=project, filters=filters, **kw)))
    tree = ResultsTree(home.results)
    return rec, [tree.read_record(p) for p in tree.records(rec.run_id)], engine


NETCUT = """\
from pathlib import Path
import os
from jigworks import phase, test


@phase(kind="setup")
def boot(t):
    t.dut.power.cycle()
    t.dut.flash(t.artifact)
    t.dut.console.expect("app ready", timeout="5s")


@phase
def wait_for_something(t):
    Path(os.environ["NETCUT_MARK"]).touch()  # the harness cuts the network now
    t.dut.console.expect("never printed", timeout=os.environ.get("NETCUT_EXPECT", "25s"))


test = test("netcut", phases=[boot, wait_for_something])
"""


def add_netcut_test(project: Path) -> None:
    (project / "tests" / "netcut.py").write_text(NETCUT)
    plan = project / "jigworks.yaml"
    plan.write_text(
        plan.read_text().replace(
            "tests:\n",
            "tests:\n"
            "  - id: netcut\n"
            "    build: app\n"
            "    entry: tests/netcut.py:test\n"
            "    timeout: 60s\n"
            "    retries: 0\n"
            "    variants:\n"
            "      hw: { provider: lab, requires: { board: nrf52840dk } }\n",
            1,
        )
    )


# ------------------------------------------------------------------------ equivalence (criterion 4)
def _shape(rec):
    return {
        "status": rec.status,
        "diagnoses": sorted((d.code, d.kind) for d in rec.diagnoses),
        "phases": [(p.name, p.kind, p.result) for p in rec.phases],
        "measurements": sorted(
            (p.name, m.name, m.outcome, m.unit) for p in rec.phases for m in p.measurements
        ),
        "dut": rec.dut_id,
        "attachments": sorted(
            Path(a).name for a in rec.attachments if not a.endswith("agent-actions.log")
        ),
    }


def test_remote_record_is_equivalent_to_local(project, home, local_lab, tmp_path):
    local, local_recs, _ = run_hw(project, home, local_lab, station="nrf-a")
    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        remote, remote_recs, _ = run_hw(project, home, lb.inventory, station="nrf-a")
        assert not lb.agent.leases  # ended, torn down
    assert local.outcome == remote.outcome == "passed"
    by_key = lambda recs: {(r.test_id, r.variant): r for r in recs}  # noqa: E731
    lr, rr = by_key(local_recs), by_key(remote_recs)
    assert lr.keys() == rr.keys()
    for k in lr:
        assert _shape(lr[k]) == _shape(rr[k]), k
        # durations: the network adds round trips, not seconds
        assert rr[k].duration_ms <= lr[k].duration_ms + 3000, (
            k,
            lr[k].duration_ms,
            rr[k].duration_ms,
        )
    hw = next(r for r in remote_recs if r.variant == "hw")
    assert any(a.endswith("agent-actions.log") for a in hw.attachments)
    assert FakeBoard("nrf-a").read()["powered"] is False  # the agent's station teardown


# ------------------------------------------------------------------------ the handle (D20)
def test_driver_errors_cross_the_wire_unchanged(local_lab, tmp_path):
    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        st = lb.inventory.get("fake-bench/nrf-a")
        h = open_station(st, attachments=tmp_path / "att")
        try:
            FakeBoard("nrf-a").update(flash_failures=1)
            img = tmp_path / "zephyr.hex"
            img.write_text(":00000001FF\n")
            from jigworks.station.drivers.base import FlashImage

            with pytest.raises(DriverError) as e:
                h.dut.flash(FlashImage.from_file(img))
            assert e.value.code == "flash_failed"
            FakeBoard("nrf-a").update(plugged=False)
            from jigworks.station.drivers.base import DeviceGone

            with pytest.raises(DeviceGone) as e2:  # the same type as locally
                h.dut.flash(FlashImage.from_file(img))
            assert e2.value.code == "device_gone"
        finally:
            h.close()


def test_guardrail_refuses_before_uploading(local_lab, tmp_path):
    from jigworks.station.drivers.base import FlashImage

    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        h = open_station(lb.inventory.get("fake-bench/nrf-a"))
        try:
            img = tmp_path / "locked.hex"
            # nRF52 UICR.APPROTECT (0x10001208) = 0x00: debug locked
            img.write_text(":020000041000EA\n:0412080000000000E2\n:00000001FF\n")
            with pytest.raises(DriverError) as e:
                h.dut.flash(FlashImage.from_file(img))
            assert e.value.code == "guardrail_refused"
            assert not any((lb.agent.artifacts).rglob("*")), "nothing uploaded"
        finally:
            h.close()


def test_station_is_locked_on_the_agent_host(local_lab, tmp_path):
    from jigworks.station.lock import StationBusy, StationLock

    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        h = open_station(lb.inventory.get("fake-bench/nrf-a"))
        with pytest.raises(StationBusy):  # e.g. `jigworks lab lease` on the bench host itself
            StationLock(lb.agent.locks, "fake-bench/nrf-a").acquire()
        h.close()
        StationLock(lb.agent.locks, "fake-bench/nrf-a").acquire().release()


def test_canary_runs_on_the_agent(local_lab, tmp_path):
    from jigworks.station.canary import run_canary

    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        res = run_canary(lb.inventory.get("fake-bench/nrf-a"), tmp_path / "c")
        assert res.ok, res.message
        assert "fake.flash ok" in (tmp_path / "c" / "driver-actions.log").read_text()


def test_lab_check_runs_a_remote_stations_canary(local_lab, tmp_path):
    # The check's own lease ends before the canary: the agent runs the canary under a lease of
    # its own, and used to find the station locked by the check's.
    from typer.testing import CliRunner

    from jigworks.cli import app

    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        r = CliRunner().invoke(
            app,
            [
                "lab",
                "check",
                "fake-bench/nrf-a",
                "--no-wiring",
                "-i",
                str(lb.inventory_dir),
                "--home",
                str(tmp_path / "home"),
            ],
        )
        assert r.exit_code == 0, r.output
        assert "canary:" in r.output and "lock" not in r.output


# ------------------------------------------------------------------------ network faults (criterion 5)
def test_network_cut_mid_test_is_broken_never_failed(
    project, home, local_lab, tmp_path, short_lost, monkeypatch
):
    add_netcut_test(project)
    mark = tmp_path / "netcut.mark"
    monkeypatch.setenv("NETCUT_MARK", str(mark))
    with loopback_agent(local_lab, tmp_path / "lb", lost_s=LOST, faults=True) as lb:
        assert lb.net is not None

        def cut() -> None:
            while not mark.exists():
                time.sleep(0.05)
            lb.net.set("blackhole")  # the cable is pulled: nothing arrives, nothing is closed

        threading.Thread(target=cut, daemon=True).start()
        t0 = time.monotonic()
        rec, recs, _ = run_hw(project, home, lb.inventory, station="nrf-a", tests=["netcut"])
        took = time.monotonic() - t0
        hw = next(r for r in recs if r.test_id.endswith("/netcut"))
        assert hw.status == "broken", (hw.status, hw.diagnoses)
        assert [(d.code, d.kind) for d in hw.diagnoses if d.kind == "station"] and any(
            d.code == "agent_unreachable" for d in hw.diagnoses
        ), hw.diagnoses
        assert rec.outcome == "incomplete"
        assert took < 25, f"gave up after {took:.0f}s, not after LOST_S"
        # D19: the agent tore the station down on its own once the heartbeats stopped
        deadline = time.monotonic() + LOST * 3
        # the lease is dropped first, then torn down: wait for the power-off itself
        while (
            lb.agent.leases or FakeBoard("nrf-a").read()["powered"]
        ) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not lb.agent.leases
        assert FakeBoard("nrf-a").read()["powered"] is False


def test_a_network_blip_shorter_than_lost_s_is_broken_never_failed(
    project, home, local_lab, tmp_path, short_lost, monkeypatch
):
    # The Orange Pi drill: the cable is out for a few seconds, the lease survives, but an expect
    # with a short timeout runs out while the console is held up. That is the network's fault.
    add_netcut_test(project)
    mark = tmp_path / "netcut.mark"
    monkeypatch.setenv("NETCUT_MARK", str(mark))
    monkeypatch.setenv("NETCUT_EXPECT", "1s")
    with loopback_agent(local_lab, tmp_path / "lb", lost_s=LOST, faults=True) as lb:
        assert lb.net is not None

        def blip() -> None:
            while not mark.exists():
                time.sleep(0.05)
            lb.net.set("blackhole")
            time.sleep(LOST * 0.6)  # back before either side gives up
            lb.net.set("ok")

        threading.Thread(target=blip, daemon=True).start()
        _, recs, _ = run_hw(project, home, lb.inventory, station="nrf-a", tests=["netcut"])
        hw = next(r for r in recs if r.test_id.endswith("/netcut"))
        assert hw.status == "broken", (hw.status, hw.diagnoses)
        assert any(d.code == "agent_unreachable" and d.kind == "station" for d in hw.diagnoses)


def test_a_quiet_board_on_a_healthy_link_is_not_blamed_on_the_network(
    project, home, local_lab, tmp_path, monkeypatch
):
    add_netcut_test(project)
    monkeypatch.setenv("NETCUT_MARK", str(tmp_path / "netcut.mark"))
    monkeypatch.setenv("NETCUT_EXPECT", "1s")
    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        _, recs, _ = run_hw(project, home, lb.inventory, station="nrf-a", tests=["netcut"])
        hw = next(r for r in recs if r.test_id.endswith("/netcut"))
        # (a silent console is a station problem of its own: console_went_silent)
        assert hw.diagnoses and not any(d.code == "agent_unreachable" for d in hw.diagnoses)


def test_agent_down_before_the_lease_is_a_station_diagnosis(
    project, home, local_lab, tmp_path, short_lost
):
    with loopback_agent(local_lab, tmp_path / "lb", faults=True) as lb:
        assert lb.net is not None
        lb.net.set("drop")
        rec, recs, _ = run_hw(project, home, lb.inventory, station="nrf-a")
    hw = next(r for r in recs if r.variant == "hw")
    assert hw.status == "broken"
    assert any(d.code == "agent_unreachable" and d.kind == "station" for d in hw.diagnoses), (
        hw.diagnoses
    )
    assert rec.outcome == "incomplete"


def test_slow_network_still_passes(project, home, local_lab, tmp_path, short_lost):
    with loopback_agent(local_lab, tmp_path / "lb", faults=True) as lb:
        assert lb.net is not None
        lb.net.set("delay", delay_s=0.05)  # 50 ms each way per chunk
        rec, _, _ = run_hw(project, home, lb.inventory, station="nrf-a")
    assert rec.outcome == "passed", [(j.key, j.status, j.reason) for j in rec.jobs]


def test_coordinator_gone_agent_tears_down(local_lab, tmp_path, short_lost):
    with loopback_agent(local_lab, tmp_path / "lb", lost_s=LOST, faults=True) as lb:
        assert lb.net is not None
        h = open_station(lb.inventory.get("fake-bench/nrf-a"))
        h.dut.power.on()
        assert FakeBoard("nrf-a").read()["powered"] is True
        lb.net.set("blackhole")
        deadline = time.monotonic() + LOST * 4
        # the lease is dropped first, then torn down: wait for the power-off itself
        while (
            lb.agent.leases or FakeBoard("nrf-a").read()["powered"]
        ) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not lb.agent.leases
        assert FakeBoard("nrf-a").read()["powered"] is False
        with pytest.raises(DriverError) as e:
            h.dut.power.on()
        assert e.value.code == "agent_unreachable"
        h.close()


# ------------------------------------------------------------------------ the coordinator (daemon)
def _registration(lb, inv: Inventory) -> dict:
    return {
        "name": lb.agent.name,
        "url": lb.url,
        "key": lb.agent.key,
        "protocol": protocol.PROTOCOL_VERSION,
        "stations": [station_json(s) for s in inv.stations],
    }


def test_daemon_runs_jobs_on_a_registered_agent(project, home, local_lab, tmp_path):
    from jigworks.sched.client import DaemonClient

    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        d = Daemon(home, no_idle_canary(), None, poll=False)
        d.start()
        try:
            r = d.register_agent(_registration(lb, local_lab))
            assert sorted(r["stations"]) == ["fake-bench/nrf-a", "fake-bench/nrf-b"]
            assert (
                home.root / "agents" / "bench1--fake-bench.yaml"
            ).stat().st_mode & 0o777 == 0o600
            client = DaemonClient(home)
            run = client.submit_and_follow(
                RunRequest(plan_root=project, filters=Filters(kinds=["hardware"])),
                lambda k, d: None,
            )
            assert run["outcome"] == "passed", run
            st = client.get("/status")
            assert st["agents"]["bench1"]["link"] == "ok"
            assert st["stations"]["fake-bench/nrf-a"]["state"] == "ready"
        finally:
            d.stop()


def test_lost_agent_makes_stations_suspect_until_it_returns(home, local_lab, tmp_path, short_lost):
    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        d = Daemon(home, no_idle_canary(), None, poll=False)
        d.start()
        try:
            body = _registration(lb, local_lab)
            d.register_agent(body)
            assert d.stations is not None
            deadline = time.monotonic() + LOST * 3
            while d.stations.state("fake-bench/nrf-a") != "suspect" and time.monotonic() < deadline:
                time.sleep(0.1)
            assert d.stations.state("fake-bench/nrf-a") == "suspect"
            time.sleep(1.0)  # no canary while it's lost: it would quarantine a healthy board
            assert d.stations.state("fake-bench/nrf-a") == "suspect"
            d.register_agent(body)  # back: the health loop's canary runs through the agent
            deadline = time.monotonic() + 20
            while d.stations.state("fake-bench/nrf-a") != "ready" and time.monotonic() < deadline:
                time.sleep(0.1)
            assert d.stations.state("fake-bench/nrf-a") == "ready"
        finally:
            d.stop()


def test_registration_refuses_clashes_and_old_protocols(home, local_lab, tmp_path):
    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        d = Daemon(home, no_idle_canary(), local_lab, poll=False)
        try:
            with pytest.raises(ValueError, match="already served by this host"):
                d.register_agent(_registration(lb, local_lab))
            body = {**_registration(lb, local_lab), "protocol": 99}
            with pytest.raises(ValueError, match="protocol"):
                d.register_agent(body)
        finally:
            pass


def test_agent_api_needs_its_key(local_lab, tmp_path):
    import json
    import urllib.error
    import urllib.request

    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        for headers in ({}, {"Authorization": "Bearer nope"}):
            req = urllib.request.Request(
                lb.url + "/leases",
                data=json.dumps({"station": "fake-bench/nrf-a"}).encode(),
                headers={"Content-Type": "application/json", **headers},
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req, timeout=5)
            assert e.value.code == 401
        assert not lb.agent.leases


def test_a_lease_ending_while_the_agent_is_lost_leaves_the_station_suspect(
    home, local_lab, tmp_path, short_lost
):
    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        d = Daemon(home, no_idle_canary(), None, poll=False)
        d.start()
        try:
            body = _registration(lb, local_lab)
            d.register_agent(body)
            lease = d.lease_start("fake-bench/nrf-a", by="alice", seconds=300)
            deadline = time.monotonic() + LOST * 3
            while not d.agents["bench1"].lost and time.monotonic() < deadline:
                time.sleep(0.1)
            assert d.agents["bench1"].lost
            d.lease_end(lease["lease_id"])
            assert d.stations is not None
            assert d.stations.state("fake-bench/nrf-a") == "suspect"
        finally:
            d.stop()


def test_a_station_busy_on_the_agent_host_is_not_scheduled(project, home, local_lab, tmp_path):
    from jigworks.sched.client import DaemonClient
    from jigworks.station.lock import StationLock

    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        # something on the bench host itself (its own daemon, `lab lease`) holds nrf-a
        held = StationLock(lb.agent.locks, "fake-bench/nrf-a").acquire()
        d = Daemon(home, no_idle_canary(), None, poll=False)
        d.start()
        try:
            body = {**_registration(lb, local_lab), "busy": lb.agent.busy()}
            assert body["busy"] == ["fake-bench/nrf-a"]
            d.register_agent(body)
            run = DaemonClient(home).submit_and_follow(
                RunRequest(plan_root=project, filters=Filters(kinds=["hardware"])),
                lambda k, d: None,
            )
            assert run["outcome"] == "passed", run
            hw = next(j for j in run["jobs"] if j["key"].startswith("test:smoke:hw"))
            assert hw["station_id"] == "fake-bench/nrf-b" and hw["attempts"] == 1
            assert d.stations is not None and d.stations.state("fake-bench/nrf-a") == "ready"
        finally:
            d.stop()
            held.release()


def assert_spaced(got: list[tuple[float, str]], dues: list[float]) -> None:
    """Lines printed 100 ms apart on the agent are scheduled exactly 100 ms apart (what broken
    playout gets wrong, by 50 ms and more), and none is delivered before its time. How late the
    playout thread wakes is up to the runner, so delivery times are only checked loosely."""
    gaps = [b - a for a, b in itertools.pairwise(dues)]
    assert all(abs(g - 0.1) < 0.001 for g in gaps), gaps
    late = [at - due for (at, _), due in zip(got, dues, strict=True)]
    assert all(-0.001 < x < 0.2 for x in late), late


def test_console_playout_removes_network_jitter():
    from jigworks.remote.client import Playout

    got: list[tuple[float, str]] = []
    dues: list[float] = []

    def deliver(k, d):
        got.append((time.monotonic(), d))
        dues.append(po.delivering or 0.0)

    po = Playout(deliver, delay=0.25)
    t0 = time.monotonic()
    # the board printed a line at agent times 0.0, 0.1, 0.2, 0.3; the network delivered them
    # with 0-150 ms of jitter (the second one late, the third early)
    for at, arrive in ((0.0, 0.05), (0.1, 0.30), (0.2, 0.31), (0.3, 0.36)):
        while time.monotonic() - t0 < arrive:
            time.sleep(0.002)
        po.push("data", f"line {at}", at=t0 - 0.05 + at)
    time.sleep(0.5)
    po.close()
    assert [d for _, d in got] == ["line 0.0", "line 0.1", "line 0.2", "line 0.3"]
    assert_spaced(got, dues)


def test_mark_flushes_buffered_output():
    from jigworks.remote.client import Playout

    got: list[str] = []
    po = Playout(lambda k, d: got.append(d), delay=5.0)
    po.push("data", "old banner", at=time.monotonic())
    po.flush()  # what RemoteConsole.mark() does before ignoring "output so far"
    assert got == ["old banner"]
    po.close()


def test_console_playout_keeps_spacing_when_latency_drops():
    # Tailscale: the first chunks are slow, later ones fast. Re-estimating the clock offset
    # from the fastest chunk mid-stream bunched the ticks together (478 ms for 500 ms).
    from jigworks.remote.client import Playout

    got: list[tuple[float, str]] = []
    dues: list[float] = []

    def deliver(k, d):
        got.append((time.monotonic(), d))
        dues.append(po.delivering or 0.0)

    po = Playout(deliver, delay=0.25)
    t0 = time.monotonic()
    for i, latency in enumerate((0.20, 0.15, 0.10, 0.05, 0.0, 0.0)):
        at = i * 0.1
        while time.monotonic() - t0 < at + latency:
            time.sleep(0.002)
        po.push("data", f"tick {i}", at=t0 + at)
    time.sleep(0.7)
    po.close()
    assert len(got) == 6
    assert_spaced(got, dues)


def test_a_station_being_torn_down_is_not_reported_busy(local_lab, tmp_path, monkeypatch):
    # The agent drops a lease, tears it down, then frees the lock: a heartbeat in between
    # mustn't tell the coordinator something else on the host holds the board.
    import jigworks.sched.executor as executor

    seen: list[list[str]] = []
    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        real = executor.station_teardown

        def slow_teardown(station, attachments):
            seen.append(lb.agent.busy())  # what a heartbeat would send right now
            return real(station, attachments)

        monkeypatch.setattr(executor, "station_teardown", slow_teardown)
        h = open_station(lb.inventory.get("fake-bench/nrf-a"))
        h.close()
    assert seen and seen[0] == []


def test_an_edited_station_on_the_agent_reaches_the_coordinator(home, local_lab, tmp_path):
    # Same stations, new settings (a hub label, a board label): the daemon must not keep its
    # old copy, or it schedules on labels the bench no longer has.
    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        d = Daemon(home, no_idle_canary(), None, poll=False)
        d.start()
        try:
            body = _registration(lb, local_lab)
            d.register_agent(body)
            assert d.inventory is not None
            st = next(s for s in body["stations"] if s["id"] == "nrf-a")
            st["labels"] = {**(st.get("labels") or {}), "rev": "b"}
            d.register_agent(body)
            assert d.inventory.get("fake-bench/nrf-a").labels.get("rev") == "b"
            assert '"rev": "b"' in (home.root / "agents" / "bench1--fake-bench.yaml").read_text()
        finally:
            d.stop()


def test_console_response_time_through_an_agent_is_the_boards(local_lab, tmp_path):
    """matched_at - sent_at measures the board, not the playout delay or the network: the
    timing test's ping round trip read ~290 ms through the Pi's agent, all of it playout."""
    from jigworks.station.drivers.fake import FakeBoard

    FakeBoard("nrf-a").update(responses={"ping": "pong"})
    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        h = open_station(lb.inventory.get("fake-bench/nrf-a"))
        try:
            con = h.dut.console
            for _ in range(3):
                t0 = time.monotonic()
                con.send(b"ping\r\n")
                con.expect("pong", timeout=5)
                wall = time.monotonic() - t0
                assert con.sent_at is not None and con.matched_at is not None
                board = con.matched_at - con.sent_at
                assert wall > 0.2  # the playout's 0.25 s, at least
                assert 0 <= board < 0.2, board  # without the 0.25 s playout (wall has it)
        finally:
            h.close()


def test_agents_send_their_host_profile(home, local_lab, tmp_path, monkeypatch):
    """Decision 0009, step 3: the coordinator keeps each agent's host profile (for status and
    for check) and writes it down only when it changes."""
    from jigworks import placement
    from jigworks.remote.registry import read_profiles

    pi = {"os": "linux", "arch": "aarch64", "emulates": [], "access": ["usb"], "tools": {}}
    monkeypatch.setattr(placement, "probe_profile", lambda tools=(): dict(pi))
    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        assert lb.agent.info()["profile"]["arch"] == "aarch64"
        d = Daemon(home, no_idle_canary(), None, poll=False)
        try:
            from fastapi.testclient import TestClient

            from jigworks.api.app import create_app

            api = TestClient(create_app(d, tcp=False))  # through the API, as an agent does
            body = {**_registration(lb, local_lab), "profile": lb.agent.profile()}
            assert api.post("/agents/register", json=body).status_code == 200
            assert d.agents["bench1"].to_json()["profile"]["arch"] == "aarch64"
            assert read_profiles(home.root / "agents") == {"bench1": pi}
            d.register_agent(_registration(lb, local_lab))  # an older agent: kept as it was
            assert d.agents["bench1"].profile == pi
        finally:
            d.stop()
