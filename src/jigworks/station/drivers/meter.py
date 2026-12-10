"""``meter`` drivers: current measured on the bench host (D21).

Inventory, a station instrument::

    instruments:
      - id: ppk2-a
        kind: meter
        driver: ppk2             # Nordic Power Profiler Kit II; `fake` in the fake lab
        wired_to: dut            # the device it measures (default: the dut)
        port: usb:C4E5A1B2C3D4   # optional: the first PPK2 found otherwise
        mode: source             # source (the PPK2 powers the board) or ampere (in series)
        voltage: 3.0V            # source mode's supply voltage, and the ampere-mode VDD level

Tests::

    series = t.meter.sample(rate="10kHz", duration="5s")   # attached to the test as CSV
    t.measure("idle_current", series.mean())

``sample`` runs where the meter is (on the agent for a remote station) and returns a
:class:`Series` of currents in amperes. ``read()`` is a short sample's mean, for monitors. A meter
takes one acquisition at a time: a monitor reading it waits while a phase's ``sample()`` runs, so
monitor the meter in a phase that doesn't sample it.
"""

from __future__ import annotations

import base64
import contextlib
import math
import random
import sys
import threading
import time
from array import array
from dataclasses import dataclass, field
from typing import Any

from jigworks.placement import Requirement
from jigworks.station.drivers.base import ActionLog, DriverError
from jigworks.util.quantity import parse_quantity
from jigworks.util.timefmt import parse_duration

MAX_SAMPLES = 10_000_000  # 100 kHz for 100 s: 40 MB of float32


def parse_rate(rate: str | float) -> float:
    q = parse_quantity(rate)
    if q.unit.base not in ("", "Hz") or q.value <= 0:
        raise DriverError(
            f"sample rate {rate!r}: expected a frequency like 10kHz", code="bad_config"
        )
    return float(q.value)


def _volts(v: str | float) -> float:
    q = parse_quantity(v)
    if q.unit.base not in ("", "V"):
        raise DriverError(f"voltage {v!r}: expected volts like 3.0V", code="bad_config")
    return float(q.value)


def _amps(v: str | float) -> float:
    q = parse_quantity(v)
    if q.unit.base not in ("", "A"):
        raise DriverError(f"current {v!r}: expected amps like 3uA", code="bad_config")
    return float(q.value)


@dataclass
class Series:
    """Evenly spaced current samples (A) from ``started_at`` (the meter host's monotonic clock)."""

    rate_hz: float
    values: array = field(default_factory=lambda: array("d"))
    started_at: float = 0.0
    attachment: str | None = None  # set by t.meter when the CSV is attached

    def __len__(self) -> int:
        return len(self.values)

    @property
    def duration_s(self) -> float:
        return len(self.values) / self.rate_hz

    def _need(self) -> None:
        if not self.values:
            raise ValueError("the series has no samples")

    def mean(self) -> float:
        self._need()
        return math.fsum(self.values) / len(self.values)

    def min(self) -> float:
        self._need()
        return min(self.values)

    def max(self) -> float:
        self._need()
        return max(self.values)

    def percentile(self, q: float) -> float:
        """Nearest-rank percentile, ``q`` in 0..100."""
        self._need()
        s = sorted(self.values)
        return s[max(0, min(len(s) - 1, math.ceil(q / 100 * len(s)) - 1))]

    def p99(self) -> float:
        return self.percentile(99)

    def charge(self) -> float:
        """Coulombs over the series (mean current x duration)."""
        return self.mean() * self.duration_s

    def summary(self) -> dict[str, float]:
        return {"mean": self.mean(), "p99": self.p99(), "max": self.max(), "min": self.min()}

    def csv(self) -> str:
        dt = 1.0 / self.rate_hz
        return "t_s,current_A\n" + "".join(
            f"{i * dt:.6f},{v:.6e}\n" for i, v in enumerate(self.values)
        )

    # over the agent's HTTP API: float32, little-endian, base64 (50k samples ~ 270 kB)
    def to_wire(self) -> dict[str, Any]:
        f32 = array("f", self.values)
        if sys.byteorder != "little":
            f32.byteswap()
        return {
            "rate_hz": self.rate_hz,
            "started_at": self.started_at,
            "f32le": base64.b64encode(f32.tobytes()).decode(),
        }

    @classmethod
    def from_wire(cls, d: dict[str, Any]) -> Series:
        f32 = array("f")
        f32.frombytes(base64.b64decode(d["f32le"]))
        if sys.byteorder != "little":
            f32.byteswap()
        return cls(float(d["rate_hz"]), array("d", f32), float(d.get("started_at", 0.0)))


class _Meter:
    name = "meter"
    max_rate_hz = 100_000.0

    def __init__(self, actions: ActionLog | None):
        self.actions = actions or ActionLog()
        # one acquisition at a time: a monitor's read() waits for the phase's sample()
        self._lock = threading.Lock()

    def _plan(self, rate: str | float, duration: str | float) -> tuple[float, float, int]:
        hz = parse_rate(rate)
        if hz > self.max_rate_hz:
            raise DriverError(
                f"{self.name} meter samples at most {self.max_rate_hz:g} Hz (asked {hz:g})",
                code="bad_config",
            )
        seconds = parse_duration(duration)
        n = round(hz * seconds)
        if n <= 0:
            raise DriverError("sample: rate x duration gives no samples", code="bad_config")
        if n > MAX_SAMPLES:
            raise DriverError(
                f"sample: {n} samples is more than {MAX_SAMPLES}; lower the rate or duration",
                code="bad_config",
            )
        return hz, seconds, n

    def sample(self, rate: str | float = "10kHz", duration: str | float = "1s") -> Series:
        hz, seconds, n = self._plan(rate, duration)
        with self._lock, self.actions.track(self.name, "sample", f"{hz:g}Hz {seconds:g}s"):
            return self._sample(hz, seconds, n)

    def _sample(self, hz: float, seconds: float, n: int) -> Series:
        raise NotImplementedError

    def read(self, duration: str | float = "10ms") -> float:
        """Mean current (A) over a short sample: for monitors."""
        seconds = parse_duration(duration)
        hz = min(self.max_rate_hz, max(1000.0, 100 / seconds))
        return self.sample(hz, seconds).mean()

    def close(self) -> None:
        pass

    def self_check(self) -> list[tuple[bool, str]]:
        return [(True, f"{self.name} meter")]


class Ppk2Meter(_Meter):
    """Nordic PPK2 through ``ppk2-api``. Samples at 100 kHz and averages down to the rate asked."""

    name = "ppk2"
    NATIVE_HZ = 100_000.0

    def __init__(
        self,
        port: str | None = None,
        mode: str = "ampere",
        voltage: str | float = "3.0V",
        actions: ActionLog | None = None,
        **_: object,
    ):
        super().__init__(actions)
        if mode not in ("ampere", "source"):
            raise DriverError("ppk2 mode is ampere or source", code="bad_config")
        self.port = port
        self.mode = mode
        self.voltage_mv = round(_volts(voltage) * 1000)
        if not 800 <= self.voltage_mv <= 5000:
            raise DriverError("ppk2 voltage is 0.8V..5V", code="bad_config")
        self._api: Any = None

    @staticmethod
    def _lib() -> Any:
        try:
            from ppk2_api.ppk2_api import PPK2_API  # pyright: ignore[reportMissingImports]
        except ImportError as e:
            raise DriverError(
                "the ppk2 meter needs ppk2-api: pip install 'jigworks[hardware]'",
                code="tool_missing",
            ) from e
        return PPK2_API

    def _resolve_port(self) -> str:
        lib = self._lib()
        if self.port:
            from jigworks.station import ports

            found_port = ports.resolve(self.port)
            if found_port is None:
                raise DriverError(f"ppk2 port {self.port} not found", code="meter_failed")
            return found_port
        found = lib.list_devices()
        if not found:
            raise DriverError("no PPK2 found (is it plugged in and powered?)", code="meter_failed")
        return found[0]

    def _open(self) -> Any:
        if self._api is not None:
            return self._api
        lib = self._lib()
        port = self._resolve_port()
        try:
            api = lib(port, timeout=1, write_timeout=1, exclusive=True)
            api.get_modifiers()  # calibration; needed before measuring
            if self.mode == "source":
                api.use_source_meter()
            else:
                api.use_ampere_meter()
            api.set_source_voltage(self.voltage_mv)
            if self.mode == "source":
                api.toggle_DUT_power("ON")
        except (OSError, ValueError) as e:
            raise DriverError(f"ppk2 on {port}: {e}", code="meter_failed") from e
        self._api = api
        return api

    def _sample(self, hz: float, seconds: float, n: int) -> Series:
        api = self._open()
        block = max(1, round(self.NATIVE_HZ / hz))
        want = n * block
        raw: list[float] = []
        try:
            api.start_measuring()
            started = time.monotonic()
            deadline = started + seconds + 2.0
            while len(raw) < want:
                data = api.get_data()
                if data:
                    samples, _ = api.get_samples(data)
                    raw.extend(samples)
                elif time.monotonic() > deadline:
                    raise DriverError(
                        f"ppk2: {len(raw)} of {want} samples after {seconds + 2:g}s",
                        code="meter_failed",
                    )
                time.sleep(0.01)
            api.stop_measuring()
        except OSError as e:
            self.close()
            raise DriverError(f"ppk2: {e}", code="meter_failed") from e
        out = array("d")
        for i in range(n):  # µA -> A, averaged down to the rate asked
            chunk = raw[i * block : (i + 1) * block]
            out.append(math.fsum(chunk) / len(chunk) / 1e6)
        return Series(self.NATIVE_HZ / block, out, started)

    def close(self) -> None:
        if self._api is not None:
            try:
                self._api.stop_measuring()
                self._api.ser.close()
            except Exception:
                pass
            self._api = None

    @staticmethod
    def requires(settings: dict | None = None) -> list[Requirement]:
        return [Requirement("access", "usb", "the PPK2")]

    def requirements(self) -> list[Requirement]:
        return self.requires()

    def self_check(self) -> list[tuple[bool, str]]:
        try:
            port = self._resolve_port()
        except DriverError as e:
            return [(False, str(e))]
        return [(True, f"ppk2 on {port} ({self.mode} mode, {self.voltage_mv} mV)")]


class FakeMeter(_Meter):
    """The fake lab's meter: the fake board's current, from its state.

    ``current`` (default 10uA) while the board is powered and running an image, ``currents``
    keyed by an image substring (like ``banners``) to model firmware variants, 0 while it is off.
    ``noise`` is a relative spread (default 0.05). Sampling takes as long as on hardware.
    """

    name = "fake"

    def __init__(
        self,
        board: str = "fake",
        state_dir: str | None = None,
        noise: float = 0.05,
        actions: ActionLog | None = None,
        **_: object,
    ):
        from jigworks.station.drivers.fake import FakeBoard

        super().__init__(actions)
        self.board = FakeBoard(board, state_dir)
        self.noise = float(noise)
        self._rng = random.Random(board)

    def _current(self) -> float:
        state = self.board.read()
        if not state.get("powered", True) or state.get("plugged", True) is False:
            return 0.0
        image = state.get("image") or ""
        for key, cur in (state.get("currents") or {}).items():
            if key in image:
                return float(parse_quantity(cur).value)
        return float(parse_quantity(state.get("current", "10uA")).value)

    def _sample(self, hz: float, seconds: float, n: int) -> Series:
        started = time.monotonic()
        base = self._current()
        time.sleep(seconds)
        g = self._rng.gauss
        values = array("d", (max(0.0, base * (1 + self.noise * g(0, 1))) for _ in range(n)))
        return Series(hz, values, started)


def _ohms(v: str | float) -> float:
    s = str(v).strip()
    for suffix in ("ohms", "ohm", "Ω", "R"):
        if s.endswith(suffix):
            s = s[: -len(suffix)].strip()
            break
    try:
        q = parse_quantity(s) if s and s[-1].isalpha() else parse_quantity(float(s))
    except ValueError:
        q = None
    if q is None or q.unit.base != "" or q.value <= 0:
        raise DriverError(f"shunt {v!r}: expected ohms like 10 or 10ohm", code="bad_config")
    return float(q.value)


class Ina219Meter(_Meter):
    """TI INA219 on the bench host's I2C bus (``smbus2``), reading the shunt voltage.

    The INA219 measures the shunt voltage in 10 uV steps, so the shunt sets the resolution and
    the range: the 0.1 ohm resistor on common modules gives 100 uA steps (fine for mA, useless
    for sleep current); 10 ohm gives 1 uA steps up to 4 mA on the 40 mV range. A bigger shunt
    drops more voltage when the board draws more (10 ohm x 15 mA = 150 mV off the supply), and
    currents beyond the range read as its maximum.

    ``average`` (1..128) averages that many conversions on the chip per reading: less noise,
    lower rate (12-bit conversions take 532 us each).

    ``offset`` is subtracted from every reading: the chip's zero error, up to 100 uV across the
    shunt (10 uA at 10 ohm). Measure it as the reading with the board unpowered.
    """

    name = "ina219"
    RANGES = {"40mV": 0b00, "80mV": 0b01, "160mV": 0b10, "320mV": 0b11}
    AVERAGES = {
        1: 0b0011,
        2: 0b1001,
        4: 0b1010,
        8: 0b1011,
        16: 0b1100,
        32: 0b1101,
        64: 0b1110,
        128: 0b1111,
    }
    CONVERSION_S = 532e-6
    REG_CONFIG, REG_SHUNT = 0x00, 0x01
    SHUNT_LSB_V = 10e-6

    def __init__(
        self,
        shunt: str | float = 0.1,
        bus: int = 1,
        address: int | str = 0x40,
        range: str = "40mV",
        average: int = 1,
        offset: str | float = 0.0,
        actions: ActionLog | None = None,
        **_: object,
    ):
        super().__init__(actions)
        self.shunt = _ohms(shunt)
        self.offset = _amps(offset)
        self.bus = int(bus)
        self.address = int(address, 0) if isinstance(address, str) else int(address)
        if range not in self.RANGES:
            raise DriverError(f"ina219 range is one of {', '.join(self.RANGES)}", code="bad_config")
        if int(average) not in self.AVERAGES:
            raise DriverError("ina219 average is 1, 2, 4, ... 128", code="bad_config")
        self.range = range
        self.average = int(average)
        self.max_rate_hz = 1.0 / (self.CONVERSION_S * self.average)
        self._smbus: Any = None

    @property
    def resolution_a(self) -> float:
        return self.SHUNT_LSB_V / self.shunt

    @property
    def full_scale_a(self) -> float:
        return float(parse_quantity(self.range).value) / self.shunt

    def _config_word(self) -> int:
        # BRNG=0 (16 V), PGA, BADC 12-bit, SADC (averaging), MODE=101 (shunt, continuous)
        return (
            (self.RANGES[self.range] << 11)
            | (0b0011 << 7)
            | (self.AVERAGES[self.average] << 3)
            | 0b101
        )

    def _open(self) -> Any:
        if self._smbus is not None:
            return self._smbus
        try:
            from smbus2 import SMBus  # pyright: ignore[reportMissingImports]
        except ImportError as e:
            raise DriverError(
                "the ina219 meter needs smbus2: pip install 'jigworks[hardware]'",
                code="tool_missing",
            ) from e
        try:
            bus = SMBus(self.bus)
            word = self._config_word()
            bus.write_i2c_block_data(self.address, self.REG_CONFIG, [word >> 8, word & 0xFF])
        except (OSError, FileNotFoundError) as e:
            raise DriverError(
                f"ina219 at 0x{self.address:02x} on i2c-{self.bus}: {e}", code="meter_failed"
            ) from e
        self._smbus = bus
        return bus

    def _read_shunt(self, bus: Any) -> float:
        hi, lo = bus.read_i2c_block_data(self.address, self.REG_SHUNT, 2)  # MSB first
        raw = (hi << 8) | lo
        if raw & 0x8000:
            raw -= 1 << 16
        return raw * self.SHUNT_LSB_V / self.shunt - self.offset

    def _sample(self, hz: float, seconds: float, n: int) -> Series:
        bus = self._open()
        out = array("d")
        try:
            started = time.monotonic()
            for i in range(n):
                wait = started + i / hz - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                out.append(self._read_shunt(bus))
            elapsed = time.monotonic() - started
        except OSError as e:
            self.close()
            raise DriverError(f"ina219: {e}", code="meter_failed") from e
        # readings are paced, not clocked by the chip: if the bus fell behind, say so in the rate
        actual = n / elapsed if elapsed > 0 else hz
        return Series(actual if abs(actual - hz) / hz > 0.05 else hz, out, started)

    def close(self) -> None:
        if self._smbus is not None:
            with contextlib.suppress(OSError):
                self._smbus.close()
            self._smbus = None

    @staticmethod
    def requires(settings: dict | None = None) -> list[Requirement]:
        return [Requirement("access", "i2c", "the INA219")]

    def requirements(self) -> list[Requirement]:
        return self.requires()

    def self_check(self) -> list[tuple[bool, str]]:
        try:
            bus = self._open()
            hi, lo = bus.read_i2c_block_data(self.address, self.REG_CONFIG, 2)
        except (DriverError, OSError) as e:
            return [(False, str(e))]
        finally:
            self.close()
        if ((hi << 8) | lo) != self._config_word():
            return [
                (False, f"ina219 at 0x{self.address:02x}: config didn't stick (another device?)")
            ]
        what = (
            f"ina219 at 0x{self.address:02x} on i2c-{self.bus}: {self.shunt:g} ohm shunt, "
            f"{self.resolution_a * 1e6:g} uA steps up to {self.full_scale_a * 1e3:g} mA"
        )
        if self.offset:
            what += f", less {self.offset * 1e6:g} uA offset"
        out = [(True, what)]
        if self.resolution_a > 10e-6:
            out.append(
                (True, "note: steps this coarse can't resolve sleep currents; see the bench guide")
            )
        return out
