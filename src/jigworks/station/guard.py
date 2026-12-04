"""Flash guardrails: refuse images that would lock or brick a board (M4).

Checked before every flash, whoever asked for it (a test, a canary, ``lab lease``):

* **Intel HEX data in protection words**: nRF52 UICR APPROTECT, nRF53/nRF91 APPROTECT,
  SECUREAPPROTECT and ERASEPROTECT, and the STM32 option-byte areas (RDP level 2 is permanent).
  The erased value, and the values that mean "debug stays open", are allowed.
* **Kconfig in the build directory** that locks debug access or burns eFuses at first boot:
  nRF APPROTECT locks, ESP32 secure boot and flash encryption.

A station whose device sets ``allow_protection_writes: true`` skips the checks (a lab that tests
its production lock-down on boards it is willing to lose). The refusal is a ``code``-kind
diagnosis: the image asked for it, the station is fine.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from jigworks.station.drivers.base import DriverError, FlashImage


@dataclass(frozen=True)
class Region:
    name: str
    start: int
    end: int  # exclusive
    # 32-bit little-endian words allowed here; None: no data allowed at all
    allowed: frozenset[int] | None = None


ERASED = 0xFFFFFFFF
REGIONS: tuple[Region, ...] = (
    # nRF52: UICR.APPROTECT. 0xFFFFFF5A is "HwDisabled" (keeps debug open on newer revisions).
    Region("nRF52 UICR APPROTECT", 0x10001208, 0x1000120C, frozenset({ERASED, 0xFFFFFF5A})),
    # nRF53 / nRF91: UICR at 0x00FF8000. 0x50FA50FA is "Unprotected".
    Region("nRF53/91 UICR APPROTECT", 0x00FF8000, 0x00FF8004, frozenset({ERASED, 0x50FA50FA})),
    Region("nRF53/91 UICR ERASEPROTECT", 0x00FF8004, 0x00FF8008, frozenset({ERASED})),
    Region(
        "nRF53/91 UICR SECUREAPPROTECT",
        0x00FF801C,
        0x00FF8020,
        frozenset({ERASED, 0x50FA50FA}),
    ),
    # STM32 option bytes (RDP, write protection): no image should carry them.
    Region("STM32 option bytes (F0/F1/F3)", 0x1FFFF800, 0x1FFFF810),
    Region("STM32 option bytes (F2/F4/F7)", 0x1FFFC000, 0x1FFFC010),
    Region("STM32 option bytes (F4 bank 2)", 0x1FFEC000, 0x1FFEC010),
    Region("STM32 option bytes (L4/G4/WB)", 0x1FFF7800, 0x1FFF7830),
    Region("STM32 option bytes (L0/L1)", 0x1FF80000, 0x1FF80020),
)

# Kconfig symbols that lock the part or burn eFuses when the image first runs.
LOCKING_KCONFIG = re.compile(
    r"^CONFIG_("
    r"NRF_APPROTECT_LOCK|NRF_SECURE_APPROTECT_LOCK|NRF_APPROTECT_USER_HANDLING_LOCK"
    r"|SECURE_BOOT|SECURE_BOOT_V1_ENABLED|SECURE_BOOT_V2_ENABLED|ESP_SECURE_BOOT\w*"
    r"|SECURE_FLASH_ENC_ENABLED|FLASH_ENCRYPTION_ENABLED|ESP_FLASH_ENCRYPTION\w*"
    r"|EFUSE_BURN\w*|ESP32_EFUSE_\w*BURN\w*"
    r")=y\s*$",
    re.MULTILINE,
)


class GuardrailRefused(DriverError):
    def __init__(self, message: str, detail: str = ""):
        super().__init__(message, code="guardrail_refused", detail=detail)


def hex_data(text: str) -> dict[int, int]:
    """Address -> byte for an Intel HEX file (data records only)."""
    data: dict[int, int] = {}
    base = 0
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if not line.startswith(":"):
            raise ValueError(f"line {n}: not an Intel HEX record")
        rec = bytes.fromhex(line[1:])
        count, addr, kind = rec[0], (rec[1] << 8) | rec[2], rec[3]
        payload = rec[4 : 4 + count]
        if kind == 0x00:
            for i, b in enumerate(payload):
                data[base + addr + i] = b
        elif kind == 0x01:
            break
        elif kind == 0x02:
            base = int.from_bytes(payload, "big") << 4
        elif kind == 0x04:
            base = int.from_bytes(payload, "big") << 16
    return data


def protection_writes(data: dict[int, int]) -> list[str]:
    """Each protection word the image writes to a value that locks or isn't allowed."""
    found: list[str] = []
    for r in REGIONS:
        touched = [a for a in range(r.start, r.end) if a in data]
        if not touched:
            continue
        if r.allowed is None:
            found.append(f"{r.name} at 0x{r.start:08X}: an image must not write option bytes")
            continue
        for word in range(r.start, r.end, 4):
            if not any(word + i in data for i in range(4)):
                continue
            value = int.from_bytes(bytes(data.get(word + i, 0xFF) for i in range(4)), "little")
            if value not in r.allowed:
                found.append(f"{r.name} at 0x{word:08X} = 0x{value:08X} (locks the part)")
    return found


def locking_kconfig(build_dir: Path | None) -> list[str]:
    if build_dir is None:
        return []
    found: list[str] = []
    for cfg in sorted(build_dir.glob("**/zephyr/.config")) or [build_dir / "zephyr" / ".config"]:
        if cfg.is_file():
            found += [
                f"{m.group(0).strip()} ({cfg.relative_to(build_dir)})"
                for m in LOCKING_KCONFIG.finditer(cfg.read_text(errors="replace"))
            ]
    return found


def check_image(image: FlashImage) -> list[str]:
    """Why this image must not be flashed (empty: fine)."""
    problems: list[str] = []
    for rel, path in image.files.items():
        if rel.endswith(".hex") and path.is_file():
            try:
                problems += [f"{rel}: {p}" for p in protection_writes(hex_data(path.read_text()))]
            except ValueError as e:
                problems.append(f"{rel}: unreadable Intel HEX ({e})")
    problems += locking_kconfig(image.build_dir)
    return problems


def guard(image: FlashImage, *, allow: bool, where: str) -> None:
    if allow:
        return
    problems = check_image(image)
    if problems:
        raise GuardrailRefused(
            f"refused to flash {where}: the image would lock or permanently change the part"
            " (set allow_protection_writes on the device to allow it)",
            detail="\n".join(problems),
        )
