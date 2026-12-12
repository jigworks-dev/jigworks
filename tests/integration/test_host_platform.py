"""What a host can run. native_sim and bsim exist only for Linux, so a run elsewhere refuses
them before building anything (``jigworks check`` warns: the plan may run on a Linux
coordinator). The cleanup of what an attempt starts (its child ledger) runs everywhere: here
for QEMU, which macOS does run."""

from __future__ import annotations

import subprocess
import textwrap
from pathlib import Path

import pytest

from jigworks import placement
from jigworks.plan.check import check_plan
from jigworks.plan.compile import Filters
from jigworks.plan.loader import load_plan
from jigworks.sched import executor
from jigworks.sched.engine import Engine, RunError, RunRequest
from tests.integration.test_run import records, run

SIM_PLAN = """\
schema_version: "1"
name: demo
builds:
  - id: sim
    source: .
    targets: [native_sim]
    command: "true"
tests:
  - id: pair
    build: sim
    entry: tests/pair.py:test
    variants:
      sim: { provider: native_sim }
  - id: unit
    runner: command
    args: ["true"]
    variants:
      host: { provider: native_sim, target: native_sim }
"""


def _sim_project(root: Path) -> Path:
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "pair.py").write_text(
        "from jigworks import phase, test\n\n\n@phase\ndef noop(t):\n    pass\n\n\n"
        'test = test("pair", phases=[noop])\n'
    )
    (root / "jigworks.yaml").write_text(SIM_PLAN)
    return root


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_linux_only_simulators_are_refused_elsewhere(tmp_path, home, monkeypatch, platform):
    monkeypatch.setattr(placement, "HOST_PLATFORM", platform)
    monkeypatch.setattr(placement, "HOST_MACHINE", "x86_64")
    root = _sim_project(tmp_path / "proj")
    lp = load_plan(root)
    check_plan(lp)
    warned = [d for d in lp.diagnostics if d.code == "linux_only"]
    engine = Engine(home)
    if platform == "linux":
        assert not warned
        engine.prepare(RunRequest(plan_root=root))
        return
    # only the test Jigworks runs on native_sim itself; a command is the plan's own business
    assert [d.severity for d in warned] == ["warning"] and "pair:sim" in str(warned[0])
    with pytest.raises(
        RunError, match=r"pair:sim can't run on the host \(darwin/x86_64\): native_sim needs Linux"
    ):
        engine.prepare(RunRequest(plan_root=root))
    engine.prepare(RunRequest(plan_root=root, filters=Filters(tests=["unit"])))


IMAGE = "ghcr.io/embeddedcontainers/zephyr:posix-1.0.1SDK@sha256:" + "0" * 64


def test_a_container_runtime_satisfies_linux_only_simulators(tmp_path, home, monkeypatch):
    """Decision 0008: a container is a Linux runtime, so check doesn't warn on a Mac. A
    command test in one is refused, for now (only test-kit native_sim tests run there)."""
    monkeypatch.setattr(placement, "HOST_PLATFORM", "darwin")
    root = _sim_project(tmp_path / "proj")
    plan = root / "jigworks.yaml"
    plan.write_text(
        plan.read_text().replace(
            "name: demo\n", f"name: demo\ndefaults:\n  runtime: {{ image: {IMAGE!r} }}\n"
        )
    )
    lp = load_plan(root)
    check_plan(lp)
    assert not [d for d in lp.diagnostics if d.severity == "error"], lp.diagnostics
    assert not [d for d in lp.diagnostics if d.code == "linux_only"]
    with pytest.raises(RunError, match="in a container runtime, only test-kit native_sim and bsim"):
        Engine(home).prepare(RunRequest(plan_root=root))


# A QEMU the attempt's ledger has to end: it survives its console closing (EOF) and the hangup
# a killed test's pty gives it on macOS, where the pty can become its controlling terminal.
LINGERING_QEMU = """\
import signal, sys, time
signal.signal(signal.SIGHUP, signal.SIG_IGN)
print("*** Booting Zephyr OS build fake-qemu ***", flush=True)
print("app ready", flush=True)
try:
    for line in sys.stdin:
        pass
except OSError:
    pass
time.sleep(3600)
"""

KILLED = """\
import signal, time
from jigworks import phase, test


@phase(kind="setup")
def boot(t):
    t.dut.power.cycle()
    t.dut.flash(t.artifact)
    t.dut.console.expect("app ready", timeout="5s")


@phase
def hang(t):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # so the executor has to SIGKILL it
    time.sleep(60)


test = test("killed", phases=[boot, hang])
"""


def test_a_killed_attempt_leaves_no_emulator(project, home, fake_lab, monkeypatch):
    """The test process is SIGKILLed, so its teardown never stops QEMU: the attempt's ledger
    sweep does, and says so."""
    monkeypatch.setattr(executor, "TERM_GRACE_S", 1.0)
    (project / "fake_qemu.py").write_text(LINGERING_QEMU)
    (project / "tests" / "killed.py").write_text(KILLED)
    plan = project / "jigworks.yaml"
    plan.write_text(
        plan.read_text()
        + textwrap.indent(
            "- id: killed\n  build: app\n  entry: tests/killed.py:test\n  timeout: 3s\n"
            "  variants:\n    emu: { provider: qemu }\n",
            "  ",
        )
    )
    record, _, _ = run(project, home, fake_lab, filters=Filters(tests=["killed"]))
    (rec,) = [r for r in records(home, record.run_id) if r.test_id == "demo/killed"][-1:]
    codes = {d.code for d in rec.diagnoses}
    assert rec.status == "broken" and "orphans_killed" in codes, rec.diagnoses
    left = subprocess.run(
        ["pgrep", "-f", str(project / "fake_qemu.py")], capture_output=True, text=True
    ).stdout.split()
    assert not left, left


def test_native_sim_nodes_in_a_container_runtime(project, home, fake_lab, monkeypatch):
    """Decision 0008: with a container runtime, native_sim runs on any host (here macOS too):
    its build runs in the image, the attempt starts one container, each node runs in it
    through exec (killed inside when stopped), and teardown removes the container."""
    import os

    from tests.helpers.fake_engine import calls, install
    from tests.integration import test_native_sim

    exe = install(project.parent / "bin")
    monkeypatch.setenv("PATH", f"{exe.parent}:{os.environ['PATH']}")
    monkeypatch.setattr(placement, "HOST_PLATFORM", "darwin")  # a container is Linux anywhere
    test_native_sim._project(project)
    plan = project / "jigworks.yaml"
    image = "sha256:" + "e" * 64
    plan.write_text(
        plan.read_text().replace(
            "defaults:\n", f"defaults:\n  runtime: {{ image: '{image}' }}\n", 1
        )
    )
    record, _, _ = run(project, home, fake_lab, filters=Filters(tests=["pair"]))
    by_key = {j.key: (j.status, j.reason) for j in record.jobs}
    assert by_key["test:pair:sim:native_sim"] == ("passed", None), by_key
    (rec,) = [r for r in records(home, record.run_id) if r.test_id == "demo/pair"]
    assert not [d for d in rec.diagnoses if d.code in ("sim_cleanup_failed", "orphans_killed")]
    log = calls(exe)
    started = [c for c in log if c[:2] == ["run", "-d"]]
    assert len(started) == 1 and started[0][-2:] == [image, "infinity"]
    name = started[0][started[0].index("--name") + 1]
    execs = [c for c in log if c[0] == "exec" and name in c and "-uart_stdinout" in c]
    assert len(execs) >= 2, log  # both nodes ran in the container
    assert ["rm", "-f", name] in log
    assert not list((exe.parent / "docker-state").glob("*.json"))  # no container left
    builds = [c for c in log if c[:2] == ["run", "--rm"]]
    assert len(builds) == 2  # both builds ran in the image


def test_bsim_devices_in_a_container_runtime(project, home, fake_lab, monkeypatch, tmp_path):
    """Decision 0008: with a container runtime, BabbleSim is built in it from the workspace's
    sources (once, shared by the builds and the test), *_bsim builds get it, and the PHY and
    devices run in the attempt's container, which teardown removes."""
    import getpass
    import os
    import shutil
    import sys

    from tests.helpers.fake_engine import calls, install
    from tests.integration import test_bsim

    exe = install(project.parent / "bin")
    monkeypatch.setenv("PATH", f"{exe.parent}:{os.environ['PATH']}")
    monkeypatch.setattr(placement, "HOST_PLATFORM", "darwin")
    monkeypatch.delenv("BSIM_OUT_PATH", raising=False)
    monkeypatch.setenv("USER", getpass.getuser())
    components = tmp_path / "ws" / "tools" / "bsim" / "components"
    (components / "common").mkdir(parents=True)
    (components / "ext_2G4_phy_v1").mkdir()
    (components / "phy.py").write_text(test_bsim.FAKE_PHY.format(py=sys.executable))
    (components / "common" / "Makefile").write_text(
        "everything:\n"
        "\tmkdir -p $(BSIM_OUT_PATH)/bin\n"
        "\tcp $(BSIM_COMPONENTS_PATH)/phy.py $(BSIM_OUT_PATH)/bin/bs_2G4_phy_v1\n"
        "\tchmod +x $(BSIM_OUT_PATH)/bin/bs_2G4_phy_v1\n"
    )
    monkeypatch.setenv("BSIM_COMPONENTS_PATH", str(components))
    test_bsim._project(project)
    plan = project / "jigworks.yaml"
    image = "sha256:" + "b" * 64
    plan.write_text(
        plan.read_text().replace(
            "defaults:\n", f"defaults:\n  runtime: {{ image: '{image}' }}\n", 1
        )
    )
    try:
        record, _, _ = run(project, home, fake_lab, filters=Filters(tests=["ble"]))
    finally:
        for d in (Path("/tmp") / f"bs_{getpass.getuser()}").glob("jw_*"):
            shutil.rmtree(d, ignore_errors=True)  # the fake PHY's FIFOs: on this host, here
    by_key = {j.key: (j.status, j.reason) for j in record.jobs}
    (rec,) = [r for r in records(home, record.run_id) if r.test_id == "demo/ble"]
    why = (rec.message, [(d.code, d.message) for d in rec.diagnoses])
    assert by_key["test:ble:sim:nrf52_bsim"] == ("passed", None), (by_key, why)
    assert not [d for d in rec.diagnoses if d.code in ("sim_cleanup_failed", "orphans_killed")]
    log = calls(exe)
    makes = [c for c in log if c[:2] == ["run", "--rm"] and "make" in c]
    assert len(makes) == 1  # BabbleSim built once, for both builds and the test
    (built,) = [p for p in (Path(home.work) / "bsim").iterdir() if p.is_dir()]
    build_runs = [c for c in log if c[:2] == ["run", "--rm"] and "make" not in c]
    assert len(build_runs) == 2 and all("BSIM_OUT_PATH" in c for c in build_runs)
    started = [c for c in log if c[:2] == ["run", "-d"]]
    assert len(started) == 1 and str(built) in " ".join(started[0])  # mounted
    name = started[0][started[0].index("--name") + 1]
    assert any(c[0] == "exec" and "bs_2G4_phy_v1" in " ".join(c) for c in log)
    assert ["rm", "-f", name] in log
    assert not list((exe.parent / "docker-state").glob("*.json"))
    attempt = next(Path(home.results).rglob("console-central.log")).parent.parent
    assert (attempt / "attachments" / "radio" / "d_2G4_00.Tx.csv").exists()
