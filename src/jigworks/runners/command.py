"""The ``command`` runner: any command that writes JUnit XML to ``$JIGWORKS_OUT``.

Measurements are optional, via ``$JIGWORKS_OUT/measurements.json``::

    [{"name": "boot_time", "value": 0.41, "unit": "s", "max": "1s"}]
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path

from jigworks.plan.models import Limit, Test
from jigworks.records.models import DiagnosisRecord, PhaseRecord, TestRecord
from jigworks.runners.caseutil import parse_junit, rollup
from jigworks.runners.spec import AttemptSpec
from jigworks.testkit.measurement import (
    Measurement,
    ValidatorError,
    evaluate,
    validators_from_limit,
)
from jigworks.util.quantity import parse_unit
from jigworks.util.timefmt import iso


def _measurements(
    path: Path, plan_limits: dict[str, Limit], phase: PhaseRecord, record: TestRecord
) -> bool:
    failed = False
    data = json.loads(path.read_text())
    items = [{"name": k, "value": v} for k, v in data.items()] if isinstance(data, dict) else data
    for item in items:
        try:
            unit = parse_unit(item.get("unit", ""))
            m = Measurement(item["name"]).with_unit(unit)
            if item.get("min") is not None or item.get("max") is not None:
                m.in_range(item.get("min"), item.get("max"))
            if item["name"] in plan_limits:
                validators, source = validators_from_limit(plan_limits[item["name"]]), "plan"
            else:
                validators, source = m.validators, "test"
            mrec = evaluate(m, item.get("value"), validators, source)
        except (KeyError, ValueError, ValidatorError) as e:
            record.diagnoses.append(
                DiagnosisRecord(
                    code="invalid_measurements", kind="test", message=str(e), phase="run"
                )
            )
            continue
        phase.measurements.append(mrec)
        failed |= mrec.outcome == "fail"
    return failed


def run(spec: AttemptSpec, record: TestRecord) -> TestRecord:
    test = Test.model_validate(spec.test)
    out_dir = Path(spec.attempt_dir) / "attachments" / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = Path(spec.attempt_dir) / "attachments" / "command.log"
    argv = list(test.args)
    env = {
        **os.environ,
        **spec.env,
        "JIGWORKS_OUT": str(out_dir),
        "JIGWORKS_TARGET": spec.target or "",
        "JIGWORKS_ARTIFACT_DIR": spec.build_dir or "",
    }
    phase = PhaseRecord(name="run", started_at=iso())
    record.phases.append(phase)
    record.attachments.append("attachments/command.log")
    with log_path.open("w") as log:
        log.write(f"$ {shlex.join(argv)}\n")
        log.flush()
        try:
            proc = subprocess.run(
                argv,
                cwd=spec.plan_root,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=spec.timeout_s,
                check=False,
            )
            rc: int | None = proc.returncode
        except FileNotFoundError as e:
            record.status = "broken"
            record.diagnoses.append(
                DiagnosisRecord(code="tool_missing", kind="station", message=str(e), phase="run")
            )
            phase.result = "error"
            return record
        except subprocess.TimeoutExpired:
            rc = None
    xmls = sorted(out_dir.glob("**/*.xml"))
    for x in xmls:
        try:
            record.cases += parse_junit(x)
        except Exception as e:
            record.diagnoses.append(
                DiagnosisRecord(
                    code="bad_junit", kind="test", message=f"{x.name}: {e}", phase="run"
                )
            )
    measurement_failed = False
    if (out_dir / "measurements.json").exists():
        measurement_failed = _measurements(
            out_dir / "measurements.json", test.limits, phase, record
        )
    if rc is None:
        record.diagnoses.append(
            DiagnosisRecord(
                code="timeout",
                kind="code",
                message=f"command timed out after {spec.timeout_s:.0f}s",
                phase="run",
            )
        )
    if any(d.kind in ("station", "test") for d in record.diagnoses):
        record.status = "broken"
    elif rc is None or measurement_failed:
        record.status = "failed"
    elif not xmls:
        if rc == 0:
            record.status = "broken"
            record.diagnoses.append(
                DiagnosisRecord(
                    code="no_results",
                    kind="test",
                    message="the command wrote no JUnit XML to $JIGWORKS_OUT",
                    phase="run",
                )
            )
        else:
            record.status = "failed"
            record.diagnoses.append(
                DiagnosisRecord(
                    code="command_failed", kind="code", message=f"exit code {rc}", phase="run"
                )
            )
    else:
        status = rollup(record.cases)
        record.status = (
            "failed"
            if status == "failed"
            else ("passed" if status in ("passed", "skipped") else status)
        )  # type: ignore[assignment]
        if status == "skipped":
            record.status = "skipped"
    phase.result = "continue" if record.status in ("passed", "skipped") else "fail"
    record.message = record.message or (None if record.status == "passed" else f"exit code {rc}")
    return record
