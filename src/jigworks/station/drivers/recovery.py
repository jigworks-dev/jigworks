"""``recovery`` flash driver (decision 0012, amendment 1): a Linux board's eMMC written by a small
recovery Linux that U-Boot starts from the end of the eMMC, for boards whose U-Boot has no USB.

To write an image the driver:

1. stops U-Boot on the station's console (power-cycling the board) and starts the recovery
   Linux: ``mmc read`` of its FIT image from the eMMC's last blocks, then ``bootm``;
2. waits for ``JW-RECOVERY-READY`` on the console (``recovery_timeout`` if it doesn't come);
3. finds the board's USB network interface on the bench host by the board's USB port (``usb``)
   and reaches the board at its fixed IPv6 link-local address (``jw-usbnet``'s MAC);
4. streams the disk image over SSH, decompressed on the board, to the eMMC (``image_write_failed``
   on any error), then reads the ``.bmap``'s mapped ranges back and checks their checksums.

The test image then boots with a power cycle (``station/linux.py``'s boot sequence). Images
are written from the start of the eMMC; one that would reach the recovery Linux's blocks is
refused (``bad_config``).
"""

from __future__ import annotations

import glob
import re
import shlex
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from jigworks.placement import Requirement
from jigworks.station.drivers._flashcommon import ToolFlash
from jigworks.station.drivers.base import (
    ActionLog,
    DriverError,
    Exec,
    ExpectTimeout,
    FlashImage,
    default_exec,
)

READY_RX = r"JW-RECOVERY-READY"
NO_IMAGE_RX = r"(Wrong Image Format|Bad FIT|bad magic|Could not find|ERROR: can't get kernel)"
# jw-usbnet's fixed MAC for the board's end (02:4a:57:00:00:02), as an EUI-64 link-local address
BOARD_LINK_LOCAL = "fe80::4a:57ff:fe00:2"
LOAD_ADDR = 0x90000000  # where U-Boot reads the FIT: above the kernel's 0x80400000, in 2 GiB
DISK_SUFFIXES = {
    ".wic.zst": "zstd -dc",
    ".wic.gz": "gzip -dc",
    ".wic": "cat",
}
BLOCK = 512


class RecoveryFlash(ToolFlash):
    name = "recovery"
    READY_TIMEOUT_S = 90.0
    LINK_TIMEOUT_S = 30.0

    def __init__(
        self,
        usb: str,
        recovery_block: int | str,
        recovery_blocks: int | str = 0x30000,
        mmc: int = 0,
        device: str = "/dev/mmcblk0",
        timeout: float = 900,
        actions: ActionLog | None = None,
        exec_: Exec = default_exec,
        **_: object,
    ):
        super().__init__(actions, exec_, timeout=float(timeout))
        self.usb = str(usb)  # the bench host's USB path of the board's device port, e.g. 1-1.2
        self.recovery_block = int(str(recovery_block), 0)  # first 512-byte block of the FIT
        self.recovery_blocks = int(str(recovery_blocks), 0)  # blocks U-Boot reads (96 MiB)
        self.mmc = int(mmc)
        self.device = device
        self._node: Any = None

    def bind(self, node: Any) -> None:
        self._node = node

    # ------------------------------------------------------------------ flash

    def pick(self, image: FlashImage) -> tuple[Path, str, Path | None]:
        for suffix, decompress in DISK_SUFFIXES.items():
            disk = image.pick(suffix)
            if disk is not None:
                bmap = image.pick(".wic.bmap")
                return disk, decompress, bmap
        raise DriverError(
            f"nothing to write: the image has no disk image ({', '.join(DISK_SUFFIXES)})",
            code="bad_config",
        )

    def flash(self, image: FlashImage) -> None:
        disk, decompress, bmap = self.pick(image)
        ranges: list[tuple[int, int, str]] = []
        block = 4096
        if bmap is not None:
            size, block, ranges = read_bmap(bmap)
            if size > self.recovery_block * BLOCK:
                raise DriverError(
                    f"the image ({size} bytes) would overwrite the recovery Linux at block "
                    f"{self.recovery_block} ({self.recovery_block * BLOCK} bytes in)",
                    code="bad_config",
                )
        self._to_recovery()
        host = self._link()
        self._write(host, disk, decompress)
        if ranges:
            self._verify(host, ranges, block, size)

    def _to_recovery(self) -> None:
        from jigworks.station.linux import BootFailed, BootSequence

        if self._node is None:
            raise DriverError("the recovery driver needs its node (bind())", code="bad_config")
        seq = BootSequence(self._node.console, self._node.power)
        try:
            seq.to_bootloader()
            seq.uboot(f"mmc dev {self.mmc}")
        except BootFailed as e:
            raise DriverError(str(e), code=e.code) from e
        console = self._node.console
        console.mark()
        start = len(console.output)
        console.send(
            f"mmc read {LOAD_ADDR:#x} {self.recovery_block:#x} {self.recovery_blocks:#x}; "
            f"bootm {LOAD_ADDR:#x}\n"
        )
        try:
            console.expect(re.compile(f"{READY_RX}|{NO_IMAGE_RX}"), timeout=self.READY_TIMEOUT_S)
        except ExpectTimeout as e:
            raise DriverError(
                f"the recovery Linux didn't start within {self.READY_TIMEOUT_S:.0f}s",
                code="recovery_timeout",
                detail=console.output[start:][-2000:],
            ) from e
        out = console.output[start:]
        failed = re.search(r"JW-RECOVERY-FAILED: [^\r\n]*", out)
        if failed:
            raise DriverError(
                f"the recovery Linux started but {failed.group(0).split(': ', 1)[1]} didn't",
                code="recovery_timeout",
                detail=out[-2000:],
            )
        if not re.search(READY_RX, out):
            raise DriverError(
                f"no recovery Linux at block {self.recovery_block} of the eMMC (U-Boot: "
                f"{re.search(NO_IMAGE_RX, out).group(0)})",  # type: ignore[union-attr]
                code="recovery_timeout",
                detail=out[-2000:],
            )

    def ssh_host(self) -> str:
        """The board's address on its USB network link, for SSH (the test image runs the same
        ``jigworks-usbnet`` setup as the recovery Linux, at the same address)."""
        return self._link()

    def _link(self) -> str:
        """The board's address on its USB network interface, once that interface is up here: it
        has appeared and this host has a link-local address on it (else: network unreachable)."""
        deadline = time.monotonic() + self.LINK_TIMEOUT_S
        while True:
            iface = find_interface(self.usb)
            if iface and has_link_local(iface):
                return f"{BOARD_LINK_LOCAL}%{iface}"
            if time.monotonic() > deadline:
                if iface:
                    raise DriverError(
                        f"the board's USB network interface {iface} appeared but got no "
                        f"link-local address within {self.LINK_TIMEOUT_S:.0f}s (is IPv6 off "
                        "on it, or is it left down?)",
                        code="recovery_timeout",
                    )
                raise DriverError(
                    f"the board's USB network interface didn't appear on USB port {self.usb} "
                    f"within {self.LINK_TIMEOUT_S:.0f}s (is its device port cabled there?)",
                    code="recovery_timeout",
                )
            time.sleep(0.5)

    def _ssh(self, host: str) -> list[str]:
        from jigworks.station.linux import SSH_OPTIONS

        return ["ssh", *SSH_OPTIONS, f"root@{host}"]

    def _write(self, host: str, disk: Path, decompress: str) -> None:
        remote = f"{decompress} | dd of={self.device} bs=4M conv=fsync 2>&1 && sync"
        ssh = shlex.join([*self._ssh(host), remote])
        self._over_ssh("write", ["sh", "-c", f"{ssh} < {shlex.quote(str(disk))}"])

    def _over_ssh(self, action: str, argv: list[str]) -> str:
        """``run``, saying what ssh's exit 255 means: the connection, not the command, failed
        (its own words are hidden by LogLevel=ERROR; what's left is the recovery Linux's)."""
        try:
            return self.run(action, argv, "image_write_failed")
        except DriverError as e:
            if "exit 255" not in str(e):
                raise
            raise DriverError(
                f"recovery {action}: the SSH connection to the board's recovery Linux failed or "
                "was lost (ssh exit 255): the board lost power, reset, or its USB link went",
                code="image_write_failed",
                detail=e.detail,
            ) from e

    def _verify(self, host: str, ranges: list[tuple[int, int, str]], block: int, size: int) -> None:
        """Hash each mapped range of the eMMC on the board; compare with the ``.bmap``'s. A
        range's checksum covers the image's bytes only: the last one may end mid-block."""
        script = "\n".join(
            f"dd if={self.device} bs={block} skip={first} count={last - first + 1} 2>/dev/null"
            f" | head -c {min((last + 1) * block, size) - first * block}"
            " | sha256sum | cut -d' ' -f1"
            for first, last, _ in ranges
        )
        out = self._over_ssh("verify", [*self._ssh(host), script])
        got = re.findall(r"^[0-9a-f]{64}$", out, re.M)
        bad = [f"{a}-{b}" for (a, b, want), have in zip(ranges, got, strict=False) if want != have]
        if len(got) != len(ranges) or bad:
            raise DriverError(
                f"the eMMC doesn't hold the image: {len(bad) or len(ranges) - len(got)} of "
                f"{len(ranges)} ranges differ (blocks {', '.join(bad[:5])})",
                code="image_write_failed",
            )

    def erase(self) -> None:
        raise DriverError("recovery: erase is not supported", code="not_supported")

    def reset(self) -> None:
        if self._node is None or self._node.power is None:
            raise DriverError("recovery: reset needs the station's power", code="not_supported")
        self._node.power.cycle()

    def device_id(self) -> str | None:
        return None

    # ------------------------------------------------------------------ host checks

    @staticmethod
    def requires(settings: dict | None = None) -> list[Requirement]:
        return [
            Requirement("tool", "ssh", "recovery", hint="apt install openssh-client"),
        ]

    def requirements(self) -> list[Requirement]:
        return self.requires()

    def self_check(self) -> list[tuple[bool, str]]:
        iface = find_interface(self.usb)
        return [(True, f"USB port {self.usb}: {iface or 'no network interface now'}")]


def find_interface(usb: str, root: str = "/sys/bus/usb/devices") -> str | None:
    """The network interface of the USB device on port ``usb`` (e.g. ``1-1.2``), if any."""
    for p in sorted(glob.glob(f"{root}/{usb}:*/net/*")):
        return Path(p).name
    return None


IFA_F_TENTATIVE = 0x40  # still in duplicate address detection: not usable yet


def has_link_local(iface: str, path: str = "/proc/net/if_inet6") -> bool:
    """Whether this host has a usable (not tentative) link-local IPv6 address on ``iface``."""
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return False
    for line in lines:
        f = line.split()
        usable = not int(f[4], 16) & IFA_F_TENTATIVE if len(f) == 6 else False
        if usable and f[5] == iface and f[0].startswith("fe80"):
            return True
    return False


def read_bmap(path: Path) -> tuple[int, int, list[tuple[int, int, str]]]:
    """A ``.bmap``'s image size, block size and mapped block ranges (first, last, sha256)."""
    root = ET.parse(path).getroot()
    size = int((root.findtext("ImageSize") or "0").strip())
    block = int((root.findtext("BlockSize") or "4096").strip())
    ranges = []
    for r in root.iter("Range"):
        span = (r.text or "").strip()
        first, _, last = span.partition("-")
        ranges.append((int(first), int(last or first), r.get("chksum", "")))
    return size, block, ranges
