from __future__ import annotations

import pytest

from jigworks.records.gate_rules import RuleError, parse_rule


def test_passed():
    assert parse_rule("passed").passed


def test_comparisons():
    r = parse_rule("delta_pct <= 1.0 and value < 64KiB")
    assert not r.passed and r.needs_baseline
    a, b = r.comparisons
    assert (a.operand, a.op, a.limit) == ("delta_pct", "<=", 1.0)
    assert b.limit == 65536 and b.holds(1000) and not b.holds(70000)


@pytest.mark.parametrize(
    "bad", ["", "delta_pct <==1", "rom <= 1", "value <= lots", "__import__('os')"]
)
def test_rejects(bad):
    with pytest.raises(RuleError):
        parse_rule(bad)
