from __future__ import annotations

import time

from jigworks.records.index import Index
from jigworks.records.models import (
    CaseRecord,
    DiagnosisRecord,
    MeasurementRecord,
    PhaseRecord,
    RunRecord,
    TestRecord,
)
from jigworks.sched.stations import StationBook


def rec(job="j_1", attempt=1, status="passed", **kw) -> TestRecord:
    return TestRecord(
        test_id="demo/smoke",
        job_id=job,
        attempt=attempt,
        run_id="r_1",
        status=status,
        started_at="t",
        variant="hw",
        target="b",
        **kw,
    )


def test_ingest_and_query(index_location):
    idx = Index(index_location)
    idx.upsert_run(
        RunRecord(
            run_id="r_1", project="demo", event="push", outcome="passed", ref="main", commit="abc"
        )
    )
    r = rec(
        phases=[
            PhaseRecord(
                name="p",
                measurements=[MeasurementRecord(name="x", value=1.5, unit="s", outcome="pass")],
            )
        ],
        diagnoses=[DiagnosisRecord(code="flash_failed", kind="station")],
        cases=[
            CaseRecord(
                name="suite",
                children=[
                    CaseRecord(name="a", status="passed"),
                    CaseRecord(name="b", status="failed", message="boom"),
                ],
            )
        ],
    )
    idx.ingest_record(r)
    idx.ingest_record(r)  # idempotent
    c = idx.counts()
    assert c["measurement"] == 1 and c["diagnosis"] == 1 and c["case"] == 1 and c["case_group"] == 1
    assert idx.failing_cases("j_1")[0]["path"] == "suite/b"
    assert idx.measurement_series("demo/smoke", "p", "x")[0]["value"] == 1.5
    assert idx.find_runs(project="demo", ref="main")[0]["id"] == "r_1"


def test_leases_expire_without_heartbeat(index_location):
    idx = Index(index_location)
    lid = idx.grant_lease("j_1", ["lab/a"], owner="t", ttl_s=600)
    assert idx.heartbeat(lid)
    assert idx.revoke_stale_leases(now=time.time() + 30) == []
    assert idx.revoke_stale_leases(now=time.time() + 61) == [lid]
    assert not idx.heartbeat(lid)
    lid2 = idx.grant_lease("j_2", ["lab/a"], owner="t", ttl_s=1)
    assert idx.revoke_stale_leases(now=time.time() + 2) == [lid2]


def test_queue_priority_then_fifo(index_location):
    idx = Index(index_location)
    idx.enqueue("r_a", 50, {"n": "a"})
    time.sleep(0.01)
    idx.enqueue("r_b", 80, {"n": "b"})
    time.sleep(0.01)
    idx.enqueue("r_c", 50, {"n": "c"})
    order = [idx.claim_next()[0] for _ in range(3)]  # type: ignore[index]
    assert order == ["r_b", "r_a", "r_c"]
    assert idx.claim_next() is None
    assert idx.requeue_running() == 3


def test_station_priority_arbitration(tmp_path, fake_lab):
    book = StationBook(fake_lab, tmp_path / "locks")
    sid = "fake-bench/nrf-a"
    book.want("low", [sid], 20, since=1.0)
    book.want("high", [sid], 80, since=2.0)
    assert not book.acquire(sid, "low")
    assert book.acquire(sid, "high")
    book.release(sid)
    book.report_canary(sid, True, "")
    book.info[sid].state = "ready"
    assert book.acquire(sid, "low")


def test_rebuild_matches_live_index(project, home, fake_lab):
    from jigworks.sched.engine import Engine, RunRequest

    idx = Index(home.index_location)
    engine = Engine(home, inventory=fake_lab, index=idx)
    engine.execute(engine.prepare(RunRequest(plan_root=project)))
    live = idx.counts()
    rebuilt = Index.rebuild(home.root / "rebuilt.db", home.results).counts()
    assert {k: v for k, v in live.items()} == rebuilt


def test_index_backend_is_the_one_ci_asked_for(home):
    import os

    dialect = Index(home.index_location).engine.dialect.name
    assert dialect == ("postgresql" if os.environ.get("JIGWORKS_TEST_PG_URL") else "sqlite")
