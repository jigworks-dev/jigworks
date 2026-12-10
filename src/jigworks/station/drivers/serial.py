"""``serial`` console driver (pyserial)."""

from __future__ import annotations

import contextlib
import os
import threading
from pathlib import Path
from typing import Any

from jigworks.placement import Requirement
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
        self._gen = 0
        self.device: str | None = None  # what self.port resolved to when last opened

    def _open(self) -> None:
        self._connect()

    def _connect(self) -> None:
        import serial  # pyserial

        from jigworks.station import ports

        device = ports.resolve(self.port)
        if device is None:
            raise DeviceGone(f"serial port {self.port} does not exist")
        self.device = device
        try:
            ser = serial.serial_for_url(device, baudrate=self.baud, timeout=0.1, do_not_open=True)
            # Boards like ESP32 DevKitC wire DTR/RTS to reset and boot-mode pins: set them before
            # opening so opening the console doesn't glitch the chip into reset.
            if self.settings.get("dtr") is not None:
                ser.dtr = bool(self.settings["dtr"])
            if self.settings.get("rts") is not None:
                ser.rts = bool(self.settings["rts"])
            ser.open()
            self._serial = ser
        except serial.SerialException as e:
            if not ports.present(self.port):
                raise DeviceGone(f"serial port {self.port} disappeared: {e}") from e
            raise DriverError(f"cannot open {self.port}: {e}", code="console_open_failed") from e
        self._gen += 1
        self._thread = threading.Thread(
            target=self._reader, args=(self._gen,), name=f"serial:{self.port}", daemon=True
        )
        self._thread.start()

    def _reader(self, gen: int) -> None:
        import serial

        ser = self._serial
        while not self._closed and gen == self._gen:
            try:
                # read(4096) would wait out the whole timeout before returning, so a line could
                # arrive up to 100 ms before we stamp it: take the first byte as soon as it's
                # there, then whatever else is waiting.
                data = ser.read(1)
                if data and ser.in_waiting:
                    data += ser.read(ser.in_waiting)
            except (serial.SerialException, OSError, TypeError, AttributeError) as e:
                if self._closed or gen != self._gen:
                    return
                self._set_gone(DeviceGone(f"serial port {self.port} lost: {e}"))
                return
            if data:
                self._feed(data)

    # Sharing the port with a flash tool (ESP32: esptool and the console use one UART) ------------
    def pause(self) -> None:
        """Release the port (keeping the buffer and log) so another program can use it."""
        with self.actions.track(self.name, "pause", self.port):
            self._gen += 1
            if self._serial is not None:
                with contextlib.suppress(Exception):
                    self._serial.close()
            if self._thread is not None:
                self._thread.join(timeout=2)
            self._serial = None

    def resume(self) -> None:
        with self.actions.track(self.name, "resume", self.port):
            self._connect()
            with self._cond:
                self._gone = None  # a port that went away during a handover or power cycle is back

    def pulse_reset(self) -> None:
        """Reset the chip through the DTR/RTS auto-reset circuit, like ``esptool --after hard_reset``."""
        import time

        with self.actions.track(self.name, "reset", "RTS pulse"):
            if self._serial is None:
                raise DriverError("console is not open", code="reset_failed")
            self._serial.dtr = False
            self._serial.rts = True
            time.sleep(0.1)
            self._serial.rts = False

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

    @staticmethod
    def requires(settings: dict | None = None) -> list[Requirement]:
        return [Requirement("access", "serial", "the serial console")]

    def requirements(self) -> list[Requirement]:
        return self.requires()

    def self_check(self) -> list[tuple[bool, str]]:
        import sys

        from jigworks.station import ports

        if ports.is_network(self.port):
            return [(True, f"console {self.port} (network)")]
        try:
            device = ports.resolve(self.port)
        except DriverError as e:
            return [(False, str(e))]
        if device is None:
            return [(False, f"console port {self.port} does not exist")]
        shown = self.port if device == self.port else f"{self.port} ({device})"
        if not os.access(device, os.R_OK | os.W_OK):
            fix = (
                "add yourself to the dialout group"
                if sys.platform.startswith("linux")
                else "check the device's permissions"
            )
            return [(False, f"no read/write access to {shown} ({fix})")]
        return [(True, f"console port {shown}")]
