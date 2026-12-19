"""Fake drivers: a scriptable board for HIL Lab's own tests and for driver authors.

A fake board's state lives in a JSON file so that every process touching it (the CLI, the
daemon, a test attempt's subprocess, the test itself) sees the same board. Inventory example::

    devices:
      - target: nrf52840dk/nrf52840
        flash:   { driver: fake, board: nrf-a }
        console: { driver: fake, board: nrf-a }
        power:   { driver: fake, board: nrf-a }

State dir: the ``state_dir`` setting, else ``$HILLAB_FAKE_DIR``, else ``<tmp>/hillab-fake``.

State fields (all optional): ``plugged`` (false = unplugged), ``flash_failures`` (fail the next N
flashes), ``console_silent``, ``unplug_after_calls`` (unplug after N driver calls), ``banner``,
``banners`` ({image-name substring: banner}), ``boot_lines``, ``responses`` ({regex: reply}),
``device_id``.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from hillab.station.drivers.base import (
    ActionLog,
    Console,
    DeviceGone,
    DriverError,
    FlashImage,
)
from hillab.util import hostos

DEFAULT_BANNER = "*** Booting Zephyr OS build fake ***"


def state_dir(setting: str | None = None) -> Path:
    if setting:
        return Path(setting)
    env = os.environ.get("HILLAB_FAKE_DIR")
    return Path(env) if env else Path(tempfile.gettempdir()) / "hillab-fake"


T = TypeVar("T")


def _shared(op: Callable[[], T]) -> T:
    """``op`` on the state file, retried for a moment on Windows: there a file being read
    can't be replaced, nor read while it is (a sharing violation, ``PermissionError``), and
    ``read()`` takes no lock."""
    deadline = time.monotonic() + 2.0
    while True:
        try:
            return op()
        except PermissionError:
            if not hostos.WINDOWS or time.monotonic() > deadline:
                raise
            time.sleep(0.005)


class FakeBoard:
    """Read-modify-write access to one fake board's JSON state, safe across processes."""

    def __init__(self, name: str, directory: str | Path | None = None):
        self.name = name
        self.dir = state_dir(str(directory) if directory else None)
        self.path = self.dir / f"{name}.json"

    @contextmanager
    def _locked(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with (self.dir / f"{self.name}.lock").open("w", encoding="utf-8") as lf:
            hostos.lock(lf.fileno())
            try:
                yield
            finally:
                hostos.unlock(lf.fileno())

    def _write(self, state: dict[str, Any]) -> None:
        """Replace the state file atomically: ``read()`` takes no lock, and a file truncated
        mid-write read as ``{}`` (a board with no state, the CI failure this fixed)."""
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        _shared(lambda: os.replace(tmp, self.path))

    def read(self) -> dict[str, Any]:
        try:
            return json.loads(_shared(lambda: self.path.read_text(encoding="utf-8")))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def update(self, **changes: Any) -> dict[str, Any]:
        with self._locked():
            state = self.read()
            state.update(changes)
            self._write(state)
            return state

    def reset(self, **initial: Any) -> None:
        with self._locked():
            self._write(initial)

    def call(self, what: str) -> dict[str, Any]:
        """Count a driver call, apply ``unplug_after_calls``; return the state."""
        with self._locked():
            state = self.read()
            state["calls"] = state.get("calls", 0) + 1
            state.setdefault("log", []).append(what)
            limit = state.get("unplug_after_calls")
            if limit is not None and state["calls"] > int(limit):
                state["plugged"] = False
            self._write(state)
            return state

    def boot(self) -> None:
        with self._locked():
            state = self.read()
            state["boot_count"] = state.get("boot_count", 0) + 1
            self._write(state)


def _plugged(state: dict[str, Any]) -> bool:
    return state.get("plugged", True) is not False


class FakePower:
    name = "fake"
    slot = "power"
    maturity = "proven"

    def __init__(
        self,
        board: str = "fake",
        state_dir: str | None = None,
        actions: ActionLog | None = None,
        **_: Any,
    ):
        self.board = FakeBoard(board, state_dir)
        self.actions = actions or ActionLog()

    def on(self) -> None:
        with self.actions.track(self.name, "on", self.board.name):
            state = self.board.call("power.on")
            self.board.update(powered=True)
            if _plugged(state):
                self.board.boot()

    def off(self) -> None:
        with self.actions.track(self.name, "off", self.board.name):
            self.board.call("power.off")
            self.board.update(powered=False)

    def cycle(self) -> None:
        with self.actions.track(self.name, "cycle", self.board.name):
            state = self.board.call("power.cycle")
            self.board.update(powered=True)
            if _plugged(state):
                self.board.boot()

    def self_check(self) -> list[tuple[bool, str]]:
        return [(True, f"fake power ({self.board.name})")]


class FakeFlash:
    name = "fake"
    slot = "flash"
    maturity = "proven"

    def __init__(
        self,
        board: str = "fake",
        state_dir: str | None = None,
        actions: ActionLog | None = None,
        **_: Any,
    ):
        self.board = FakeBoard(board, state_dir)
        self.actions = actions or ActionLog()

    def _check(self, what: str) -> dict[str, Any]:
        state = self.board.call(what)
        if not _plugged(state):
            raise DeviceGone(f"fake board {self.board.name} is unplugged")
        return state

    def flash(self, image: FlashImage) -> None:
        names = ",".join(sorted(str(p) for p in image.files.values())) or "?"
        with self.actions.track(self.name, "flash", names):
            state = self._check("flash")
            failures = int(state.get("flash_failures", 0))
            if failures > 0:
                self.board.update(flash_failures=failures - 1)
                raise DriverError("fake flash: verify failed", code="flash_failed")
            self.board.update(image=names, artifact=image.artifact)
            if state.get("powered", True):
                self.board.boot()

    def erase(self) -> None:
        with self.actions.track(self.name, "erase", self.board.name):
            self._check("erase")
            self.board.update(image=None)

    def reset(self) -> None:
        with self.actions.track(self.name, "reset", self.board.name):
            self._check("reset")
            self.board.boot()

    def device_id(self) -> str | None:
        state = self._check("device_id")
        return state.get("device_id") or f"fake:{self.board.name}"

    def self_check(self) -> list[tuple[bool, str]]:
        state = self.board.read()
        return [(_plugged(state), f"fake probe ({self.board.name})")]


class FakeConsole(Console):
    name = "fake"
    slot = "console"
    maturity = "proven"
    poll_s = 0.02  # how often the poller looks for boots (a test can slow it)

    def __init__(
        self,
        board: str = "fake",
        state_dir: str | None = None,
        log_path: Path | None = None,
        actions: ActionLog | None = None,
        **_: Any,
    ):
        super().__init__(log_path, actions)
        self.board = FakeBoard(board, state_dir)
        self._thread: threading.Thread | None = None
        self._seen_boot = 0
        self._boot_lock = threading.Lock()

    def _open(self) -> None:
        state = self.board.call("console.open")
        if not _plugged(state):
            raise DeviceGone(f"fake board {self.board.name}: console port missing")
        self._seen_boot = state.get("boot_count", 0)
        self._thread = threading.Thread(
            target=self._poll, daemon=True, name=f"fake:{self.board.name}"
        )
        self._thread.start()

    def _banner(self, state: dict[str, Any]) -> list[str]:
        image = (state.get("image") or "").replace("\\", "/")  # a Windows path: one key
        for key, banner in (state.get("banners") or {}).items():
            if key in image:
                return [banner]
        return [state.get("banner", DEFAULT_BANNER), *state.get("boot_lines", [])]

    def _catch_up(self, state: dict[str, Any]) -> None:
        """Print the banner of a boot not yet seen. Called by the poller and before each send:
        a real UART has a boot's output buffered by the time the test sends its next command,
        so a boot that happened before the send must not arrive after it (it would count as the
        board answering, and a hang would look like a wrong answer)."""
        with self._boot_lock:
            boots = state.get("boot_count", 0)
            if boots <= self._seen_boot:
                return
            self._seen_boot = boots
            if (
                state.get("powered", True)
                and state.get("image")
                and not state.get("console_silent")
            ):
                for line in self._banner(state):
                    self._feed((line + "\n").encode())

    def _poll(self) -> None:
        while not self._closed:
            state = self.board.read()
            if not _plugged(state):
                self._set_gone(DeviceGone(f"fake board {self.board.name}: console port lost"))
                return
            self._catch_up(state)
            time.sleep(self.poll_s)

    def send(self, data: bytes | str) -> None:
        state = self.board.read()
        if _plugged(state):
            self._catch_up(state)
        super().send(data)

    def _write(self, data: bytes) -> None:
        state = self.board.call("console.send")
        if not _plugged(state):
            raise DeviceGone(f"fake board {self.board.name}: console port lost")
        if state.get("console_silent") or not state.get("powered", True):
            return
        text = data.decode(errors="replace")
        for pattern, reply in (state.get("responses") or {}).items():
            if re.search(pattern, text):
                self._feed((reply + "\n").encode())

    def _close(self) -> None:
        if self._thread is not None:
            self._thread.join(timeout=1)

    def self_check(self) -> list[tuple[bool, str]]:
        return [(_plugged(self.board.read()), f"fake console ({self.board.name})")]
