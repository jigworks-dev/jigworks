"""The gate rule grammar: a tiny expression language, not a programming language.

::

    rule        := "passed" | comparison ("and" comparison)*
    comparison  := operand OP literal
    operand     := "value" | "delta" | "delta_pct"
    OP          := "<=" | "<" | ">=" | ">" | "==" | "!="
    literal     := number with optional unit, e.g. 1.0, 2KiB, 15uA

``value`` is the measurement in this run; ``delta`` is value minus baseline; ``delta_pct`` is
``100 * delta / baseline``. Parsed by hand; nothing is ever ``eval``-ed.
"""

from __future__ import annotations

import operator
import re
from collections.abc import Callable
from dataclasses import dataclass

from jigworks.util.quantity import parse_quantity

OPERANDS = ("value", "delta", "delta_pct")
_OPS: dict[str, Callable[[float, float], bool]] = {
    "<=": operator.le,
    "<": operator.lt,
    ">=": operator.ge,
    ">": operator.gt,
    "==": operator.eq,
    "!=": operator.ne,
}
_CMP_RE = re.compile(r"^\s*([a-z_]+)\s*(<=|>=|==|!=|<|>)\s*(\S+)\s*$")


class RuleError(ValueError):
    pass


@dataclass(frozen=True)
class Comparison:
    operand: str
    op: str
    limit: float

    def holds(self, x: float) -> bool:
        return _OPS[self.op](x, self.limit)

    def __str__(self) -> str:
        return f"{self.operand} {self.op} {self.limit:g}"


@dataclass(frozen=True)
class Rule:
    passed: bool
    comparisons: tuple[Comparison, ...] = ()

    @property
    def needs_baseline(self) -> bool:
        return any(c.operand != "value" for c in self.comparisons)


def parse_rule(text: str) -> Rule:
    text = text.strip()
    if text == "passed":
        return Rule(passed=True)
    if not text:
        raise RuleError("empty rule")
    comparisons = []
    for part in re.split(r"\s+and\s+", text):
        m = _CMP_RE.match(part)
        if not m:
            raise RuleError(
                f"cannot parse {part!r}; expected e.g. 'delta_pct <= 1.0' or 'value < 64KiB'"
            )
        operand, op, literal = m.groups()
        if operand not in OPERANDS:
            raise RuleError(f"unknown operand {operand!r}; use one of {', '.join(OPERANDS)}")
        try:
            limit = parse_quantity(literal).value
        except ValueError as e:
            raise RuleError(str(e)) from e
        comparisons.append(Comparison(operand, op, limit))
    return Rule(passed=False, comparisons=tuple(comparisons))
