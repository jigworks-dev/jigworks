"""Series attachments drawn in the report (report/trace.py)."""

from __future__ import annotations

from jigworks.records.models import Bound, MeasurementRecord, PhaseRecord, TestRecord
from jigworks.report.trace import read_series, traces


def _record(phases: list[PhaseRecord]) -> TestRecord:
    return TestRecord.model_validate(
        {
            "test_id": "p/power",
            "job_id": "j_1",
            "attempt": 1,
            "run_id": "r_1",
            "variant": "hw",
            "provider": "lab",
            "runner": "jigworks",
            "status": "failed",
            "started_at": "2026-12-08T00:00:00.000Z",
            "phases": [ph.model_dump() for ph in phases],
        }
    )


def test_a_meter_trace_is_drawn_with_its_limits(tmp_path):
    adir = tmp_path / "attempt"
    (adir / "attachments" / "idle").mkdir(parents=True)
    rows = "".join(f"{i / 1000:.6f},{(600 if i % 50 else 900) * 1e-6:.6e}\n" for i in range(2000))
    (adir / "attachments" / "idle" / "meter-1.csv").write_text("t_s,current_A\n" + rows)
    (adir / "attachments" / "idle" / "notes.csv").write_text("a,b\n1,2\n")  # not a series
    m = MeasurementRecord(
        name="idle_current",
        value=6e-4,
        unit="A",
        display_unit="uA",
        validators=[Bound(op="<=", value=20e-6)],
        marginal=[Bound(op="<=", value=18e-6)],
    )
    phase = PhaseRecord.model_validate(
        {
            "name": "idle",
            "kind": "main",
            "result": "fail",
            "measurements": [m.model_dump()],
            "attachments": ["attachments/idle/meter-1.csv", "attachments/idle/notes.csv"],
        }
    )
    [c] = traces(_record([phase]), adir, "../x/")
    assert c["title"] == "idle · meter-1.csv" and c["href"] == "../x/attachments/idle/meter-1.csv"
    assert [r["label"] for r in c["refs"]] == ["<= 20uA", "marginal <= 18uA"]
    assert c["summary"].startswith("2000 samples at 1000 Hz · mean 606uA")
    assert "max 900uA" in c["summary"] and c["duration"] == "2 s"
    # one band point per pixel column, top and bottom: the spikes survive the downsampling
    assert len(c["band"].split()) == 2 * len(c["mean"].split()) == 2 * 480


def test_a_monitor_trace_matches_its_measurement_by_name(tmp_path):
    f = tmp_path / "temp.csv"
    f.write_text("t_s,temp_C\n0.0,25\n0.1,26\n0.2,85\n")
    assert read_series(f) == ("temp_C", [0.0, 0.1, 0.2], [25.0, 26.0, 85.0])
    assert read_series(tmp_path / "missing.csv") is None
    phase = PhaseRecord.model_validate(
        {
            "name": "soak",
            "kind": "main",
            "result": "continue",
            "measurements": [
                MeasurementRecord(name="other", unit="C", display_unit="C").model_dump(),
                MeasurementRecord(
                    name="temp", unit="C", display_unit="C", validators=[Bound(op="<=", value=80)]
                ).model_dump(),
            ],
            "attachments": ["temp.csv"],
        }
    )
    [c] = traces(_record([phase]), tmp_path, "")
    assert [r["label"] for r in c["refs"]] == ["<= 80C"]
