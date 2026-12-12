"""Canary: flash the station's known image and expect its banner (typically 10 to 30 seconds)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from jigworks.station.drivers.base import ActionLog, DriverError, FlashImage
from jigworks.station.handle import open_station
from jigworks.station.inventory import Station
from jigworks.util.timefmt import parse_duration


@dataclass
class CanaryResult:
    ok: bool
    message: str
    duration_s: float
    code: str | None = None  # diagnosis code when not ok


def run_canary(station: Station, workdir: Path, inventory_root: Path | None = None) -> CanaryResult:
    """Power-cycle, flash ``canary.image`` on the ``dut`` (or only) device, expect ``canary.expect``."""
    t0 = time.monotonic()
    if station.canary is None:
        return CanaryResult(True, "no canary configured", 0.0)
    if station.agent is not None:  # the agent has the image and the board
        from jigworks.remote.client import remote_canary

        return CanaryResult(*remote_canary(station, workdir))
    image_path = Path(station.canary.image)
    if not image_path.is_absolute():
        image_path = (inventory_root or station.source_dir) / image_path
    if not image_path.exists():
        return CanaryResult(
            False, f"canary image {image_path} not found", 0.0, "canary_image_missing"
        )
    workdir.mkdir(parents=True, exist_ok=True)
    actions = ActionLog(path=workdir / "driver-actions.log")
    try:
        handle = open_station(station, attachments=workdir, actions=actions)
    except DriverError as e:
        return CanaryResult(False, f"open: {e}", time.monotonic() - t0, e.code)
    try:
        node = handle.dut
        if getattr(node, "bootloader", False):  # a Linux board (decision 0012)
            return _linux_canary(node, image_path, station.canary.expect, t0)
        node.power.cycle()
        node.flash(FlashImage.from_file(image_path))
        if node.has_console:
            node.console.expect(
                station.canary.expect, timeout=parse_duration(station.canary.timeout)
            )
        return CanaryResult(True, f"banner {station.canary.expect!r} seen", time.monotonic() - t0)
    except DriverError as e:
        return CanaryResult(False, str(e), time.monotonic() - t0, e.code)
    finally:
        handle.close()


def _linux_canary(node, image_path: Path, expect: str, t0: float) -> CanaryResult:
    """Write the known-good disk image (and the ``.bmap`` beside it, to check the write), boot
    it through U-Boot to a shell, and look for ``expect`` in what it printed."""
    import re

    from jigworks.station.linux import BootFailed, BootSequence

    files = {image_path.name: image_path}
    for suffix in (".wic.zst", ".wic.gz", ".wic"):
        if image_path.name.endswith(suffix):
            bmap = image_path.with_name(image_path.name[: -len(suffix)] + ".wic.bmap")
            if bmap.exists():
                files[bmap.name] = bmap
            break
    node.flash(FlashImage(artifact=None, files=files))
    start = len(node.console.output)
    try:
        boot = BootSequence(node.console, node.power, bootloader=True).to_shell()
    except BootFailed as e:
        return CanaryResult(False, str(e), time.monotonic() - t0, e.code)
    if not re.search(expect, node.console.output[start:]):
        return CanaryResult(
            False,
            f"booted to a shell in {boot.total_s:.0f}s but {expect!r} never showed",
            time.monotonic() - t0,
            "boot_banner_missing",
        )
    return CanaryResult(
        True, f"known-good image booted to a shell in {boot.total_s:.0f}s", time.monotonic() - t0
    )
