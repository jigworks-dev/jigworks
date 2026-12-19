from __future__ import annotations

import pytest
from typer.testing import CliRunner

from hillab.cli import app
from hillab.plan.selectors import parse_selector
from hillab.station.canary import run_canary
from hillab.station.drivers.fake import FakeBoard
from hillab.station.handle import open_station
from tests.conftest import FIXTURES


def test_inventory_labels_and_matching(fake_lab):
    st = fake_lab.get("fake-bench/nrf-a")
    labels = st.device_labels(st.device())
    assert labels["board"] == "nrf52840dk" and labels["target"] == "nrf52840dk/nrf52840"
    assert st.matching_device(parse_selector({"board": "nrf52840dk", "rev": ">=A"}))
    if st.agent is None:  # behind a loopback agent, the coordinator's copy lives elsewhere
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
    from hillab.station.drivers.fake import FakeBoard

    FakeBoard("nrf-a").update(powered=False)
    h = open_station(fake_lab.get("nrf-a"), attachments=tmp_path / "att")
    try:
        assert FakeBoard("nrf-a").read()["powered"] is True
    finally:
        h.close()


def test_station_locks_are_shared_across_homes(tmp_path):
    from hillab.home import Home
    from hillab.station.lock import StationBusy, StationLock

    a, b = Home.resolve(tmp_path / "a"), Home.resolve(tmp_path / "b")
    assert a.locks == b.locks
    with StationLock(a.locks, "lab/x"):
        import pytest

        with pytest.raises(StationBusy):
            StationLock(b.locks, "lab/x").acquire()


@pytest.mark.posix_only
def test_power_wiring_check_catches_swapped_cables(tmp_path):
    """After a bench move, a hub port can switch another board: this board's port stays."""
    from hillab.station.drivers.base import ActionLog
    from hillab.station.handle import Node, check_power_wiring

    port = tmp_path / "ttyACM-board-a"
    port.touch()

    class Switch:
        name = "testpower"

        def __init__(self, controls: bool):
            self.controls = controls

        def describe(self):
            return "hub 1-1 port 1"

        def on(self):
            if self.controls:
                port.touch()

        def off(self):
            if self.controls:
                port.unlink(missing_ok=True)

    class Console:
        is_open = False

        def __init__(self):
            self.port = str(port)

    ok = check_power_wiring(Node("dut", None, {}, Switch(True), None, Console(), ActionLog()))
    assert ok is not None and ok[0] and port.exists()
    bad = check_power_wiring(
        Node("dut", None, {}, Switch(False), None, Console(), ActionLog()), timeout=0.5
    )
    assert bad is not None and not bad[0] and "cables swapped" in bad[1]


IOREG = """+-o Root  <class IORegistryEntry, id 0x100000100, retain 17>
    +-o USB2.0 Hub             @14130000  <class AppleUSBDevice, id 0x100000bbf, registered>
        "USB Serial Number" = "hubserial"
        +-o CP2102N USB to UART Bridge Controller@14133000  <class AppleUSBDevice, id {id}, registered>
          {{
            "kUSBSerialNumberString" = "08bd8600"
            "USB Serial Number" = "08bd8600"
          }}
"""


def _macos(monkeypatch, state: dict):
    """macOS as seen on sharedmac (Dec 2026): a device stays listed, with the same IORegistry
    id, while its hub port is off; a new id replaces it once power is back."""
    import sys

    from hillab.station import ports

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        ports,
        "list_ports",
        lambda: [ports.PortInfo("/dev/cu.usbserial-141330", "08bd8600")],
    )
    monkeypatch.setattr(ports, "ioreg_usb", lambda: IOREG.format(id=state["id"]))


def test_usb_identity_is_the_ioregistry_id_on_macos(monkeypatch):
    from hillab.station import ports

    _macos(monkeypatch, {"id": "0x100000cc8"})
    assert ports.usb_identity("usb:08bd8600") == "0x100000cc8"
    assert ports.usb_identity("/dev/cu.usbserial-141330") == "0x100000cc8"
    assert ports.usb_identity("usb:someoneelse") is None


def test_usb_identity_is_none_on_linux(monkeypatch):
    import sys

    from hillab.station import ports

    monkeypatch.setattr(sys, "platform", "linux")
    assert ports.usb_identity("usb:08bd8600") is None


def test_power_wiring_on_macos_is_proved_by_a_new_device(monkeypatch):
    """macOS keeps the port while it's off: the check can't wait for it to go, and passes when
    the device is replaced; a switch that powers another board leaves the same device."""
    from hillab.station.drivers.base import ActionLog
    from hillab.station.handle import Node, check_power_wiring

    state = {"id": "0x100000cc8"}
    _macos(monkeypatch, state)

    class Switch:
        name = "uhubctl"
        off_time = 0

        def __init__(self, controls: bool):
            self.controls = controls

        def describe(self):
            return "hub 20-1.3 port 3"

        def off(self):
            pass  # the device stays listed either way

        def on(self):
            if self.controls:
                state["id"] = hex(int(state["id"], 16) + 0x26)

    class Console:
        is_open = False
        port = "usb:08bd8600"

    monkeypatch.setattr("time.sleep", lambda s: None)
    ok = check_power_wiring(Node("dut", None, {}, Switch(True), None, Console(), ActionLog()))
    assert ok == (True, "hub 20-1.3 port 3 switches this board (its USB device was replaced)")
    clock = iter(range(0, 1000, 5))
    monkeypatch.setattr("time.monotonic", lambda: next(clock))
    bad = check_power_wiring(Node("dut", None, {}, Switch(False), None, Console(), ActionLog()))
    assert bad is not None and not bad[0] and "same USB device" in bad[1]


def test_after_a_power_cycle_on_macos_the_console_waits_for_the_new_device(monkeypatch):
    """Reattaching to the old device (still listed for a moment after power-on) would lose the
    console as soon as macOS replaces it."""
    from hillab.station.drivers.base import ActionLog
    from hillab.station.handle import Node

    state = {"id": "0x100000cc8"}
    _macos(monkeypatch, state)
    polls = {"n": 0}

    class Switch:
        name = "uhubctl"

        def off(self):
            pass

        def on(self):
            pass  # macOS replaces the device a few polls later

        def cycle(self):
            pass

    class Console:
        port = "usb:08bd8600"
        is_open = True
        _serial: object | None = object()
        resumed_with: str | None = None

        def pause(self):
            self._serial = None

        def resume(self):
            Console.resumed_with = state["id"]
            self._serial = object()

    import hillab.station.ports as ports

    real = ports.usb_identity

    def identity(spec):
        polls["n"] += 1
        if polls["n"] == 4:  # the new device appears after a few polls
            state["id"] = "0x100000cee"
        return real(spec)

    monkeypatch.setattr(ports, "usb_identity", identity)
    monkeypatch.setattr("time.sleep", lambda s: None)
    node = Node("dut", None, {}, Switch(), None, Console(), ActionLog())  # type: ignore[arg-type]
    node.power.cycle()
    assert Console.resumed_with == "0x100000cee"


def test_lab_check_reports_a_driver_that_wont_open_and_goes_on(tmp_path):
    """Bench finding (M2): a station naming a driver this host doesn't have made `lab check`
    end in a traceback; it fails that station and checks the rest."""
    lab = tmp_path / "lab"
    lab.mkdir()
    text = (FIXTURES / "fake_lab" / "stations.yaml").read_text()
    (lab / "stations.yaml").write_text(
        text
        + """  - id: plug-a
    devices:
      - target: plug/none
        power: { driver: not-installed, host: 127.0.0.1 }
"""
    )
    (lab / "canaries").symlink_to(FIXTURES / "fake_lab" / "canaries")
    r = CliRunner().invoke(
        app, ["lab", "check", "-i", str(lab), "--home", str(tmp_path / "home"), "--no-canary"]
    )
    assert r.exit_code == 1 and isinstance(r.exception, SystemExit), r.output  # no traceback
    assert "fake-bench/nrf-a: ok" in r.output and "fake-bench/nrf-b: ok" in r.output
    assert "fake-bench/plug-a: FAILED" in r.output
    assert "-.open:" in r.output and "not-installed" in r.output
