"""Write a minimal 32-bit little-endian ARM ELF with .text, .rodata, .data and .bss."""

from __future__ import annotations

import struct
from pathlib import Path

SHT_PROGBITS, SHT_NOBITS, SHT_STRTAB = 1, 8, 3
SHF_WRITE, SHF_ALLOC, SHF_EXEC = 1, 2, 4


def write_elf(
    path: Path, text: int = 1000, rodata: int = 200, data: int = 64, bss: int = 512
) -> None:
    sections = [
        (".text", SHT_PROGBITS, SHF_ALLOC | SHF_EXEC, text),
        (".rodata", SHT_PROGBITS, SHF_ALLOC, rodata),
        (".data", SHT_PROGBITS, SHF_ALLOC | SHF_WRITE, data),
        (".bss", SHT_NOBITS, SHF_ALLOC | SHF_WRITE, bss),
    ]
    names = b"\0" + b"".join(n.encode() + b"\0" for n, *_ in sections) + b".shstrtab\0"
    body = b""
    offsets = []
    off = 52
    for _, typ, _, size in sections:
        offsets.append(off)
        if typ != SHT_NOBITS:
            body += b"\0" * size
            off += size
    strtab_off = off
    body += names
    off += len(names)
    shoff = off
    shdrs = [b"\0" * 40]
    name_idx = 1
    for (name, typ, flags, size), o in zip(sections, offsets, strict=True):
        shdrs.append(struct.pack("<10I", name_idx, typ, flags, 0, o, size, 0, 0, 4, 0))
        name_idx += len(name) + 1
    shdrs.append(
        struct.pack("<10I", name_idx, SHT_STRTAB, 0, 0, strtab_off, len(names), 0, 0, 1, 0)
    )
    ident = b"\x7fELF" + bytes([1, 1, 1, 0]) + b"\0" * 8
    header = ident + struct.pack(
        "<HHIIIIIHHHHHH", 2, 40, 1, 0, 0, shoff, 0, 52, 0, 0, 40, len(shdrs), len(shdrs) - 1
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + body + b"".join(shdrs))
