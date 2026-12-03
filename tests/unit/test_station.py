from __future__ import annotations

from typer.testing import CliRunner

from jigworks.cli import app
from jigworks.plan.selectors import parse_selector
from jigworks.station.canary import run_canary
from jigworks.station.drivers.fake import FakeBoard
from jigworks.station.handle import open_station
from tests.conftest import FIXTURES


def test_inventory_labels_and_matching(fake_lab):
    st = fake_lab.get("fake-bench/nrf-a")
    labels = st.device_labels(st.device())
    assert labels["board"] == "nrf52840dk" and labels["target"] == "nrf52840dk/nrf52840"
    assert st.matching_device(parse_selector({"board": "nrf52840dk", "rev": ">=A"}))
    assert st.source_dir == FIXTURES / "fake_lab"


def test_open_station_and_canary(fake_lab, tmp_path):
    st = fake_lab.get("nrf-a")
    res = run_canary(st, tmp_path / "c")
    assert res.ok, res.message
    assert "fake.flash ok" in (tmp_path / "c" / "driver-actions.log").read_text()
    h = open_station(st, attachments=tmp_path / "att")
    assert h.dut.dut_id == "fake:nrf-a"
    h.close()


def test_canary_fails_on_silent_console(fake_lab, tmp_path):
    FakeBoard("nrf-a").update(console_silent=True)
    res = run_canary(fake_lab.get("nrf-a"), tmp_path / "c")
    assert not res.ok and res.code == "expect_timeout"


def test_lab_cli(fake_lab, tmp_path):
    runner = CliRunner()
    inv = str(FIXTURES / "fake_lab")
    home = str(tmp_path / "home")
    r = runner.invoke(app, ["lab", "list", "-i", inv, "--home", home])
    assert r.exit_code == 0 and "fake-bench/nrf-a" in r.output
    r = runner.invoke(app, ["lab", "check", "-i", inv, "--home", home])
    assert r.exit_code == 0, r.output
    assert "canary: banner 'canary ok' seen" in r.output
    FakeBoard("nrf-b").update(plugged=False)
    r = runner.invoke(app, ["lab", "check", "nrf-b", "-i", inv, "--home", home])
    assert r.exit_code == 1 and "FAILED" in r.output


def test_open_station_powers_on_a_board_left_off(fake_lab, tmp_path):
    from jigworks.station.drivers.fake import FakeBoard

    FakeBoard("nrf-a").update(powered=False)
    h = open_station(fake_lab.get("nrf-a"), attachments=tmp_path / "att")
    try:
        assert FakeBoard("nrf-a").read()["powered"] is True
    finally:
        h.close()


def test_station_locks_are_shared_across_homes(tmp_path):
    from jigworks.home import Home
    from jigworks.station.lock import StationBusy, StationLock

    a, b = Home.resolve(tmp_path / "a"), Home.resolve(tmp_path / "b")
    assert a.locks == b.locks
    with StationLock(a.locks, "lab/x"):
        import pytest

        with pytest.raises(StationBusy):
            StationLock(b.locks, "lab/x").acquire()
