"""Port specs: ``usb:<serial number>`` resolves on Linux and macOS alike."""

from __future__ import annotations

import os

import pytest

from jigworks.station import ports
from jigworks.station.drivers.base import DeviceGone, DriverError
from jigworks.station.drivers.serial import SerialConsole
from jigworks.station.ports import PortInfo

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


def test_serial_console_opens_by_usb_serial_number(listed, tmp_path):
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


def test_same_port_through_two_spellings(listed):
    master, slave = os.openpty()
    try:
        listed([PortInfo(os.ttyname(slave), "ABC123")])
        assert ports.same("usb:ABC123", os.ttyname(slave))  # ESP32: esptool and the console
        assert not ports.same("usb:ABC123", "/dev/null")
    finally:
        os.close(master)
        os.close(slave)
