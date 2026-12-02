"""Units and quantities (decision D10).

Values are stored in the unit's SI base (A, V, W, s, Hz, B, ...) and the declared unit is kept
for display, so a unit change never breaks a trend. ``Decimal`` is used while scaling so that
``15uA`` becomes exactly ``1.5e-05``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

# base unit -> human description
BASE_UNITS: dict[str, str] = {
    "A": "ampere",
    "V": "volt",
    "W": "watt",
    "J": "joule",
    "Ohm": "ohm",
    "F": "farad",
    "s": "second",
    "Hz": "hertz",
    "B": "byte",
    "bit": "bit",
    "%": "percent",
    "dB": "decibel",
    "dBm": "decibel-milliwatt",
    "C": "degree Celsius",
    "": "dimensionless",
}

SI_PREFIXES: dict[str, Decimal] = {
    "p": Decimal("1e-12"),
    "n": Decimal("1e-9"),
    "u": Decimal("1e-6"),
    "µ": Decimal("1e-6"),
    "m": Decimal("1e-3"),
    "": Decimal(1),
    "k": Decimal("1e3"),
    "M": Decimal("1e6"),
    "G": Decimal("1e9"),
}
BINARY_PREFIXES: dict[str, Decimal] = {
    "Ki": Decimal(1024),
    "Mi": Decimal(1024**2),
    "Gi": Decimal(1024**3),
}
# units that take no prefix
UNPREFIXED = {"%", "dB", "dBm", "C", ""}
# non-SI time units accepted for convenience
TIME_ALIASES: dict[str, Decimal] = {"min": Decimal(60), "h": Decimal(3600)}


@dataclass(frozen=True)
class Unit:
    """A display unit: ``Unit("uA", "A", 1e-6)``."""

    name: str
    base: str
    factor: float

    def to_base(self, value: float) -> float:
        return float(Decimal(repr(value)) * Decimal(repr(self.factor)))

    def from_base(self, value: float) -> float:
        return float(Decimal(repr(value)) / Decimal(repr(self.factor)))

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True)
class Quantity:
    """A value in SI base units plus the unit it was written in."""

    value: float
    unit: Unit

    @property
    def display_value(self) -> float:
        return self.unit.from_base(self.value)

    def __str__(self) -> str:
        return f"{self.display_value:g}{self.unit.name}"


def parse_unit(name: str) -> Unit:
    """Parse a unit name such as ``uA``, ``kHz``, ``KiB``, ``ms``, ``%`` or ``""``."""
    name = name.strip()
    if name in BASE_UNITS:
        return Unit(name, name, 1.0)
    if name in TIME_ALIASES:
        return Unit(name, "s", float(TIME_ALIASES[name]))
    for prefixes in (BINARY_PREFIXES, SI_PREFIXES):
        for prefix, factor in prefixes.items():
            if not prefix or not name.startswith(prefix):
                continue
            base = name[len(prefix) :]
            if base in BASE_UNITS and base not in UNPREFIXED:
                if prefixes is BINARY_PREFIXES and base not in ("B", "bit"):
                    continue
                canonical = "u" + base if prefix == "µ" else name
                return Unit(canonical, base, float(factor))
    raise ValueError(f"unknown unit {name!r}")


_QUANTITY_RE = re.compile(r"^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([A-Za-zµ%]*)\s*$")


def parse_quantity(value: str | int | float) -> Quantity:
    """Parse ``"15uA"``, ``"2s"``, ``"10kHz"``, ``"2%"`` or a bare number."""
    if isinstance(value, bool):
        raise ValueError(f"not a quantity: {value!r}")
    if isinstance(value, int | float):
        return Quantity(float(value), Unit("", "", 1.0))
    m = _QUANTITY_RE.match(value)
    if not m:
        raise ValueError(f"invalid quantity {value!r}; use a number and unit such as 15uA or 2s")
    unit = parse_unit(m.group(2))
    try:
        number = Decimal(m.group(1))
    except InvalidOperation as e:  # pragma: no cover - regex guards this
        raise ValueError(f"invalid number in {value!r}") from e
    return Quantity(float(number * Decimal(repr(unit.factor))), unit)


def convertible(a: Unit, b: Unit) -> bool:
    return a.base == b.base
