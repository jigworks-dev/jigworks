"""GATT write-without-response throughput between a central and a peripheral, both ways at
once: each side writes as fast as it can and prints its rate once a second
(``write_cmd_cb: count= N, len= N, rate= N bps.``). The first second (MTU exchange, ramp-up)
is skipped; the median of the next five is the measurement."""

import statistics

from jigworks import Measurement, measures, phase, test

RATE = r"write_cmd_cb: count= \d+, len= \d+, rate= (\d+) bps"
SAMPLES = 5


@phase(kind="setup")
def start(t):
    # Peripheral first: the central connects to the first connectable device it hears nearby.
    for role in ("peripheral", "central"):
        node = t.node(role)
        node.power.on()
        node.flash(node.image)


@phase
def connect(t):
    t.node("peripheral").console.expect(r"Advertising successfully started", timeout="10s")
    t.node("central").console.expect(r"MTU exchange successful", timeout="20s")


def _rates(con):
    rates = []
    while len(rates) < SAMPLES + 1:
        bps = int(con.expect(RATE, timeout="5s").group(1))
        if bps or rates:  # skip the zero lines before the first write completes
            rates.append(bps)
    return rates[1:]  # and the first, partial second


@phase
@measures(
    Measurement("central_kbps").in_range(minimum=100),
    Measurement("peripheral_kbps").in_range(minimum=100),
)
def throughput(t):
    for role in ("central", "peripheral"):
        rates = _rates(t.node(role).console)
        t.measure(f"{role}_kbps", statistics.median(rates) / 1000)


test = test("throughput", phases=[start, connect, throughput])
