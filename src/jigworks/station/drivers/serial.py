"""``serial`` console driver (pyserial)."""

from __future__ import annotations

import contextlib
import os
import threading
from pathlib import Path
from typing import Any

from jigworks.station.drivers.base import ActionLog, Console, DeviceGone, DriverError


class SerialConsole(Console):
    name = "serial"

    def __init__(
        self,
        port: str,
        baud: int = 115200,
        log_path: Path | None = None,
        actions: ActionLog | None = None,
        **settings: Any,
    ):
        super().__init__(log_path, actions)
        self.port = port
        self.baud = int(baud)
        self.settings = settings
        self._serial: Any = None
        self._thread: threading.Thread | None = None

    def _open(self) -> None:
        import serial  # pyserial

        if not self.port.startswith(("socket://", "rfc2217://", "loop://")) and not os.path.exists(
            self.port
        ):
            raise DeviceGone(f"serial port {self.port} does not exist")
        try:
            self._serial = serial.serial_for_url(self.port, baudrate=self.baud, timeout=0.1)
        except serial.SerialException as e:
            if not os.path.exists(self.port):
                raise DeviceGone(f"serial port {self.port} disappeared: {e}") from e
            raise DriverError(f"cannot open {self.port}: {e}", code="console_open_failed") from e
        self._thread = threading.Thread(
            target=self._reader, name=f"serial:{self.port}", daemon=True
        )
        self._thread.start()

    def _reader(self) -> None:
        import serial

        while not self._closed:
            try:
                data = self._serial.read(4096)
            except (serial.SerialException, OSError, TypeError) as e:
                if self._closed:
                    return
                self._set_gone(DeviceGone(f"serial port {self.port} lost: {e}"))
                return
            if data:
                self._feed(data)

    def _write(self, data: bytes) -> None:
        import serial

        try:
            # No flush(): tcdrain() blocks until the far end reads, which can deadlock on PTYs.
            self._serial.write(data)
        except (serial.SerialException, OSError) as e:
            err = DeviceGone(f"serial port {self.port} lost: {e}")
            self._set_gone(err)
            raise err from e

    def _close(self) -> None:
        if self._serial is not None:
            with contextlib.suppress(Exception):
                self._serial.close()
        if self._thread is not None:
            self._thread.join(timeout=1)

    def self_check(self) -> list[tuple[bool, str]]:
        if self.port.startswith(("socket://", "rfc2217://", "loop://")):
            return [(True, f"console {self.port} (network)")]
        if not os.path.exists(self.port):
            return [(False, f"console port {self.port} does not exist")]
        if not os.access(self.port, os.R_OK | os.W_OK):
            return [
                (False, f"no read/write access to {self.port} (add yourself to the dialout group)")
            ]
        return [(True, f"console port {self.port}")]
