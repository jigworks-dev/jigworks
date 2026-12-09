"""Matching a multi-node topology's roles to lab stations (one station per role)."""

from __future__ import annotations

from dataclasses import dataclass

from jigworks.sched.matcher import assignable, role_selectors


@dataclass(frozen=True)
class _St:
    qualified_id: str


@dataclass(frozen=True)
class _C:
    station: _St


def _by_role(**roles: list[str]):
    return {r: [_C(_St(s)) for s in sids] for r, sids in roles.items()}


def test_a_map_applies_to_every_role_a_list_names_roles():
    sel = role_selectors({"board": "nrf52840dk"}, ["central", "peripheral"])
    assert sel["central"] is sel["peripheral"]
    sel = role_selectors([{"role": "central", "board": "nrf52840dk"}], ["central", "peripheral"])
    assert sel["central"].describe() != "(any)"
    assert sel["peripheral"].describe() == "(any)" and sel["peripheral"].role == "peripheral"


def test_assignable_needs_a_distinct_station_per_role():
    assert assignable(_by_role(a=["s1", "s2"], b=["s1"]))  # a must take s2
    assert not assignable(_by_role(a=["s1"], b=["s1"]))
    assert not assignable(_by_role(a=["s1", "s2"], b=["s1", "s2"], c=["s2"]))
    assert not assignable(_by_role(a=[], b=["s1"]))
    # greedy would give s1 to a and fail b; matching finds a=s2, b=s1, c=s3
    assert assignable(_by_role(a=["s1", "s2"], b=["s1"], c=["s2", "s3"]))
