"""Two Zephyr native_sim nodes on Jigworks' simulated network: the host reaches both, then the
client pings the server with Zephyr's own net shell. On `lossy`, each direction of the link
adds 50 ms and drops 20%, so the round trip is ~100 ms longer and some pings are lost."""

import re

from jigworks import Measurement, measures, phase, test, units

COUNT = 20


@phase(kind="setup")
def start(t):
    for role in ("server", "client"):
        node = t.node(role)
        node.flash(node.image)
        node.power.on()
        node.console.expect("ipnode ready", timeout="10s")


@phase
def host_reaches_both(t):
    for role in ("server", "client"):
        res = t.network.run(["ping", "-c", "2", "-W", "2", t.network.address(role)])
        assert res.returncode == 0, res.stdout


@phase
@measures(
    Measurement("replies"),
    Measurement("rtt_avg").with_unit(units.MILLISECOND),
)
def node_to_node(t):
    console = t.node("client").console
    server = t.network.address("server")
    console.send(f"net ping -c {COUNT} -i 200 {server}\n")
    rtts = []
    for _ in range(COUNT):
        try:
            m = console.expect(rf"bytes from {re.escape(server)}.*time=([\d.]+) ms", timeout="3s")
        except Exception:
            continue  # lost
        rtts.append(float(m.group(1)))
    t.measure("replies", len(rtts))
    if rtts:
        t.measure("rtt_avg", sum(rtts) / len(rtts) / 1000)
    assert rtts, "no ping replies between the nodes"


@phase(kind="teardown")
def stop(t):
    for role in ("client", "server"):
        t.node(role).power.off()


test = test("ping", phases=[start, host_reaches_both, node_to_node, stop])
