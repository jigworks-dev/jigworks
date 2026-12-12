"""The test kit on BabbleSim (``bsim``): a topology's nodes as devices on one simulated PHY,
with the attempt's seed, a bounded simulation, radio dumps attached and cleanup checked
(Phase 2b M4).

BabbleSim is faked: ``$BSIM_OUT_PATH/bin/bs_2G4_phy_v1`` is a script that writes its arguments
into a radio dump and holds the simulation's FIFO directory until stopped; each build's
``zephyr.exe`` prints like an ``nrf52_bsim`` device (``d_NN: @time  ``) and exits, as devices do
when the simulation ends."""

from __future__ import annotations

import getpass
import sys
from pathlib import Path

import pytest

from jigworks.plan.compile import Filters
from tests.integration.test_native_sim import BUILD
from tests.integration.test_run import records, run

# native_sim and bsim run on a Linux host only (Jigworks refuses them elsewhere); these drive
# fake simulators through the real providers, so they run where the providers can.
pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="native_sim and bsim need a Linux host"
)

FAKE_PHY = """\
#!{py}
import os, sys, time
from pathlib import Path
opts = dict(a.lstrip("-").split("=", 1) for a in sys.argv[1:] if "=" in a)
results = Path("..") / "results" / opts["s"]
results.mkdir(parents=True, exist_ok=True)
(results / "d_2G4_00.Tx.csv").write_text(" ".join(sys.argv[1:]) + "\\n")
fifos = Path("/tmp") / ("bs_" + os.environ.get("USER", "")) / opts["s"]
fifos.mkdir(parents=True, exist_ok=True)
while True:
    time.sleep(1)
"""

FAKE_DEVICE = """\
#!{py}
import os, sys, time
from pathlib import Path
opts = dict(a.lstrip("-").split("=", 1) for a in sys.argv[1:] if "=" in a)
fifos = Path("/tmp") / ("bs_" + os.environ.get("USER", "")) / opts["s"]
while not fifos.exists():  # a device blocks until the PHY is up
    time.sleep(0.01)
p = "d_%02d: @00:00:00.000000  " % int(opts["d"])
print(p + "*** Booting Zephyr OS build v4.2.0 ***")
print(p + "{name} up rs=" + opts.get("rs", "none"))
print(p + "{name} connected")
"""

TEST = """\
from jigworks import phase, test


@phase(kind="setup")
def start(t):
    for role in ("central", "peripheral"):
        node = t.node(role)
        node.flash(node.image)
        node.power.on()


@phase
def connected(t):
    for i, role in enumerate(("central", "peripheral")):
        con = t.node(role).console
        # generous: starting both devices' processes takes seconds on a loaded macOS runner
        con.expect(rf"{role} up rs={t.seed + i + 1}\\b", timeout="20s")
        con.expect(rf"{role} connected", timeout="20s")


test = test("ble", phases=[start, connected])
"""


@pytest.fixture
def fake_bsim(tmp_path, monkeypatch):
    out = tmp_path / "bsim"
    (out / "bin").mkdir(parents=True)
    phy = out / "bin" / "bs_2G4_phy_v1"
    phy.write_text(FAKE_PHY.format(py=sys.executable))
    phy.chmod(0o755)
    monkeypatch.setenv("BSIM_OUT_PATH", str(out))
    monkeypatch.setenv("USER", getpass.getuser())
    return out


def _project(project, variant="{ provider: bsim, sim_length: 5s }"):
    py = sys.executable
    for name in ("central", "peripheral"):
        (project / f"{name}.exe.in").write_text(FAKE_DEVICE.format(py=py, name=name))
    (project / "sim_build.py").write_text(BUILD)
    (project / "tests" / "ble.py").write_text(TEST)
    plan = (project / "jigworks.yaml").read_text()
    builds = "".join(
        f'  - id: {n}\n    targets: [nrf52_bsim]\n    command: "{py} sim_build.py {n} {n}.exe.in"\n'
        for n in ("central", "peripheral")
    ) + (
        "topologies:\n"
        "  link:\n"
        "    nodes:\n"
        "      - { role: central, build: central }\n"
        "      - { role: peripheral, build: peripheral }\n"
        "    medium: { kind: ble }\n"
    )
    plan = plan.replace("tests:\n", builds + "tests:\n", 1) + (
        "  - id: ble\n"
        "    topology: link\n"
        "    entry: tests/ble.py:test\n"
        "    timeout: 30s\n"
        "    variants:\n"
        f"      sim: {variant}\n"
    )
    (project / "jigworks.yaml").write_text(plan)


def test_two_bsim_devices_on_one_phy(project, home, fake_lab, fake_bsim):
    _project(project)
    record, _, _ = run(project, home, fake_lab, filters=Filters(tests=["ble"]))
    by_key = {j.key: (j.status, j.reason) for j in record.jobs}
    assert by_key["test:ble:sim:nrf52_bsim"] == ("passed", None), by_key
    (rec,) = [r for r in records(home, record.run_id) if r.test_id == "demo/ble"]
    assert rec.provider == "bsim" and rec.seed is not None
    assert not any(d.code == "sim_cleanup_failed" for d in rec.diagnoses), rec.diagnoses
    attempt = next(Path(home.results).rglob("console-central.log")).parent.parent
    phy_args = (attempt / "attachments" / "radio" / "d_2G4_00.Tx.csv").read_text().split()
    assert "-D=2" in phy_args and f"-rs={rec.seed}" in phy_args
    assert "-sim_length=5000000" in phy_args
    sim_id = next(a for a in phy_args if a.startswith("-s=")).split("=", 1)[1]
    assert not (fake_bsim / "results" / sim_id).exists()
    assert not (Path("/tmp") / f"bs_{getpass.getuser()}" / sim_id).exists()
    console = (attempt / "attachments" / "console-peripheral.log").read_text()
    assert "peripheral up rs=" in console and "d_01: @" in console


def test_bsim_without_babblesim_is_a_setup_failure(project, home, fake_lab, monkeypatch):
    monkeypatch.delenv("BSIM_OUT_PATH", raising=False)
    _project(project)
    record, _, _ = run(project, home, fake_lab, filters=Filters(tests=["ble"]))
    rec = [r for r in records(home, record.run_id) if r.test_id == "demo/ble"][-1]  # retried
    assert rec.status == "broken" and "BSIM_OUT_PATH" in (rec.message or "")


def test_a_rerun_with_the_seed_replays_the_record(project, home, fake_lab, fake_bsim):
    """Criterion 4: same artifacts and seed, same record (host timestamps aside)."""
    from jigworks.records.writer import ResultsTree
    from jigworks.sched.repro import last_attempt, replay_differences

    _project(project)
    tree = ResultsTree(home.results)

    def attempt(seed):
        record, _, _ = run(project, home, fake_lab, filters=Filters(tests=["ble"]), seed=seed)
        job = next(j for j in record.jobs if j.kind == "test")
        last = last_attempt(tree, record.run_id, job.job_id)
        assert last is not None and last[0].status == "passed"
        return last

    first = attempt(1234)
    assert replay_differences(first, attempt(1234)) == []
    diff = replay_differences(first, attempt(99))
    assert "seed: 1234 -> 99" in diff
    assert any(d.startswith("console-central.log differs from line") for d in diff), diff
