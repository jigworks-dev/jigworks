"""What a host can run. native_sim and bsim exist only for Linux, so a run elsewhere refuses
them before building anything (``jigworks check`` warns: the plan may run on a Linux
coordinator). The cleanup of what an attempt starts (its child ledger) runs everywhere: here
for QEMU, which macOS does run."""

from __future__ import annotations

import subprocess
import textwrap
from pathlib import Path

import pytest

from jigworks.plan import check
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
    monkeypatch.setattr(check, "HOST_PLATFORM", platform)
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
    with pytest.raises(RunError, match=r"pair:sim: native_sim and bsim need a Linux runtime"):
        engine.prepare(RunRequest(plan_root=root))
    engine.prepare(RunRequest(plan_root=root, filters=Filters(tests=["unit"])))


IMAGE = "ghcr.io/embeddedcontainers/zephyr:posix-1.0.1SDK@sha256:" + "0" * 64


def test_a_container_runtime_satisfies_linux_only_simulators(tmp_path, home, monkeypatch):
    """Decision 0008: a container is a Linux runtime, so check doesn't warn on a Mac. Runs are
    refused until M4b executes containers."""
    monkeypatch.setattr(check, "HOST_PLATFORM", "darwin")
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
    with pytest.raises(RunError, match="tests in a container runtime are not executed yet"):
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
