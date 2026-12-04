"""meter end to end: an idle-current test with a limit and a monitor, on a local station and
through a loopback agent (where sample() runs on the agent, D20)."""

from __future__ import annotations

from pathlib import Path

import pytest

from jigworks.plan.compile import Filters
from jigworks.records.writer import ResultsTree
from jigworks.sched.engine import Engine, RunRequest
from jigworks.station.drivers.fake import FakeBoard
from jigworks.station.inventory import Inventory
from tests.helpers.agent import loopback_agent
from tests.integration.test_remote import no_idle_canary

FIXTURES = Path(__file__).parents[1] / "fixtures"

POWER_TEST = """\
from jigworks import Measurement, measures, monitors, phase, test, units


@phase(kind="setup")
def boot(t):
    t.dut.power.cycle()
    t.dut.flash(t.artifact)
    t.dut.console.expect("app ready", timeout="5s")


@phase
@monitors(
    Measurement("supply_current").with_unit(units.MICROAMP).in_range(maximum="1mA"),
    lambda t: t.meter.read("5ms"),
    period="50ms",
)
def soak(t):
    t.dut.console.send(b"ping\\r\\n")  # the console in use while the monitor reads the meter
    t.dut.console.expect("pong", timeout="2s")
    t.sleep(0.3)


@phase
@measures(
    Measurement("idle_current").with_unit(units.MICROAMP).in_range(maximum="50uA"),
    Measurement("idle_p99").with_unit(units.MICROAMP),
)
def idle(t):
    series = t.meter.sample(rate="1kHz", duration="300ms")
    t.measure("idle_current", series.mean())
    t.measure("idle_p99", series.p99())


test = test("idle-power", phases=[boot, soak, idle])
"""


@pytest.fixture
def local_lab(fake_lab):
    return Inventory.load(FIXTURES / "fake_lab")  # never behind the suite's own agent


def add_power_test(project: Path) -> None:
    (project / "tests" / "power_hw.py").write_text(POWER_TEST)
    plan = project / "jigworks.yaml"
    entry = (
        "  - id: idle-power\n"
        "    build: app\n"
        "    entry: tests/power_hw.py:test\n"
        "    retries: 0\n"
        "    variants:\n"
        "      hw: { provider: lab, requires: { board: nrf52840dk } }\n"
    )
    plan.write_text(plan.read_text().replace("tests:\n", "tests:\n" + entry, 1))


def run(project, home, inventory, current: str):
    for name in ("nrf-a", "nrf-b"):
        FakeBoard(name).update(current=current)
    engine = Engine(home, no_idle_canary(), inventory=inventory)
    rec = engine.execute(
        engine.prepare(
            RunRequest(plan_root=project, filters=Filters(kinds=["hardware"], tests=["idle-power"]))
        )
    )
    tree = ResultsTree(home.results)
    recs = [tree.read_record(p) for p in tree.records(rec.run_id)]
    [r] = [r for r in recs if r.kind == "test" and r.test_id.endswith("idle-power")]
    return r, tree


def check(project, home, inventory):
    ok, _ = run(project, home, inventory, "12uA")
    assert ok.status == "passed", (ok.status, ok.diagnoses, ok.message)
    m = ok.measurement("idle", "idle_current")
    assert m is not None and m.value == pytest.approx(12e-6, rel=0.05)
    mon = ok.measurement("soak", "supply_current")
    assert mon is not None and mon.samples and mon.samples >= 3 and mon.series
    names = [Path(a).name for p in ok.phases for a in p.attachments]
    assert "meter-1.csv" in names and "supply_current.csv" in names

    # firmware that never sleeps: the limit fails it, the code's fault
    bad, _ = run(project, home, inventory, "3mA")
    assert bad.status == "failed"
    codes = {(d.code, d.kind) for d in bad.diagnoses}
    assert ("limit_exceeded", "code") in codes
    # the monitor fails first (3 mA > 1 mA) and stops the test before idle samples
    assert any("supply_current" in d.message for d in bad.diagnoses)
    assert [p.result for p in bad.phases] == ["continue", "fail", "skip"]


def test_meter_on_a_local_station(project, home, local_lab):
    add_power_test(project)
    check(project, home, local_lab)


def test_meter_through_an_agent(project, home, local_lab, tmp_path):
    add_power_test(project)
    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        check(project, home, lb.inventory)
