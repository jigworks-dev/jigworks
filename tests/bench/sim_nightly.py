"""Nightly simulated examples on the Linux host (Phase 2b criteria 3 and 4).

GitHub's runners have neither Zephyr nor BabbleSim, so the simulated halves of the multi-node
examples run here instead, nightly::

    python tests/bench/sim_nightly.py --out ~/sim-nightly/$(date +%F).json

* ``examples/ble-link``, tests ``hr-link`` and ``throughput``, variant ``sim`` (BabbleSim): each
  runs twice with the same seed; the second must replay the first exactly (artifact, seed,
  outcome, measurements, consoles).
* ``examples/ip-ping``, variants ``clean`` and ``lossy`` (native_sim on a simulated network):
  both must pass. These talk to the host's network stack, so they aren't expected to replay
  byte for byte; their measurements are reported.

The environment needs what the examples' builds and simulators need: ZEPHYR_BASE, the Zephyr
SDK, BSIM_OUT_PATH and BSIM_COMPONENTS_PATH, and the network helper (``jigworks netns
install``). Exit code 0 when everything passed and replayed.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sys
import tempfile
from pathlib import Path

from jigworks.home import Home
from jigworks.plan.compile import Filters
from jigworks.records.writer import ResultsTree
from jigworks.sched.engine import Engine, RunRequest
from jigworks.sched.repro import last_attempt, replay_differences

REPO = Path(__file__).resolve().parents[2]


def run_test(home: Home, plan: Path, test: str, variant: str, seed: int | None):
    engine = Engine(home)
    filters = Filters(tests=[test], variants=[variant])
    run = engine.execute(engine.prepare(RunRequest(plan_root=plan, filters=filters, seed=seed)))
    job = next((j for j in run.jobs if j.kind == "test"), None)
    if job is None:
        return run, None
    return run, last_attempt(ResultsTree(home.results), run.run_id, job.job_id)


def summary(last) -> dict:
    if last is None:
        return {"status": "no test ran"}
    rec, _ = last
    return {
        "status": rec.status,
        "seed": rec.seed,
        "duration_ms": rec.duration_ms,
        "message": rec.message,
        "measurements": {f"{p.name}.{m.name}": m.value for p in rec.phases for m in p.measurements},
        "diagnoses": [d.code for d in rec.diagnoses],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, default=Path("sim-nightly.json"))
    ap.add_argument("--home", type=Path, help="results home (default: a scratch one)")
    args = ap.parse_args()
    for var in ("ZEPHYR_BASE", "BSIM_OUT_PATH"):
        if not os.environ.get(var):
            sys.exit(f"{var} is not set (see the docstring)")
    scratch = None
    if args.home is None:
        scratch = Path(tempfile.mkdtemp(prefix="jw-nightly-"))
    home = Home.resolve(args.home or scratch / "home").ensure()  # type: ignore[operator]
    report: dict = {"ok": True}

    ble = REPO / "examples" / "ble-link"
    for test in ("hr-link", "throughput"):
        seed = random.randrange(1, 2**31 - 1)
        _, first = run_test(home, ble, test, "sim", seed)
        _, again = run_test(home, ble, test, "sim", seed)
        diffs = replay_differences(first, again) if first and again else ["a run didn't happen"]
        report[f"ble-link:{test}:sim"] = {
            **summary(first),
            "replayed": not diffs,
            "replay_differences": diffs,
        }
        report["ok"] &= bool(first and first[0].status == "passed" and not diffs)

    ip = REPO / "examples" / "ip-ping"
    for variant in ("clean", "lossy"):
        _, last = run_test(home, ip, "ping", variant, None)
        report[f"ip-ping:{variant}"] = summary(last)
        report["ok"] &= bool(last and last[0].status == "passed")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, default=str))
    print(json.dumps(report, indent=2, default=str))
    if scratch is not None and report["ok"]:
        shutil.rmtree(scratch, ignore_errors=True)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
