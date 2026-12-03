"""Stability: the shell keeps answering for a sustained stretch (a ping every 100 ms for ~20 s).

Also the test the automated unplug drill (tests/bench/power_drill.py) cuts power during: its main
phase is long enough to be interrupted mid-test, which a smoke test's few hundred ms are not.
"""

import time

from jigworks import Measurement, measures, phase, test

ROUNDS = 200
INTERVAL_S = 0.1
PROMPT = r"demo:~\$"


@phase(kind="setup")
def flash_and_boot(t):
    t.dut.power.cycle()
    t.dut.flash(t.artifact)
    t.dut.console.expect(r"\*\*\* Booting Zephyr", timeout="10s")
    t.dut.console.expect("app ready", timeout="5s")
    t.dut.console.expect(PROMPT, timeout="3s")  # the shell drops input sent before its prompt


@phase
@measures(Measurement("pongs").equals(ROUNDS))
def sustained_ping(t):
    pongs = 0
    for _ in range(ROUNDS):
        t.dut.console.send(b"ping\r\n")
        t.dut.console.expect("pong", timeout="2s")
        pongs += 1
        time.sleep(INTERVAL_S)
    t.measure("pongs", pongs)


@phase(kind="teardown")
def power_off(t):
    t.dut.power.off()


test = test("stability", phases=[flash_and_boot, sustained_ping, power_off])
