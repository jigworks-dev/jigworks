"""Topologies in the plan: nodes by role, the implicit ``dut``, checks and compilation."""

from __future__ import annotations

from pathlib import Path

import pytest

from jigworks.plan.check import check_plan
from jigworks.plan.compile import compile_plan
from jigworks.plan.loader import load_plan
from jigworks.plan.models import Topology
from jigworks.runners.spec import AttemptSpec, NodeImage, node_images
from jigworks.station.drivers.base import ActionLog
from jigworks.station.handle import Node, StationHandle

PLAN = """\
schema_version: "1"
name: demo
defaults:
  toolchain: "zephyr-sdk@0.17.4"
builds:
  - id: client
    targets: [native_sim, qemu_cortex_m3, nrf52840dk/nrf52840]
  - id: server
    targets: [native_sim, nrf52840dk/nrf52840]
topologies:
  sensor:
    nodes:
      - { role: sensor, build: client }
  pair:
    medium:
      kind: ip
      impairments:
        - { link: client-echo-server, delay: 80ms, jitter: 20ms, loss: "2%" }
    nodes:
      - { role: client, build: client }
      - { role: echo-server, build: server }
tests:
  - id: smoke
    topology: sensor
    entry: tests/smoke.py:test
    variants:
      emu: { provider: qemu }
      hw: { provider: lab, requires: { board: nrf52840dk } }
"""

PAIR_TEST = """\
  - id: echo
    topology: pair
    entry: tests/echo.py:test
    variants:
      sim: { provider: native_sim }
"""


def _load(tmp_path: Path, text: str):
    p = tmp_path / "jigworks.yaml"
    p.write_text(text)
    lp = load_plan(p)
    check_plan(lp)
    return lp


def _errors(lp) -> list[tuple[str, str]]:
    return [(d.code, d.message) for d in lp.diagnostics if d.severity == "error"]


def test_a_one_node_topology_checks_and_compiles(tmp_path):
    lp = _load(tmp_path, PLAN)
    assert _errors(lp) == []
    assert any(d.code == "unused_topology" for d in lp.diagnostics)  # 'pair' has no test
    g = compile_plan(lp.plan, "manual")
    job = g.job("test:smoke:emu:qemu_cortex_m3")
    assert job.depends_on == ["build:client:qemu_cortex_m3"] and job.build_id == "client"


def test_the_implicit_topology_is_one_dut_node_with_the_tests_build(tmp_path):
    lp = _load(tmp_path, PLAN)
    plan = lp.plan
    name, topo = plan.topology_for(plan.test_by_id("smoke"))
    assert (name, topo.roles) == ("sensor", ["sensor"])
    plan.tests[0].topology, plan.tests[0].build = None, "client"
    name, topo = plan.topology_for(plan.tests[0])
    assert (name, topo.roles, topo.nodes[0].build) == ("dut", ["dut"], "client")


def test_a_multi_node_test_needs_every_nodes_build_and_runs_on_native_sim(tmp_path):
    lp = _load(tmp_path, PLAN + PAIR_TEST)
    plan = lp.plan
    assert plan.test_builds(plan.test_by_id("echo")) == ["client", "server"]
    # two nodes on native_sim with an ip medium: runnable
    assert _errors(lp) == []
    # ...and not on qemu
    lp = _load(tmp_path, PLAN + PAIR_TEST.replace("provider: native_sim", "provider: qemu"))
    assert any("2 nodes" in m for c, m in _errors(lp) if c == "unsupported"), _errors(lp)
    # compiling (bypassing check) depends on both builds, on the targets they share
    g = compile_plan(plan, "manual")
    job = g.job("test:echo:sim:native_sim")
    assert sorted(job.depends_on) == ["build:client:native_sim", "build:server:native_sim"]
    assert not any(j.key.startswith("test:echo:sim:qemu") for j in g.jobs)


@pytest.mark.parametrize(
    ("patch", "code"),
    [
        (("topology: sensor", "topology: nope"), "unknown_topology"),
        (("    topology: sensor\n", "    topology: sensor\n    build: client\n"), "topology_build"),
        (("{ role: sensor, build: client }", "{ role: sensor, build: nope }"), "unknown_build"),
        (
            ("{ role: sensor, build: client }", "{ role: sensor, build: client, provider: qemu }"),
            "unsupported",
        ),
        (("link: client-echo-server", "link: client-nobody"), "impairment_link"),
        (
            ("emu: { provider: qemu }", 'emu: { provider: qemu, impairments: [{ loss: "5%" }] }'),
            "impairments_medium",
        ),
        (
            ("requires: { board: nrf52840dk }", "requires: [{ role: dut, board: nrf52840dk }]"),
            "requires_role",
        ),
        (("{ role: echo-server, build: server }", "{ role: client, build: server }"), "schema"),
        (('loss: "2%"', 'loss: "200%"'), "schema"),
    ],
)
def test_topology_errors(tmp_path, patch, code):
    lp = _load(tmp_path, PLAN.replace(*patch))
    assert code in [c for c, _ in _errors(lp)], [str(d) for d in lp.diagnostics]


def test_a_variant_can_override_the_impairments(tmp_path):
    text = PLAN + PAIR_TEST.replace(
        "sim: { provider: native_sim }",
        'sim: { provider: native_sim }\n      lossy: { provider: native_sim, impairments: [{ link: "*", loss: "10%" }] }',
    )
    lp = _load(tmp_path, text)
    assert _errors(lp) == []
    assert lp.plan.test_by_id("echo").variants["lossy"].impairments[0].loss == "10%"


def test_impairment_links_may_join_hyphenated_roles():
    topo = Topology.model_validate(
        {"nodes": [{"role": "a-b"}, {"role": "c"}, {"role": "b-c"}, {"role": "a"}]}
    )
    assert topo.link_roles("a-b-c") in (("a-b", "c"), ("a", "b-c"))
    assert topo.link_roles("a-c") == ("a", "c")
    assert topo.link_roles("a-x") is None


def _node(role: str) -> Node:
    return Node(role, None, {}, None, None, None, ActionLog())


def test_a_one_node_topology_names_the_stations_only_device():
    h = StationHandle(id="lab/a", nodes={"dut": _node("dut")}, actions=ActionLog())
    h.bind_roles(["sensor"])
    assert list(h.nodes) == ["sensor"] and h.node("sensor") is h.dut
    assert h.dut.role == "dut"  # the inventory role, which drivers and agents use
    two = StationHandle(id="lab/b", nodes={"a": _node("a"), "b": _node("b")}, actions=ActionLog())
    two.bind_roles(["a", "b"])
    assert list(two.nodes) == ["a", "b"]


def test_each_node_gets_its_roles_image(tmp_path):
    (tmp_path / "c.elf").write_bytes(b"c")
    (tmp_path / "s.elf").write_bytes(b"s")
    spec = AttemptSpec(
        run_id="r",
        job_id="j",
        job_key="k",
        attempt=1,
        attempt_dir=str(tmp_path),
        results_root=str(tmp_path),
        plan_root=str(tmp_path),
        plan_name="demo",
        test={},
        variant="sim",
        provider="native_sim",
        nodes={
            "client": NodeImage(
                build="client", artifact="sha256:c", files={"zephyr.elf": str(tmp_path / "c.elf")}
            ),
            "server": NodeImage(
                build="server", artifact="sha256:s", files={"zephyr.elf": str(tmp_path / "s.elf")}
            ),
            "observer": NodeImage(),
        },
    )
    h = StationHandle(
        id="sim",
        nodes={r: _node(r) for r in ("client", "server", "observer")},
        actions=ActionLog(),
    )
    first = node_images(spec, h)
    assert first is not None and first.artifact == "sha256:c"
    assert h.node("server").image is not None and h.node("server").image.artifact == "sha256:s"
    assert h.node("observer").image is None


def test_medium_services_are_not_runnable_yet(tmp_path):
    text = PLAN.replace("      kind: ip\n", "      kind: ip\n      services: [echo]\n") + PAIR_TEST
    assert any("services" in m for c, m in _errors(_load(tmp_path, text)) if c == "unsupported")


BLE = """\
schema_version: "1"
name: demo
defaults:
  toolchain: "zephyr-sdk@0.17.4"
builds:
  - id: central
    targets: [nrf52_bsim, nrf52840dk/nrf52840]
  - id: peripheral
    targets: [nrf52_bsim, nrf52840dk/nrf52840]
topologies:
  link:
    medium: { kind: ble }
    nodes:
      - { role: central, build: central }
      - { role: peripheral, build: peripheral }
tests:
  - id: hr
    topology: link
    entry: tests/hr.py:test
    variants:
      sim: { provider: bsim, sim_length: 10s }
      hw:
        provider: lab
        requires:
          - { role: central, board: nrf52840dk }
          - { role: peripheral, board: nrf52840dk }
"""


def test_a_ble_topology_runs_on_babblesim_and_on_the_lab(tmp_path):
    lp = _load(tmp_path, BLE)
    assert _errors(lp) == []
    g = compile_plan(lp.plan, "manual")
    sim = [j.key for j in g.jobs if j.key.startswith("test:hr:sim:")]
    assert sim == ["test:hr:sim:nrf52_bsim"]
    lp = _load(tmp_path, BLE.replace("provider: bsim, sim_length: 10s", "provider: native_sim"))
    assert any("medium 'ble'" in m for c, m in _errors(lp) if c == "unsupported"), _errors(lp)
