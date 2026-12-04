"""Three minutes of ticks: long enough to walk to the bench and pull a cable or a network
mid-test (the guided drills in tests/bench/ interrupt this one)."""

from tick import flash_and_boot  # same directory

from jigworks import phase, test


@phase
def listen(t):
    for _ in range(360):
        t.dut.console.expect(r"tick \d+", timeout="5s")


test = test("listen", phases=[flash_and_boot, listen])
