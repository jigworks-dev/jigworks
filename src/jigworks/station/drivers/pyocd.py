"""``pyocd`` flash driver for CMSIS-DAP and other pyOCD-supported probes."""

from __future__ import annotations

import shutil
import sys

from jigworks.placement import Requirement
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

    @staticmethod
    def requires(settings: dict | None = None) -> list[Requirement]:
        return [
            Requirement("access", "probe", "pyocd"),
            Requirement("tool", "pyocd", "pyocd", hint="pip install pyocd"),
        ]

    def requirements(self) -> list[Requirement]:
        return self.requires()

    def self_check(self) -> list[tuple[bool, str]]:
        ok = shutil.which("pyocd") is not None
        checks = [(ok, "pyocd on PATH" if ok else "pyocd missing (pip install 'jigworks[pyocd]')")]
        if not ok or not self.serial:
            return checks
        res = self.exec(["pyocd", "list", "--probes"], 30)
        if self.serial in res.output:
            checks.append((True, f"probe {self.serial} visible to pyocd"))
        else:
            hint = (
                " (on Linux, a udev rule must let you open the probe: see https://jigworks-dev.github.io/jigworks/bench-guide/#cmsis-dap-probes-pyocd-nxp-mcu-link-daplink)"
                if sys.platform.startswith("linux")
                else ""
            )
            checks.append((False, f"probe {self.serial} not visible to pyocd{hint}"))
        if self.target:
            res = self.exec(["pyocd", "list", "--targets"], 30)
            known = any(line.split()[:1] == [self.target] for line in res.output.splitlines())
            checks.append(
                (known, f"pyocd target {self.target}")
                if known
                else (
                    False,
                    f"pyocd doesn't know target {self.target} (pyocd pack install {self.target})",
                )
            )
        return checks
