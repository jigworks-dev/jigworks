from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from jigworks.util.quantity import parse_quantity, parse_unit
from jigworks.util.timefmt import format_duration, parse_duration
from jigworks.util.yamlio import load_yaml


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("10m", 600), ("2s", 2), ("500ms", 0.5), ("1h30m", 5400), (30, 30), ("1.5s", 1.5), ("7", 7)],
)
def test_parse_duration(text, seconds):
    assert parse_duration(text) == pytest.approx(seconds)


@pytest.mark.parametrize("bad", ["", "10x", "m10", "1h 30m", True, -1])
def test_parse_duration_rejects(bad):
    with pytest.raises(ValueError):
        parse_duration(bad)


@given(st.integers(min_value=0, max_value=10**6))
def test_duration_roundtrip_seconds(n):
    assert parse_duration(f"{n}s") == n
    assert format_duration(n)


@pytest.mark.parametrize(
    ("text", "value", "base"),
    [
        ("15uA", 1.5e-5, "A"),
        ("15µA", 1.5e-5, "A"),
        ("2s", 2.0, "s"),
        ("10kHz", 1e4, "Hz"),
        ("2%", 2.0, "%"),
        ("4KiB", 4096.0, "B"),
        ("64kB", 64000.0, "B"),
        ("10min", 600.0, "s"),
        ("3.3V", 3.3, "V"),
        ("-40dBm", -40.0, "dBm"),
        (5, 5.0, ""),
    ],
)
def test_parse_quantity(text, value, base):
    q = parse_quantity(text)
    assert q.value == pytest.approx(value, rel=1e-12)
    assert q.unit.base == base


def test_quantity_exact_decimal_scaling():
    assert parse_quantity("15uA").value == 1.5e-05
    assert parse_quantity("12uA").value == 1.2e-05


@pytest.mark.parametrize("bad", ["15 furlongs", "kA%", "1.2.3V", "m%", "5KiA"])
def test_parse_quantity_rejects(bad):
    with pytest.raises(ValueError):
        parse_quantity(bad)


def test_unit_display_roundtrip():
    u = parse_unit("uA")
    assert u.from_base(u.to_base(15)) == pytest.approx(15)


def test_yaml_lint_anchors_and_ambiguous_scalars():
    y = load_yaml("a: &x 1\nb: *x\nc: yes\nd: 'no'\ne: [on]\n")
    msgs = [e.message for e in y.lint]
    assert any("anchors" in m for m in msgs)
    assert sum("ambiguous" in m for m in msgs) == 2  # c and e[0]; quoted d is fine
    assert y.data["c"] == "yes"  # YAML 1.2: a string, never a boolean


def test_yaml_lines():
    y = load_yaml("a:\n  b:\n    - x\n    - y\n")
    assert y.line_for(("a", "b", 1)) == 4
    assert y.line_for(("a", "missing")) == 2
