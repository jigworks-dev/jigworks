"""Run one test attempt in a child process; enforce the timeout; always run station teardown.

The parent holds the lease (and its heartbeat) and the station lock; the child runs the test. If
the child hangs it gets SIGTERM (it then runs test teardown), then SIGKILL after a grace period.
Station teardown runs here, in the parent, whatever happened in the child.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from jigworks.records.models import DiagnosisRecord, TestRecord
from jigworks.records.writer import ResultsTree
from jigworks.runners.spec import AttemptSpec
from jigworks.sched.attempt import base_record
from jigworks.station.drivers.base import ActionLog, DriverError
from jigworks.station.inventory import Station
from jigworks.util.fs import atomic_write_text

TERM_GRACE_S = 20.0


@dataclass
class AttemptResult:
    record: TestRecord
    teardown_ok: bool = True
    teardown_message: str = ""
    teardown: dict[str, bool] = field(default_factory=dict)  # station -> its teardown worked


def station_teardown(station: Station, attachments: Path | None) -> tuple[bool, str]:
    """Stop captures, power off (or reset when there's no power control), release handles."""
    from jigworks.station.handle import open_station

    if station.agent is not None:
        from jigworks.remote.client import remote_teardown

        return remote_teardown(station, attachments)

    actions = ActionLog(path=attachments / "station-teardown.log" if attachments else None)
    try:
        handle = open_station(station, actions=actions, open_consoles=False)
    except DriverError as e:
        return False, f"teardown could not open station: {e}"
    errors = []
    try:
        for node in handle.nodes.values():
            power_driver = getattr(node.power, "name", "none")
            try:
                if power_driver != "none":
                    node.power.off()
                else:
                    node.reset()
            except DriverError as e:
                errors.append(f"{node.role}: {e}")
    finally:
        handle.close()
    return (not errors), "; ".join(errors) or "station powered off"


def run_attempt(
    spec: AttemptSpec,
    results: ResultsTree,
    *,
    station: Station | list[Station] | None = None,
    env: dict[str, str] | None = None,
    base_env: dict[str, str] | None = None,
    heartbeat: Callable[[], bool] | None = None,
    heartbeat_every: float = 15.0,
    on_start: Callable[[subprocess.Popen[bytes]], None] | None = None,
    cancelled: threading.Event | None = None,
) -> AttemptResult:
    """Run the attempt and return its record (also written to disk).

    ``heartbeat`` is called every ``heartbeat_every`` seconds; returning False means the lease was
    revoked and the attempt is stopped with a ``lease_revoked`` diagnosis.
    """
    attempt_dir = Path(spec.attempt_dir)
    attempt_dir.mkdir(parents=True, exist_ok=True)
    spec_path = attempt_dir / "attempt-spec.json"
    atomic_write_text(spec_path, spec.model_dump_json(indent=2))
    record_path = attempt_dir / "record.json"
    record_path.unlink(missing_ok=True)

    from jigworks.station import children

    child_env = {**(os.environ if base_env is None else base_env), **(env or {})}
    ledger = Path(spec.work_dir or spec.attempt_dir) / children.LEDGER
    ledger.parent.mkdir(parents=True, exist_ok=True)
    children.sweep(ledger)  # a stale one from an earlier try of this attempt
    child_env[children.ENV] = str(ledger)
    src = str(Path(__file__).resolve().parents[2])
    child_env["PYTHONPATH"] = src + (
        os.pathsep + child_env["PYTHONPATH"] if child_env.get("PYTHONPATH") else ""
    )
    log = (attempt_dir / "attachments").mkdir(parents=True, exist_ok=True) or (
        attempt_dir / "attachments" / "runner.log"
    )
    with log.open("ab") as logf:
        proc = subprocess.Popen(
            [sys.executable, "-m", "jigworks.sched.attempt", str(spec_path)],
            stdout=logf,
            stderr=subprocess.STDOUT,
            env=child_env,
            start_new_session=True,
        )
        if on_start:
            on_start(proc)
        deadline = time.monotonic() + spec.timeout_s
        next_beat = time.monotonic() + heartbeat_every
        reason: str | None = None
        while proc.poll() is None:
            now = time.monotonic()
            if now >= deadline:
                reason = "timeout"
                break
            if cancelled is not None and cancelled.is_set():
                # Ctrl-C on the run: stop the test like a timeout does (its teardown phases
                # still run), then station teardown below.
                reason = "cancelled"
                break
            if heartbeat is not None and now >= next_beat:
                next_beat = now + heartbeat_every
                if not heartbeat():
                    reason = "lease_revoked"
                    break
            time.sleep(0.05)
        if reason is not None:
            _stop(proc)

    record: TestRecord | None = None
    if record_path.exists():
        try:
            record = results.read_record(record_path)
        except Exception:
            record = None
    if record is None:
        record = base_record(spec)
        record.status = "broken"
        if reason == "timeout":
            record.diagnoses.append(
                DiagnosisRecord(
                    code="timeout",
                    kind="test",
                    message=f"test process did not stop after {spec.timeout_s:.0f}s timeout",
                )
            )
        else:
            record.diagnoses.append(
                DiagnosisRecord(
                    code="executor_lost",
                    kind="station",
                    message=f"test process exited {proc.returncode} without a record; see runner.log",
                )
            )
    if reason == "cancelled":
        record.status = "skipped"
        record.diagnoses = [
            d for d in record.diagnoses if d.code not in ("timeout", "test_timeout")
        ]
        record.diagnoses.append(
            DiagnosisRecord(code="cancelled", kind="info", message="run interrupted; test stopped")
        )
    elif reason == "lease_revoked":
        record.status = "broken"
        record.diagnoses.append(
            DiagnosisRecord(
                code="lease_revoked",
                kind="station",
                message="lease heartbeat lost; attempt stopped",
            )
        )
    elif reason == "timeout" and not any(d.code == "timeout" for d in record.diagnoses):
        record.diagnoses.append(
            DiagnosisRecord(
                code="timeout", kind="code", message=f"timed out after {spec.timeout_s:.0f}s"
            )
        )
        if record.status == "passed":
            record.status = "failed"

    # Whatever the ending (a kill skips the attempt's own teardown), nothing it started lives on.
    left = children.sweep(ledger)
    if left:
        record.diagnoses.append(
            DiagnosisRecord(
                code="orphans_killed",
                kind="info",
                message=f"still running after the test process ended, killed: {', '.join(left)}",
            )
        )

    result = AttemptResult(record)
    stations = [] if station is None else station if isinstance(station, list) else [station]
    for st in stations:
        ok, msg = station_teardown(st, attempt_dir / "attachments")
        if len(stations) > 1:
            msg = f"{st.qualified_id}: {msg}"
        result.teardown[st.qualified_id] = ok
        if not ok:
            result.teardown_ok = False
            result.teardown_message = "; ".join(filter(None, [result.teardown_message, msg]))
            record.diagnoses.append(
                DiagnosisRecord(code="teardown_failed", kind="station", message=msg)
            )
            record.status = "broken"
        elif result.teardown_ok and not result.teardown_message:
            result.teardown_message = msg
    record.attachments = sorted(
        {
            *record.attachments,
            *(
                str(p.relative_to(attempt_dir))
                for p in (attempt_dir / "attachments").rglob("*")
                if p.is_file()
            ),
        }
    )
    results.write_record(record)
    return result


def _stop(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except PermissionError:  # macOS: the group just exited and awaits reaping
        pass
    try:
        proc.wait(timeout=TERM_GRACE_S)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
