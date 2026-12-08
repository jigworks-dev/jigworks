from __future__ import annotations

import sys
from array import array

import pytest

from jigworks.station.drivers.base import DriverError
from jigworks.station.drivers.fake import FakeBoard
from jigworks.station.drivers.meter import FakeMeter, Ppk2Meter, Series


def test_series_stats_csv_and_wire():
    s = Series(1000.0, array("d", [i * 1e-6 for i in range(1, 101)]), started_at=5.0)
    assert len(s) == 100 and s.duration_s == pytest.approx(0.1)
    assert s.mean() == pytest.approx(50.5e-6)
    assert (s.min(), s.max(), s.p99()) == pytest.approx((1e-6, 100e-6, 99e-6))
    assert s.charge() == pytest.approx(50.5e-6 * 0.1)
    lines = s.csv().splitlines()
    assert lines[0] == "t_s,current_A" and lines[2] == "0.001000,2.000000e-06"
    back = Series.from_wire(s.to_wire())
    assert back.rate_hz == 1000.0 and back.started_at == 5.0
    assert back.values.tolist() == pytest.approx(s.values.tolist(), rel=1e-6)  # float32
    with pytest.raises(ValueError):
        Series(10.0).mean()


@pytest.mark.parametrize(
    ("rate", "duration", "match"),
    [("1MHz", "1s", "at most"), ("10kHz", "0s", "no samples"), ("10V", "1s", "frequency")],
)
def test_sample_arguments(tmp_path, rate, duration, match):
    with pytest.raises(DriverError, match=match) as e:
        FakeMeter("m", state_dir=str(tmp_path)).sample(rate, duration)
    assert e.value.code == "bad_config"


def test_fake_meter_follows_the_board(tmp_path):
    board = FakeBoard("m", tmp_path)
    board.reset(image="app/zephyr.hex", current="12uA", currents={"nosleep": "3mA"}, powered=True)
    m = FakeMeter("m", state_dir=str(tmp_path), noise=0.01)
    s = m.sample("1kHz", "50ms")
    assert len(s) == 50 and s.mean() == pytest.approx(12e-6, rel=0.02)
    board.update(image="nosleep/zephyr.hex")
    assert m.read("10ms") == pytest.approx(3e-3, rel=0.02)
    board.update(powered=False)
    assert m.read("10ms") == 0.0


class StandInPPK2:
    """ppk2-api's PPK2_API, enough for the driver: 100 kHz of 5 uA then 15 uA, alternating."""

    calls: list = []

    def __init__(self, port, **kw):
        self.calls.append(("open", port))
        self.ser = self

    @staticmethod
    def list_devices():
        return ["/dev/ttyACM9"]

    def get_modifiers(self):
        self.calls.append(("modifiers",))

    def use_source_meter(self):
        self.calls.append(("source",))

    def use_ampere_meter(self):
        self.calls.append(("ampere",))

    def set_source_voltage(self, mv):
        self.calls.append(("voltage", mv))

    def toggle_DUT_power(self, state):
        self.calls.append(("dut", state))

    def start_measuring(self):
        self.n = 0

    def stop_measuring(self):
        pass

    def get_data(self):
        return b"x"

    def get_samples(self, buf):
        out = [5.0 if (self.n + i) % 2 == 0 else 15.0 for i in range(1000)]
        self.n += 1000
        return out, []

    def close(self):
        self.calls.append(("close",))


def test_ppk2_averages_down_and_converts(monkeypatch):
    StandInPPK2.calls = []
    monkeypatch.setattr(Ppk2Meter, "_lib", staticmethod(lambda: StandInPPK2))
    m = Ppk2Meter(mode="source", voltage="3.3V")
    s = m.sample("50kHz", "10ms")  # blocks of 2 native samples: 5 and 15 uA
    assert len(s) == 500 and s.rate_hz == 50_000
    assert s.min() == s.max() == pytest.approx(10e-6)
    assert StandInPPK2.calls[:5] == [
        ("open", "/dev/ttyACM9"),
        ("modifiers",),
        ("source",),
        ("voltage", 3300),
        ("dut", "ON"),
    ]
    assert m.self_check() == [(True, "ppk2 on /dev/ttyACM9 (source mode, 3300 mV)")]
    m.close()
    assert StandInPPK2.calls[-1] == ("close",)


def test_ppk2_no_data_is_a_station_fault(monkeypatch):
    class Silent(StandInPPK2):
        def get_data(self):
            return b""

    monkeypatch.setattr(Ppk2Meter, "_lib", staticmethod(lambda: Silent))
    monkeypatch.setattr("jigworks.station.drivers.meter.time.sleep", lambda s: None)
    clock = iter(range(0, 10_000))
    monkeypatch.setattr("jigworks.station.drivers.meter.time.monotonic", lambda: next(clock))
    with pytest.raises(DriverError, match="0 of 1000 samples") as e:
        Ppk2Meter().sample("10kHz", "10ms")
    assert e.value.code == "meter_failed"


def test_ppk2_bad_settings():
    with pytest.raises(DriverError, match="mode"):
        Ppk2Meter(mode="volt")
    with pytest.raises(DriverError, match=r"0\.8V\.\.5V"):
        Ppk2Meter(voltage="12V")


class StandInBus:
    """smbus2.SMBus with an INA219 at 0x40: the shunt register reads ``raw`` (10 uV steps)."""

    def __init__(self, raw: int = 5):
        self.raw = raw
        self.config = [0x39, 0x9F]  # the chip's power-on default
        self.reads = 0
        self.closed = False

    def write_i2c_block_data(self, addr, reg, data):
        if addr != 0x40:
            raise OSError(121, "Remote I/O error")
        assert reg == 0x00
        self.config = list(data)

    def read_i2c_block_data(self, addr, reg, n):
        if addr != 0x40:
            raise OSError(121, "Remote I/O error")  # what Linux says when nothing ACKs
        assert n == 2
        if reg == 0x00:
            return self.config
        self.reads += 1
        v = self.raw & 0xFFFF
        return [v >> 8, v & 0xFF]

    def close(self):
        self.closed = True


@pytest.fixture
def i2c(monkeypatch):
    """A stand-in smbus2 whose bus 1 holds an INA219 at 0x40."""
    import types

    bus = StandInBus()
    opened: list[int] = []

    def smbus(n):
        opened.append(n)
        return bus

    monkeypatch.setitem(sys.modules, "smbus2", types.SimpleNamespace(SMBus=smbus))
    bus.opened = opened
    return bus


def test_ina219_reads_the_shunt(i2c):
    from jigworks.station.drivers.meter import Ina219Meter

    bus = i2c
    bus.raw = 5  # 50 uV
    m = Ina219Meter(shunt="10ohm")
    s = m.sample("1kHz", "20ms")
    assert len(s) == 20 and bus.reads == 20
    assert s.mean() == pytest.approx(5e-6)  # 50 uV / 10 ohm
    bus.raw = -3  # negative: current flowing back
    assert m.read("5ms") == pytest.approx(-3e-6)
    assert (m.resolution_a, m.full_scale_a) == pytest.approx((1e-6, 4e-3))
    # 40 mV range, 12-bit bus, 1 sample, shunt continuous
    assert bus.config == [0x01, 0x9D] and bus.opened == [1]
    m.close()
    assert bus.closed


def test_ina219_rate_and_settings():
    from jigworks.station.drivers.meter import Ina219Meter

    m = Ina219Meter(shunt=10, average=8, range="80mV")
    assert m.max_rate_hz == pytest.approx(1 / (8 * 532e-6))
    with pytest.raises(DriverError, match="at most"):
        m.sample("1kHz", "1s")
    assert m._config_word() == (0b01 << 11) | (0b0011 << 7) | (0b1011 << 3) | 0b101
    for bad in ({"shunt": "0"}, {"shunt": "ten"}, {"range": "50mV"}, {"average": 3}):
        with pytest.raises(DriverError) as e:
            Ina219Meter(**bad)
        assert e.value.code == "bad_config"
    assert Ina219Meter(address="0x41").address == 0x41
    with pytest.raises(DriverError, match="amps"):
        Ina219Meter(offset="3mV")


def test_ina219_subtracts_its_offset(i2c):
    from jigworks.station.drivers.meter import Ina219Meter

    i2c.raw = 5  # 50 uV: 5 uA at 10 ohm, 3 of it the chip's zero error
    m = Ina219Meter(shunt=10, offset="3uA")
    assert m.read("5ms") == pytest.approx(2e-6)
    assert m.self_check()[0][1].endswith("up to 4 mA, less 3 uA offset")


def test_ina219_self_check(i2c):
    from jigworks.station.drivers.meter import Ina219Meter

    ok = Ina219Meter(shunt="10R").self_check()
    assert ok == [(True, "ina219 at 0x40 on i2c-1: 10 ohm shunt, 1 uA steps up to 4 mA")]
    coarse = Ina219Meter().self_check()  # the module's own 0.1 ohm
    assert coarse[0][0] and "100 uA steps" in coarse[0][1] and "can't resolve" in coarse[1][1]
    assert Ina219Meter(address=0x41).self_check()[0][0] is False  # nothing answers there
