"""Heart-rate central and peripheral: they connect, the central subscribes, and notifications
flow once a second. On BabbleSim (simulated time) or on two boards (host time)."""

import re

from jigworks import Measurement, measures, phase, test


@phase(kind="setup")
def start(t):
    # Peripheral first, so the central (which connects to the first heart-rate sensor it hears)
    # finds ours. On BabbleSim the order doesn't matter: the simulation starts once both joined.
    for role in ("peripheral", "central"):
        node = t.node(role)
        node.power.on()
        node.flash(node.image)


@phase
def connect(t):
    t.node("peripheral").console.expect(r"Advertising successfully started", timeout="10s")
    t.node("central").console.expect(r"Connected: ", timeout="20s")
    t.node("peripheral").console.expect(r"HRS notifications enabled", timeout="10s")
    t.node("central").console.expect(r"\[SUBSCRIBED\]", timeout="10s")


def _when(con, match):
    """Simulated time from BabbleSim's line prefix; on a board, when the line arrived."""
    sim = re.search(r"@(\d+):(\d\d):(\d\d\.\d+)", match.group(0))
    if sim is None:
        return con.matched_at
    h, m, s = sim.groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


@phase
@measures(Measurement("notify_period_s").in_range(minimum=0.95, maximum=1.05))
def notifications(t):
    con = t.node("central").console
    stamps = []
    # The rate over eight intervals: on the boards notifications can arrive in pairs (3 ms
    # apart, every 2 s), which a short window would misread.
    for _ in range(9):
        stamps.append(_when(con, con.expect(r".*\[NOTIFICATION\] data", timeout="10s")))
    t.measure("notify_period_s", (stamps[-1] - stamps[0]) / 8)


test = test("hr-link", phases=[start, connect, notifications])
