"""Flash guardrails: images that would lock a part are refused before any tool runs."""

from __future__ import annotations

from pathlib import Path

import pytest

from jigworks.station.drivers.base import ActionLog, FlashImage
from jigworks.station.guard import GuardrailRefused, check_image, hex_data, protection_writes
from jigworks.station.handle import Node
from jigworks.testkit.diagnosers import diagnose_exception


def ihex(chunks: dict[int, bytes]) -> str:
    """A minimal Intel HEX file: one extended-linear-address record per chunk."""
    lines = []

    def rec(kind: int, addr: int, payload: bytes) -> str:
        body = bytes([len(payload), addr >> 8, addr & 0xFF, kind]) + payload
        return ":" + (body + bytes([(-sum(body)) & 0xFF])).hex().upper()

    for addr, data in chunks.items():
        lines.append(rec(0x04, 0, (addr >> 16).to_bytes(2, "big")))
        lines.append(rec(0x00, addr & 0xFFFF, data))
    lines.append(rec(0x01, 0, b""))
    return "\n".join(lines) + "\n"


APP = {0x00000000: bytes(range(16))}
LE = lambda v: v.to_bytes(4, "little")  # noqa: E731


def test_hex_parser_reads_extended_addresses():
    data = hex_data(ihex({0x10001208: LE(0x12345678)}))
    assert data[0x10001208] == 0x78 and data[0x1000120B] == 0x12


@pytest.mark.parametrize(
    ("addr", "value", "refused"),
    [
        (0x10001208, 0x00000000, True),  # nRF52 APPROTECT enabled
        (0x10001208, 0xFFFFFF5A, False),  # HwDisabled: debug stays open
        (0x10001208, 0xFFFFFFFF, False),  # erased
        (0x00FF8004, 0x00000000, True),  # nRF53 ERASEPROTECT
        (0x00FF8000, 0x50FA50FA, False),  # nRF53 APPROTECT "Unprotected"
        (0x1FFFC000, 0xFFFFAAAA, True),  # STM32F4 option bytes: never from an image
        (0x10001080, 0x00000000, False),  # nRF52 UICR customer area: fine
    ],
)
def test_protection_words(addr, value, refused):
    found = protection_writes(hex_data(ihex({**APP, addr: LE(value)})))
    assert bool(found) is refused, found


def test_locking_kconfig_in_build_dir(tmp_path: Path):
    cfg = tmp_path / "build" / "zephyr" / ".config"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("CONFIG_FOO=y\n# CONFIG_SECURE_BOOT is not set\n")
    image = FlashImage(artifact=None, files={}, build_dir=tmp_path / "build")
    assert check_image(image) == []
    cfg.write_text("CONFIG_FOO=y\nCONFIG_NRF_APPROTECT_LOCK=y\n")
    assert "CONFIG_NRF_APPROTECT_LOCK=y" in check_image(image)[0]
    cfg.write_text("CONFIG_SECURE_FLASH_ENC_ENABLED=y\n")
    assert check_image(image)


class _Recorder:
    name = "rec"

    def __init__(self):
        self.flashed: list[FlashImage] = []

    def flash(self, image: FlashImage) -> None:
        self.flashed.append(image)


def _node(allow: bool) -> tuple[Node, _Recorder]:
    drv = _Recorder()
    node = Node("dut", "nrf52840dk/nrf52840", {}, None, drv, None, ActionLog(), allow)
    return node, drv


def test_node_refuses_before_the_flash_tool_runs(tmp_path: Path):
    hexfile = tmp_path / "zephyr.hex"
    hexfile.write_text(ihex({**APP, 0x10001208: LE(0)}))
    image = FlashImage(artifact="a", files={"zephyr/zephyr.hex": hexfile})
    node, drv = _node(allow=False)
    with pytest.raises(GuardrailRefused) as e:
        node.flash(image)
    assert drv.flashed == []
    assert "APPROTECT" in (e.value.detail or "")
    d = diagnose_exception(e.value, "flash", "setup", console_ever_spoke=False)
    assert (d.code, d.kind) == ("guardrail_refused", "code")  # the image's fault, not the lab's

    node, drv = _node(allow=True)  # a station that allows it
    node.flash(image)
    assert drv.flashed == [image]


def test_clean_image_flashes(tmp_path: Path):
    hexfile = tmp_path / "zephyr.hex"
    hexfile.write_text(ihex(APP))
    node, drv = _node(allow=False)
    node.flash(FlashImage(artifact="a", files={"zephyr.hex": hexfile}))
    assert len(drv.flashed) == 1
