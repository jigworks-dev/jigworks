"""Unit constants for ``Measurement(...).with_unit(units.MICROAMP)``.

Bare numbers passed to ``t.measure`` and to validators are in the unit's SI base (A, s, B, Hz,
V, W); strings carry their own unit (``"15uA"``). The declared unit is used for display only.
"""

from __future__ import annotations

from jigworks.util.quantity import Unit, parse_unit

NONE = parse_unit("")
PERCENT = parse_unit("%")

SECOND = parse_unit("s")
MILLISECOND = parse_unit("ms")
MICROSECOND = parse_unit("us")
MINUTE = parse_unit("min")

AMPERE = parse_unit("A")
MILLIAMP = parse_unit("mA")
MICROAMP = parse_unit("uA")
NANOAMP = parse_unit("nA")

VOLT = parse_unit("V")
MILLIVOLT = parse_unit("mV")

WATT = parse_unit("W")
MILLIWATT = parse_unit("mW")
MICROWATT = parse_unit("uW")
JOULE = parse_unit("J")

HERTZ = parse_unit("Hz")
KILOHERTZ = parse_unit("kHz")
MEGAHERTZ = parse_unit("MHz")

BYTE = parse_unit("B")
KIBIBYTE = parse_unit("KiB")
MEBIBYTE = parse_unit("MiB")

DECIBEL = parse_unit("dB")
DBM = parse_unit("dBm")
CELSIUS = parse_unit("C")


def parse(name: str) -> Unit:
    return parse_unit(name)
