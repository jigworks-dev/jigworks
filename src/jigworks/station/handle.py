"""The ``Station`` handle a test receives: nodes by role, each with typed drivers.

Local mode (POC) calls drivers in-process; the remote agent (Phase 2a) will implement the same
interface over HTTP.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jigworks.station.drivers import make_console, make_flash, make_power
from jigworks.station.drivers.base import ActionLog, Console, DriverError, FlashImage
from jigworks.station.inventory import Device, Station


class Node:
    """One device (or simulated instance) addressed by role."""

    def __init__(
        self,
        role: str,
        target: str | None,
        labels: dict[str, str],
        power: Any,
        flash_driver: Any,
        console: Console | None,
        actions: ActionLog,
    ):
        self.role = role
        self.target = target
        self.labels = labels
        self.power = power
        self._flash = flash_driver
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

    def flash(self, image: FlashImage) -> None:
        if self._console is not None and self._console.is_open:
            self._console.mark()  # expect() after flashing only sees new output
        self._flash.flash(image)

    def erase(self) -> None:
        self._flash.erase()

    def reset(self) -> None:
        if self._console is not None and self._console.is_open:
            self._console.mark()
        self._flash.reset()

    @property
    def dut_id(self) -> str | None:
        if self._dut_id is None:
            try:
                self._dut_id = self._flash.device_id()
            except DriverError:
                return None
        return self._dut_id

    def close(self) -> None:
        if self._console is not None:
            self._console.close()

    def self_check(self) -> list[tuple[str, bool, str]]:
        out = []
        for cap, drv in (("power", self.power), ("flash", self._flash), ("console", self._console)):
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

    def close(self) -> None:
        for n in self.nodes.values():
            n.close()


def open_station(
    station: Station,
    attachments: Path | None = None,
    actions: ActionLog | None = None,
    roles: dict[str, Device] | None = None,
    open_consoles: bool = True,
) -> StationHandle:
    """Build a handle with drivers for every device on ``station`` (or the chosen ``roles``)."""
    actions = actions or ActionLog(path=attachments / "driver-actions.log" if attachments else None)
    nodes: dict[str, Node] = {}
    for role, device in (roles or {d.role: d for d in station.devices}).items():
        log = attachments / f"console-{role}.log" if attachments else None
        nodes[role] = Node(
            role=role,
            target=device.target,
            labels=station.device_labels(device),
            power=make_power(device.power, device, actions),
            flash_driver=make_flash(device.flash, device, actions),
            console=make_console(device.console, device, actions, log),
            actions=actions,
        )
    handle = StationHandle(
        id=station.qualified_id,
        nodes=nodes,
        actions=actions,
        station=station,
        attachments=attachments,
    )
    if open_consoles:
        # Consoles open before anything else so boot output after power-on or flash is captured.
        try:
            for n in nodes.values():
                if n.has_console:
                    n.console.open()
        except Exception:
            handle.close()
            raise
    return handle
