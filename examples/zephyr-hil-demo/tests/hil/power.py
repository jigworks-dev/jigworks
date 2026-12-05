"""Power: the board's idle current, measured by the station's meter (a PPK2 or INA2xx).

The firmware's ``idle <s>`` command suspends the console UART and sleeps; the meter samples
in the middle of that window. The limits are in jigworks.yaml (``limits: idle_current``), where
review sees them; the ``power`` gate fails a run whose idle current breaks them.
"""

from jigworks import Measurement, measures, phase, test, units

PROMPT = r"demo:~\$"
IDLE_S = 4  # the board idles this long...
SETTLE_S = 0.5  # ...the meter starts once the console has stopped...
SAMPLE = "2s"  # ...and samples this long, well inside the window


@phase(kind="setup")
def flash_and_boot(t):
    t.dut.power.cycle()
    t.dut.flash(t.artifact)
    t.dut.console.expect("app ready", timeout="10s")
    t.dut.console.expect(PROMPT, timeout="3s")  # the shell drops input sent before its prompt


@phase
@measures(
    Measurement("idle_current").with_unit(units.MICROAMP),
    Measurement("idle_p99").with_unit(units.MICROAMP),
)
def idle_current(t):
    t.dut.console.send(f"idle {IDLE_S}\r\n".encode())
    t.dut.console.expect(f"idle {IDLE_S}s", timeout="2s")
    t.sleep(SETTLE_S)
    series = t.meter.sample(rate="1kHz", duration=SAMPLE)  # attached as meter-1.csv
    t.measure("idle_current", series.mean())
    t.measure("idle_p99", series.p99())
    t.dut.console.expect("awake", timeout=f"{IDLE_S + 3}s")  # it woke up again


@phase(kind="teardown")
def power_off(t):
    t.dut.power.off()


test = test("power", phases=[flash_and_boot, idle_current, power_off])
