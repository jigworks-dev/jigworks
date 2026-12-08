"""The smoke test (smoke.py) written in pytest: the image boots, the shell answers, and a CRC
computed on target matches the host's. Run by the plan's ``smoke-pytest`` entry
(``runner: pytest``), on QEMU and on hardware, with the node from the ``dut`` and ``jigworks``
fixtures.
"""

import pytest

PROMPT = r"demo:~\$"


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


@pytest.fixture(scope="module")
def booted(dut, jigworks):
    dut.power.cycle()
    dut.flash(jigworks.artifact)
    dut.console.expect(r"\*\*\* Booting Zephyr", timeout="10s")
    t0 = jigworks.clock()
    dut.console.expect("app ready", timeout="5s")
    jigworks.measure("boot_to_ready", jigworks.clock() - t0, "ms", max="2s")
    yield dut
    dut.power.off()


def test_crc_matches(booted):
    booted.console.expect(PROMPT, timeout="3s")  # the shell drops input sent before its prompt
    booted.console.send(b"crc jigworks\r\n")
    m = booted.console.expect(r"crc (0x[0-9A-F]{4})", timeout="3s")
    assert m.group(1) == f"0x{crc16(b'jigworks'):04X}"


@pytest.mark.parametrize("text", ["a", "hello", "0123456789"])
def test_crc_of(booted, text):
    booted.console.send(f"crc {text}\r\n".encode())
    m = booted.console.expect(r"crc (0x[0-9A-F]{4})", timeout="3s")
    assert m.group(1) == f"0x{crc16(text.encode()):04X}"
