"""The ip medium's plumbing that doesn't need Linux: which conditions apply to which frames, the
tc commands for them, and the options each node gets."""

from __future__ import annotations

import pytest

from jigworks.station.drivers.base import DriverError
from jigworks.station.network import (
    NetNode,
    NetworkError,
    link_conditions,
    mark_commands,
    netem_args,
    split_link,
    tc_commands,
)

ROLES = ["client", "echo-server", "relay"]


def test_split_link_handles_hyphenated_roles():
    assert split_link("client-echo-server", ROLES) == ("client", "echo-server")
    assert split_link("echo-server-relay", ROLES) == ("echo-server", "relay")
    with pytest.raises(NetworkError):
        split_link("client-nobody", ROLES)


def test_star_then_specific_links_override_field_by_field():
    c = link_conditions(
        ROLES,
        [
            {"link": "client-relay", "loss": "5%"},
            {"link": "*", "delay": "10ms", "loss": "1%"},
        ],
    )
    # both directions of the specific link: the star's delay, the link's loss
    assert c["client"]["relay"] == {"delay": "10ms", "loss": "5%"}
    assert c["relay"]["client"] == {"delay": "10ms", "loss": "5%"}
    assert c["client"]["echo-server"] == {"delay": "10ms", "loss": "1%"}
    assert "client" not in c["client"]


def test_no_impairments_no_conditions():
    assert link_conditions(ROLES, []) == {r: {} for r in ROLES}
    assert link_conditions(ROLES, [{"link": "*"}]) == {r: {} for r in ROLES}
    assert tc_commands("jw-0", {}) == []


def test_netem_args():
    assert netem_args(
        {"delay": "80ms", "jitter": "20ms", "loss": "2%", "duplicate": 1, "rate": "1mbit"}
    ) == ["delay", "80ms", "20ms", "loss", "2%", "duplicate", "1%", "rate", "1mbit"]
    assert netem_args({"jitter": "5ms"}) == ["delay", "0ms", "5ms"]
    assert netem_args({"delay": "1s", "reorder": "25%"}) == ["delay", "1000ms", "reorder", "25%"]


def test_tc_filters_by_the_senders_mark():
    # the sender's TAP marks what it sends, whatever MAC the firmware chose
    assert mark_commands("jw-0", 1)[1][-4:] == ["action", "skbedit", "mark", "1"]
    cmds = tc_commands("jw-1", {1: {"delay": "80ms"}})
    assert cmds[0][:5] == ["qdisc", "add", "dev", "jw-1", "root"]
    assert cmds[3][-3:] == ["netem", "delay", "80ms"]
    assert cmds[4][-5:] == ["handle", "1", "fw", "flowid", "1:10"]


def test_node_args_follow_what_the_build_accepts():
    n = NetNode("client", "jw-0", "02:4a:57:00:00:01", "192.0.2.1", mark=1)
    full = frozenset({"-eth-if", "-mac-addr", "-ipv4-addr", "-ipv4-nm"})
    assert n.node_args(full) == [
        "-eth-if=jw-0",
        "-mac-addr=02:4a:57:00:00:01",
        "-ipv4-addr=192.0.2.1",
        "-ipv4-nm=255.255.255.0",
    ]
    assert n.node_args(frozenset({"-eth-if"})) == ["-eth-if=jw-0"]
    with pytest.raises(DriverError) as e:
        n.node_args(frozenset({"-seed"}))
    assert e.value.code == "sim_setup_failed"
