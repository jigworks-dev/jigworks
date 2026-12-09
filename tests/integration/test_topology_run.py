"""A test on a one-node named topology runs on QEMU and on a leased station, addressing its
node by role (`t.node("sensor")`), with the node's image from the node's build."""

from __future__ import annotations

from jigworks.plan.compile import Filters
from tests.integration.test_run import records, run

ROLE_TEST = """\
from jigworks import phase, test


@phase(kind="setup")
def flash(t):
    node = t.node("sensor")
    assert node is t.dut, "the only node is also t.dut"
    assert node.image is not None and node.image.artifact == t.artifact.artifact
    node.power.cycle()
    node.flash(node.image)
    node.console.expect(r"\\*\\*\\* Booting Zephyr", timeout="5s")


@phase
def ready(t):
    t.node("sensor").console.expect("app ready", timeout="5s")


test = test("roles", phases=[flash, ready])
"""


def test_a_named_one_node_topology_runs_everywhere(project, home, fake_lab):
    plan = (project / "jigworks.yaml").read_text()
    plan = plan.replace(
        "tests:\n",
        "topologies:\n  sensor:\n    nodes:\n      - { role: sensor, build: app }\ntests:\n",
        1,
    ) + (
        "  - id: roles\n"
        "    topology: sensor\n"
        "    entry: tests/roles.py:test\n"
        "    timeout: 30s\n"
        "    variants:\n"
        "      emu: { provider: qemu }\n"
        "      hw: { provider: lab, requires: { board: nrf52840dk } }\n"
    )
    (project / "jigworks.yaml").write_text(plan)
    (project / "tests" / "roles.py").write_text(ROLE_TEST)
    record, _, _ = run(project, home, fake_lab, filters=Filters(tests=["roles"]))
    statuses = {j.key: (j.status, j.reason) for j in record.jobs if j.kind == "test"}
    assert statuses == {
        "test:roles:emu:qemu_cortex_m3": ("passed", None),
        "test:roles:hw:nrf52840dk/nrf52840": ("passed", None),
    }, statuses
    recs = [r for r in records(home, record.run_id) if r.test_id == "demo/roles"]
    assert {r.environment.get("topology") for r in recs} == {"sensor"}
