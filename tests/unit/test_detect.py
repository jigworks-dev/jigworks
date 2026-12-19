from __future__ import annotations

import os
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from hillab.cli.init import render_stations
from hillab.station.detect import detect, parse_uhubctl, udev_rule
from hillab.station.inventory import Inventory

UHUBCTL = """\
Current status for hub 2-2 [2109:0817 VIA Labs, Inc. USB3.0 Hub, USB 3.10, 4 ports, ppps]
  Port 1: 00a0 off
Current status for hub 1-1.2.4 [2109:2817 VIA Labs, Inc. USB2.0 Hub, USB 2.10, 4 ports, ppps]
  Port 2: 0103 power enable connect [10c4:ea60]
  Port 3: 0503 power highspeed enable connect [1366:1024 SEGGER J-Link 000683612121]
Current status for hub 1-1.2 [2109:2817 VIA Labs, Inc. USB2.0 Hub, USB 2.10, 4 ports, ppps]
  Port 1: 0000 off
  Port 2: 0103 power enable connect [10c4:ea60]
"""


def fake_board(
    root: Path,
    by_id: str,
    tty: str,
    usb_path: str,
    vendor: str,
    serial: str | None,
    product: str | None = None,
):
    """/dev/serial/by-id/<by_id> -> ttyX, and /sys/class/tty/ttyX/device inside the USB device."""
    dev = root / "dev"
    (dev / "serial" / "by-id").mkdir(parents=True, exist_ok=True)
    (dev / tty).touch()
    os.symlink(dev / tty, dev / "serial" / "by-id" / by_id)
    usb = root / "sys" / "devices" / "usb1" / usb_path
    iface = usb / f"{usb_path}:1.0" / tty
    iface.mkdir(parents=True)
    (usb / "idVendor").write_text(vendor + "\n")
    if product:
        (usb / "idProduct").write_text(product + "\n")
    (usb / "product").write_text("probe\n")
    if serial:
        (usb / "serial").write_text(serial + "\n")
    (root / "sys" / "class" / "tty" / tty).mkdir(parents=True)
    os.symlink(iface, root / "sys" / "class" / "tty" / tty / "device")


def bench(tmp_path: Path):
    fake_board(
        tmp_path,
        "usb-SEGGER_J-Link_000683612121-if00",
        "ttyACM0",
        "1-1.2.4.3",
        "1366",
        "000683612121",
    )
    fake_board(
        tmp_path, "usb-Silicon_Labs_CP2102N_aa-if00-port0", "ttyUSB0", "1-1.2.2", "10c4", "aa"
    )
    fake_board(
        tmp_path, "usb-SEGGER_J-Link_000683930094-if00", "ttyACM1", "1-3", "1366", "000683930094"
    )
    return detect(tmp_path / "dev" / "serial" / "by-id", tmp_path / "sys", uhubctl_output=UHUBCTL)


def test_parse_uhubctl_keeps_switchable_hubs_and_off_ports():
    hubs, off = parse_uhubctl(UHUBCTL)
    assert hubs == {"2-2": "2109:0817", "1-1.2.4": "2109:2817", "1-1.2": "2109:2817"}
    assert ("1-1.2", "1") in off


@pytest.mark.posix_only
def test_detect_traces_ports_to_probes_and_hub_ports(tmp_path):
    det = bench(tmp_path)
    by_serial = {p.serial: p for p in det.ports}
    nrf = by_serial["000683612121"]
    assert (nrf.family, nrf.hub, nrf.hub_port) == ("nrf", "1-1.2.4", "3")
    assert by_serial["aa"].family == "esp32"
    assert det.ports_off == [("1-1.2", "1")]  # USB 3 halves are left out


@pytest.mark.posix_only
def test_init_inventory_from_detected_boards_loads(tmp_path):
    det = bench(tmp_path)
    text, msgs = render_stations("nrf52840dk/nrf52840", det)
    inv_file = tmp_path / "lab" / "stations.yaml"
    inv_file.parent.mkdir()
    inv_file.write_text(text)
    inv = Inventory.load(inv_file.parent)
    a, b = inv.stations
    assert a.device().serial == "000683612121"
    assert a.device().power.settings == {"hub": "1-1.2.4", "port": 3}
    assert b.device().power.driver == "none"  # on a port nothing can switch
    assert len(msgs) == 2

    text, _ = render_stations("esp32c3_devkitc/esp32c3", det)
    esp = YAML(typ="safe").load(text)["stations"][0]["devices"][0]
    assert esp["flash"] == {"driver": "esptool", "port": det.ports[2].by_id, "chip": "esp32c3"}
    assert esp["console"]["dtr"] is False and esp["console"]["rts"] is False


def test_init_template_when_nothing_is_connected():
    text, msgs = render_stations("nrf52840dk/nrf52840", None, sysfs=True)
    assert "/dev/serial/by-id/CHANGE-ME" in text and msgs == []


def test_init_template_where_there_is_no_sysfs_names_ports_by_usb_serial():
    """Found walking the quickstart as a new macOS user: the template named Linux's
    /dev/serial/by-id, which a Mac doesn't have, and didn't say detection never ran."""
    text, [msg] = render_stations("esp32s3_devkitc/esp32s3/procpu", None, sysfs=False)
    assert "port: usb:CHANGE-ME" in text and "by-id" not in text
    assert "usb:<the board's USB serial number>" in msg


def test_udev_rule_names_the_hub():
    rule = udev_rule({"1-1.2": "2109:2817", "2-2": "2109:0817"})
    assert 'ATTRS{idVendor}=="2109", ATTRS{idProduct}=="0817|2817"' in rule
    assert "*-port*/disable" in rule


@pytest.mark.posix_only
def test_ports_switched_off_in_sysfs_without_uhubctl(tmp_path):
    """HIL Lab keeps a port off through its sysfs 'disable' file, readable by anyone: init
    reports it even where uhubctl can't list the hub (not installed, or no permission)."""
    port = tmp_path / "sys" / "bus" / "usb" / "devices" / "1-1.2.4:1.0" / "1-1.2.4-port3"
    port.mkdir(parents=True)
    (port / "disable").write_text("1\n")
    on = port.parent / "1-1.2.4-port1"
    on.mkdir()
    (on / "disable").write_text("0\n")
    (tmp_path / "dev" / "serial" / "by-id").mkdir(parents=True)
    det = detect(tmp_path / "dev" / "serial" / "by-id", tmp_path / "sys", uhubctl_output="")
    assert det.ports_off == [("1-1.2.4", "3")]


def test_no_board_found_says_what_to_check(tmp_path):
    (tmp_path / "by-id").mkdir()
    det = detect(tmp_path / "by-id", tmp_path / "sys", uhubctl_output="")
    _, [msg] = render_stations("nrf52840dk/nrf52840", det, sysfs=True)
    assert "nrfutil device list" in msg and "hillab init --force" in msg
    _, [msg] = render_stations("esp32c3_devkitc/esp32c3", det, sysfs=True)
    assert "/dev/serial/by-id/" in msg


def test_a_template_left_unfilled_is_the_inventorys_fault_not_the_boards(tmp_path):
    """Found walking the quickstart: `hillab run` before filling in `init`'s template tried
    the board three times as `device_gone` and raised its fault rate. It is `bad_config`: the
    test's setup, not retried, and nothing to tear down."""
    from hillab.sched.executor import station_teardown
    from hillab.station.drivers.base import DriverError
    from hillab.station.handle import open_station, placeholders
    from hillab.testkit.diagnosers import diagnose_exception

    text, _ = render_stations("nrf52840dk/nrf52840", None)
    (tmp_path / "lab").mkdir()
    (tmp_path / "lab" / "stations.yaml").write_text(text)
    (st,) = Inventory.load(tmp_path / "lab").stations
    assert placeholders(st)  # the probe's serial and the console port, at least
    with pytest.raises(DriverError) as e:
        open_station(st)
    assert e.value.code == "bad_config" and "CHANGE-ME" in str(e.value)
    assert diagnose_exception(e.value, "open", "setup", False).kind == "test"
    ok, _msg, code = station_teardown(st, None)
    assert ok and code is None


class ProbePower:
    """A driver from a package: it knows its own probe by vendor and product."""

    slot = "power"
    name = "probepower"
    usb_ids = (("CAFE", "0x00Ab", "acme"), ("cafe", None, None), ("bad", None, None))

    def on(self) -> None: ...
    def off(self) -> None: ...
    def cycle(self) -> None: ...


@pytest.fixture
def probe_driver(monkeypatch):
    from importlib.metadata import EntryPoint, entry_points

    from hillab.station.drivers import registry

    eps = [
        *entry_points(group=registry.GROUP),
        EntryPoint("power.probepower", f"{__name__}:ProbePower", registry.GROUP),
    ]
    monkeypatch.setattr(registry, "entry_points", lambda group: eps)
    registry.reset()
    yield
    registry.reset()


def test_the_built_in_drivers_recognize_the_boards_they_flash():
    from hillab.station.drivers.registry import usb_ids

    by_vendor = {(i.vendor, i.product): (i.family, i.driver) for i in usb_ids()}
    assert by_vendor[("1366", None)] == ("nrf", "flash.west")
    for vendor in ("10c4", "1a86", "303a"):
        assert by_vendor[(vendor, None)] == ("esp32", "flash.esptool")


@pytest.mark.posix_only
def test_an_installed_driver_adds_the_devices_detect_and_the_udev_rule_know(tmp_path, probe_driver):
    fake_board(tmp_path, "usb-Acme_probe_p1-if00", "ttyACM0", "1-4", "cafe", "p1", "00ab")
    fake_board(tmp_path, "usb-Acme_other_p2-if00", "ttyACM1", "1-5", "cafe", "p2", "0001")
    det = detect(tmp_path / "dev" / "serial" / "by-id", tmp_path / "sys", uhubctl_output="")
    by_serial = {p.serial: p for p in det.ports}
    assert (by_serial["p1"].family, by_serial["p1"].driver) == ("acme", "power.probepower")
    # any other product of the vendor: recognized, with no family
    assert (by_serial["p2"].family, by_serial["p2"].driver) == (None, "power.probepower")

    rule = udev_rule({"1-1.2": "2109:2817"})
    assert 'ATTR{idVendor}=="cafe", ATTR{idProduct}=="00ab", MODE="0660", GROUP="dialout"' in rule
    assert "# for power.probepower" in rule
    # a whole vendor gets no rule, and the built-in drivers name none by product
    assert rule.count("cafe") == 1 and "1366" not in rule


def test_the_udev_rule_without_driver_devices_is_the_hubs_alone():
    rule = udev_rule({"1-1.2": "2109:2817"}, usb_ids=[])
    assert len(rule.splitlines()) == 3


def test_detect_on_windows_says_to_give_ports_by_hand(monkeypatch, tmp_path):
    """Detection reads Linux's /dev/serial/by-id and sysfs: on Windows it says what to do
    instead of failing on paths Windows can't have."""
    from hillab.util import hostos

    monkeypatch.setattr(hostos, "WINDOWS", True)
    det = detect(by_id_dir=tmp_path / "by-id", sys_root=tmp_path / "sys", uhubctl_output="")
    assert det.ports == []
    assert any("COM5" in n for n in det.notes)
