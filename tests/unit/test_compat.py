"""Files written by earlier versions keep loading (tests/fixtures/compat/README.md)."""

from __future__ import annotations

import shutil

from jigworks.plan.loader import load_plan
from jigworks.records.index import Index
from jigworks.records.writer import ResultsTree
from jigworks.station.inventory import Inventory

V1 = __import__("pathlib").Path(__file__).parents[1] / "fixtures" / "compat" / "v1"
RUN = "r_01M8YNXVGJ6JZWYMERPDH5M19S"


def test_plan_v1_loads():
    lp = load_plan(V1 / "plan" / "jigworks.yaml")
    assert lp.plan is not None, [str(d) for d in lp.diagnostics]
    assert not [d for d in lp.diagnostics if d.severity == "error"]


def test_inventory_v1_loads():
    inv = Inventory.load(V1 / "lab")
    assert {s.id for s in inv.stations} >= {"nrf52-a", "nrf52-b"}


def test_results_v1_read_and_index(tmp_path, index_location):
    tree = ResultsTree(V1 / "results")
    run = tree.read_run(RUN)
    records = [tree.read_record(p) for p in tree.records(RUN)]
    by_status = sorted((r.attempt, r.status) for r in records if r.kind == "test")
    assert by_status == [(1, "broken"), (2, "passed")]
    broken = next(r for r in records if r.status == "broken")
    assert "device_gone" in {d.code for d in broken.diagnoses}

    results = tmp_path / "results"
    shutil.copytree(V1 / "results", results)
    idx = Index.rebuild(index_location, results)
    assert idx.runs(limit=5)[0]["id"] == run.run_id
