"""Selectors: label constraints a test requires, matched against device labels.

A constraint is one of:

* an exact value: ``board: nrf52840dk``
* a set: ``board: [nrf52840dk, nrf5340dk]``
* a revision comparison: ``rev: ">=B"`` (also ``>``, ``<=``, ``<``, ``==``, ``!=``)
* presence: ``meter: true`` (or absence: ``meter: false``)

Revisions compare single letters alphabetically and numeric or dotted revisions numerically.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_COMPARE_RE = re.compile(r"^(>=|<=|==|!=|>|<)\s*(\S+)$")
_LETTER_RE = re.compile(r"^[A-Za-z]$")
_NUMERIC_RE = re.compile(r"^\d+(?:\.\d+)*$")


class SelectorError(ValueError):
    pass


def revision_scheme(rev: str) -> str:
    """``letter``, ``numeric`` or ``other``."""
    if _LETTER_RE.match(rev):
        return "letter"
    if _NUMERIC_RE.match(rev):
        return "numeric"
    return "other"


def _rev_key(rev: str) -> tuple[Any, ...]:
    scheme = revision_scheme(rev)
    if scheme == "letter":
        return (rev.upper(),)
    if scheme == "numeric":
        return tuple(int(p) for p in rev.split("."))
    raise SelectorError(f"revision {rev!r} is neither a letter nor numeric")


def compare_revisions(a: str, b: str) -> int:
    """-1, 0 or 1. Raises :class:`SelectorError` if the schemes differ."""
    sa, sb = revision_scheme(a), revision_scheme(b)
    if sa != sb:
        raise SelectorError(f"cannot compare revision {a!r} ({sa}) with {b!r} ({sb})")
    ka, kb = _rev_key(a), _rev_key(b)
    if sa == "numeric":
        n = max(len(ka), len(kb))
        ka = ka + (0,) * (n - len(ka))
        kb = kb + (0,) * (n - len(kb))
    return (ka > kb) - (ka < kb)


_OPS = {
    ">=": lambda c: c >= 0,
    "<=": lambda c: c <= 0,
    ">": lambda c: c > 0,
    "<": lambda c: c < 0,
    "==": lambda c: c == 0,
    "!=": lambda c: c != 0,
}


@dataclass(frozen=True)
class Constraint:
    key: str
    kind: str  # exact | set | compare | presence
    values: tuple[str, ...] = ()
    op: str | None = None
    present: bool = True

    def matches(self, labels: Mapping[str, str]) -> bool:
        if self.kind == "presence":
            return (self.key in labels) == self.present
        if self.key not in labels:
            return False
        actual = str(labels[self.key])
        if self.kind == "exact":
            return actual == self.values[0]
        if self.kind == "set":
            return actual in self.values
        assert self.op is not None
        try:
            return _OPS[self.op](compare_revisions(actual, self.values[0]))
        except SelectorError:
            return False

    def describe(self) -> str:
        if self.kind == "presence":
            return f"{self.key}" if self.present else f"!{self.key}"
        if self.kind == "set":
            return f"{self.key} in [{', '.join(self.values)}]"
        if self.kind == "compare":
            return f"{self.key}{self.op}{self.values[0]}"
        return f"{self.key}={self.values[0]}"


@dataclass(frozen=True)
class Selector:
    constraints: tuple[Constraint, ...]
    role: str = "dut"

    def matches(self, labels: Mapping[str, str]) -> bool:
        return all(c.matches(labels) for c in self.constraints)

    def get(self, key: str) -> Constraint | None:
        return next((c for c in self.constraints if c.key == key), None)

    def describe(self) -> str:
        return ", ".join(c.describe() for c in self.constraints) or "(any)"


def parse_constraint(key: str, value: Any) -> Constraint:
    if isinstance(value, bool):
        return Constraint(key, "presence", present=value)
    if isinstance(value, list):
        if not value:
            raise SelectorError(f"selector {key!r}: empty set")
        return Constraint(key, "set", tuple(str(v) for v in value))
    text = str(value)
    m = _COMPARE_RE.match(text)
    if m:
        op, rev = m.groups()
        if revision_scheme(rev) == "other":
            raise SelectorError(f"selector {key!r}: {rev!r} is not a revision (letter or number)")
        return Constraint(key, "compare", (rev,), op=op)
    return Constraint(key, "exact", (text,))


def parse_selector(requires: Mapping[str, Any] | None, role: str = "dut") -> Selector:
    requires = dict(requires or {})
    role = str(requires.pop("role", role))
    return Selector(tuple(parse_constraint(k, v) for k, v in requires.items()), role=role)


def parse_requires(requires: Any) -> list[Selector]:
    """A variant's ``requires``: a map (single node, role ``dut``) or a list with roles."""
    if requires is None:
        return [Selector(())]
    if isinstance(requires, Mapping):
        return [parse_selector(requires)]
    selectors = [parse_selector(r) for r in requires]
    roles = [s.role for s in selectors]
    if len(set(roles)) != len(roles):
        raise SelectorError(f"duplicate roles in requires: {roles}")
    return selectors


def split_target(target: str) -> tuple[str, str | None]:
    """``nrf52840dk/nrf52840@B`` -> (``nrf52840dk/nrf52840``, ``B``)."""
    if "@" in target:
        board, rev = target.split("@", 1)
        return board, rev
    return target, None


def board_name(target: str) -> str:
    """``nrf52840dk/nrf52840@B`` -> ``nrf52840dk``."""
    return split_target(target)[0].split("/", 1)[0]


def target_matches(build_target: str, device_target: str) -> bool:
    """Whether a device whose ``target`` is ``device_target`` can run a build for ``build_target``.

    Boards and qualifiers must be equal; a revision on the build target must equal the device's.
    """
    b_board, b_rev = split_target(build_target)
    d_board, d_rev = split_target(device_target)
    if b_board != d_board:
        return False
    return b_rev is None or b_rev == d_rev
