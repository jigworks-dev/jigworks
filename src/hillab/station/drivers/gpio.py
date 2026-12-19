"""``gpio`` drivers: bench-host lines wired to the board (D21).

Inventory, on a device::

    gpio:
      driver: gpiod                 # libgpiod v2 (Linux); `fake` in the fake lab
      chip: gpiochip0               # or /dev/gpiochip0
      lines:
        button: { line: 17, direction: out }              # drives a DUT input
        led:    { line: 27, direction: in, bias: pull_down }  # reads a DUT output
        nreset: { line: 22, direction: out, active_low: true, initial: 0 }
        press:  { line: 23, direction: out, active_low: true, drive: open_drain }  # pulls low only

Tests address lines by name::

    t0 = t.dut.gpio.set("button", 1)               # when the line changed
    t1 = t.dut.gpio.wait_edge("led", "rising", timeout="100ms")
    t.measure("response", t1 - t0)

``set`` and ``wait_edge`` return times on the bench host's monotonic clock (``set``: just before
the line was driven; ``wait_edge``: the kernel's timestamp of the edge), so their differences measure the board, not the network, when
the station is behind an agent (D20). Don't compare them with ``t.clock()``.

``wait_edge`` returns the first matching edge after the later of the last ``set`` on this gpio
and the last edge it returned for that line (``after=`` overrides), so a response that comes
before the call is still seen, and waiting again returns the next edge. A missing edge raises
``EdgeTimeout`` (``edge_timeout``, the code's fault, like an ``expect`` timeout).
"""

from __future__ import annotations

import contextlib
import queue
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hillab.placement import Requirement
from hillab.station.drivers.base import ActionLog, DriverError
from hillab.util.timefmt import parse_duration

EDGES = ("rising", "falling", "both")
HISTORY_S = 60.0  # edges kept for wait_edge


class EdgeTimeout(DriverError):
    def __init__(self, line: str, edge: str, timeout: float):
        super().__init__(f"no {edge} edge on {line} within {timeout:g}s", code="edge_timeout")


@dataclass
class LineSpec:
    name: str
    line: int
    direction: str  # "in" | "out"
    active_low: bool = False
    bias: str | None = None  # pull_up | pull_down | disabled
    initial: int = 0
    drive: str | None = None  # outputs: push_pull (default) | open_drain | open_source

    @classmethod
    def parse(cls, name: str, raw: Any) -> LineSpec:
        if not isinstance(raw, dict) or "line" not in raw or "direction" not in raw:
            raise DriverError(
                f"gpio line {name!r}: expected {{line: <offset>, direction: in|out}}",
                code="bad_config",
            )
        direction = str(raw["direction"])
        if direction not in ("in", "out"):
            raise DriverError(f"gpio line {name!r}: direction is in or out", code="bad_config")
        bias = raw.get("bias")
        if bias is not None and bias not in ("pull_up", "pull_down", "disabled"):
            raise DriverError(
                f"gpio line {name!r}: bias is pull_up, pull_down or disabled", code="bad_config"
            )
        drive = raw.get("drive")
        if drive is not None and (
            drive not in ("push_pull", "open_drain", "open_source") or direction != "out"
        ):
            raise DriverError(
                f"gpio line {name!r}: drive is push_pull, open_drain or open_source, on outputs",
                code="bad_config",
            )
        return cls(
            name,
            int(raw["line"]),
            direction,
            bool(raw.get("active_low", False)),
            bias,
            int(bool(raw.get("initial", 0))),
            drive,
        )


class _Edges:
    """Edge events by line, and the wait/cursor rules both drivers share."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._events: list[tuple[float, str, str]] = []  # (time, line, "rising"|"falling")
        self._cursor: dict[str, float] = {}
        self._last_set = float("-inf")

    def add(self, at: float, line: str, kind: str) -> None:
        with self._cond:
            # a line's edges keep distinct times: Windows' monotonic clock ticks every ~16 ms,
            # and waiting "after" an edge must still find the next one stamped in that tick
            last = next((e[0] for e in reversed(self._events) if e[1] == line), None)
            if last is not None and at <= last:
                at = last + 1e-6
            self._events.append((at, line, kind))
            horizon = time.monotonic() - HISTORY_S
            if self._events and self._events[0][0] < horizon:
                self._events = [e for e in self._events if e[0] >= horizon]
            self._cond.notify_all()

    def did_set(self, at: float) -> None:
        with self._cond:
            self._last_set = at

    def find(self, line: str, edge: str, after: float) -> float | None:
        for at, ln, kind in self._events:
            if ln == line and at > after and (edge == "both" or kind == edge):
                return at
        return None

    def default_after(self, line: str, started: float) -> float:
        last = max(self._last_set, self._cursor.get(line, float("-inf")))
        return last if last != float("-inf") else started

    def returned(self, line: str, at: float) -> None:
        self._cursor[line] = at


class _Gpio:
    """Shared by the drivers: line lookup, action logging, the wait_edge loop."""

    name = "gpio"

    def __init__(self, lines: dict[str, Any], actions: ActionLog | None):
        if not lines:
            raise DriverError("gpio needs at least one entry under 'lines'", code="bad_config")
        self.lines = {n: LineSpec.parse(n, v) for n, v in lines.items()}
        self.actions = actions or ActionLog()
        self.edges = _Edges()

    def _line(self, name: str, direction: str | None = None) -> LineSpec:
        try:
            spec = self.lines[name]
        except KeyError:
            raise DriverError(
                f"no gpio line {name!r}; lines: {', '.join(self.lines)}", code="bad_config"
            ) from None
        if direction and spec.direction != direction:
            what = "set" if direction == "out" else "wait for edges on"
            raise DriverError(
                f"gpio line {name!r} is an {spec.direction}put; can't {what} it",
                code="bad_config",
            )
        return spec

    # the driver-specific parts
    def _write(self, spec: LineSpec, value: int) -> None:
        raise NotImplementedError

    def _read(self, spec: LineSpec) -> int:
        raise NotImplementedError

    def _pump(self, timeout: float) -> None:
        """Move edge events into ``self.edges``, waiting up to ``timeout`` for one."""
        with self.edges._cond:
            self.edges._cond.wait(timeout)

    # the API
    def set(self, name: str, value: int | bool) -> float:
        spec = self._line(name, "out")
        with self.actions.track(self.name, "set", f"{name}={int(bool(value))}"):
            # stamped before the write: a board that answers within the syscall (an nRF's
            # interrupt takes ~10 us) still answers after it
            at = time.monotonic()
            self._write(spec, int(bool(value)))
        self.edges.did_set(at)
        return at

    def get(self, name: str) -> int:
        spec = self._line(name)
        with self.actions.track(self.name, "get", name):
            return self._read(spec)

    def wait_edge(
        self,
        name: str,
        edge: str = "both",
        timeout: str | float = 1.0,
        after: float | None = None,
    ) -> float:
        if edge not in EDGES:
            raise DriverError(f"edge is one of {', '.join(EDGES)}", code="bad_config")
        self._line(name, "in")
        seconds = parse_duration(timeout)
        started = time.monotonic()
        since = after if after is not None else self.edges.default_after(name, started)
        deadline = started + seconds
        with self.actions.track(self.name, "wait_edge", f"{name} {edge}"):
            while True:
                self._pump(0)
                at = self.edges.find(name, edge, since)
                if at is not None:
                    self.edges.returned(name, at)
                    return at
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise EdgeTimeout(name, edge, seconds)
                self._pump(min(remaining, 0.2))

    def close(self) -> None:
        pass

    def self_check(self) -> list[tuple[bool, str]]:
        return [(True, f"{len(self.lines)} gpio lines")]


class GpiodGpio(_Gpio):
    """libgpiod v2 (``pip install gpiod``; the kernel's GPIO character device)."""

    name = "gpiod"
    slot = "gpio"
    maturity = "proven"

    def __init__(
        self,
        lines: dict[str, Any],
        chip: str = "gpiochip0",
        actions: ActionLog | None = None,
    ):
        super().__init__(lines, actions)
        self.chip = chip if chip.startswith("/") else f"/dev/{chip}"
        self._req: Any = None
        self._by_offset = {s.line: s for s in self.lines.values()}

    @staticmethod
    def _gpiod() -> Any:
        try:
            import gpiod  # pyright: ignore[reportMissingImports]
        except ImportError as e:
            from hillab.util.install import extra_hint

            raise DriverError(
                f"the gpiod driver needs libgpiod v2's Python bindings: it {extra_hint('hardware')}",
                code="tool_missing",
            ) from e
        return gpiod

    def _request(self) -> Any:
        if self._req is not None:
            return self._req
        gpiod = self._gpiod()
        from gpiod.line import (  # pyright: ignore[reportMissingImports]
            Bias,
            Direction,
            Drive,
            Edge,
            Value,
        )

        config = {}
        for s in self.lines.values():
            if s.direction == "out":
                config[s.line] = gpiod.LineSettings(
                    direction=Direction.OUTPUT,
                    active_low=s.active_low,
                    output_value=Value.ACTIVE if s.initial else Value.INACTIVE,
                    drive={
                        None: Drive.PUSH_PULL,
                        "push_pull": Drive.PUSH_PULL,
                        "open_drain": Drive.OPEN_DRAIN,
                        "open_source": Drive.OPEN_SOURCE,
                    }[s.drive],
                )
            else:
                config[s.line] = gpiod.LineSettings(
                    direction=Direction.INPUT,
                    active_low=s.active_low,
                    edge_detection=Edge.BOTH,
                    bias={
                        None: Bias.AS_IS,
                        "pull_up": Bias.PULL_UP,
                        "pull_down": Bias.PULL_DOWN,
                        "disabled": Bias.DISABLED,
                    }[s.bias],
                )
        try:
            self._req = gpiod.request_lines(self.chip, consumer="hillab", config=config)
        except (OSError, ValueError) as e:
            raise DriverError(f"gpio {self.chip}: {e}", code="gpio_failed") from e
        return self._req

    def _write(self, spec: LineSpec, value: int) -> None:
        from gpiod.line import Value  # pyright: ignore[reportMissingImports]

        try:
            self._request().set_value(spec.line, Value.ACTIVE if value else Value.INACTIVE)
        except OSError as e:
            raise DriverError(f"gpio {spec.name}: {e}", code="gpio_failed") from e

    def _read(self, spec: LineSpec) -> int:
        from gpiod.line import Value  # pyright: ignore[reportMissingImports]

        try:
            return 1 if self._request().get_value(spec.line) == Value.ACTIVE else 0
        except OSError as e:
            raise DriverError(f"gpio {spec.name}: {e}", code="gpio_failed") from e

    def _pump(self, timeout: float) -> None:
        req = self._request()
        try:
            if not req.wait_edge_events(timeout):
                return
            events = req.read_edge_events()
        except OSError as e:
            raise DriverError(f"gpio {self.chip}: {e}", code="gpio_failed") from e
        for ev in events:
            spec = self._by_offset.get(ev.line_offset)
            if spec is None:
                continue
            rising = ev.event_type == ev.Type.RISING_EDGE
            # CLOCK_MONOTONIC, the clock behind time.monotonic() on Linux
            self.edges.add(ev.timestamp_ns / 1e9, spec.name, "rising" if rising else "falling")

    def close(self) -> None:
        if self._req is not None:
            with contextlib.suppress(OSError):
                self._req.release()  # outputs go back to the kernel's default
            self._req = None

    @staticmethod
    def requires(settings: dict | None = None) -> list[Requirement]:
        return [Requirement("access", "gpio", "gpiod")]

    def requirements(self) -> list[Requirement]:
        return self.requires()

    def self_check(self) -> list[tuple[bool, str]]:
        if not Path(self.chip).exists():
            return [(False, f"gpio chip {self.chip} not found")]
        try:
            self._request()
        except DriverError as e:
            return [(False, str(e))]
        finally:
            self.close()
        return [(True, f"gpio {self.chip}: {len(self.lines)} lines requested")]


class FakeGpio(_Gpio):
    """Simulated lines for the fake lab. ``echo: {button: led}`` makes the "firmware" copy an
    output to an input after ``echo_delay`` (default 2 ms)."""

    name = "fake"
    slot = "gpio"
    maturity = "proven"

    def __init__(
        self,
        lines: dict[str, Any],
        echo: dict[str, str] | None = None,
        echo_delay: str | float = "2ms",
        actions: ActionLog | None = None,
        **_: object,
    ):
        super().__init__(lines, actions)
        self.values = {n: s.initial if s.direction == "out" else 0 for n, s in self.lines.items()}
        self.echo = dict(echo or {})
        self.echo_delay = parse_duration(echo_delay)
        for src, dst in self.echo.items():
            self._line(src, "out")
            self._line(dst, "in")
        # One thread answers every write, in order: a timer per write could fire out of order
        # on a loaded machine (a release echoed before its press), which no firmware does.
        self._echoes: queue.Queue[tuple[float, str, int]] = queue.Queue()
        self._echo_thread: threading.Thread | None = None

    def _write(self, spec: LineSpec, value: int) -> None:
        self.values[spec.name] = value
        dst = self.echo.get(spec.name)
        if dst is not None:
            self._echoes.put((time.monotonic() + self.echo_delay, dst, value))
            if self._echo_thread is None:
                self._echo_thread = threading.Thread(
                    target=self._echo_loop, daemon=True, name="fake-gpio-echo"
                )
                self._echo_thread.start()

    def _echo_loop(self) -> None:
        while True:
            due, dst, value = self._echoes.get()
            time.sleep(max(0.0, due - time.monotonic()))
            self.drive(dst, value)

    def _read(self, spec: LineSpec) -> int:
        return self.values[spec.name]

    def drive(self, name: str, value: int) -> None:
        """The board changes an input line (what the echo does; tests can call it too)."""
        old, self.values[name] = self.values[name], int(bool(value))
        if old != self.values[name]:
            self.edges.add(time.monotonic(), name, "rising" if value else "falling")
