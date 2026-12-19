from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from hillab.station.drivers.base import (
    ActionLog,
    Console,
    DeviceGone,
    DriverError,
    ExecResult,
    ExpectTimeout,
    FlashImage,
)
from hillab.station.drivers.esptool import EsptoolFlash
from hillab.station.drivers.fake import FakeBoard, FakeConsole, FakeFlash, FakePower
from hillab.station.drivers.serial import SerialConsole
from hillab.station.drivers.uhubctl import UhubctlPower
from hillab.station.drivers.west import WestFlash
from hillab.station.lock import StationBusy, StationLock


class Recorder:
    def __init__(self, *results: ExecResult):
        self.calls: list[list[str]] = []
        self.results = list(results) or [ExecResult(0, "")]

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]


# --- console engine ------------------------------------------------------------------------------


class FeedConsole(Console):
    def _write(self, data: bytes) -> None:
        self._feed(b"echo:" + data)


def test_expect_matches_across_chunks_and_advances(tmp_path):
    c = FeedConsole(log_path=tmp_path / "console.log").open()
    c._feed(b"*** Boot")
    c._feed(b"ing Zephyr ***\nready\n")
    assert c.expect(r"\*\*\* Booting Zephyr", timeout=1)
    assert c.expect("ready", timeout=1)
    with pytest.raises(ExpectTimeout) as e:
        c.expect("ready", timeout=0.1)  # already consumed
    assert e.value.received_any
    c.send("hi")
    assert c.expect("echo:hi", timeout=1)
    c.close()
    log = (tmp_path / "console.log").read_text()
    assert log.startswith("[20") and "ready" in log


def test_expect_reports_silence():
    c = FeedConsole().open()
    with pytest.raises(ExpectTimeout) as e:
        c.expect("x", timeout=0.1)
    assert not e.value.received_any and "no output" in str(e.value)


def test_expect_wakes_on_feed_from_thread():
    c = FeedConsole().open()
    threading.Timer(0.1, lambda: c._feed(b"late\n")).start()
    t0 = time.monotonic()
    c.expect("late", timeout=5)
    assert time.monotonic() - t0 < 2


def test_gone_raises_device_gone():
    c = FeedConsole().open()
    c._set_gone(DeviceGone("unplugged"))
    with pytest.raises(DeviceGone):
        c.expect("x", timeout=5)


@pytest.mark.posix_only
def test_serial_console_over_pty(tmp_path):
    master, slave = os.openpty()
    port = os.ttyname(slave)
    c = SerialConsole(port, 115200, log_path=tmp_path / "serial.log").open()
    try:
        os.write(master, b"*** Booting Zephyr OS ***\r\n")
        c.expect("Booting Zephyr", timeout=2)
        c.send(b"ping\n")
        assert os.read(master, 100).startswith(b"ping")
    finally:
        c.close()
        os.close(master)
        os.close(slave)


def test_serial_open_waits_out_a_stale_macos_device(tmp_path, monkeypatch):
    # macOS lists a USB-serial device while its port is off and until it re-enumerates;
    # opening that node fails EBUSY. The open retries instead of failing the attempt.
    import serial

    from hillab.station.drivers import serial as serial_driver

    monkeypatch.setattr(serial_driver.sys, "platform", "darwin")
    monkeypatch.setattr(serial_driver.time, "sleep", lambda s: None)
    port = tmp_path / "cu.usbserial-1"
    port.write_text("")
    tries = []

    class Fake:
        dtr = rts = None
        in_waiting = 0

        def open(self):
            tries.append(1)
            if len(tries) < 3:
                raise serial.SerialException(16, "could not open port: [Errno 16] Resource busy")

        def read(self, n=1):
            return b""

        def close(self):
            pass

    monkeypatch.setattr(serial, "serial_for_url", lambda *a, **k: Fake())
    c = SerialConsole(str(port)).open()
    try:
        assert len(tries) == 3
    finally:
        c.close()

    # ... or no node at all for a moment, between the old one going and the new one appearing
    from hillab.station import ports

    real, gaps = ports.resolve, [None, None]
    monkeypatch.setattr(ports, "resolve", lambda spec: gaps.pop() if gaps else real(spec))
    tries.clear()
    c = SerialConsole(str(port)).open()
    try:
        assert not gaps and len(tries) == 3  # two gaps, then the busy node twice, then open
    finally:
        c.close()

    tries.clear()
    monkeypatch.setattr(serial_driver.sys, "platform", "linux")  # nowhere else: fail at once
    with pytest.raises(DriverError):
        SerialConsole(str(port)).open()
    assert len(tries) == 1


def test_serial_missing_port_is_device_gone(monkeypatch):
    from hillab.station.drivers import serial as serial_driver

    monkeypatch.setattr(serial_driver, "STALE_OPEN_S", 0.0)  # macOS waits for a re-enumeration
    with pytest.raises(DeviceGone):
        SerialConsole("/dev/does-not-exist").open()


# --- tool-wrapping drivers -----------------------------------------------------------------------


@pytest.mark.posix_only
def test_uhubctl_commands_and_verification():
    rec = Recorder(
        ExecResult(
            0,
            "Current status\n  Port 3: 0503 power\nSent power off request\nNew status\n  Port 3: 0000 off\n",
        )
    )
    p = UhubctlPower("1-1", 3, exec_=rec, off_time=0)
    p.off()
    assert rec.calls[0][0].endswith("uhubctl")
    assert rec.calls[0][1:] == ["-l", "1-1", "-p", "3", "-a", "off"]
    rec2 = Recorder(ExecResult(0, "New status\n  Port 3: 0503 power\n"))
    with pytest.raises(DriverError, match="still on"):
        UhubctlPower("1-1", 3, exec_=rec2).off()
    with pytest.raises(DriverError) as e:
        UhubctlPower(
            "1-1", 3, exec_=Recorder(ExecResult(1, "No compatible devices detected")), off_time=0
        ).on()
    assert e.value.code == "power_failed"


@pytest.mark.posix_only
def test_uhubctl_keeps_a_port_off_for_off_time_whoever_switched_it_off(monkeypatch):
    """Found on the bench (M7): one check switched an nRF DK's port off, the next switched it on
    a second later, and its J-Link came back as 1366:0101 with no serial port."""
    import hillab.station.drivers.uhubctl as mod

    slept: list[float] = []
    monkeypatch.setattr(mod.time, "sleep", slept.append)
    off = "New status\n  Port 3: 0000 off\n"
    on = "New status\n  Port 3: 0503 power\n"
    UhubctlPower("1-1", 3, exec_=Recorder(ExecResult(0, off)), off_time=5).off()
    # another driver for the same port (the next lease), straight after
    UhubctlPower("1-1", 3, exec_=Recorder(ExecResult(0, on)), off_time=5).on()
    assert len(slept) == 1 and 4 < slept[0] <= 5
    # a port that's been off long enough, or another port, doesn't wait
    UhubctlPower("1-1", 4, exec_=Recorder(ExecResult(0, on)), off_time=5).on()
    assert len(slept) == 1


def test_west_flash_with_build_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("hillab.station.drivers.west.which", lambda name: f"/bin/{name}")
    rec = Recorder()
    hexf = tmp_path / "zephyr.hex"
    image = FlashImage("sha256:x", {"zephyr/zephyr.hex": hexf}, build_dir=tmp_path)
    WestFlash(runner="nrfutil", serial="683", exec_=rec).flash(image)
    assert rec.calls[0][0].endswith("west")
    assert rec.calls[0][1:] == [
        "flash",
        "-d",
        str(tmp_path),
        "--skip-rebuild",
        "-r",
        "nrfutil",
        "--dev-id",
        "683",
        "--hex-file",
        str(hexf),
    ]


def test_west_flash_direct_without_build_dir(tmp_path):
    rec = Recorder()
    WestFlash(runner="nrfutil", serial="683", exec_=rec).flash(
        FlashImage.from_file(tmp_path / "c.hex")
    )
    assert rec.calls[0][:3] == ["nrfutil", "device", "program"]
    assert rec.calls[0][-2:] == ["--serial-number", "683"]


def test_west_flash_without_west_programs_the_hex(tmp_path, monkeypatch):
    """An agent's host has the runner's tool but no west: the .hex is enough, and lab check
    shouldn't call the station broken for it."""
    monkeypatch.setattr(
        "hillab.station.drivers.west.which", lambda name: None if name == "west" else f"/bin/{name}"
    )
    rec = Recorder()
    hexf = tmp_path / "zephyr.hex"
    image = FlashImage("sha256:x", {"zephyr/zephyr.hex": hexf}, build_dir=tmp_path)
    flash = WestFlash(runner="nrfutil", serial="683", exec_=rec)
    flash.flash(image)
    assert rec.calls[0][:3] == ["nrfutil", "device", "program"]
    assert flash.self_check()[0] == (
        True,
        "west not found: .hex images are flashed with runner nrfutil",
    )
    assert WestFlash(runner="esp32", serial="1").self_check()[0] == (
        False,
        "west is not on PATH (runner esp32 needs it)",
    )


def test_flash_failure_classification(tmp_path):
    image = FlashImage.from_file(tmp_path / "c.hex")
    with pytest.raises(DeviceGone):
        WestFlash(serial="1", exec_=Recorder(ExecResult(1, "Error: No J-Link found"))).flash(image)
    with pytest.raises(DriverError) as e:
        WestFlash(serial="1", exec_=Recorder(ExecResult(1, "verify mismatch at 0x1000"))).flash(
            image
        )
    assert e.value.code == "flash_failed" and not isinstance(e.value, DeviceGone)


def test_a_protected_chip_says_how_to_unlock_it(tmp_path):
    """A new nRF5340 refuses the debugger (AP-Protect): the error names the fix, not just an
    exit code; any other failure names the tool and its last line."""
    image = FlashImage.from_file(tmp_path / "c.hex")
    locked = (
        "Error: One or more program tasks failed:\n * 960162213: Failed to attach to target: The "
        "Application core access port is currently closed. AP-Protect might be enabled "
        "(NotAvailableBecauseProtection)\n"
    )
    with pytest.raises(DriverError) as e:
        WestFlash(serial="000960162213", exec_=Recorder(ExecResult(1, locked))).flash(image)
    assert e.value.code == "flash_failed"
    assert "nrfutil device recover --serial-number 000960162213" in str(e.value)
    assert "nrfutil" in str(e.value) and "erases" in str(e.value)
    with pytest.raises(DriverError) as e:
        WestFlash(serial="1", exec_=Recorder(ExecResult(2, "x\nverify mismatch\n"))).flash(image)
    assert str(e.value).endswith("failed (nrfutil, exit 2): verify mismatch"), str(e.value)


def test_esptool_flash_and_device_id(tmp_path):
    rec = Recorder(ExecResult(0, "Chip is ESP32-S3\nMAC: 7c:df:a1:00:11:22\n"))
    drv = EsptoolFlash(port="/dev/ttyUSB0", exec_=rec)
    drv.flash(FlashImage("a", {"zephyr/zephyr.bin": tmp_path / "zephyr.bin"}))
    assert "write_flash" in rec.calls[0] and rec.calls[0][-2:] == [
        "0x0",
        str(tmp_path / "zephyr.bin"),
    ]
    assert drv.device_id() == "efuse_mac:7c:df:a1:00:11:22"


@pytest.mark.posix_only
def test_actions_are_logged(tmp_path):
    log = ActionLog(path=tmp_path / "actions.log")
    UhubctlPower(
        "1-1", 3, actions=log, exec_=Recorder(ExecResult(0, "  Port 3: 0503 power\n"))
    ).on()
    assert "uhubctl.on ok" in (tmp_path / "actions.log").read_text()


# --- fakes ---------------------------------------------------------------------------------------


def test_fake_board_boots_and_answers(fake_dir, tmp_path):
    FakeBoard("b").reset(responses={"ping": "pong"})
    con = FakeConsole(board="b").open()
    FakePower(board="b").cycle()
    FakeFlash(board="b").flash(FlashImage.from_file(tmp_path / "app.hex"))
    con.expect("Booting Zephyr", timeout=2)
    con.send("ping\n")
    con.expect("pong", timeout=2)
    con.close()


def test_fake_boot_before_a_send_is_heard_before_it(fake_dir, tmp_path):
    """A boot that happened before a command (power cycle, then flash: two boots) is output the
    board gave before the command, as on a real UART. If it arrived after, the console would
    count it as the board answering, and a hang would read as a wrong answer (a CI flake)."""
    from hillab.station.drivers.base import ExpectTimeout

    FakeBoard("b").reset(responses={})  # never answers
    con = FakeConsole(board="b").open()
    FakeFlash(board="b").flash(FlashImage.from_file(tmp_path / "app.hex"))
    con.expect("Booting Zephyr", timeout=2)
    con.poll_s = 0.2  # a slow runner: the poller looks again only after the send
    time.sleep(0.1)
    FakeBoard("b").boot()
    con.send("ping\n")
    with pytest.raises(ExpectTimeout) as e:
        con.expect("pong", timeout=1)
    assert e.value.silent
    assert con.expect("Booting Zephyr", timeout=0.1)  # the second boot's banner, before the send
    con.close()


def test_fake_faults(fake_dir, tmp_path):
    board = FakeBoard("b")
    board.reset(flash_failures=1)
    flash = FakeFlash(board="b")
    with pytest.raises(DriverError) as e:
        flash.flash(FlashImage.from_file(tmp_path / "a.hex"))
    assert e.value.code == "flash_failed"
    flash.flash(FlashImage.from_file(tmp_path / "a.hex"))  # second try works

    con = FakeConsole(board="b").open()
    board.update(plugged=False)
    with pytest.raises(DeviceGone):
        con.expect("never", timeout=2)
    with pytest.raises(DeviceGone):
        flash.reset()
    FakePower(board="b").off()  # the hub still switches an unplugged port
    assert board.read()["powered"] is False


# --- lock ----------------------------------------------------------------------------------------


def test_station_lock_is_exclusive(tmp_path):
    with StationLock(tmp_path, "lab/a"), pytest.raises(StationBusy, match="pid"):
        StationLock(tmp_path, "lab/a").acquire()
    StationLock(tmp_path, "lab/a").acquire().release()


def test_station_lock_across_processes(tmp_path):
    import subprocess
    import sys

    code = (
        "import sys,time; sys.path.insert(0, {!r});"
        "from hillab.station.lock import StationLock;"
        "l=StationLock(__import__('pathlib').Path({!r}),'x').acquire(); print('held',flush=True); time.sleep(5)"
    ).format(str(Path(__file__).parents[2] / "src"), str(tmp_path))
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "held"
        with pytest.raises(StationBusy):
            StationLock(tmp_path, "x").acquire()
    finally:
        p.kill()
        p.wait()
    StationLock(tmp_path, "x").acquire().release()


@pytest.mark.posix_only
def test_uhubctl_found_in_sbin(monkeypatch):
    import shutil as sh

    from hillab.station.drivers import uhubctl

    real = sh.which
    monkeypatch.setattr(
        uhubctl.shutil,
        "which",
        lambda cmd, path=None: (
            "/usr/sbin/uhubctl"
            if path and "sbin" in path
            else None
            if cmd == "uhubctl"
            else real(cmd)
        ),
    )
    assert uhubctl.uhubctl_path() == "/usr/sbin/uhubctl"
    assert UhubctlPower("1-1", 3)._argv("on")[0] == "/usr/sbin/uhubctl"


@pytest.mark.posix_only
def test_shared_port_is_handed_to_the_flash_tool(tmp_path):
    """ESP32: esptool and the console share a UART. The console steps aside during the flash,
    esptool doesn't reset, and the chip is reset through the console so the banner is caught."""
    import os as _os

    from hillab.station.handle import Node

    events: list[str] = []
    master, slave = _os.openpty()
    port = _os.ttyname(slave)

    class Console(SerialConsole):
        def pulse_reset(self):
            events.append("pulse_reset")
            _os.write(master, b"*** Booting Zephyr ***\r\n")

    class Flash:
        def __init__(self):
            self.port = port
            self.after = "hard_reset"

        def flash(self, image):
            events.append(f"flash(console_open={con._serial is not None}, after={self.after})")

        def device_id(self):
            events.append(f"device_id(console_open={con._serial is not None})")
            return "efuse_mac:x"

    con = Console(port).open()
    try:
        node = Node("dut", "esp32c3", {}, None, Flash(), con, ActionLog())
        node.flash(FlashImage.from_file(tmp_path / "zephyr.bin"))
        node.console.expect("Booting Zephyr", timeout=2)
        assert node.dut_id == "efuse_mac:x"
        assert events == [
            "flash(console_open=False, after=no_reset)",
            "pulse_reset",
            "device_id(console_open=False)",
        ]
        assert con._serial is not None  # the console has the port back
    finally:
        con.close()
        _os.close(master)
        _os.close(slave)


@pytest.mark.posix_only
def test_port_that_never_enumerates_is_powered_off(tmp_path):
    """A wedged USB device makes the kernel retry enumeration forever while the port is powered,
    stalling the whole hub, so a port that never appears is switched off before failing."""
    from hillab.station.drivers.base import DeviceGone
    from hillab.station.handle import Node, _ConsoleAwarePower, _power_up_for_console
    from hillab.testkit.diagnosers import diagnose_exception

    calls: list[str] = []

    class Power:
        name = "fakepower"

        def on(self):
            calls.append("on")

        def off(self):
            calls.append("off")

    console = SerialConsole(str(tmp_path / "never-appears"))
    node = Node("dut", "esp32c3", {}, Power(), None, console, ActionLog())
    assert isinstance(node.power, _ConsoleAwarePower)
    with pytest.raises(DeviceGone) as e:
        _power_up_for_console(node, timeout=0.3)
    assert calls == ["on", "off"]
    assert e.value.code == "port_not_enumerating" and "now powered off" in str(e.value)
    diag = diagnose_exception(e.value, "setup", "setup", console_ever_spoke=False)
    assert (diag.code, diag.kind) == ("port_not_enumerating", "station")


def _sysfs_port(root: Path, hub: str, port: int) -> Path:
    d = root / f"{hub}:1.0" / f"{hub}-port{port}"
    d.mkdir(parents=True)
    (d / "disable").write_text("0")
    return d / "disable"


@pytest.mark.posix_only
def test_uhubctl_off_disables_the_port_in_sysfs_first(tmp_path):
    disable = _sysfs_port(tmp_path, "1-1.2", 3)
    rec = Recorder(ExecResult(0, "New status\n  Port 3: 0000 off\n"))
    UhubctlPower("1-1.2", 3, exec_=rec, sysfs_root=tmp_path).off()
    assert disable.read_text() == "1" and rec.calls[0][-2:] == ["-a", "off"]


@pytest.mark.posix_only
def test_uhubctl_on_that_hangs_switches_the_port_back_off(tmp_path):
    """A device that won't enumerate makes 'uhubctl on' hang; the port must not stay powered."""
    disable = _sysfs_port(tmp_path, "1-1.2", 3)
    calls: list[list[str]] = []

    def exec_(argv, timeout):
        calls.append(list(argv))
        if argv[-1] == "on":
            raise DriverError(f"uhubctl on timed out after {timeout}s", code="tool_timeout")
        return ExecResult(0, "New status\n  Port 3: 0000 off\n")

    with pytest.raises(DriverError, match="the port is now off") as e:
        UhubctlPower("1-1.2", 3, exec_=exec_, sysfs_root=tmp_path).on()
    assert e.value.code == "tool_timeout"
    assert [c[-1] for c in calls] == ["on", "off"] and disable.read_text() == "1"


def test_expect_timeout_tells_silence_from_wrong_output():
    """Silence while waiting (hang, or a dead target behind a live probe) is not the same as
    the firmware printing something other than what the test expects."""
    from hillab.testkit.diagnosers import diagnose_exception

    c = FeedConsole().open()
    c._feed(b"booted\n")
    with pytest.raises(ExpectTimeout) as silent:
        c.expect("pong", timeout=0.2)
    assert silent.value.silent and "console silent" in str(silent.value)
    threading.Timer(0.05, lambda: c._feed(b"error: unknown command\n")).start()
    with pytest.raises(ExpectTimeout) as chatty:
        c.expect("pong", timeout=0.3)
    assert not chatty.value.silent

    d = diagnose_exception(silent.value, "ping", "main", console_ever_spoke=True)
    assert (d.code, d.kind) == ("console_went_silent", "station")
    d = diagnose_exception(chatty.value, "ping", "main", console_ever_spoke=True)
    assert (d.code, d.kind) == ("expect_timeout", "code")


def test_reply_before_the_expect_starts_is_not_silence():
    """A fast target answers before expect() is called; that answer counts."""
    c = FeedConsole().open()  # FeedConsole echoes synchronously inside send()
    c._feed(b"booted\n")
    c.send("ping")  # -> "echo:ping" arrives before the expect below starts
    with pytest.raises(ExpectTimeout) as e:
        c.expect("pong", timeout=0.2)
    assert not e.value.silent


def test_send_to_a_lost_device_is_logged(tmp_path):
    log = ActionLog(path=tmp_path / "actions.log")
    c = FeedConsole(actions=log).open()
    c._set_gone(DeviceGone("serial port x lost: unplugged"))
    with pytest.raises(DeviceGone):
        c.send("ping")
    assert "send FAILED" in (tmp_path / "actions.log").read_text()


def test_nrf_device_id_from_nrfutil(monkeypatch):
    # nrfutil's output on the bench (nrfjprog isn't installed there)
    out = "683930094\n0x10000060: 17AE454D 2A19D7DA                     |ME.....*|\n"
    monkeypatch.setattr(
        "hillab.station.drivers.west.which",
        lambda t: f"/x/{t}" if t == "nrfutil" else None,
    )
    rec = Recorder(ExecResult(0, out))
    drv = WestFlash(serial="000683930094", runner="nrfutil", exec_=rec)
    assert drv.device_id() == "ficr:17ae454d2a19d7da"
    assert rec.calls[0][:3] == ["nrfutil", "device", "read"]
    assert rec.calls[0][-2:] == ["--serial-number", "000683930094"]

    rec = Recorder(ExecResult(1, "Error: No devices with requested serial number(s) found"))
    drv = WestFlash(serial="000683930094", runner="nrfutil", exec_=rec)
    assert drv.device_id() == "probe:000683930094"


@pytest.mark.posix_only
def test_exec_timeout_kills_children_and_returns_promptly(tmp_path):
    import time as _time

    from hillab.station.drivers.base import default_exec

    marker = tmp_path / "child-alive"
    # The child outlives a plain kill of its parent unless the whole group is killed.
    script = f"sh -c 'sleep 3; touch {marker}' & wait"
    t0 = _time.monotonic()
    with pytest.raises(DriverError) as e:
        default_exec(["sh", "-c", script], 0.5)
    assert e.value.code == "tool_timeout"
    assert _time.monotonic() - t0 < 2
    _time.sleep(3.5)
    assert not marker.exists()


def test_exec_timeout_kills_the_tools_grandchildren_on_any_os(tmp_path):
    """west flash -> nrfutil -> JLink: a timed-out tool's whole tree goes, on Windows too (a Job
    Object there; decision 0038, D73). Python stands in for both, so this runs anywhere."""
    import os
    import signal
    import subprocess as sp
    import sys
    import time as _time

    from hillab.station.drivers.base import default_exec
    from hillab.util import hostos

    pid_file = tmp_path / "grandchild.pid"
    grandchild = "import time; time.sleep(60)"
    tool = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', {grandchild!r}])\n"
        f"open({str(pid_file)!r}, 'w', encoding='utf-8').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    t0 = _time.monotonic()
    with pytest.raises(DriverError) as e:
        default_exec([sys.executable, "-c", tool], 3)
    assert e.value.code == "tool_timeout"
    assert _time.monotonic() - t0 < 6
    gpid = int(pid_file.read_text(encoding="utf-8"))
    deadline = _time.monotonic() + 5
    while hostos.pid_alive(gpid) and _time.monotonic() < deadline:
        _time.sleep(0.1)  # killed with the group; init (or nothing, on Windows) reaps it
    alive = hostos.pid_alive(gpid)
    if alive:  # don't leave it behind when the test fails
        if sys.platform == "win32":
            sp.run(["taskkill", "/F", "/PID", str(gpid)], capture_output=True, check=False)
        else:
            os.kill(gpid, signal.SIGKILL)
    assert not alive


@pytest.mark.posix_only
def test_exec_abandons_a_process_that_cannot_be_killed(monkeypatch):
    import subprocess as sp

    from hillab.station.drivers import base

    class Stuck:
        pid = 999999
        returncode = None

        def communicate(self, timeout=None):
            raise sp.TimeoutExpired("uhubctl", timeout)

        def wait(self):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(base.subprocess, "Popen", lambda *a, **k: Stuck())
    monkeypatch.setattr(base, "KILL_GRACE_S", 0.01)
    with pytest.raises(DriverError, match="abandoned") as e:
        base.default_exec(["uhubctl", "-a", "on"], 0.01)
    assert e.value.code == "tool_timeout"


@pytest.mark.posix_only
def test_exec_kills_the_tool_when_the_attempt_is_stopped(monkeypatch):
    from hillab.station.drivers import base

    killed = []

    class Running:
        pid = 4242

        def communicate(self, timeout=None):
            raise KeyboardInterrupt  # what the attempt's SIGTERM handler or Ctrl-C raises here

    monkeypatch.setattr(base.subprocess, "Popen", lambda *a, **k: Running())
    monkeypatch.setattr(base, "_kill_group", lambda p: killed.append(p.pid))
    with pytest.raises(KeyboardInterrupt):
        base.default_exec(["west", "flash"], 60)
    assert killed == [4242]


def test_pyocd_self_check_needs_the_probe_and_the_target(monkeypatch):
    import shutil

    from hillab.station.drivers.base import ExecResult
    from hillab.station.drivers.pyocd import PyocdFlash

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    probes = "  #   Probe/Board   Unique ID   Target\n  0   MCU-LINK FRDM-MCXA153   OA4TWXYSPZLUW   mcxa153\n"
    targets = "  mcxa153     NXP   MCXA153   MCXA153   pack\n"

    def exec_(outputs):
        return lambda argv, timeout: ExecResult(0, outputs[argv[2]])

    drv = PyocdFlash(
        target="mcxa153",
        serial="OA4TWXYSPZLUW",
        exec_=exec_({"--probes": probes, "--targets": targets}),
    )
    assert all(ok for ok, _ in drv.self_check())
    # a probe Linux won't let us open isn't listed; a target without its pack isn't either
    drv = PyocdFlash(
        target="mcxa153",
        serial="OA4TWXYSPZLUW",
        exec_=exec_({"--probes": "No available debug probes are connected\n", "--targets": ""}),
    )
    failed = [msg for ok, msg in drv.self_check() if not ok]
    assert any("not visible to pyocd" in m for m in failed)
    assert any("pyocd pack install mcxa153" in m for m in failed)


def test_matched_at_is_when_the_match_arrived_not_when_expect_ran():
    from hillab.station.drivers.base import Console

    c = Console().open()
    c._feed(b"*** Booting Zephyr ***\ntick 0\n")
    t_tick0 = time.monotonic()
    time.sleep(0.2)  # e.g. a 2 s pyocd reset still returning
    c._feed(b"tick 1\n")
    t_tick1 = time.monotonic()
    c.expect(r"tick \d+")
    assert c.matched_at is not None and abs(c.matched_at - t_tick0) < 0.01
    c.expect(r"tick \d+")
    assert c.matched_at is not None and abs(c.matched_at - t_tick1) < 0.01
    c.close()


def test_sent_at_and_matched_at_time_a_response():
    from hillab.station.drivers.base import Console

    class Writable(Console):
        def _write(self, data: bytes) -> None:
            pass

    c = Writable().open()
    assert c.sent_at is None
    c.send(b"ping\r\n")
    time.sleep(0.05)  # the board takes its time
    c._feed(b"pong\n")
    c.expect("pong")
    assert c.sent_at is not None and c.matched_at is not None
    # the reply's arrival, not when expect() got to it; bounded by now, however slow the runner
    assert 0.04 < c.matched_at - c.sent_at <= time.monotonic() - c.sent_at
    c.close()


@pytest.mark.posix_only
def test_serial_console_stamps_lines_when_they_arrive(tmp_path):
    master, slave = os.openpty()
    c = SerialConsole(os.ttyname(slave), 115200).open()
    try:
        errors = []
        for i in range(5):
            time.sleep(0.137)  # out of step with any read timeout
            sent = time.monotonic()
            os.write(master, f"tick {i}\n".encode())
            c.expect(rf"tick {i}\n", timeout=2)
            assert c.matched_at is not None
            errors.append(c.matched_at - sent)
        assert max(errors) < 0.03, errors  # was up to 0.1 s with read(4096)
    finally:
        c.close()
        os.close(master)
        os.close(slave)


def test_a_line_ending_on_its_own_does_not_make_a_console_talkative():
    from hillab.station.drivers.base import Console, ExpectTimeout

    c = Console().open()
    c._feed(b"tick 39")
    c.expect(r"tick \d+")
    c._feed(b"\r\n")  # the rest of that line, read separately; then the board stops
    with pytest.raises(ExpectTimeout) as e:
        c.expect(r"tick \d+", timeout=0.3)
    assert e.value.silent
    c.close()


def test_fake_board_reads_never_see_a_half_written_state(tmp_path):
    """``read()`` takes no lock; a writer mustn't expose a truncated file to it (an empty
    state made a CI run fail with KeyError: 'powered')."""
    import threading

    from hillab.station.drivers.fake import FakeBoard

    board = FakeBoard("torn", tmp_path)
    board.reset(powered=False, log=["x" * 2000])
    stop = threading.Event()

    def writer():
        i = 0
        while not stop.is_set():
            board.update(powered=bool(i % 2))
            i += 1

    t = threading.Thread(target=writer)
    t.start()
    try:
        empty = sum(1 for _ in range(3000) if "powered" not in board.read())
    finally:
        stop.set()
        t.join()
    assert empty == 0


def test_uhubctl_refuses_on_windows(monkeypatch):
    """Decision 0038, D75: libusb can't switch hub port power on Windows. lab check says so
    (self_check), and a lease's power cycle fails with the same reason, not a missing tool."""
    import sys

    from hillab.station.drivers.uhubctl import UhubctlPower

    monkeypatch.setattr(sys, "platform", "win32")
    p = UhubctlPower("1-1", "2", off_time=0)
    ((ok, why),) = p.self_check()
    assert not ok and "power: none" in why and "Shelly" in why
    with pytest.raises(DriverError, match="can't switch hub port power on Windows") as e:
        p.off()
    assert e.value.code == "bad_config"
