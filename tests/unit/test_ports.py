"""Port specs: ``usb:<serial number>`` resolves on Linux and macOS alike."""

from __future__ import annotations

import os

import pytest

from hillab.station import ports
from hillab.station.drivers.base import DeviceGone, DriverError
from hillab.station.drivers.serial import SerialConsole
from hillab.station.ports import PortInfo

LINUX = [
    PortInfo("/dev/ttyACM0", "000683612121", "1-1.2.1:1.0"),
    PortInfo("/dev/ttyACM1", "000683930094", "1-1.2.4.3:1.0"),
    # an nRF5340 DK's J-Link: three VCOMs, listed out of order
    PortInfo("/dev/ttyACM4", "001050099999", "1-1.3:1.5"),
    PortInfo("/dev/ttyACM2", "001050099999", "1-1.3:1.0"),
    PortInfo("/dev/ttyACM3", "001050099999", "1-1.3:1.3"),
]
MACOS = [
    PortInfo("/dev/cu.usbmodem0006836121211", "000683612121", "20-1.2"),
    PortInfo("/dev/tty.usbmodem0006836121211", "000683612121", "20-1.2"),
    PortInfo("/dev/cu.usbmodem0010500999993", "001050099999", "20-3"),
    PortInfo("/dev/cu.usbmodem0010500999991", "001050099999", "20-3"),
    PortInfo("/dev/cu.usbmodem0010500999995", "001050099999", "20-3"),
    PortInfo("/dev/cu.Bluetooth-Incoming-Port", None),
]


@pytest.fixture
def listed(monkeypatch):
    def use(lst):
        monkeypatch.setattr(ports, "list_ports", lambda: list(lst))

    return use


def test_linux_names(listed):
    listed(LINUX)
    assert ports.resolve("usb:000683612121") == "/dev/ttyACM0"
    assert ports.resolve("usb:000683930094") == "/dev/ttyACM1"
    # several interfaces: pick by index, in interface order
    assert [ports.resolve(f"usb:001050099999#{i}") for i in range(3)] == [
        "/dev/ttyACM2",
        "/dev/ttyACM3",
        "/dev/ttyACM4",
    ]


def test_macos_names_prefer_cu(listed):
    listed(MACOS)
    assert ports.resolve("usb:000683612121") == "/dev/cu.usbmodem0006836121211"
    assert ports.resolve("usb:001050099999#0") == "/dev/cu.usbmodem0010500999991"
    assert ports.resolve("usb:001050099999#2") == "/dev/cu.usbmodem0010500999995"


def test_absent_ambiguous_and_bad_specs(listed):
    listed(LINUX)
    assert ports.resolve("usb:999999999999") is None  # unplugged or powered off
    assert not ports.present("usb:999999999999")
    assert ports.resolve("usb:001050099999#7") is None
    with pytest.raises(DriverError, match="has 3 serial ports"):
        ports.resolve("usb:001050099999")
    assert ports.present("usb:001050099999")  # there; the open says which to pick
    with pytest.raises(DriverError, match="bad port"):
        ports.resolve("usb:")
    assert ports.resolve("socket://bench:4000") == "socket://bench:4000"
    assert ports.resolve("/dev/does-not-exist") is None
    assert ports.is_local("usb:000683612121") and ports.is_local("/dev/ttyACM0")
    assert not ports.is_local("rfc2217://bench:4000")


@pytest.mark.posix_only
def test_serial_console_opens_by_usb_serial_number(listed, tmp_path, monkeypatch):
    # macOS waits STALE_OPEN_S for a gone port to come back before DeviceGone
    monkeypatch.setattr("hillab.station.drivers.serial.STALE_OPEN_S", 0.0)
    master, slave = os.openpty()
    listed([PortInfo(os.ttyname(slave), "000683612121", "1-1.2.1:1.0")])
    c = SerialConsole("usb:000683612121", 115200).open()
    try:
        assert c.device == os.ttyname(slave)
        os.write(master, b"*** Booting Zephyr OS ***\n")
        c.expect("Booting Zephyr", timeout=2)
        assert c.self_check()[0][0] is True
        assert "(" + os.ttyname(slave) + ")" in c.self_check()[0][1]
    finally:
        c.close()
        os.close(master)
        os.close(slave)
    listed([])
    with pytest.raises(DeviceGone):
        SerialConsole("usb:000683612121").open()


@pytest.mark.posix_only
def test_same_port_through_two_spellings(listed):
    master, slave = os.openpty()
    try:
        listed([PortInfo(os.ttyname(slave), "ABC123")])
        assert ports.same("usb:ABC123", os.ttyname(slave))  # ESP32: esptool and the console
        assert not ports.same("usb:ABC123", "/dev/null")
    finally:
        os.close(master)
        os.close(slave)


# pyserial on Windows: COM names, and locations that end in the interface (":x.<n>")
WINDOWS = [
    PortInfo("COM3", "000683612121", "1-2:x.0"),
    # an nRF5340 DK's J-Link: COM numbers in no particular order
    PortInfo("COM9", "001050099999", "1-3:x.5"),
    PortInfo("COM7", "001050099999", "1-3:x.0"),
    PortInfo("COM12", "001050099999", "1-3:x.3"),
    PortInfo("COM1", None),  # the motherboard's own
]


def test_windows_com_ports(listed):
    """Decision 0038, D74: COM ports are local, resolve while listed, and usb: names find them."""
    listed(WINDOWS)
    assert ports.is_local("COM3") and ports.is_local("com3") and ports.is_local("\\\\.\\COM12")
    assert not ports.is_local("COMX") and not ports.is_network("COM3")
    assert ports.resolve("COM3") == "COM3"
    assert ports.resolve("com12") == "COM12"
    assert ports.resolve("COM4") is None  # unplugged: not listed
    assert ports.resolve("usb:000683612121") == "COM3"
    assert [ports.resolve(f"usb:001050099999#{i}") for i in range(3)] == ["COM7", "COM12", "COM9"]
    # the flash tool and the console on one port: the handover sees it, by either name
    assert ports.same("COM3", "usb:000683612121")
    assert ports.same("\\\\.\\COM3", "com3")
    assert not ports.same("COM3", "COM7")
    assert ports._serial_of("COM7") == "001050099999"
