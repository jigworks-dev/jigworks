"""``pyocd`` flash driver for CMSIS-DAP and other pyOCD-supported probes."""

from __future__ import annotations

import shutil

from jigworks.station.drivers._flashcommon import ToolFlash
from jigworks.station.drivers.base import ActionLog, DriverError, Exec, FlashImage, default_exec


class PyocdFlash(ToolFlash):
    name = "pyocd"

    def __init__(
        self,
        target: str | None = None,
        serial: str | None = None,
        actions: ActionLog | None = None,
        exec_: Exec = default_exec,
        **_: object,
    ):
        super().__init__(actions, exec_)
        self.target = target
        self.serial = serial

    def _opts(self) -> list[str]:
        opts = []
        if self.serial:
            opts += ["-u", self.serial]
        if self.target:
            opts += ["-t", self.target]
        return opts

    def flash(self, image: FlashImage) -> None:
        f = image.pick(".hex", ".elf", ".bin")
        if f is None:
            raise DriverError("no .hex/.elf/.bin to flash", code="flash_failed")
        self.run("flash", ["pyocd", "flash", *self._opts(), str(f)], "flash_failed")

    def erase(self) -> None:
        self.run("erase", ["pyocd", "erase", "--chip", *self._opts()], "erase_failed")

    def reset(self) -> None:
        self.run("reset", ["pyocd", "reset", *self._opts()], "reset_failed", timeout=30)

    def device_id(self) -> str | None:
        return f"probe:{self.serial}" if self.serial else None

    def self_check(self) -> list[tuple[bool, str]]:
        ok = shutil.which("pyocd") is not None
        return [(ok, "pyocd on PATH" if ok else "pyocd missing (pip install 'jigworks[pyocd]')")]
