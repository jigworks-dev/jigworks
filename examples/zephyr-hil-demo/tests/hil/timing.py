"""Timing: shell round-trip latency with a limit, plus the GPIO loopback on hardware."""

import statistics

from jigworks import Measurement, measures, phase, test, units

ROUNDS = 20
PROMPT = r"demo:~\$"


@phase(kind="setup")
def flash_and_boot(t):
    t.dut.power.cycle()
    t.dut.flash(t.artifact)
    t.dut.console.expect("app ready", timeout="10s")
    t.dut.console.expect(PROMPT, timeout="3s")  # the shell drops input sent before its prompt


@phase
@measures(
    Measurement("ping_rtt_p50").with_unit(units.MILLISECOND).in_range(maximum="50ms"),
    Measurement("ping_rtt_max")
    .with_unit(units.MILLISECOND)
    .in_range(maximum="200ms", marginal_max="100ms"),
)
def ping_rtt(t):
    # The board's round trip: when "ping" went out to when "pong" came in, both stamped where the
    # serial port is. Timing it with t.clock() would add the network (and the console's playout
    # delay) when the station is behind an agent.
    con = t.dut.console
    samples = []
    for _ in range(ROUNDS):
        con.send(b"ping\r\n")
        con.expect("pong", timeout="2s")
        samples.append(con.matched_at - con.sent_at)
    t.attach("rtt.csv", "seconds\n" + "\n".join(f"{s:.6f}" for s in samples))
    t.measure("ping_rtt_p50", statistics.median(samples))
    t.measure("ping_rtt_max", max(samples))


@phase
@measures(Measurement("loopback").equals("ok"))
def gpio_loopback(t):
    t.dut.console.send(b"loopback\r\n")
    m = t.dut.console.expect(r"loopback (ok|fail[^\r\n]*|unsupported)", timeout="3s")
    t.measure("loopback", m.group(1))


@phase(kind="teardown")
def power_off(t):
    t.dut.power.off()


test = test("timing", phases=[flash_and_boot, ping_rtt, gpio_loopback, power_off])
