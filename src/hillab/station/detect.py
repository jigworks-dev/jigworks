"""Find connected boards for ``hillab init``: probes, console ports and switchable hub ports.

Linux only (sysfs). Every serial port under ``/dev/serial/by-id`` is traced to its USB device to
read the vendor, the probe serial number and the hub port it hangs off. A hub port counts as
switchable only when ``uhubctl`` lists the hub with per-port power switching (``ppps``).

What a USB device is (its board family) comes from the installed drivers' ``usb_ids``
(``registry.usb_ids``): the ESP32 bridges from esptool, the J-Link from west.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from hillab.util import hostos

if TYPE_CHECKING:
    from hillab.station.drivers.registry import UsbId


@dataclass
class DetectedPort:
    by_id: str  # /dev/serial/by-id/... (stable across replugs)
    vendor: str
    product: str
    serial: str | None  # USB serial number (the J-Link serial for nRF DKs)
    usb_path: str  # e.g. "1-1.2.4.3"
    family: str | None
    product_id: str = ""
    driver: str | None = None  # the driver that recognized it, ``slot.name``

    @property
    def hub(self) -> str | None:
        return self.usb_path.rsplit(".", 1)[0] if "." in self.usb_path else None

    @property
    def hub_port(self) -> str | None:
        return self.usb_path.rsplit(".", 1)[1] if "." in self.usb_path else None


@dataclass
class Detection:
    ports: list[DetectedPort] = field(default_factory=list)
    switchable_hubs: dict[str, str] = field(default_factory=dict)  # location -> "vid:pid"
    ports_off: list[tuple[str, str]] = field(default_factory=list)  # (hub, port) switched off
    unwritable_disable: dict[str, str] = field(default_factory=dict)  # hub -> vid:pid
    notes: list[str] = field(default_factory=list)


def _read(p: Path) -> str | None:
    try:
        return p.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _usb_device_dir(tty_device: Path) -> Path | None:
    """Walk up from a tty's sysfs device to the USB device (the dir holding ``idVendor``)."""
    for d in (tty_device, *tty_device.parents):
        if (d / "idVendor").exists():
            return d
    return None


def _installed_usb_ids() -> list[UsbId]:
    from hillab.station.drivers.registry import usb_ids

    return usb_ids()


def recognize(vendor: str, product: str, ids: list[UsbId]) -> UsbId | None:
    """The entry that names this device: one with its product id first, then one for any of
    its vendor's products; the first driver's (by slot, then name) when several do."""
    vendor, product = vendor.lower(), product.lower()
    exact = next((i for i in ids if i.vendor == vendor and i.product == product), None)
    return exact or next((i for i in ids if i.vendor == vendor and i.product is None), None)


def parse_uhubctl(output: str) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """Hubs with per-port power switching ({location: vid:pid}) and the ports switched off."""
    hubs: dict[str, str] = {}
    off: list[tuple[str, str]] = []
    current: str | None = None
    for line in output.splitlines():
        m = re.match(r"Current status for hub (\S+) \[([0-9a-f]{4}:[0-9a-f]{4})[^\]]*\]", line)
        if m:
            current = m.group(1) if "ppps" in line else None
            if current:
                hubs[current] = m.group(2)
            continue
        m = re.match(r"\s+Port (\d+): \w+ off\b", line)
        if m and current:
            off.append((current, m.group(1)))
    return hubs, off


def detect(
    by_id_dir: Path = Path("/dev/serial/by-id"),
    sys_root: Path = Path("/sys"),
    uhubctl_output: str | None = None,
    usb_ids: list[UsbId] | None = None,
) -> Detection:
    """``usb_ids``: what to recognize; by default every installed driver's."""
    det = Detection()
    if hostos.WINDOWS:
        det.notes.append(
            "detecting boards reads Linux's /dev/serial/by-id and sysfs: on Windows, give a "
            "station's ports by hand (COM5, or usb:<serial number>)"
        )
        return det
    ids = _installed_usb_ids() if usb_ids is None else usb_ids
    if uhubctl_output is None:
        uhubctl_output = _run_uhubctl()
    if uhubctl_output is None:
        det.notes.append("uhubctl not found: no power switching (apt install uhubctl)")
    else:
        det.switchable_hubs, off = parse_uhubctl(uhubctl_output)
        # USB 3 halves (bus 2) of a hub carry no USB 2 serial devices; only report USB 2 ports.
        det.ports_off = [(h, p) for h, p in off if not h.startswith("2-")]
    # Ports switched off through sysfs (how HIL Lab keeps a port off; readable by anyone, so
    # this works without uhubctl or its permissions).
    for f in sorted((sys_root / "bus" / "usb" / "devices").glob("*:1.0/*-port*/disable")):
        hub, _, port = f.parent.name.rpartition("-port")
        if _read(f) == "1" and not hub.startswith("2-") and (hub, port) not in det.ports_off:
            det.ports_off.append((hub, port))
    if not by_id_dir.is_dir():
        det.notes.append(f"{by_id_dir} doesn't exist: no USB serial ports found")
        return det
    for link in sorted(by_id_dir.iterdir()):
        tty = Path(os.path.realpath(link)).name
        dev = sys_root / "class" / "tty" / tty / "device"
        usb = _usb_device_dir(Path(os.path.realpath(dev))) if dev.exists() else None
        if usb is None:
            continue
        vendor = _read(usb / "idVendor") or ""
        product_id = _read(usb / "idProduct") or ""
        known = recognize(vendor, product_id, ids)
        det.ports.append(
            DetectedPort(
                by_id=str(link),
                vendor=vendor,
                product=_read(usb / "product") or "",
                serial=_read(usb / "serial"),
                usb_path=usb.name,
                family=known.family if known else None,
                product_id=product_id,
                driver=known.driver if known else None,
            )
        )
    for p in det.ports:
        if p.hub in det.switchable_hubs:
            disable = (
                sys_root
                / "bus"
                / "usb"
                / "devices"
                / f"{p.hub}:1.0"
                / f"{p.hub}-port{p.hub_port}"
                / "disable"
            )
            if disable.exists() and not os.access(disable, os.W_OK):
                det.unwritable_disable[p.hub] = det.switchable_hubs[p.hub]
    return det


def _run_uhubctl() -> str | None:
    from hillab.station.drivers.uhubctl import uhubctl_path

    exe = uhubctl_path()
    if exe is None:
        return None
    try:
        return subprocess.run([exe], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None


def board_family(board: str) -> str:
    name = board.split("/")[0]
    if name.startswith("nrf"):
        return "nrf"
    if name.startswith("esp32"):
        return "esp32"
    return "other"


def esp_chip(board: str) -> str:
    m = re.match(r"(esp32(?:c2|c3|c5|c6|h2|p4|s2|s3)?)", board.split("/")[0])
    return m.group(1) if m else "esp32"


def udev_rule(hubs: dict[str, str], usb_ids: list[UsbId] | None = None) -> str:
    """The rule that lets the ``dialout`` group switch the hubs' ports (Linux re-powers a port
    switched off by uhubctl unless its sysfs ``disable`` file is written too), and open the
    USB devices installed drivers name by product (``usb_ids``, by default every installed
    driver's). An entry for any of a vendor's products gets no rule: that would open too much."""
    ids = _installed_usb_ids() if usb_ids is None else usb_ids
    vids = sorted({v.split(":")[0] for v in hubs.values()})
    pids = "|".join(sorted({v.split(":")[1] for v in hubs.values()}))
    lines = ["# /etc/udev/rules.d/52-hillab-uhubctl.rules"]
    for vid in vids:
        lines.append(
            f'SUBSYSTEM=="usb", DRIVER=="usb", ATTR{{idVendor}}=="{vid}", ATTR{{idProduct}}=="{pids}", MODE="0664", GROUP="dialout"'
        )
        lines.append(
            f'SUBSYSTEM=="usb", DRIVER=="hub", ATTRS{{idVendor}}=="{vid}", ATTRS{{idProduct}}=="{pids}", '
            'RUN+="/bin/sh -c \\"chown -f root:dialout $sys$devpath/*-port*/disable; chmod -f 660 $sys$devpath/*-port*/disable\\""'
        )
    devices: dict[tuple[str, str], list[str]] = {}
    for i in ids:
        if i.product is not None:
            devices.setdefault((i.vendor, i.product), []).append(i.driver)
    for (vid, pid), by in sorted(devices.items()):
        lines.append(f"# for {', '.join(dict.fromkeys(by))}")  # udev has no trailing comments
        lines.append(
            f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="{vid}", ATTR{{idProduct}}=="{pid}", MODE="0660", GROUP="dialout"'
        )
    return "\n".join(lines)
