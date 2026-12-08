"""The demo's power test (examples/zephyr-hil-demo/tests/hil/power.py) on the fake lab, with
the plan entry, limits and gate commented in the example's jigworks.yaml (criterion 6 without
the hardware): a board that sleeps passes; one whose sleep is broken fails the power gate, with
the current trace attached."""

from __future__ import annotations

import re
import shutil
import sys
import textwrap
from pathlib import Path

import pytest

from jigworks.plan.compile import Filters
from jigworks.records.writer import ResultsTree
from jigworks.sched.engine import Engine, RunRequest
from jigworks.station.drivers.fake import FakeBoard
from jigworks.station.inventory import Inventory
from tests.helpers.agent import loopback_agent
from tests.helpers.project import plan_text
from tests.integration.test_remote import no_idle_canary

ROOT = Path(__file__).parents[2]
DEMO = ROOT / "examples" / "zephyr-hil-demo"
FIXTURES = ROOT / "tests" / "fixtures"


def commented_power_entry() -> str:
    """The plan entry for `power`, as commented in the demo's jigworks.yaml."""
    lines = (DEMO / "jigworks.yaml").read_text().splitlines()
    start = next(i for i, ln in enumerate(lines) if "add here:" in ln) + 2
    block = []
    for ln in lines[start:]:
        if ln.strip() == "#":
            break
        block.append(ln.split("#", 1)[1][1:] if "# " in ln else "")
    text = textwrap.dedent("\n".join(block)) + "\n"
    assert text.startswith("- id: power"), text
    return textwrap.indent(text, "  ")


@pytest.fixture
def local_lab(fake_lab):
    return Inventory.load(FIXTURES / "fake_lab")  # never behind the suite's own agent


@pytest.fixture
def demo_project(project: Path) -> Path:
    (project / "tests" / "hil").mkdir(parents=True)
    shutil.copy(DEMO / "tests" / "hil" / "power.py", project / "tests" / "hil" / "power.py")
    gates = "gates:\n  - id: power\n    tests: [power]\n    rule: passed\n"
    (project / "jigworks.yaml").write_text(
        plan_text(sys.executable, extra_tests=commented_power_entry(), gates=gates)
    )
    for name in ("nrf-a", "nrf-b"):  # the demo firmware, as far as the test sees it
        FakeBoard(name).update(
            boot_lines=["app ready", "demo:~$ "], responses={r"^idle 4": "idle 4s\nawake"}
        )
    return project


def run(project: Path, home, inventory, current: str):
    for name in ("nrf-a", "nrf-b"):
        FakeBoard(name).update(current=current)
    engine = Engine(home, no_idle_canary(), inventory=inventory)
    run = engine.execute(
        engine.prepare(
            RunRequest(plan_root=project, filters=Filters(kinds=["hardware"], tests=["power"]))
        )
    )
    tree = ResultsTree(home.results)
    [rec] = [
        r
        for r in (tree.read_record(p) for p in tree.records(run.run_id))
        if r.kind == "test" and r.test_id.endswith("power")
    ]
    [gate] = [g for g in run.gates if g.id == "power"]
    return run, rec, gate


def check(project: Path, home, inventory) -> None:
    _, ok, gate = run(project, home, inventory, "5uA")
    assert ok.status == "passed", (ok.status, ok.diagnoses, ok.message)
    m = ok.measurement("idle_current", "idle_current")
    assert m is not None and m.value == pytest.approx(5e-6, rel=0.05)
    assert m.limit_source == "plan" and not m.is_marginal
    assert gate.result == "passed"

    # a push that breaks sleep (the console UART left running): the power gate fails
    run_rec, bad, gate = run(project, home, inventory, "600uA")
    assert bad.status == "failed" and gate.result == "failed" and run_rec.outcome == "failed"
    assert [(d.code, d.kind) for d in bad.diagnoses] == [("limit_exceeded", "code")]
    # in the measurement's unit: "idle_current=612.3uA outside limits (plan)"
    assert re.match(r"idle_current=\d+(\.\d+)?uA outside limits", bad.diagnoses[0].message)
    trace = [a for p in bad.phases for a in p.attachments if a.endswith("meter-1.csv")]
    assert trace, "the current trace is attached to the failing test"
    # ...and drawn on the run's report page, with the limit it broke
    from jigworks.records.index import Index
    from jigworks.report.generate import generate

    generate(home, Index.rebuild(home.index_location, home.results), home.config())
    page = (home.report_dir / "runs" / f"{run_rec.run_id}.html").read_text()
    assert "<h2>Traces</h2>" in page and "<polygon" in page and "&lt;= 20uA" in page
    assert re.search(r'href="[^"]*attachments/idle_current/meter-1\.csv">meter-1\.csv', page)


def test_power_example_on_a_local_station(demo_project, home, local_lab):
    check(demo_project, home, local_lab)


def test_power_example_through_an_agent(demo_project, home, local_lab, tmp_path):
    with loopback_agent(local_lab, tmp_path / "lb") as lb:
        check(demo_project, home, lb.inventory)
