"""A test's history across runs and the station timeline (report/history.py)."""

from __future__ import annotations

from jigworks.records.index import Index
from jigworks.records.models import (
    DiagnosisRecord,
    JobSummary,
    MeasurementRecord,
    PhaseRecord,
    RunRecord,
    TestRecord,
)
from jigworks.report.history import _busy_s, _sessions, fmt_ms, history_rows, timeline


def _fmt(v, unit, display_unit):
    return f"{v:g}{unit}"


def _run(idx: Index, n: int, at: str, jobs: list[tuple[str, str, int]]) -> None:
    """A run with one test job per (job id, final status, attempts)."""
    idx.upsert_run(
        RunRecord(
            run_id=f"r_{n:02d}",
            project="demo",
            event="push",
            outcome="passed",
            ref="main",
            commit=f"c{n:02d}" + "0" * 38,
            started_at=at,
            jobs=[
                JobSummary(
                    job_id=j,
                    key=f"test:smoke:hw:b{n}",
                    kind="test",
                    test_id="smoke",
                    variant="hw",
                    variant_kind="hardware",
                    target="b",
                    status=st,  # type: ignore[arg-type]
                    attempts=a,
                )
                for j, st, a in jobs
            ],
        )
    )


def _attempt(job: str, n: int, run: str, status: str, station: str, at: str, ms: int, **kw):
    return TestRecord(
        test_id="demo/smoke",
        job_id=job,
        attempt=n,
        run_id=run,
        status=status,  # type: ignore[arg-type]
        started_at=at,
        duration_ms=ms,
        variant="hw",
        target="b",
        station_id=station,
        **kw,
    )


def _value(v: float) -> list[PhaseRecord]:
    return [
        PhaseRecord(
            name="crc",
            measurements=[MeasurementRecord(name="took", value=v, unit="s", outcome="pass")],
        )
    ]


def _seed(idx: Index) -> None:
    # run 1: passed first try on a; run 2: broken on b, then passed on a; run 3: failed on b
    _run(idx, 1, "2026-12-09T10:00:00.000Z", [("j_1", "passed", 1)])
    idx.ingest_record(
        _attempt(
            "j_1",
            1,
            "r_01",
            "passed",
            "lab/a",
            "2026-12-09T10:00:10.000Z",
            20_000,
            phases=_value(1.0),
        )
    )
    _run(idx, 2, "2026-12-09T10:05:00.000Z", [("j_2", "passed", 2)])
    idx.ingest_record(
        _attempt(
            "j_2",
            1,
            "r_02",
            "broken",
            "lab/b",
            "2026-12-09T10:05:10.000Z",
            5_000,
            diagnoses=[DiagnosisRecord(code="device_gone", kind="station")],
            phases=_value(9.0),
        )
    )
    idx.ingest_record(
        _attempt(
            "j_2",
            2,
            "r_02",
            "passed",
            "lab/a",
            "2026-12-09T10:05:20.000Z",
            22_000,
            phases=_value(1.2),
        )
    )
    _run(idx, 3, "2026-12-09T10:10:00.000Z", [("j_3", "failed", 1)])
    idx.ingest_record(
        _attempt("j_3", 1, "r_03", "failed", "lab/b", "2026-12-09T10:10:10.000Z", 30_000)
    )


def test_history_rows_and_summary(index_location):
    idx = Index(index_location)
    _seed(idx)
    hist = list(reversed(idx.job_history("smoke", "hw", "b")))  # oldest first, as the report has it
    th = history_rows(idx, hist, _fmt)
    rows = th["rows"]
    assert [r["run_id"] for r in rows] == ["r_03", "r_02", "r_01"]  # newest first
    retried = rows[1]
    assert retried["attempts"] == 2 and retried["codes"] == ["device_gone"]
    assert [(t["n"], t["station"], t["status"]) for t in retried["tries"]] == [
        (1, "lab/b", "broken"),
        (2, "lab/a", "passed"),
    ]
    # the final attempt's value, not the broken attempt's
    assert th["columns"] == ["crc.took"] and retried["vals"] == ["1.2s"]
    assert retried["duration"] == "22.0 s"
    sm = th["summary"]
    assert (sm["passed"], sm["failed"], sm["pass_rate"], sm["first_try"], sm["retried"]) == (
        2,
        1,
        "67%",
        1,
        1,
    )
    assert sm["median"] == "21.0 s"
    by = {s["id"]: s for s in sm["stations"]}
    assert (by["lab/a"]["passed"], by["lab/a"]["median"]) == (2, "21.0 s")
    assert (by["lab/b"]["broken"], by["lab/b"]["failed"], by["lab/b"]["median"]) == (1, 1, "")


def test_timeline_lanes_and_sessions(index_location):
    idx = Index(index_location)
    _seed(idx)
    # an hour later: a separate session
    _run(idx, 4, "2026-12-09T11:30:00.000Z", [("j_4", "passed", 1)])
    idx.ingest_record(
        _attempt("j_4", 1, "r_04", "passed", "lab/a", "2026-12-09T11:30:00.000Z", 10_000)
    )
    sessions = timeline(idx)
    assert len(sessions) == 2
    newest, older = sessions
    assert newest["attempts"] == 1 and newest["runs"] == 1
    assert older["attempts"] == 4 and older["statuses"] == {"passed": 2, "broken": 1, "failed": 1}
    assert [lane["name"] for lane in older["lanes"]] == ["lab/a", "lab/b"]
    # 10:00:10 to 10:10:40: lab/a busy 42 s of 630 s
    assert older["lanes"][0]["busy"] == "7%"
    bars = older["bars"]
    assert len(bars) == 4 and all(b["x"] >= older["left"] for b in bars)
    assert {b["status"] for b in bars} == {"passed", "broken", "failed"}
    assert all("smoke:hw @ b" in b["title"] for b in bars)


def test_timeline_puts_builds_and_overlaps_on_their_own_rows():
    attempts = [
        {
            "job_id": f"j_{i}",
            "n": 1,
            "run_id": "r_1",
            "test_id": "demo/build:app",
            "variant": None,
            "target": "b",
            "station_id": None,
            "status": "passed",
            "started_at": f"2026-12-09T10:00:0{i}.000Z",
            "duration_ms": 5_000,
            "kind": "build",
            "variant_kind": None,
        }
        for i in range(3)
    ]
    (s,) = _sessions(attempts)
    assert {b.lane for b in s.bars} == {"builds"}
    assert _busy_s(s.bars) == 7.0  # 10:00:00-10:00:07, overlaps counted once


def test_fmt_ms():
    assert (fmt_ms(None), fmt_ms(1234), fmt_ms(200_000), fmt_ms(3_725_000)) == (
        "",
        "1.2 s",
        "3m 20s",
        "1h 02m",
    )


def test_emulated_runs_are_kept_apart(index_location):
    """Decision 0009: a run under emulation (an amd64 image on an arm64 engine) is slower and
    its timing less steady, so it's out of the pass rate, retries and durations, summarized on
    its own."""
    idx = Index(index_location)
    emulated = {"place": {"kind": "container", "emulated": True, "host_arch": "arm64"}}
    for n, (status, ms, env) in enumerate(
        [("passed", 10_000, {}), ("passed", 12_000, {}), ("failed", 90_000, emulated)], 1
    ):
        at = f"2026-12-10T10:0{n}:00.000Z"
        _run(idx, n, at, [(f"j_{n}", status, 1)])
        idx.ingest_record(
            _attempt(f"j_{n}", 1, f"r_{n:02d}", status, "lab/a", at, ms, environment=env)
        )
    hist = list(reversed(idx.job_history("smoke", "hw", "b")))
    th = history_rows(idx, hist, _fmt)
    assert [r["emulated"] for r in th["rows"]] == [True, False, False]
    sm = th["summary"]
    assert (sm["runs"], sm["passed"], sm["failed"], sm["pass_rate"]) == (2, 2, 0, "100%")
    assert sm["slowest"] == "12.0 s"  # the emulated 90 s isn't among the native durations
    assert sm["emulated"]["runs"] == 1 and sm["emulated"]["failed"] == 1
