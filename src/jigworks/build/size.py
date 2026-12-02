"""ROM and RAM usage of a build (decision D8)."""

from __future__ import annotations

import re
from pathlib import Path

_UNIT = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}
_ROW_RE = re.compile(
    r"^\s*([A-Za-z0-9_]+):\s+(\d+)\s+(B|KB|MB|GB)\s+(\d+)\s+(B|KB|MB|GB)\s+[\d.]+%\s*$"
)
ROM_REGIONS = ("FLASH", "ROM", "IROM", "FLASH_CODE")
RAM_REGIONS = ("RAM", "SRAM", "DRAM", "IRAM", "DRAM0_0_SEG", "IRAM0_0_SEG")


def parse_memory_report(log: str) -> dict[str, int]:
    """Parse the linker's "Memory region / Used Size" table that Zephyr prints at link time."""
    regions: dict[str, int] = {}
    in_table = False
    for line in log.splitlines():
        if "Memory region" in line and "Used Size" in line:
            in_table = True
            regions = {}
            continue
        if in_table:
            m = _ROW_RE.match(line)
            if m:
                regions[m.group(1)] = int(m.group(2)) * _UNIT[m.group(3)]
            elif line.strip():
                in_table = False
    return regions


def from_memory_report(log: str) -> tuple[int | None, int | None]:
    regions = parse_memory_report(log)
    rom = sum(v for k, v in regions.items() if k.upper() in ROM_REGIONS) if regions else None
    ram = sum(v for k, v in regions.items() if k.upper() in RAM_REGIONS) if regions else None
    if regions and not any(k.upper() in ROM_REGIONS for k in regions):
        rom = None
    if regions and not any(k.upper() in RAM_REGIONS for k in regions):
        ram = None
    return rom, ram


def from_elf(path: Path) -> tuple[int, int]:
    """Fallback: ROM = allocated read-only sections + initialized data; RAM = writable sections."""
    from elftools.elf.constants import SH_FLAGS
    from elftools.elf.elffile import ELFFile

    rom = ram = 0
    with path.open("rb") as f:
        elf = ELFFile(f)
        for sec in elf.iter_sections():
            flags = sec["sh_flags"]
            if not flags & SH_FLAGS.SHF_ALLOC or sec["sh_size"] == 0:
                continue
            size = sec["sh_size"]
            nobits = sec["sh_type"] == "SHT_NOBITS"
            if flags & SH_FLAGS.SHF_WRITE:
                ram += size
                if not nobits:
                    rom += size  # initialized data is stored in ROM and copied to RAM
            else:
                rom += size
    return rom, ram


def measure(build_log: str, elf: Path | None) -> tuple[int | None, int | None, str]:
    """(rom_bytes, ram_bytes, source)."""
    rom, ram = from_memory_report(build_log)
    if rom is not None and ram is not None:
        return rom, ram, "linker"
    if elf is not None and elf.exists():
        try:
            e_rom, e_ram = from_elf(elf)
            return (rom if rom is not None else e_rom), (ram if ram is not None else e_ram), "elf"
        except Exception:
            pass
    return rom, ram, "none"
