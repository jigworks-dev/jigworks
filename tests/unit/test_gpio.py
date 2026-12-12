from __future__ import annotations

import time

import pytest

from jigworks.station.drivers.base import DriverError
from jigworks.station.drivers.gpio import EdgeTimeout, FakeGpio

LINES = {
    "button": {"line": 17, "direction": "out"},
    "led": {"line": 27, "direction": "in"},
}


def fake(**kw) -> FakeGpio:
    return FakeGpio(LINES, echo={"button": "led"}, echo_delay="20ms", **kw)


def test_set_then_wait_edge_measures_the_board():
    g = fake()
    t0 = g.set("button", 1)
    t1 = g.wait_edge("led", "rising", timeout="1s")
    returned = time.monotonic()
    # the edge's own time: at least the 20 ms echo after the set, and no later than the call
    # returned (how late the echo thread wakes is up to the runner; macOS CI ~100 ms)
    assert 0.015 < t1 - t0 <= returned - t0 < 1.0
    assert g.get("led") == 1 and g.get("button") == 1


def test_an_edge_before_the_wait_is_still_seen():
    # over the network the response can beat the wait_edge call
    g = fake()
    g.set("button", 1)
    time.sleep(0.5)  # the 20 ms echo, woken up to ~100 ms late on macOS CI (0.1 s flaked)
    assert g.wait_edge("led", "rising", timeout="10ms") > 0


def test_waiting_again_returns_the_next_edge():
    g = FakeGpio(LINES)
    for v in (1, 0, 1):
        g.drive("led", v)
        time.sleep(0.01)
    a = g.wait_edge("led", "both", timeout=0.1, after=0)
    b = g.wait_edge("led", "both", timeout=0.1)
    c = g.wait_edge("led", "rising", timeout=0.1)
    assert a < b < c
    with pytest.raises(EdgeTimeout) as e:
        g.wait_edge("led", "both", timeout=0.05)
    assert e.value.code == "edge_timeout"


def test_edge_kinds_filter():
    g = fake()
    g.set("button", 1)
    with pytest.raises(EdgeTimeout):
        g.wait_edge("led", "falling", timeout=0.1)
    g.set("button", 0)
    g.wait_edge("led", "falling", timeout=0.5)


@pytest.mark.parametrize(
    ("call", "match"),
    [
        (lambda g: g.set("led", 1), "is an input"),
        (lambda g: g.wait_edge("button"), "is an output"),
        (lambda g: g.get("nope"), "no gpio line 'nope'"),
        (lambda g: g.wait_edge("led", "up"), "edge is one of"),
    ],
)
def test_misuse_is_a_config_error(call, match):
    with pytest.raises(DriverError, match=match) as e:
        call(fake())
    assert e.value.code == "bad_config"


def test_bad_line_config():
    with pytest.raises(DriverError, match="direction"):
        FakeGpio({"x": {"line": 1, "direction": "sideways"}})
    with pytest.raises(DriverError, match="expected"):
        FakeGpio({"x": 17})
    with pytest.raises(DriverError, match="drive"):
        FakeGpio({"x": {"line": 1, "direction": "out", "drive": "strong"}})
    with pytest.raises(DriverError, match="drive"):  # inputs don't drive
        FakeGpio({"x": {"line": 1, "direction": "in", "drive": "open_drain"}})


def test_gpiod_requests_open_drain_outputs(monkeypatch):
    """An open-drain line only pulls low: a 3.3 V host pressing a 3.0 V board's button."""
    import enum
    import sys
    import types

    from jigworks.station.drivers.gpio import GpiodGpio

    line = types.SimpleNamespace(
        **{
            n: enum.Enum(n, members)
            for n, members in {
                "Bias": "AS_IS PULL_UP PULL_DOWN DISABLED",
                "Direction": "INPUT OUTPUT",
                "Drive": "PUSH_PULL OPEN_DRAIN OPEN_SOURCE",
                "Edge": "NONE BOTH",
                "Value": "INACTIVE ACTIVE",
            }.items()
        }
    )
    requested = {}

    def request_lines(chip, consumer, config):
        requested.update(config)
        return object()

    gpiod = types.SimpleNamespace(
        LineSettings=lambda **kw: kw, request_lines=request_lines, line=line
    )
    monkeypatch.setitem(sys.modules, "gpiod", gpiod)
    monkeypatch.setitem(sys.modules, "gpiod.line", line)
    GpiodGpio(
        {
            "button": {"line": 17, "direction": "out", "active_low": True, "drive": "open_drain"},
            "reset": {"line": 22, "direction": "out"},
            "led": {"line": 27, "direction": "in", "active_low": True},
        }
    )._request()
    assert requested[17]["drive"] is line.Drive.OPEN_DRAIN and requested[17]["active_low"]
    assert requested[22]["drive"] is line.Drive.PUSH_PULL
    assert "drive" not in requested[27] and requested[27]["edge_detection"] is line.Edge.BOTH


def test_edge_timeout_is_the_codes_fault():
    from jigworks.testkit.diagnosers import diagnose_exception

    d = diagnose_exception(EdgeTimeout("led", "rising", 0.1), "p", "main", True)
    assert (d.code, d.kind) == ("edge_timeout", "code")


def test_agent_runs_instrument_calls_alongside_board_ops():
    import threading

    from jigworks.remote.agent import Lease

    lease = Lease.__new__(Lease)  # only the operation bookkeeping
    lease.ops = threading.Lock()
    lease._inflight = 0
    lease._idle = threading.Condition()
    order: list[str] = []
    in_flash = threading.Event()
    release = threading.Event()

    def flash():
        with lease.operation("flash"):
            in_flash.set()
            release.wait(2)
            order.append("flash done")

    th = threading.Thread(target=flash)
    th.start()
    in_flash.wait(2)
    with lease.operation("meter/read"):  # doesn't wait for the flash
        order.append("meter read")
    assert not lease.ops.acquire(blocking=False)  # a second board op would wait
    ended = threading.Event()

    def teardown():
        with lease.ops:
            lease.wait_idle(5)
            ended.set()

    td = threading.Thread(target=teardown)
    td.start()
    assert not ended.wait(0.1)
    release.set()
    th.join(2)
    td.join(2)
    assert ended.is_set() and order == ["meter read", "flash done"]
