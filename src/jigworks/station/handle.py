"""The ``Station`` handle a test receives: nodes by role, each with typed drivers.

Local mode (POC) calls drivers in-process; the remote agent (Phase 2a) will implement the same
interface over HTTP.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jigworks.station import ports
from jigworks.station.drivers import (
    make_console,
    make_flash,
    make_gpio,
    make_meter,
    make_power,
    meter_role,
)
from jigworks.station.drivers.base import ActionLog, Console, DriverError, FlashImage
from jigworks.station.inventory import Device, Station


class _ConsoleAwarePower:
    """Wraps a power driver so the console survives intentional power cycles.

    On USB-powered boards (ESP32 DevKitC, ...) the USB-serial bridge loses power with the board,
    so its port disappears. The console lets go of the port before power goes off and reattaches
    once the port is back, instead of reporting the board as gone.
    """

    PORT_TIMEOUT_S = 15.0

    def __init__(self, power: Any, node: Node):
        self._power = power
        self._node = node
        self.name = getattr(power, "name", "power")
        self._before: str | None = None  # the console's USB device before power went off (macOS)

    def __getattr__(self, item: str) -> Any:
        return getattr(self._power, item)

    def _console(self) -> Any:
        c = self._node._console
        if c is None or not hasattr(c, "pause") or not ports.is_local(getattr(c, "port", "")):
            return None
        if not getattr(self._power, "powers_console", True):
            return None  # the console's port stays while the board is off: keep reading it
        return c

    def _release(self) -> Any:
        c = self._console()
        self._before = ports.usb_identity(c.port) if c is not None else None
        if c is not None and c.is_open and c._serial is not None:
            c.pause()
            return c
        return None

    def _reattach(self) -> None:
        import time

        c = self._console()
        if c is None or not c.is_open or c._serial is not None:
            return
        deadline = time.monotonic() + self.PORT_TIMEOUT_S
        while time.monotonic() < deadline:
            # on macOS the old device stays listed until the new one replaces it: wait for that
            if ports.present(c.port) and (
                self._before is None or ports.usb_identity(c.port) not in (self._before, None)
            ):
                try:
                    time.sleep(0.3)  # let udev finish with the new port
                    c.resume()
                    return
                except DriverError:
                    pass
            time.sleep(0.2)
        err = _port_not_enumerating(self._power, c.port, "did not come back after power on")
        c._set_gone(err)
        raise err

    def on(self) -> None:
        self._power.on()
        self._reattach()

    def off(self) -> None:
        self._release()
        self._power.off()

    def cycle(self) -> None:
        self._release()
        self._power.cycle()
        self._reattach()


class Node:
    """One device (or simulated instance) addressed by role."""

    # The image this node's topology role runs (set by the runner; None without a build).
    image: FlashImage | None = None

    def __init__(
        self,
        role: str,
        target: str | None,
        labels: dict[str, str],
        power: Any,
        flash_driver: Any,
        console: Console | None,
        actions: ActionLog,
        allow_protection_writes: bool = False,
        gpio: Any = None,
        meter: Any = None,
    ):
        self.role = role
        self._gpio = gpio
        self._meter = meter
        self.allow_protection_writes = allow_protection_writes
        self.target = target
        self.labels = labels
        has_power = power is not None and getattr(power, "name", "none") != "none"
        self.power: Any = _ConsoleAwarePower(power, self) if has_power else power
        self._flash = flash_driver
        from jigworks.station.linux import BOOTLOADER_FLASH

        # a Linux board whose boot starts in U-Boot (station/linux.py); QEMU's doesn't
        self.bootloader = getattr(flash_driver, "name", None) in BOOTLOADER_FLASH
        if hasattr(flash_driver, "bind"):
            flash_driver.bind(self)  # drivers that reach the bootloader through the console
        self._console = console
        self.actions = actions
        self._dut_id: str | None = None

    @property
    def console(self) -> Console:
        if self._console is None:
            raise DriverError(f"node {self.role!r} has no console", code="no_console")
        if not self._console.is_open:  # opened lazily on first use
            self._console.open()
        return self._console

    @property
    def has_console(self) -> bool:
        return self._console is not None

    @property
    def meter(self) -> Any:
        """The meter instrument wired to this device (``station/drivers/meter.py``)."""
        if self._meter is None:
            raise DriverError(f"node {self.role!r} has no meter", code="no_meter")
        return self._meter

    @property
    def gpio(self) -> Any:
        """Bench-host lines wired to this device (``station/drivers/gpio.py``)."""
        if self._gpio is None:
            raise DriverError(f"node {self.role!r} has no gpio", code="no_gpio")
        return self._gpio

    def _shares_port(self) -> bool:
        """True when the flash tool and the console use the same serial port (e.g. ESP32 + esptool)."""

        fp = getattr(self._flash, "port", None)
        cp = getattr(self._console, "port", None)
        if not fp or not cp:
            return False
        return ports.same(fp, cp)

    @contextlib.contextmanager
    def _port_handover(self) -> Iterator[bool]:
        """Lend a shared port to the flash tool, then take it back. Yields whether it was shared."""
        console = self._console
        shared = (
            console is not None
            and console.is_open
            and self._shares_port()
            and hasattr(console, "pause")
        )
        if shared:
            assert console is not None
            console.pause()  # type: ignore[attr-defined]
        try:
            yield shared
        finally:
            if shared:
                assert console is not None
                console.resume()  # type: ignore[attr-defined]

    def flash(self, image: FlashImage) -> None:
        from jigworks.station.guard import guard

        guard(image, allow=self.allow_protection_writes, where=f"node {self.role!r}")
        if self._console is not None and self._console.is_open:
            self._console.mark()  # expect() after flashing only sees new output
        shared = self._console is not None and self._console.is_open and self._shares_port()
        if shared and hasattr(self._flash, "after"):
            self._flash.after = "no_reset"
        with self._port_handover() as handed_over:
            self._flash.flash(image)
        if handed_over and hasattr(self._console, "pulse_reset"):
            self._console.pulse_reset()  # type: ignore[union-attr]

    def erase(self) -> None:
        with self._port_handover():
            self._flash.erase()

    def network_host(self) -> str:
        """The board's address on this host's link to it (Linux boards, decision 0012)."""
        if not hasattr(self._flash, "ssh_host"):
            raise DriverError(
                f"node {self.role!r} has no network link to its board (its flash driver "
                f"{getattr(self._flash, 'name', '?')!r} doesn't give one)",
                code="bad_config",
            )
        try:
            return self._flash.ssh_host()
        except DriverError as e:
            # the booted image's link, not the recovery Linux's (same wait, other step)
            if e.code != "recovery_timeout":
                raise
            raise DriverError(str(e), code="network_setup_failed", detail=e.detail) from e

    def oeqa(
        self, export: Path, suites: list[str], timeout: float, workdir: Path | None = None
    ) -> dict[str, Any]:
        """Yocto's exported runtime tests (``testexport.tar.gz``) against this board, run on
        this host (``station/oetest.py``)."""
        import tempfile

        from jigworks.station.oetest import run_oe_test

        host = self.network_host()
        with self.actions.track("oetest", "run", " ".join(suites)):
            if workdir is not None:
                return run_oe_test(export, host, suites, timeout, workdir).to_wire()
            with tempfile.TemporaryDirectory(prefix="jw-oetest-") as d:
                return run_oe_test(export, host, suites, timeout, Path(d)).to_wire()

    def reset(self) -> None:
        if self._console is not None and self._console.is_open:
            self._console.mark()
            if self._shares_port() and hasattr(self._console, "pulse_reset"):
                self._console.pulse_reset()  # type: ignore[attr-defined]
                return
        self._flash.reset()

    @property
    def dut_id(self) -> str | None:
        if self._dut_id is None:
            try:
                with self._port_handover():
                    self._dut_id = self._flash.device_id()
            except DriverError:
                return None
        return self._dut_id

    def close(self) -> None:
        if self._console is not None:
            self._console.close()
        if self._gpio is not None:
            self._gpio.close()
        if self._meter is not None:
            self._meter.close()

    def self_check(self) -> list[tuple[str, bool, str]]:
        out = []
        for cap, drv in (
            ("power", self.power),
            ("flash", self._flash),
            ("console", self._console),
            ("gpio", self._gpio),
            ("meter", self._meter),
        ):
            if drv is None:
                continue
            check = getattr(drv, "self_check", None)
            if check is None:
                continue
            try:
                for ok, msg in check():
                    out.append((cap, ok, msg))
            except Exception as e:  # a self-check must never crash `lab check`
                out.append((cap, False, f"self-check error: {e}"))
        return out


@dataclass
class StationHandle:
    """What ``t.station`` is. ``dut`` is the node with role ``dut``, or the only node."""

    id: str
    nodes: dict[str, Node]
    actions: ActionLog
    station: Station | None = None
    attachments: Path | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def dut(self) -> Node:
        if "dut" in self.nodes:
            return self.nodes["dut"]
        if len(self.nodes) == 1:
            return next(iter(self.nodes.values()))
        raise KeyError("this station has several nodes and none has role 'dut'; use node(role)")

    def node(self, role: str) -> Node:
        try:
            return self.nodes[role]
        except KeyError:
            raise KeyError(f"no node with role {role!r}; roles: {', '.join(self.nodes)}") from None

    def bind_roles(self, roles: list[str]) -> None:
        """Address the nodes by the test's topology roles. A one-node topology takes the
        station's only device whatever its inventory role (``dut`` usually)."""
        if len(roles) == 1 and len(self.nodes) == 1 and roles[0] not in self.nodes:
            # Re-keyed only: node.role stays the inventory role, which drivers and agents use.
            self.nodes = {roles[0]: next(iter(self.nodes.values()))}

    def close(self) -> None:
        for n in self.nodes.values():
            n.close()


class MultiStationHandle(StationHandle):
    """One node per topology role, each a device on its own leased station (M4)."""

    def __init__(self, parts: dict[str, tuple[StationHandle, str]], actions: ActionLog):
        nodes = {role: h.nodes[dev_role] for role, (h, dev_role) in parts.items()}
        super().__init__(
            id=" + ".join(h.id for h, _ in parts.values()), nodes=nodes, actions=actions
        )
        self.parts = [h for h, _ in parts.values()]

    def close(self) -> None:
        for h in self.parts:
            h.close()


def open_stations(
    stations: dict[str, tuple[Station, Device]],
    attachments: Path | None = None,
) -> StationHandle:
    """Open each role's device on its station and address them by role."""
    actions = ActionLog(path=attachments / "driver-actions.log" if attachments else None)
    parts: dict[str, tuple[StationHandle, str]] = {}
    try:
        for role, (station, device) in stations.items():
            h = open_station(
                station,
                attachments=attachments,
                actions=actions,
                roles={device.role: device},
                log_names={device.role: role},
            )
            parts[role] = (h, device.role)
    except BaseException:
        for h, _ in parts.values():
            h.close()
        raise
    return MultiStationHandle(parts, actions)


def open_station(
    station: Station,
    attachments: Path | None = None,
    actions: ActionLog | None = None,
    roles: dict[str, Device] | None = None,
    open_consoles: bool = True,
    log_names: dict[str, str] | None = None,
) -> StationHandle:
    """Build a handle with drivers for every device on ``station`` (or the chosen ``roles``).
    ``log_names`` names a device's console log after another role (a topology's)."""
    if station.agent is not None:  # served by `jigworks agent` on another host (D20)
        from jigworks.remote.client import open_remote_station

        return open_remote_station(
            station, attachments, actions, roles, open_consoles, log_names=log_names
        )
    actions = actions or ActionLog(path=attachments / "driver-actions.log" if attachments else None)
    nodes: dict[str, Node] = {}
    meters = {
        meter_role(station, inst): make_meter(inst, actions)
        for inst in station.instruments
        if inst.kind == "meter"
    }
    for role, device in (roles or {d.role: d for d in station.devices}).items():
        log_role = (log_names or {}).get(role, role)
        log = attachments / f"console-{log_role}.log" if attachments else None
        nodes[role] = Node(
            role=role,
            target=device.target,
            labels=station.device_labels(device),
            power=make_power(device.power, device, actions),
            flash_driver=make_flash(device.flash, device, actions),
            console=make_console(device.console, device, actions, log),
            actions=actions,
            allow_protection_writes=device.allow_protection_writes,
            gpio=make_gpio(device.gpio, device, actions),
            meter=meters.get(device.role),
        )
    handle = StationHandle(
        id=station.qualified_id,
        nodes=nodes,
        actions=actions,
        station=station,
        attachments=attachments,
    )
    if open_consoles:
        try:
            # A station may have been left powered off (station teardown powers boards off). On
            # USB-powered boards the console port only exists while the board has power, so
            # switch it on and wait for the port before opening the console.
            for n in nodes.values():
                _power_up_for_console(n)
            # Consoles open before anything else so boot output after power-on or flash is captured.
            for n in nodes.values():
                if n.has_console:
                    n.console.open()
        except Exception:
            handle.close()
            raise
    return handle


def _port_not_enumerating(power: Any, port: str, what: str) -> DriverError:
    """The board's port never showed up after power on: switch the port off before failing.

    A device that fails USB enumeration (wedged USB-serial bridge, dead hub port) is retried by
    the kernel indefinitely while the port is powered, and those retries stall every other
    request to the same hub, so other stations' power commands time out too. Seen on the
    reference bench: one bad VL817 port made ``uhubctl on`` for healthy ports take 20-60 s.
    """
    from jigworks.station.drivers.base import DeviceGone

    try:
        power.off()
        state = "the port is now powered off"
    except DriverError as e:
        state = f"powering the port off also failed: {e}"
    return DeviceGone(
        f"console port {port} {what} (USB enumeration failed or nothing attached); {state}",
        code="port_not_enumerating",
    )


def _power_up_for_console(node: Node, timeout: float = 15.0) -> None:
    import time

    if not isinstance(node.power, _ConsoleAwarePower):
        return  # no power control
    node.power._power.on()
    port = getattr(node._console, "port", None)
    if not port or not ports.is_local(port):
        return
    deadline = time.monotonic() + timeout
    while not ports.present(port):
        if time.monotonic() > deadline:
            raise _port_not_enumerating(node.power._power, port, "did not appear after power on")
        time.sleep(0.2)
    time.sleep(0.3)  # let udev finish with the new port


def _check_wiring_by_identity(power: Any, port: str, what: str, before: str) -> tuple[bool, str]:
    """macOS: the device stays listed while its port is off, so the proof is a new device
    (a new IORegistry id) after switching off and on (ports.usb_identity)."""
    import time

    power.off()
    time.sleep(max(1.0, float(getattr(power, "off_time", 0) or 0)))
    power.on()
    deadline = time.monotonic() + 30.0
    while True:
        now = ports.usb_identity(port)
        if now not in (before, None) and ports.present(port):
            time.sleep(0.3)
            return (True, f"{what} switches this board (its USB device was replaced)")
        if time.monotonic() > deadline:
            if now == before:
                return (
                    False,
                    f"{port} is the same USB device after switching {what} off and on: that "
                    "switch powers another board (cables swapped after a move?), or this board "
                    "has another power source",
                )
            return (False, f"{port} did not come back after switching {what} on")
        time.sleep(0.2)


def check_power_wiring(node: Node, timeout: float = 10.0) -> tuple[bool, str] | None:
    """Does this node's power switch power *this* board? Off: its console port must go away;
    on: it must come back. None when it can't be told (no power control, a network console).

    Catches swapped cables after a bench is moved: the hub port still exists, but switches
    another board, and this board's port stays.
    """
    import time

    if not isinstance(node.power, _ConsoleAwarePower):
        return None
    port = getattr(node._console, "port", None)
    if not port or not ports.is_local(port):
        return None
    power = node.power._power
    if not getattr(power, "powers_console", True):
        return None  # the console's port doesn't go away with the board's power
    where = getattr(power, "describe", None)
    what = where() if callable(where) else f"{getattr(power, 'name', 'power')}"
    before = ports.usb_identity(port)
    if before is not None:
        return _check_wiring_by_identity(power, port, str(what), before)
    power.off()
    deadline = time.monotonic() + timeout
    while ports.present(port):
        if time.monotonic() > deadline:
            power.on()
            return (
                False,
                f"{port} is still there after switching off {what}: that switch powers another "
                "board (cables swapped after a move?), or this board has another power source",
            )
        time.sleep(0.2)
    # Stay off as long as a power cycle would: on-board probes (the nRF DK's J-Link) switched
    # back on too soon can boot in the wrong mode and never enumerate.
    time.sleep(float(getattr(power, "off_time", 0) or 0))
    power.on()
    deadline = time.monotonic() + 30.0
    while not ports.present(port):
        if time.monotonic() > deadline:
            return (False, f"{port} did not come back after switching {what} on")
        time.sleep(0.2)
    time.sleep(0.3)
    return (True, f"{what} switches this board (console port went away and came back)")
