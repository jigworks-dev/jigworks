"""``esptool`` flash driver for ESP32 boards."""

from __future__ import annotations

import re
import shutil
import sys

from jigworks.station.drivers._flashcommon import ToolFlash
from jigworks.station.drivers.base import (
    ActionLog,
    DeviceGone,
    DriverError,
    Exec,
    FlashImage,
    default_exec,
)
from jigworks.util.tools import which


def esptool_argv() -> list[str]:
    for exe in ("esptool", "esptool.py"):
        found = which(exe)
        if found:
            return [found]
    return [sys.executable, "-m", "esptool"]


class EsptoolFlash(ToolFlash):
    name = "esptool"

    def __init__(
        self,
        port: str,
        chip: str = "auto",
        baud: int = 921600,
        offset: str = "0x0",
        actions: ActionLog | None = None,
        exec_: Exec = default_exec,
        **_: object,
    ):
        super().__init__(actions, exec_)
        self.port = port
        self.chip = chip
        self.baud = int(baud)
        self.offset = str(offset)
        # The node sets "no_reset" when the console shares this port; it then resets the chip
        # through the console so the boot output isn't lost while the port changes hands.
        self.after = "hard_reset"

    def _base(self) -> list[str]:
        from jigworks.station import ports

        device = self.port  # a path or URL goes to esptool as-is (it reports a missing port)
        if ports.is_usb(self.port):
            device = ports.resolve(self.port) or ""
            if not device:
                raise DeviceGone(f"serial port {self.port} does not exist")
        return [*esptool_argv(), "--chip", self.chip, "--port", device]

    def flash(self, image: FlashImage) -> None:
        binary = image.pick("zephyr.bin", ".bin")
        if binary is None:
            raise DriverError("no .bin file to flash", code="flash_failed")
        argv = [
            *self._base(),
            "--baud",
            str(self.baud),
            "--after",
            self.after,
            "write_flash",
            self.offset,
            str(binary),
        ]
        self.run("flash", argv, "flash_failed")

    def erase(self) -> None:
        self.run("erase", [*self._base(), "erase_flash"], "erase_failed")

    def reset(self) -> None:
        self.run(
            "reset",
            [*self._base(), "--after", "hard_reset", "read_mac"],
            "reset_failed",
            timeout=30,
        )

    def device_id(self) -> str | None:
        try:
            out = self.run("device_id", [*self._base(), "read_mac"], "device_id_failed", timeout=30)
        except DriverError:
            return None
        m = re.search(r"MAC:\s*([0-9a-fA-F:]{17})", out)
        return f"efuse_mac:{m.group(1).lower()}" if m else None

    def self_check(self) -> list[tuple[bool, str]]:

        ok_tool = bool(shutil.which("esptool") or shutil.which("esptool.py"))
        if not ok_tool:
            import importlib.util

            ok_tool = importlib.util.find_spec("esptool") is not None
        return [
            (
                ok_tool,
                "esptool available"
                if ok_tool
                else "esptool missing (pip install 'jigworks[esptool]')",
            ),
            (_present(self.port), f"port {self.port}"),
        ]


def _present(spec: str) -> bool:
    from jigworks.station import ports

    return ports.present(spec)
