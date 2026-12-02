from __future__ import annotations

import pytest

from jigworks.plan.selectors import (
    SelectorError,
    compare_revisions,
    parse_requires,
    parse_selector,
    target_matches,
)


@pytest.mark.parametrize(
    ("a", "b", "cmp"),
    [
        ("B", "A", 1),
        ("A", "A", 0),
        ("a", "B", -1),
        ("1.10", "1.9", 1),
        ("2", "2.0", 0),
        ("10", "9", 1),
    ],
)
def test_compare_revisions(a, b, cmp):
    assert compare_revisions(a, b) == cmp


def test_compare_mixed_schemes_raises():
    with pytest.raises(SelectorError):
        compare_revisions("B", "2")


LABELS = {"board": "nrf52840dk", "rev": "B", "radio": "ble", "meter": "ppk2-a"}


@pytest.mark.parametrize(
    ("requires", "ok"),
    [
        ({"board": "nrf52840dk"}, True),
        ({"board": "esp32"}, False),
        ({"board": ["esp32", "nrf52840dk"]}, True),
        ({"rev": ">=B"}, True),
        ({"rev": ">B"}, False),
        ({"rev": "<C"}, True),
        ({"rev": ">=2"}, False),  # mixed scheme never matches
        ({"meter": True}, True),
        ({"meter": False}, False),
        ({"shield": True}, False),
        ({"shield": False}, True),
        ({"board": "nrf52840dk", "radio": "ble", "rev": ">=A"}, True),
        ({}, True),
    ],
)
def test_selector_matches(requires, ok):
    assert parse_selector(requires).matches(LABELS) is ok


def test_selector_rejects_bad_revision():
    with pytest.raises(SelectorError):
        parse_selector({"rev": ">=B2x"})


def test_parse_requires_roles():
    sels = parse_requires([{"role": "central", "board": "a"}, {"role": "peripheral", "board": "b"}])
    assert [s.role for s in sels] == ["central", "peripheral"]
    with pytest.raises(SelectorError):
        parse_requires([{"role": "x"}, {"role": "x"}])


@pytest.mark.parametrize(
    ("build", "device", "ok"),
    [
        ("nrf52840dk/nrf52840", "nrf52840dk/nrf52840", True),
        ("nrf52840dk/nrf52840@B", "nrf52840dk/nrf52840@B", True),
        ("nrf52840dk/nrf52840@B", "nrf52840dk/nrf52840", False),
        ("nrf52840dk/nrf52840", "nrf52840dk/nrf52840@B", True),
        ("nrf52840dk/nrf52840", "nrf5340dk/nrf5340/cpuapp", False),
    ],
)
def test_target_matches(build, device, ok):
    assert target_matches(build, device) is ok
