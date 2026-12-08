"""Response: how fast the board answers a button press, timed from the bench host.

The bench host presses button 1 through a gpio line and waits for LED 1 on another. Both times
are on the bench host's clock (``set`` before the line moves, ``wait_edge`` the kernel's edge
timestamp), so this measures the board even when the station is behind an agent. The firmware
echoes the button to the LED from its interrupt once ``button_echo on`` is sent. The limits are
in jigworks.yaml.
"""

import statistics

from jigworks import Measurement, measures, phase, test, units

PROMPT = r"demo:~\$"
PRESSES = 20


@phase(kind="setup")
def flash_and_boot(t):
    t.dut.power.cycle()
    t.dut.flash(t.artifact)
    t.dut.console.expect("app ready", timeout="10s")
    t.dut.console.expect(PROMPT, timeout="3s")  # the shell drops input sent before its prompt


@phase
@measures(
    Measurement("button_to_led_p50").with_unit(units.MICROSECOND),
    Measurement("button_to_led_max").with_unit(units.MICROSECOND),
)
def button_to_led(t):
    gpio = t.dut.gpio
    gpio.set("button", 0)
    t.dut.console.send(b"button_echo on\r\n")
    t.dut.console.expect("button_echo on", timeout="2s")
    samples = []
    for _ in range(PRESSES):
        for level in (1, 0):  # press, then release: the LED follows both
            pressed = gpio.set("button", level)
            samples.append(gpio.wait_edge("led", timeout="100ms") - pressed)
        t.sleep(0.005)
    t.attach("button_to_led.csv", "seconds\n" + "".join(f"{s:.6f}\n" for s in samples))
    t.measure("button_to_led_p50", statistics.median(samples))
    t.measure("button_to_led_max", max(samples))


@phase(kind="teardown")
def power_off(t):
    t.dut.power.off()


test = test("response", phases=[flash_and_boot, button_to_led, power_off])
