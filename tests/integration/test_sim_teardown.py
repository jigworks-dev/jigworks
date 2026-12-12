"""Simulation teardown cleans up after every ending (Phase 2b criterion 5): pass, fail, the
test's timeout (its teardown runs) and a kill (a test that ignores the timeout, so the executor
kills the test process and its teardown never runs). After each, no simulator process, FIFO or
ledger is left. The ledger also covers an engine that died mid-attempt: the next engine sweeps
what it left.

The simulators are this suite's fakes (native_sim's nodes run until stopped; BabbleSim's PHY
holds its FIFO directory until stopped). The same mix runs 100 times against the real ones on
the Linux host: tests/bench/sim_teardown_soak.py."""

from __future__ import annotations

import getpass
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import jigworks.sched.executor as executor
from jigworks.plan.compile import Filters
from jigworks.station import children
from tests.integration import test_bsim, test_native_sim
from tests.integration.test_bsim import fake_bsim as fake_bsim  # the fixture
from tests.integration.test_run import records, run

# native_sim and bsim run on a Linux host only (Jigworks refuses them elsewhere): the endings
# test drives fake simulators through the real providers, so it runs where they can. The
# ledger's own tests run everywhere.
linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="native_sim and bsim need a Linux host"
)

ENDINGS = ("pass", "fail", "timeout", "kill")

# Each node is started, then the test ends the way its seed says.
ENDING = """
import time
from jigworks import phase, test

ROLES = {roles!r}
ENDINGS = ("pass", "fail", "timeout", "kill")


@phase(kind="setup")
def start(t):
    for role in ROLES:
        node = t.node(role)
        node.flash(node.image)
        node.power.on()
    for role in ROLES:
        t.node(role).console.expect(r"Booting Zephyr", timeout="5s")


@phase
def end(t):
    ending = ENDINGS[t.seed % 4]
    if ending == "fail":
        assert False, "failing on purpose"
    if ending == "timeout":
        time.sleep(60)  # the test's timeout stops this; teardown runs
    if ending == "kill":
        while True:  # ignores the timeout: the executor kills the test process
            try:
                time.sleep(0.2)
            except BaseException:
                pass


test = test("ending", phases=[start, end])
"""


def _fifo_dirs() -> set[str]:
    fifos = Path("/tmp") / f"bs_{getpass.getuser()}"
    return {p.name for p in fifos.glob("jw_*")} if fifos.exists() else set()


def _leftovers(roots: list[Path], fifos_before: set[str]) -> list[str]:
    out = []
    for root in roots:
        res = subprocess.run(["pgrep", "-f", str(root)], capture_output=True, text=True)
        out += [f"process {p}" for p in res.stdout.split()]
    out += [f"fifos {n}" for n in sorted(_fifo_dirs() - fifos_before)]
    return out


def _setup(provider, project, monkeypatch):
    monkeypatch.setattr(executor, "TERM_GRACE_S", 1.0)
    if provider == "bsim":
        test_bsim._project(project)
        roles, test_file = ("central", "peripheral"), "ble.py"
    else:
        test_native_sim._project(project)
        roles, test_file = ("client", "server"), "pair.py"
    (project / "tests" / test_file).write_text(ENDING.format(roles=roles))
    plan = (project / "jigworks.yaml").read_text()
    assert "timeout: 30s" in plan  # the test's own; shortened here so the endings come quickly
    plan = plan.replace("timeout: 30s", "timeout: 3s")
    (project / "jigworks.yaml").write_text(plan)
    return test_file.removesuffix(".py")


@linux_only
@pytest.mark.parametrize("provider", ["bsim", "native_sim"])
def test_every_ending_cleans_up(provider, project, home, fake_lab, fake_bsim, monkeypatch):
    test_id = _setup(provider, project, monkeypatch)
    fifos_before = _fifo_dirs()
    seen = {}
    for i, ending in enumerate(ENDINGS):
        seed = 1000 + i  # seed % 4 picks the ending
        record, _, _ = run(project, home, fake_lab, filters=Filters(tests=[test_id]), seed=seed)
        rec = [r for r in records(home, record.run_id) if r.test_id == f"demo/{test_id}"][-1]
        seen[ending] = rec.status
        codes = {d.code for d in rec.diagnoses}
        assert "sim_cleanup_failed" not in codes, rec.diagnoses
        # only a kill skips the test's own teardown, leaving the ledger to clean up
        assert ("orphans_killed" in codes) == (ending == "kill"), (ending, rec.diagnoses)
        left = _leftovers([project, fake_bsim], fifos_before)
        assert not left, (ending, left)
    assert not list((home.work / "attempts").glob(f"*/{children.LEDGER}"))
    assert seen == {"pass": "passed", "fail": "failed", "timeout": "failed", "kill": "broken"}


def test_an_engine_sweeps_what_a_dead_one_left(tmp_path, home, fake_lab):
    """A ledger whose attempt process is gone (the daemon died mid-attempt): the next engine
    kills what it lists and removes its paths."""
    sim = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    fifo = tmp_path / "fifos"
    fifo.mkdir()
    ledger = home.work / "attempts" / "j_x-1" / children.LEDGER
    ledger.parent.mkdir(parents=True)
    entry = {
        "pid": sim.pid,
        "start": children.process_start(sim.pid),
        "kind": "bsim_phy",
        "paths": [str(fifo)],
        "owner": dead.pid,
        "owner_start": "long gone",
    }
    ledger.write_text(json.dumps(entry) + "\n")
    # ...but one whose attempt process is alive (another engine's) is left alone
    live = home.work / "attempts" / "j_y-1" / children.LEDGER
    live.parent.mkdir(parents=True)
    live.write_text(
        json.dumps(
            {**entry, "owner": os.getpid(), "owner_start": children.process_start(os.getpid())}
        )
        + "\n"
    )
    from jigworks.sched.engine import Engine

    Engine(home, inventory=fake_lab)
    deadline = time.monotonic() + 5
    while sim.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert sim.poll() is not None and not fifo.exists() and not ledger.exists()
    assert live.exists()


def test_a_reused_pid_is_not_killed(tmp_path):
    """An entry whose pid now belongs to another process (its start time differs) is skipped."""
    bystander = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    try:
        ledger = tmp_path / children.LEDGER
        ledger.write_text(json.dumps({"pid": bystander.pid, "start": "another time"}) + "\n")
        assert children.sweep(ledger) == []
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait()
