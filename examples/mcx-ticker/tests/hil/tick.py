"""The firmware ticks every 500 ms: flash, boot, then time ten ticks on the console."""

from jigworks import Measurement, measures, phase, test, units


@phase(kind="setup")
def flash_and_boot(t):
    t.dut.flash(t.artifact)
    t.dut.console.expect(r"\*\*\* Booting Zephyr", timeout="10s")
    t.dut.console.expect(r"ticker on frdm_mcxa153", timeout="5s")


@phase
@measures(
    Measurement("tick_period").with_unit(units.SECOND).in_range(minimum="0.49s", maximum="0.51s")
)
def ticks(t):
    # time from when each line arrived, not from when expect() returned: the first tick may
    # already be waiting in the buffer when the flash returns
    t.dut.console.expect(r"tick \d+", timeout="5s")
    t0 = t.dut.console.matched_at
    for _ in range(10):
        t.dut.console.expect(r"tick \d+", timeout="5s")
    t.measure("tick_period", (t.dut.console.matched_at - t0) / 10)


test = test("tick", phases=[flash_and_boot, ticks])
