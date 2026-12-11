"""``fastboot`` flash driver for Linux boards whose U-Boot speaks fastboot over USB (decision 0012,
D38): NXP's i.MX boards, written with NXP's ``uuu``.

To write an image the driver powers the board on, stops U-Boot's autoboot on the console, starts
``fastboot <usb>`` there and runs ``uuu`` on the bench host against the board's USB device:

* the disk image (``.wic``, ``.wic.zst``, ...) goes to the eMMC's user area;
* with ``bootloader: true`` the boot image (``imx-boot``) goes to the eMMC's ``boot0`` and the
  eMMC is set to boot from it, as NXP's ``uuu -b emmc_all`` does. Never by default: a broken
  U-Boot can only be recovered by hand (serial download).

The driver leaves the board at U-Boot's prompt; the boot sequence (``station/linux.py``) then
power-cycles it and checks that the new image boots.
"""

from __future__ import annotations

import contextlib
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from jigworks.placement import Requirement
from jigworks.station.drivers._flashcommon import ToolFlash
from jigworks.station.drivers.base import (
    ActionLog,
    DeviceGone,
    DriverError,
    Exec,
    ExpectTimeout,
    FlashImage,
    default_exec,
)
from jigworks.util.tools import which

DISK_SUFFIXES = (".wic.zst", ".wic.gz", ".wic.bz2", ".wic.xz", ".wic", ".sdcard.zst", ".sdcard")
BOOTLOADER_NAMES = ("imx-boot", "flash.bin")
# uuu's words for "no device came": the fastboot device never appeared on the bench host.
_NO_DEVICE_RX = re.compile(r"(timeout|wait for known usb device|no known usb device)", re.I)
# U-Boot's word for a fastboot gadget that couldn't start (no USB on that controller).
_FASTBOOT_FAILED_RX = re.compile(r"(USB init failed|Failed to initialize board for USB)", re.I)


def uuu_script(disk: Path | None, bootloader: Path | None, mmc: int) -> str:
    """The ``uuu`` command list that writes ``disk`` to the user area and ``bootloader`` to
    ``boot0`` of eMMC ``mmc``, then ends fastboot (U-Boot returns to its prompt)."""
    lines = [
        "uuu_version 1.4.149",
        "FB: ucmd setenv fastboot_dev mmc",
        f"FB: ucmd setenv mmcdev {mmc}",
        f"FB: ucmd setenv emmc_dev {mmc}",
        f"FB: ucmd mmc dev {mmc}",
    ]
    if disk is not None:
        lines.append(f'FB: flash -raw2sparse all "{disk}"')
    if bootloader is not None:
        # u-boot-imx writes "bootloader" at offset 0 of boot0 when emmc_dev is this device; the
        # eMMC then boots from boot0 (partconf <dev> <ack> <boot partition> <access>)
        lines.append(f'FB: flash -scanterm -scanlimited 0x800000 bootloader "{bootloader}"')
        lines.append(f"FB: ucmd mmc partconf {mmc} 0 1 0")
    lines.append("FB: done")
    return "\n".join(lines) + "\n"


class FastbootFlash(ToolFlash):
    name = "fastboot"
    SETTLE_S = 2.0  # how long U-Boot gets to refuse "fastboot" before uuu looks for the device

    def __init__(
        self,
        usb: str | None = None,
        uuu: str = "uuu",
        mmc: int = 0,
        gadget: int = 0,
        bootloader: bool = False,
        timeout: float = 900,
        device_timeout: float = 30,
        actions: ActionLog | None = None,
        exec_: Exec = default_exec,
        **_: object,
    ):
        super().__init__(actions, exec_, timeout=float(timeout))
        self.usb = str(usb) if usb else None  # uuu's USB path (`uuu -lsusb`), to pick the board
        self.uuu = uuu
        self.mmc = int(mmc)
        self.gadget = int(gadget)  # U-Boot's USB controller for fastboot (P2 on the FRDM: 0)
        self.bootloader = bool(bootloader)
        self.device_timeout = float(device_timeout)
        self._node: Any = None

    def bind(self, node: Any) -> None:
        """The node whose console and power this driver drives to reach U-Boot."""
        self._node = node

    # ------------------------------------------------------------------ flash

    def pick(self, image: FlashImage) -> tuple[Path | None, Path | None]:
        disk = image.pick(*DISK_SUFFIXES)
        boot = None
        if self.bootloader:
            boot = next(
                (
                    p
                    for rel, p in image.files.items()
                    if Path(rel).name.startswith(BOOTLOADER_NAMES)
                ),
                None,
            )
            if boot is None:
                raise DriverError(
                    "the station writes the bootloader (bootloader: true) but the image has no "
                    f"{' or '.join(BOOTLOADER_NAMES)}",
                    code="bad_config",
                )
        if disk is None and boot is None:
            raise DriverError(
                f"nothing to write: the image has no disk image ({', '.join(DISK_SUFFIXES)})",
                code="bad_config",
            )
        return disk, boot

    def flash(self, image: FlashImage) -> None:
        disk, boot = self.pick(image)
        self._to_fastboot()
        with tempfile.TemporaryDirectory(prefix="jw-uuu-") as tmp:
            script = Path(tmp) / "uuu.lst"
            script.write_text(uuu_script(disk, boot, self.mmc))
            self._uuu("write", [str(script)])
        self._back_at_prompt()

    def _to_fastboot(self) -> None:
        from jigworks.station.linux import BootFailed, BootSequence

        if self._node is None:
            raise DriverError("the fastboot driver needs its node (bind())", code="bad_config")
        seq = BootSequence(self._node.console, self._node.power)
        try:
            seq.to_bootloader()
        except BootFailed as e:
            raise DriverError(str(e), code=e.code) from e
        console = self._node.console
        console.mark()
        start = len(console.output)
        console.send(f"fastboot {self.gadget}\n")
        # U-Boot prints nothing more while fastboot runs; a gadget that can't start says so and
        # returns to the prompt at once
        _settle(console, self.SETTLE_S)
        out = console.output[start:]
        if _FASTBOOT_FAILED_RX.search(out):
            raise DriverError(
                f"U-Boot couldn't start fastboot on USB controller {self.gadget}",
                code="flash_failed",
                detail=out[-2000:],
            )

    def _back_at_prompt(self) -> None:
        """After ``FB: done`` U-Boot leaves fastboot; wait for its prompt so the console is
        quiet before the boot sequence power-cycles the board."""
        from jigworks.station.linux import UBOOT_PROMPT_RX

        # the write is done either way: the boot sequence checks the result
        with contextlib.suppress(ExpectTimeout):
            self._node.console.expect(re.compile(UBOOT_PROMPT_RX, re.M), timeout=10)

    def _uuu(self, action: str, args: list[str]) -> str:
        argv = [self.uuu, "-t", f"{self.device_timeout:.0f}"]
        if self.usb:
            argv += ["-m", self.usb]
        try:
            return self.run(action, [*argv, *args], code="image_write_failed")
        except DriverError as e:
            if not isinstance(e, DeviceGone) and _NO_DEVICE_RX.search(e.detail or ""):
                where = f" at USB path {self.usb}" if self.usb else ""
                raise DeviceGone(
                    f"the board's fastboot device didn't appear{where} within "
                    f"{self.device_timeout:.0f}s (is its USB OTG port cabled to the bench host?)",
                    detail=e.detail,
                ) from e
            raise

    def erase(self) -> None:
        raise DriverError("fastboot: erase is not supported", code="not_supported")

    def reset(self) -> None:
        if self._node is None or self._node.power is None:
            raise DriverError("fastboot: reset needs the station's power", code="not_supported")
        self._node.power.cycle()

    def device_id(self) -> str | None:
        return None

    # ------------------------------------------------------------------ host checks

    @staticmethod
    def requires(settings: dict | None = None) -> list[Requirement]:
        return [
            Requirement("access", "usb", "fastboot", why="uuu talks to the board over USB"),
            Requirement(
                "tool", "uuu", "fastboot", hint="apt install uuu (and its udev rule: uuu -udev)"
            ),
        ]

    def requirements(self) -> list[Requirement]:
        return self.requires()

    def self_check(self) -> list[tuple[bool, str]]:
        found = which(self.uuu) or shutil.which(self.uuu)
        return [(bool(found), f"uuu: {found or 'not found'}")]


def _settle(console: Any, seconds: float) -> None:
    """Let the console collect output for ``seconds``."""
    with contextlib.suppress(ExpectTimeout):  # expected: nothing matches, it only waits
        console.expect(re.compile(r"(?!)"), timeout=seconds)
