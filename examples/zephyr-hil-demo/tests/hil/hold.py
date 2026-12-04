"""Hold: the stability test's ping, kept up for 3 minutes.

The guided bench drills (tests/bench/unplug_guided.py, net_drill_guided.py) interrupt this one:
long enough to walk to the bench and pull a cable after being told to.
"""

import time

from stability import INTERVAL_S, flash_and_boot, power_off  # same directory

from jigworks import Measurement, measures, phase, test

HOLD_S = 180  # by the clock, not a count of pings: a round trip through a remote agent's
# console is ~0.3 s longer than on a local bench


@phase
@measures(Measurement("pongs").in_range(minimum=100))
def held_ping(t):
    pongs = 0
    end = t.clock() + HOLD_S
    while t.clock() < end:
        t.dut.console.send(b"ping\r\n")
        t.dut.console.expect("pong", timeout="2s")
        pongs += 1
        time.sleep(INTERVAL_S)
    t.measure("pongs", pongs)


test = test("hold", phases=[flash_and_boot, held_ping, power_off])
