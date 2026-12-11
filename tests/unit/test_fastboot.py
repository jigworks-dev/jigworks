"""The fastboot flash driver (decision 0012, D38): U-Boot reached on the console, ``uuu`` writing
the eMMC over USB. On a scripted board (tests/helpers/linuxboard.py) and a fake ``uuu``."""

from __future__ import annotations

from pathlib import Path

import pytest

from jigworks.station import linux
from jigworks.station.drivers import make_flash, station_requirements
from jigworks.station.drivers.base import ActionLog, DeviceGone, DriverError, ExecResult, FlashImage
from jigworks.station.drivers.fastboot import FastbootFlash, uuu_script
from jigworks.station.handle import Node
from tests.helpers.linuxboard import FakeBoard


@pytest.fixture(autouse=True)
def short_timeouts(monkeypatch):
    s = linux.BOOTLOADER
    monkeypatch.setattr(linux, "BOOTLOADER", linux.Stage(s.name, s.pattern, 0.5, s.code))
    monkeypatch.setattr(linux, "UBOOT_PROMPT_TIMEOUT_S", 0.5)
    monkeypatch.setattr(FastbootFlash, "SETTLE_S", 0.1)


class FakeUuu:
    """Records each call and the command list it was given; ``FB: done`` ends fastboot."""

    def __init__(self, board: FakeBoard, rc: int = 0, output: str = "Success 1    Failure 0\n"):
        self.board, self.rc, self.output = board, rc, output
        self.calls: list[list[str]] = []
        self.scripts: list[str] = []

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        self.scripts.append(Path(argv[-1]).read_text())
        assert self.board.state == "fastboot", "uuu ran before U-Boot was in fastboot"
        if self.rc == 0:
            self.board.fastboot_done()
        return ExecResult(self.rc, self.output)


def node_with(board: FakeBoard, uuu: FakeUuu, **settings) -> Node:
    flash = FastbootFlash(exec_=uuu, actions=ActionLog(), **settings)
    return Node("dut", None, {}, board.power, flash, board.console, ActionLog())


def image(tmp_path: Path, *names: str) -> FlashImage:
    files = {}
    for n in names:
        (tmp_path / n).write_bytes(b"x")
        files[n] = tmp_path / n
    return FlashImage(artifact="a1", files=files)


WIC = "core-image-minimal-imx93-11x11-lpddr4x-frdm.rootfs.wic.zst"
BOOT = "imx-boot-imx93-11x11-lpddr4x-frdm-sd.bin-flash_singleboot"


def test_writes_the_disk_image_through_uboots_fastboot(tmp_path):
    board = FakeBoard()
    uuu = FakeUuu(board)
    node = node_with(board, uuu, usb="3:12")
    node.flash(image(tmp_path, WIC, BOOT, "Image"))
    assert "fastboot 0\n" in board.sent
    argv = uuu.calls[0]
    assert argv[:5] == ["uuu", "-t", "30", "-m", "3:12"]
    script = uuu.scripts[0]
    assert f'FB: flash -raw2sparse all "{tmp_path / WIC}"' in script
    assert "bootloader" not in script.replace("FB: done", "")  # never by default
    assert script.rstrip().endswith("FB: done")
    assert board.state == "uboot"  # left at the prompt for the boot sequence


def test_writes_uboots_boot_image_to_boot0_only_when_asked(tmp_path):
    board = FakeBoard()
    uuu = FakeUuu(board)
    node_with(board, uuu, bootloader=True).flash(image(tmp_path, WIC, BOOT))
    script = uuu.scripts[0]
    assert f'bootloader "{tmp_path / BOOT}"' in script
    assert "FB: ucmd mmc partconf 0 0 1 0" in script  # boot from boot0, as uuu emmc_all
    assert script.index("raw2sparse") < script.index("bootloader")


def test_the_script_matches_nxps_emmc_all():
    s = uuu_script(Path("/i/a.wic"), Path("/i/imx-boot"), 0)
    assert s.splitlines() == [
        "uuu_version 1.4.149",
        "FB: ucmd setenv fastboot_dev mmc",
        "FB: ucmd setenv mmcdev 0",
        "FB: ucmd setenv emmc_dev 0",
        "FB: ucmd mmc dev 0",
        'FB: flash -raw2sparse all "/i/a.wic"',
        'FB: flash -scanterm -scanlimited 0x800000 bootloader "/i/imx-boot"',
        "FB: ucmd mmc partconf 0 0 1 0",
        "FB: done",
    ]


def test_bootloader_asked_for_but_not_built_is_a_config_error(tmp_path):
    board = FakeBoard()
    with pytest.raises(DriverError) as e:
        node_with(board, FakeUuu(board), bootloader=True).flash(image(tmp_path, WIC))
    assert e.value.code == "bad_config" and "imx-boot" in str(e.value)
    assert board.state == "off"  # nothing was touched


def test_no_disk_image_is_a_config_error(tmp_path):
    board = FakeBoard()
    with pytest.raises(DriverError) as e:
        node_with(board, FakeUuu(board)).flash(image(tmp_path, "Image", "u-boot.bin"))
    assert e.value.code == "bad_config"


def test_uboots_silence_is_bootloader_timeout(tmp_path):
    board = FakeBoard(fail_at="bootloader")
    uuu = FakeUuu(board)
    with pytest.raises(DriverError) as e:
        node_with(board, uuu).flash(image(tmp_path, WIC))
    assert e.value.code == "bootloader_timeout"
    assert uuu.calls == []


def test_a_uboot_without_usb_says_so(tmp_path):
    board = FakeBoard(usb=False)
    uuu = FakeUuu(board)
    with pytest.raises(DriverError) as e:
        node_with(board, uuu).flash(image(tmp_path, WIC))
    assert e.value.code == "flash_failed" and "fastboot" in str(e.value)
    assert "USB init failed" in (e.value.detail or "")
    assert uuu.calls == []


def test_no_fastboot_device_on_the_host_is_device_gone(tmp_path):
    board = FakeBoard()
    uuu = FakeUuu(
        board, rc=1, output="Wait for Known USB Device Appear...\nTimeout: Wait for USB device\n"
    )
    with pytest.raises(DeviceGone) as e:
        node_with(board, uuu, usb="3:12").flash(image(tmp_path, WIC))
    assert "3:12" in str(e.value) and "OTG" in str(e.value)


def test_a_failed_write_is_image_write_failed(tmp_path):
    board = FakeBoard()
    uuu = FakeUuu(board, rc=1, output="FB: flash -raw2sparse all a.wic\nFail: FAILwrite error\n")
    with pytest.raises(DriverError) as e:
        node_with(board, uuu).flash(image(tmp_path, WIC))
    assert e.value.code == "image_write_failed" and not isinstance(e.value, DeviceGone)


def test_the_driver_comes_from_inventory_and_declares_uuu():
    from jigworks.station.inventory import Device

    dev = Device.model_validate(
        {"role": "dut", "target": "imx93", "flash": {"driver": "fastboot", "usb": "3:12"}}
    )
    flash = make_flash(dev.flash, dev, ActionLog())
    assert isinstance(flash, FastbootFlash) and flash.usb == "3:12" and not flash.bootloader
    reqs = FastbootFlash.requires()
    assert {(r.axis, r.value) for r in reqs} == {("access", "usb"), ("tool", "uuu")}
    assert callable(station_requirements)


def test_a_console_with_its_own_power_is_kept_through_a_power_cycle():
    """The FRDM's debug bridge isn't powered by the switched port: the console keeps reading,
    so U-Boot's first lines after power-on aren't missed."""
    from jigworks.station.handle import check_power_wiring

    board = FakeBoard()
    board.power.powers_console = False  # type: ignore[attr-defined]
    node = node_with(board, FakeUuu(board))
    assert node.power._console() is None
    assert check_power_wiring(node) is None
