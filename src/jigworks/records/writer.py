"""The ``results/`` tree::

results/
  runs/<run-id>/
    run.json
    provenance.json
    jobs/<job-id>/
      repro.sh
      attempts/<n>/
        record.json
        attachments/
  stations/<station-id>/history.jsonl
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

from jigworks.records.models import Provenance, RunRecord, TestRecord
from jigworks.util.fs import atomic_write_text


class ResultsTree:
    def __init__(self, root: Path):
        self.root = root

    def run_dir(self, run_id: str) -> Path:
        return self.root / "runs" / run_id

    def job_dir(self, run_id: str, job_id: str) -> Path:
        return self.run_dir(run_id) / "jobs" / job_id

    def attempt_dir(self, run_id: str, job_id: str, attempt: int) -> Path:
        return self.job_dir(run_id, job_id) / "attempts" / str(attempt)

    def write_run(self, run: RunRecord) -> Path:
        path = self.run_dir(run.run_id) / "run.json"
        atomic_write_text(path, run.model_dump_json(indent=2) + "\n")
        return path

    def read_run(self, run_id: str) -> RunRecord:
        return RunRecord.model_validate_json((self.run_dir(run_id) / "run.json").read_text())

    def write_provenance(self, run_id: str, prov: Provenance) -> Path:
        path = self.run_dir(run_id) / "provenance.json"
        atomic_write_text(path, prov.model_dump_json(indent=2) + "\n")
        return path

    def write_record(self, record: TestRecord) -> Path:
        path = self.attempt_dir(record.run_id, record.job_id, record.attempt) / "record.json"
        atomic_write_text(path, record.model_dump_json(indent=2) + "\n")
        return path

    def read_record(self, path: Path) -> TestRecord:
        return TestRecord.model_validate_json(path.read_text())

    def records(self, run_id: str) -> list[Path]:
        return sorted(self.run_dir(run_id).glob("jobs/*/attempts/*/record.json"))

    def run_ids(self) -> list[str]:
        runs = self.root / "runs"
        if not runs.exists():
            return []
        return sorted(p.name for p in runs.iterdir() if (p / "run.json").exists())

    def write_repro(self, run_id: str, job_id: str, argv: list[str], cwd: str | None) -> Path:
        path = self.job_dir(run_id, job_id) / "repro.sh"
        lines = [
            "#!/bin/sh",
            "# Reproduce this job on a machine with the same toolchain.",
            "set -e",
        ]
        if cwd:
            lines.append(f"cd {shlex.quote(cwd)}")
        lines.append(shlex.join(argv))
        atomic_write_text(path, "\n".join(lines) + "\n")
        path.chmod(0o755)
        return path

    def append_station_event(self, station_id: str, event: dict) -> None:
        path = self.root / "stations" / station_id.replace("/", "__") / "history.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(json.dumps(event) + "\n")
