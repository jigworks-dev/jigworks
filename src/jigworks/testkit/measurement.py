"""Measurements and validators."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from jigworks.plan.models import Limit
from jigworks.records.models import Bound, MeasurementRecord
from jigworks.util.quantity import Quantity, Unit, parse_quantity, parse_unit


class ValidatorError(ValueError):
    """A validator that can't be applied (a test defect, not a measurement failure)."""


def _num(v: Any, unit: Unit | None) -> float:
    """A bound in SI base: bare numbers are base; strings carry units that must match."""
    if isinstance(v, bool):
        raise ValidatorError(f"{v!r} is not a number")
    if isinstance(v, int | float):
        return float(v)
    if isinstance(v, Quantity):
        q = v
    else:
        try:
            q = parse_quantity(str(v))
        except ValueError as e:
            raise ValidatorError(str(e)) from e
    if unit is not None and q.unit.base and unit.base != q.unit.base:
        raise ValidatorError(
            f"limit {v!r} is in {q.unit.base or 'no unit'} but the measurement is in {unit.base}"
        )
    return q.value


@dataclass
class Validator:
    """One check. ``kind`` is range | equals | matches | within_pct | custom."""

    kind: str
    lo: Any = None
    hi: Any = None
    marginal_lo: Any = None
    marginal_hi: Any = None
    value: Any = None
    pct: float | None = None
    fn: Callable[[Any], bool] | None = None
    label: str = ""

    def resolve(self, unit: Unit | None) -> Validator:
        """Convert bounds to SI base numbers (raises ValidatorError on unit mismatch)."""
        if self.kind == "range":
            return Validator(
                "range",
                lo=None if self.lo is None else _num(self.lo, unit),
                hi=None if self.hi is None else _num(self.hi, unit),
                marginal_lo=None if self.marginal_lo is None else _num(self.marginal_lo, unit),
                marginal_hi=None if self.marginal_hi is None else _num(self.marginal_hi, unit),
            )
        if self.kind == "within_pct":
            return Validator("within_pct", value=_num(self.value, unit), pct=self.pct)
        if self.kind == "equals" and isinstance(self.value, str) and unit is not None and unit.base:
            try:
                return Validator("equals", value=_num(self.value, unit))
            except ValidatorError:
                return self
        return self

    def check(self, v: Any) -> tuple[bool, bool]:
        """(passes, marginal)."""
        if self.kind == "range":
            if not isinstance(v, int | float) or isinstance(v, bool):
                return False, False
            ok = (self.lo is None or v >= self.lo) and (self.hi is None or v <= self.hi)
            marginal = ok and (
                (self.marginal_lo is not None and v < self.marginal_lo)
                or (self.marginal_hi is not None and v > self.marginal_hi)
            )
            return ok, marginal
        if self.kind == "equals":
            if isinstance(self.value, float) and isinstance(v, int | float):
                return abs(v - self.value) <= 1e-12 * max(1.0, abs(self.value)), False
            return v == self.value, False
        if self.kind == "matches":
            return isinstance(v, str) and re.search(self.value, v) is not None, False
        if self.kind == "within_pct":
            if not isinstance(v, int | float) or self.value == 0:
                return False, False
            return abs(v - self.value) / abs(self.value) * 100 <= (self.pct or 0), False
        if self.kind == "custom" and self.fn is not None:
            return bool(self.fn(v)), False
        return False, False

    def bounds(self) -> tuple[list[Bound], list[Bound]]:
        if self.kind == "range":
            b = []
            if self.lo is not None:
                b.append(Bound(op=">=", value=self.lo))
            if self.hi is not None:
                b.append(Bound(op="<=", value=self.hi))
            m = []
            if self.marginal_lo is not None:
                m.append(Bound(op=">=", value=self.marginal_lo))
            if self.marginal_hi is not None:
                m.append(Bound(op="<=", value=self.marginal_hi))
            return b, m
        if self.kind == "equals":
            return [Bound(op="==", value=self.value)], []
        if self.kind == "matches":
            return [Bound(op="matches", value=self.value)], []
        if self.kind == "within_pct":
            return [Bound(op="within_pct", value=self.pct, of=self.value)], []
        return [Bound(op="==", value=f"custom:{self.label or 'fn'}")], []


@dataclass
class Measurement:
    """A declared measurement: name, unit, optional dimensions and default validators."""

    name: str
    unit: Unit = field(default_factory=lambda: parse_unit(""))
    dimensions: tuple[str, ...] = ()
    validators: list[Validator] = field(default_factory=list)
    docstring: str = ""

    def with_unit(self, unit: Unit | str) -> Measurement:
        self.unit = parse_unit(unit) if isinstance(unit, str) else unit
        return self

    def with_dimensions(self, *dims: str) -> Measurement:
        self.dimensions = dims
        return self

    def doc(self, text: str) -> Measurement:
        self.docstring = text
        return self

    def in_range(
        self,
        minimum: Any = None,
        maximum: Any = None,
        *,
        marginal_min: Any = None,
        marginal_max: Any = None,
    ) -> Measurement:
        self.validators.append(Validator("range", minimum, maximum, marginal_min, marginal_max))
        return self

    def equals(self, value: Any) -> Measurement:
        self.validators.append(Validator("equals", value=value))
        return self

    def matches(self, regex: str) -> Measurement:
        re.compile(regex)
        self.validators.append(Validator("matches", value=regex))
        return self

    def within_pct(self, reference: Any, pct: float) -> Measurement:
        self.validators.append(Validator("within_pct", value=reference, pct=pct))
        return self

    def with_validator(self, fn: Callable[[Any], bool], label: str = "") -> Measurement:
        self.validators.append(
            Validator("custom", fn=fn, label=label or getattr(fn, "__name__", "fn"))
        )
        return self


def validators_from_limit(limit: Limit) -> list[Validator]:
    out = []
    if any(v is not None for v in (limit.min, limit.max, limit.marginal_min, limit.marginal_max)):
        out.append(Validator("range", limit.min, limit.max, limit.marginal_min, limit.marginal_max))
    if limit.equals is not None:
        out.append(Validator("equals", value=limit.equals))
    if limit.regex is not None:
        out.append(Validator("matches", value=limit.regex))
    return out


def limit_units(limit: Limit) -> set[str]:
    bases = set()
    for v in (limit.min, limit.max, limit.marginal_min, limit.marginal_max):
        if isinstance(v, str):
            try:
                base = parse_quantity(v).unit.base
            except ValueError:
                continue
            if base:
                bases.add(base)
    return bases


def to_si(value: Any, unit: Unit) -> Any:
    """``t.measure`` value -> stored value. Numbers are SI base; strings with units are parsed."""
    if isinstance(value, Quantity):
        if unit.base and value.unit.base != unit.base:
            raise ValidatorError(f"value {value} is not in {unit.base}")
        return value.value
    if isinstance(value, str) and unit.base:
        try:
            q = parse_quantity(value)
        except ValueError:
            return value
        if q.unit.base == unit.base:
            return q.value
    return value


def shown(value: Any, unit: Unit) -> str:
    """A stored (SI) value in its measurement's unit, for messages: ``774.5uA``."""
    if isinstance(value, int | float) and not isinstance(value, bool) and unit.base:
        return f"{unit.from_base(value):.4g}{unit.name}"
    return f"{value}{unit.base}"


def evaluate(
    m: Measurement, value: Any, validators: list[Validator], source: str
) -> MeasurementRecord:
    """Apply ``validators`` (already chosen: test defaults or plan limits) to a value."""
    rec = MeasurementRecord(
        name=m.name,
        value=value,
        unit=m.unit.base,
        display_unit=m.unit.name,
        dimensions=list(m.dimensions),
        limit_source=source if validators else "none",  # type: ignore[arg-type]
    )
    if value is None:
        rec.outcome = "unset"
        for v in validators:
            b, mg = v.resolve(m.unit).bounds()
            rec.validators += b
            rec.marginal += mg
        return rec
    ok_all, marginal_any = True, False
    for v in validators:
        rv = v.resolve(m.unit)
        ok, marginal = rv.check(value)
        b, mg = rv.bounds()
        rec.validators += b
        rec.marginal += mg
        ok_all &= ok
        marginal_any |= marginal
    rec.outcome = "pass" if ok_all else "fail"
    rec.is_marginal = ok_all and marginal_any
    return rec
