"""A two-node topology on the lab: one station per role, leased together, each node flashed
with its own build and addressed by role (Phase 2b M4)."""

from __future__ import annotations

import pytest

from jigworks.plan.compile import Filters
from jigworks.sched.engine import RunError
from tests.integration.test_run import records, run

PAIR_TEST = """\
from jigworks import phase, test


@phase(kind="setup")
def flash(t):
    for role in ("central", "peripheral"):
        node = t.node(role)
        node.power.cycle()
        node.flash(node.image)
        node.console.expect(r"\\\\*\\\\*\\\\* Booting Zephyr", timeout="5s")


@phase
def talk(t):
    for role in ("central", "peripheral"):
        t.node(role).console.send("ping\\\\n")
        t.node(role).console.expect("pong", timeout="5s")
    assert t.station.node("central") is not t.station.node("peripheral")


test = test("pair", phases=[flash, talk])
"""


def _project(project, requires: str, extra_node: bool = False) -> None:
    plan = (project / "jigworks.yaml").read_text()
    plan = plan.replace(
        "tests:\n",
        "topologies:\n"
        "  pair:\n"
        "    nodes:\n"
        "      - { role: central, build: app }\n"
        "      - { role: peripheral, build: app }\n"
        + ("      - { role: observer, build: app }\n" if extra_node else "")
        + "tests:\n",
        1,
    ) + (
        "  - id: pair\n"
        "    topology: pair\n"
        "    entry: tests/pair.py:test\n"
        "    timeout: 30s\n"
        "    variants:\n"
        f"      hw: {{ provider: lab, requires: {requires} }}\n"
    )
    (project / "jigworks.yaml").write_text(plan)
    (project / "tests" / "pair.py").write_text(PAIR_TEST)


def test_two_roles_lease_two_stations(project, home, fake_lab):
    _project(
        project,
        "[{ role: central, board: nrf52840dk }, { role: peripheral, board: nrf52840dk }]",
    )
    record, _, _ = run(project, home, fake_lab, filters=Filters(tests=["pair"]))
    (rec,) = [r for r in records(home, record.run_id) if r.test_id == "demo/pair"]
    assert rec.status == "passed", (rec.message, [(d.code, d.message) for d in rec.diagnoses])
    stations = rec.environment["stations"]
    assert set(stations) == {"central", "peripheral"}
    assert sorted(stations.values()) == ["fake-bench/nrf-a", "fake-bench/nrf-b"]
    assert {"attachments/console-central.log", "attachments/console-peripheral.log"} <= set(
        rec.attachments
    )


def _job(project, home, fake_lab):
    record, _, _ = run(project, home, fake_lab, filters=Filters(tests=["pair"]))
    return next(j for j in record.jobs if j.key.startswith("test:pair"))


def test_a_role_no_station_matches_stops_the_run_at_check(project, home, fake_lab):
    _project(project, "[{ role: central }, { role: peripheral, radio: wifi }]")
    with pytest.raises(RunError, match="lab_no_target"):
        _job(project, home, fake_lab)


def test_more_roles_than_stations_is_unschedulable(project, home, fake_lab):
    _project(project, "{ board: nrf52840dk }", extra_node=True)
    job = _job(project, home, fake_lab)
    assert (job.status, job.reason) == ("broken", "unschedulable"), (job.status, job.reason)


def test_multi_station_jobs_and_single_jobs_share_the_lab(project, home, fake_lab):
    _project(
        project,
        "[{ role: central, board: nrf52840dk }, { role: peripheral, board: nrf52840dk }]",
    )
    plan = (project / "jigworks.yaml").read_text()
    plan = plan.replace(
        "      hw: { provider: lab, requires: [{ role: central",
        "      again: { provider: lab, requires: { board: nrf52840dk } }\n"
        "      hw: { provider: lab, requires: [{ role: central",
    )
    (project / "jigworks.yaml").write_text(plan)
    record, _, _ = run(project, home, fake_lab, filters=Filters(tests=["pair", "smoke"]))
    tests = {j.key: j.status for j in record.jobs if j.kind == "test"}
    assert set(tests.values()) == {"passed"}, tests
    assert len([k for k in tests if k.startswith("test:pair")]) == 2
