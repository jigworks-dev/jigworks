from __future__ import annotations

import os
from pathlib import Path

from ruamel.yaml import YAML

from jigworks.cli.init import render_stations
from jigworks.station.detect import detect, parse_uhubctl, udev_rule
from jigworks.station.inventory import Inventory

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


def fake_board(root: Path, by_id: str, tty: str, usb_path: str, vendor: str, serial: str | None):
    """/dev/serial/by-id/<by_id> -> ttyX, and /sys/class/tty/ttyX/device inside the USB device."""
    dev = root / "dev"
    (dev / "serial" / "by-id").mkdir(parents=True, exist_ok=True)
    (dev / tty).touch()
    os.symlink(dev / tty, dev / "serial" / "by-id" / by_id)
    usb = root / "sys" / "devices" / "usb1" / usb_path
    iface = usb / f"{usb_path}:1.0" / tty
    iface.mkdir(parents=True)
    (usb / "idVendor").write_text(vendor + "\n")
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


def test_detect_traces_ports_to_probes_and_hub_ports(tmp_path):
    det = bench(tmp_path)
    by_serial = {p.serial: p for p in det.ports}
    nrf = by_serial["000683612121"]
    assert (nrf.family, nrf.hub, nrf.hub_port) == ("nrf", "1-1.2.4", "3")
    assert by_serial["aa"].family == "esp32"
    assert det.ports_off == [("1-1.2", "1")]  # USB 3 halves are left out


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
    text, msgs = render_stations("nrf52840dk/nrf52840", None)
    assert "CHANGE-ME" in text and msgs == []


def test_udev_rule_names_the_hub():
    rule = udev_rule({"1-1.2": "2109:2817", "2-2": "2109:0817"})
    assert 'ATTRS{idVendor}=="2109", ATTRS{idProduct}=="0817|2817"' in rule
    assert "*-port*/disable" in rule


def test_ports_switched_off_in_sysfs_without_uhubctl(tmp_path):
    """Jigworks keeps a port off through its sysfs 'disable' file, readable by anyone: init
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
    _, [msg] = render_stations("nrf52840dk/nrf52840", det)
    assert "nrfutil device list" in msg and "jigworks init --force" in msg
    _, [msg] = render_stations("esp32c3_devkitc/esp32c3", det)
    assert "/dev/serial/by-id/" in msg
