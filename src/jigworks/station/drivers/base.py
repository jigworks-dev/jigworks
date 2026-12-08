"""Driver interfaces, typed errors, the action log and a reusable console engine.

A driver implements one capability with a small, typed interface. Drivers raise
:class:`DriverError` with a stable ``code`` so diagnosers never parse messages.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from jigworks.util.timefmt import iso, parse_duration

# --- errors -------------------------------------------------------------------------------------


class DriverError(Exception):
    """A driver failure. ``code`` is stable and drives diagnoses, e.g. ``flash_failed``."""

    code = "driver_error"

    def __init__(self, message: str, code: str | None = None, detail: str | None = None):
        super().__init__(message)
        if code:
            self.code = code
        self.detail = detail


class DeviceGone(DriverError):
    """The device, probe or port disappeared (unplugged, USB reset, hub port dead)."""

    code = "device_gone"


class ExpectTimeout(DriverError):
    code = "expect_timeout"

    def __init__(
        self, pattern: str, timeout: float, received_any: bool, tail: str, silent: bool = False
    ):
        self.pattern = pattern
        self.timeout = timeout
        self.received_any = received_any
        self.tail = tail
        # Not a single byte arrived while waiting: a hung firmware, or a target that lost power
        # behind a probe that is still connected. The diagnoser treats that as ambiguous.
        self.silent = silent
        if not received_any:
            what = "no output at all"
        elif silent:
            what = f"console silent while waiting; last output: {tail[-200:]!r}"
        else:
            what = f"last output: {tail[-200:]!r}"
        super().__init__(f"did not see {pattern!r} within {timeout:g}s ({what})")


class NotSupported(DriverError):
    code = "not_supported"


# --- action log ---------------------------------------------------------------------------------


@dataclass
class Action:
    at: str
    driver: str
    action: str
    detail: str = ""
    ok: bool = True
    duration_ms: int = 0

    def line(self) -> str:
        status = "ok" if self.ok else "FAILED"
        detail = f" {self.detail}" if self.detail else ""
        return f"{self.at} {self.driver}.{self.action} {status} ({self.duration_ms}ms){detail}"


@dataclass
class ActionLog:
    """Timestamped record of every driver action; attached to the test record."""

    path: Path | None = None
    entries: list[Action] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, action: Action) -> None:
        with self._lock:
            self.entries.append(action)
            if self.path is not None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a") as f:
                    f.write(action.line() + "\n")

    def track(self, driver: str, action: str, detail: str = "") -> _Tracked:
        return _Tracked(self, driver, action, detail)


class _Tracked:
    def __init__(self, log: ActionLog, driver: str, action: str, detail: str):
        self.log, self.driver, self.action, self.detail = log, driver, action, detail

    def __enter__(self) -> _Tracked:
        self.t0 = time.monotonic()
        self.at = iso()
        return self

    def __exit__(self, exc_type: Any, exc: BaseException | None, tb: Any) -> None:
        detail = self.detail
        if exc is not None:
            detail = f"{detail} -> {exc}".strip()
        self.log.add(
            Action(
                at=self.at,
                driver=self.driver,
                action=self.action,
                detail=detail,
                ok=exc is None,
                duration_ms=int((time.monotonic() - self.t0) * 1000),
            )
        )


# --- subprocess execution (mockable) ------------------------------------------------------------


@dataclass
class ExecResult:
    returncode: int
    output: str


Exec = Callable[[Sequence[str], float], ExecResult]


KILL_GRACE_S = 2.0


def default_exec(argv: Sequence[str], timeout: float) -> ExecResult:
    """Run a tool; on timeout kill its whole process group (``west flash`` runs nrfutil or
    JLinkExe as children).

    A process stuck in an uninterruptible kernel call (``uhubctl`` on a hub whose port keeps
    failing enumeration) can't die until the kernel lets go, which took minutes on the bench.
    Rather than wait for it, it is abandoned after ``KILL_GRACE_S``: a background thread reaps
    it whenever it exits, and the caller gets ``tool_timeout`` now.
    """
    try:
        proc = subprocess.Popen(
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except FileNotFoundError as e:
        raise DriverError(f"{argv[0]} not found on PATH", code="tool_missing") from e
    try:
        out, _ = proc.communicate(timeout=timeout)
    except BaseException as e:
        if not isinstance(e, subprocess.TimeoutExpired):
            # Stopped from outside (the test's timeout, Ctrl-C): the tool is in its own process
            # group, so it would outlive the attempt unless killed here.
            _kill_group(proc)
            raise
        _kill_group(proc)
        msg = f"{shlex.join(argv)} timed out after {timeout:g}s"
        try:
            proc.communicate(timeout=KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            threading.Thread(target=proc.wait, name="reap", daemon=True).start()
            msg += " and didn't exit when killed (stuck in the kernel?); abandoned it"
        raise DriverError(msg, code="tool_timeout") from None
    return ExecResult(proc.returncode, out or "")


def _kill_group(proc: subprocess.Popen[str]) -> None:
    import os
    import signal

    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()


# --- capability interfaces ----------------------------------------------------------------------


@dataclass
class FlashImage:
    """What a flash driver needs: the artifact id, its files and (optionally) the build dir."""

    artifact: str | None
    files: dict[str, Path]
    build_dir: Path | None = None

    def pick(self, *suffixes: str) -> Path | None:
        for suffix in suffixes:
            for rel, p in self.files.items():
                if rel.endswith(suffix):
                    return p
        return None

    @classmethod
    def from_file(cls, path: Path) -> FlashImage:
        return cls(artifact=None, files={path.name: path})


@runtime_checkable
class Power(Protocol):
    def on(self) -> None: ...
    def off(self) -> None: ...
    def cycle(self) -> None: ...


@runtime_checkable
class Flash(Protocol):
    def flash(self, image: FlashImage) -> None: ...
    def erase(self) -> None: ...
    def reset(self) -> None: ...
    def device_id(self) -> str | None: ...


class SelfCheck(Protocol):
    def self_check(self) -> list[tuple[bool, str]]: ...


# --- console engine -----------------------------------------------------------------------------


class Console:
    """Buffered console with ``expect``/``send``. Subclasses feed bytes via :meth:`_feed`.

    Every byte received is written, with a timestamp per line, to the console log.
    """

    name = "console"

    def __init__(self, log_path: Path | None = None, actions: ActionLog | None = None):
        self._buf = ""
        self._pos = 0
        self._cond = threading.Condition()
        self._closed = False
        self._gone: DriverError | None = None
        self._received_any = False
        # Chunks received, and the count when the last command was sent: an expect that times
        # out with nothing received since the command (or since it began) saw total silence.
        self._rx_count = 0
        self._rx_at_send: int | None = None
        self._log_path = log_path
        self._log_file: Any = None
        self._at_line_start = True
        self._opened = False
        self.actions = actions or ActionLog()
        # Listeners for everything received (the remote agent streams consoles with these).
        self._taps: list[Callable[[str, Any], None]] = []
        # (end offset in _buf, time.monotonic() it arrived) per chunk, for matched_at
        self._arrivals: list[tuple[int, float]] = []
        self.matched_at: float | None = None
        # when the last send went out, on matched_at's clock: matched_at - sent_at is the board's
        # response time, also behind an agent (whose playout delays both by the same amount)
        self.sent_at: float | None = None

    @property
    def is_open(self) -> bool:
        return self._opened and not self._closed

    # subclass hooks
    def _open(self) -> None: ...
    def _close(self) -> None: ...
    def _write(self, data: bytes) -> None:
        raise NotSupported("this console is read-only")

    # public API
    def open(self) -> Console:
        if self._log_path is not None and self._log_file is None:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_file = self._log_path.open("a", encoding="utf-8", errors="replace")
        if self._opened:
            return self
        with self.actions.track(self.name, "open"):
            self._open()
        self._opened = True
        return self

    def close(self) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._cond.notify_all()
        try:
            self._close()
        finally:
            if self._log_file is not None:
                self._log_file.close()
                self._log_file = None

    def __enter__(self) -> Console:
        return self.open()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @property
    def output(self) -> str:
        with self._cond:
            return self._buf

    @property
    def received_any(self) -> bool:
        return self._received_any

    def _arrived(self, end: int) -> float | None:
        """When the text up to ``end`` had all arrived (the chunk holding its last character)."""
        import bisect

        i = bisect.bisect_left(self._arrivals, (end, float("-inf")))
        return self._arrivals[i][1] if i < len(self._arrivals) else None

    def subscribe(self, tap: Callable[[str, Any], None]) -> str:
        """Call ``tap("data", text)`` for every chunk from now on, and ``tap("gone", error)`` if
        the device goes away. Returns everything received so far (atomically: no chunk is
        missed or repeated)."""
        with self._cond:
            self._taps.append(tap)
            if self._gone is not None:
                tap("gone", self._gone)
            return self._buf

    def unsubscribe(self, tap: Callable[[str, Any], None]) -> None:
        with self._cond:
            if tap in self._taps:
                self._taps.remove(tap)

    def mark(self) -> None:
        """Ignore output received so far for the next ``expect``."""
        with self._cond:
            self._pos = len(self._buf)

    def expect(self, pattern: str | re.Pattern[str], timeout: str | float = 10) -> re.Match[str]:
        rx = re.compile(pattern) if isinstance(pattern, str) else pattern
        seconds = parse_duration(timeout)
        deadline = time.monotonic() + seconds
        with self.actions.track(self.name, "expect", rx.pattern), self._cond:
            # A fast target can answer before the expect starts: count from the command.
            baseline = self._rx_at_send if self._rx_at_send is not None else self._rx_count
            self._rx_at_send = None
            while True:
                m = rx.search(self._buf, self._pos)
                if m:
                    self._pos = m.end()
                    self.matched_at = self._arrived(m.end())
                    return m
                if self._gone is not None:
                    raise self._gone
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closed:
                    raise ExpectTimeout(
                        rx.pattern,
                        seconds,
                        self._received_any,
                        self._buf[self._pos :],
                        silent=self._rx_count == baseline,
                    )
                self._cond.wait(min(remaining, 0.2))

    def send(self, data: bytes | str) -> None:
        if isinstance(data, str):
            data = data.encode()
        with self.actions.track(self.name, "send", repr(data)[:80]):
            if self._gone is not None:
                raise self._gone  # inside track: the action log shows the device was lost
            with self._cond:
                if self._rx_at_send is None:  # first command since the last expect
                    self._rx_at_send = self._rx_count
            self.sent_at = time.monotonic()
            self._write(data)

    # feeding
    def _feed(self, data: bytes, at: float | None = None) -> None:
        if not data:
            return
        text = data.decode("utf-8", errors="replace")
        with self._cond:
            self._buf += text
            self._received_any = True
            if text.strip():
                # what "silent" counts: the tail of a line already matched ("\r\n" in a chunk
                # of its own) doesn't mean the board is still talking
                self._rx_count += 1
            self._arrivals.append((len(self._buf), time.monotonic() if at is None else at))
            if len(self._buf) > 4_000_000:  # bound memory on chatty consoles
                drop = len(self._buf) - 2_000_000
                self._buf = self._buf[drop:]
                self._pos = max(0, self._pos - drop)
                self._arrivals = [(end - drop, at) for end, at in self._arrivals if end > drop]
            self._cond.notify_all()
            for tap in self._taps:  # under the lock: in order, and none missed by subscribe()
                tap("data", text)
        if self._log_file is not None:
            out = []
            for ch in text:
                if self._at_line_start:
                    out.append(f"[{iso()}] ")
                    self._at_line_start = False
                out.append(ch)
                if ch == "\n":
                    self._at_line_start = True
            self._log_file.write("".join(out))
            self._log_file.flush()

    def _set_gone(self, err: DriverError) -> None:
        with self._cond:
            self._gone = err
            self._cond.notify_all()
            for tap in self._taps:
                tap("gone", err)
