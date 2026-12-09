"""Simulation teardown soak (Phase 2b criterion 5): 100 runs mixing pass, fail, timeout and kill
on the real simulators, then a scan of the host after each.

Run it on the Linux host, with BabbleSim built and the network helper installed::

    export ZEPHYR_BASE=~/zephyrproject/zephyr ZEPHYR_SDK_INSTALL_DIR=~/zephyr-sdk-0.17.2 \\
        ZEPHYR_TOOLCHAIN_VARIANT=zephyr BSIM_OUT_PATH=~/zephyrproject/tools/bsim \\
        BSIM_COMPONENTS_PATH=~/zephyrproject/tools/bsim/components
    python tests/bench/sim_teardown_soak.py --runs 100

Each run starts two topologies from the repo's examples: the BLE heart-rate pair on BabbleSim
(a simulation long enough to still be running when the test ends) and the IP pair on
native_sim with an ``ip`` medium (a namespace, a bridge and two TAPs). The run's seed picks how
the tests end (``seed % 4``):

* ``pass`` and ``fail``: the test ends; its teardown runs.
* ``timeout``: the test outlives its timeout and is stopped; its teardown runs.
* ``kill``: the test ignores the stop, so the executor kills the test process after the grace
  period: its teardown never runs, and the attempt's ledger of children is all that's left.

After every run the host is scanned for what a simulation leaves: simulator processes,
BabbleSim's FIFO directories, network-helper holders (each holds a namespace), TAPs or bridges in
the host's namespace, new ``/dev/shm`` entries and attempt ledgers. Any leftover, or an ending
with the wrong status, fails the soak. Results go to ``--out`` (JSON).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import jigworks.sched.executor as executor
from jigworks.home import Home
from jigworks.records.writer import ResultsTree
from jigworks.sched.engine import Engine, RunRequest

REPO = Path(__file__).resolve().parents[2]
ENDINGS = ("pass", "fail", "timeout", "kill")
EXPECTED = {"pass": "passed", "fail": "failed", "timeout": "failed", "kill": "broken"}

ENDING_TEST = """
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
        t.node(role).console.expect(r"Booting Zephyr", timeout="20s")


@phase
def end(t):
    ending = ENDINGS[t.seed % 4]
    if ending == "fail":
        assert False, "failing on purpose"
    if ending == "timeout":
        time.sleep(600)  # stopped by the test's timeout; teardown runs
    if ending == "kill":
        while True:  # ignores the stop: the executor kills the test process
            try:
                time.sleep(0.2)
            except BaseException:
                pass


test = test("{name}", phases=[start, end])
"""

PLAN = """\
schema_version: "1"
name: soak

defaults:
  toolchain: "zephyr-sdk@0.17.2"
  timeout: 10m

builds:
  - id: central
    source: central
    targets: [nrf52_bsim]
  - id: peripheral
    source: peripheral
    targets: [nrf52_bsim]
  - id: node
    source: node
    targets: [native_sim/native/64]

topologies:
  ble:
    nodes:
      - { role: central, build: central }
      - { role: peripheral, build: peripheral }
    medium: { kind: ble }
  ip:
    nodes:
      - { role: server, build: node }
      - { role: client, build: node }
    medium: { kind: ip }

tests:
  - id: ble-ending
    topology: ble
    entry: tests/ble_ending.py:test
    timeout: 15s
    variants:
      # a day of simulated time (~15 min here): still running when the test ends
      sim: { provider: bsim, sim_length: 24h }
  - id: ip-ending
    topology: ip
    entry: tests/ip_ending.py:test
    timeout: 15s
    variants:
      sim: { provider: native_sim }
"""


def make_project(root: Path) -> Path:
    ex = REPO / "examples"
    shutil.copytree(ex / "ble-link" / "hr-central", root / "central")
    shutil.copytree(ex / "ble-link" / "hr-peripheral", root / "peripheral")
    shutil.copytree(ex / "ip-ping" / "node", root / "node")
    (root / "tests").mkdir()
    (root / "tests" / "ble_ending.py").write_text(
        ENDING_TEST.format(roles=("central", "peripheral"), name="ble-ending")
    )
    (root / "tests" / "ip_ending.py").write_text(
        ENDING_TEST.format(roles=("server", "client"), name="ip-ending")
    )
    (root / "jigworks.yaml").write_text(PLAN)
    return root


def _lines(argv: list[str]) -> list[str]:
    res = subprocess.run(argv, capture_output=True, text=True, check=False)
    return [ln for ln in res.stdout.splitlines() if ln.strip()]


def snapshot() -> dict[str, set[str]]:
    fifos = Path("/tmp") / f"bs_{getpass.getuser()}"
    shm = Path("/dev/shm")
    return {
        "fifos": {p.name for p in fifos.glob("jw_*")} if fifos.exists() else set(),
        "shm": {p.name for p in shm.iterdir()} if shm.exists() else set(),
    }


def scan(home: Path, before: dict[str, set[str]]) -> list[str]:
    """What a simulation left on the host (empty when teardown cleaned up)."""
    left = []
    me = str(os.getpid())
    for argv, what in (
        (["pgrep", "-af", str(home)], "process"),  # nodes run from the home's artifacts/work
        (["pgrep", "-af", "bs_2G4_phy_v1 -s=jw_"], "phy"),
        (["pgrep", "-af", "jigworks-netns hold"], "netns holder"),
    ):
        left += [f"{what}: {ln}" for ln in _lines(argv) if ln.split()[0] != me]
    left += [f"host link: {ln}" for ln in _lines(["ip", "-o", "link"]) if ": jw" in ln]
    now = snapshot()
    left += [f"fifos: {n}" for n in sorted(now["fifos"] - before["fifos"])]
    left += [f"/dev/shm: {n}" for n in sorted(now["shm"] - before["shm"])]
    left += [f"ledger: {p}" for p in (home / "work" / "attempts").glob("*/children.jsonl")]
    return left


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--runs", type=int, default=100)
    ap.add_argument("--grace", type=float, default=2.0, help="seconds before a kill")
    ap.add_argument("--out", type=Path, default=Path("sim-teardown-soak.json"))
    ap.add_argument("--keep", action="store_true", help="keep the scratch home")
    args = ap.parse_args()
    for var in ("ZEPHYR_BASE", "BSIM_OUT_PATH"):
        if not os.environ.get(var):
            sys.exit(f"{var} is not set (see the docstring)")
    executor.TERM_GRACE_S = args.grace

    scratch = Path(tempfile.mkdtemp(prefix="jw-soak-"))
    project = make_project(scratch / "proj")
    home = Home.resolve(scratch / "home").ensure()
    results = ResultsTree(home.results)
    tally: Counter[tuple[str, str, str]] = Counter()
    orphans: Counter[str] = Counter()
    problems: list[dict] = []
    t0 = time.monotonic()
    for i in range(args.runs):
        ending = ENDINGS[i % 4]
        before = snapshot()
        engine = Engine(home)
        run = engine.execute(engine.prepare(RunRequest(plan_root=project, seed=i)))
        recs = [results.read_record(p) for p in results.records(run.run_id)]
        for rec in recs:
            if rec.kind != "test":
                continue
            test = rec.test_id.split("/")[-1]
            tally[(test, ending, rec.status)] += 1
            if any(d.code == "orphans_killed" for d in rec.diagnoses):
                orphans[f"{test}:{ending}"] += 1
            if rec.status != EXPECTED[ending]:
                problems.append(
                    {
                        "run": i,
                        "test": test,
                        "ending": ending,
                        "status": rec.status,
                        "diagnoses": [(d.code, d.message) for d in rec.diagnoses],
                    }
                )
        if not any(r.kind == "test" for r in recs):
            problems.append({"run": i, "error": "no test records", "outcome": run.outcome})
        left = scan(scratch, before)
        if left:
            problems.append({"run": i, "ending": ending, "leftovers": left})
        mark = "ok" if not left else f"LEFT {len(left)}"
        print(f"run {i + 1:3}/{args.runs} {ending:8} {run.outcome:10} {mark}", flush=True)

    report = {
        "runs": args.runs,
        "minutes": round((time.monotonic() - t0) / 60, 1),
        "statuses": {f"{t}:{e}:{s}": n for (t, e, s), n in sorted(tally.items())},
        "orphans_killed": dict(orphans),
        "problems": problems,
    }
    args.out.write_text(json.dumps(report, indent=2))
    print(json.dumps({k: v for k, v in report.items() if k != "problems"}, indent=2))
    print(f"{len(problems)} problem(s); report: {args.out}")
    if not args.keep and not problems:
        shutil.rmtree(scratch, ignore_errors=True)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
