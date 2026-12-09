"""The components' Unity tests, on the board: every test tagged [checksum] in test/."""

from jigworks import phase, test
from jigworks.testkit import unity


@phase(kind="setup")
def flash(t):
    t.dut.flash(t.artifact)


@phase
def checksum(t):
    unity.run(t, "[checksum]", timeout="30s")


test = test("unit", phases=[flash, checksum])
