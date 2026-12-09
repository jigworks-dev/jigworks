"""Smoke: the app boots, and a CRC computed on the board matches the host's."""

from jigworks import Measurement, measures, phase, test, units

PROMPT = r"demo> "


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


@phase(kind="setup")
def flash_and_boot(t):
    t.dut.flash(t.artifact)  # every image in flasher_args.json; esptool resets the chip after
    t.dut.console.expect(r"ESP-ROM:esp32\w*", timeout="10s")  # any ESP32 family chip


@phase
@measures(Measurement("boot_to_ready").with_unit(units.MILLISECOND).in_range(maximum="3s"))
def ready(t):
    t0 = t.clock()
    t.dut.console.expect(r"demo \S+ ready", timeout="5s")
    t.measure("boot_to_ready", t.clock() - t0)


@phase
@measures(Measurement("crc").equals(f"0x{crc16(b'jigworks'):04X}"))
def crc_matches(t):
    t.dut.console.expect(PROMPT, timeout="3s")
    t.dut.console.send(b"crc jigworks\r")
    m = t.dut.console.expect(r"crc (0x[0-9A-F]{4})", timeout="3s")
    t.measure("crc", m.group(1))


test = test("smoke", phases=[flash_and_boot, ready, crc_matches])
