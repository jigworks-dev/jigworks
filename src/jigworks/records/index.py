"""The SQLite index over ``results/``: runs, jobs, attempts, measurements, diagnoses, cases,
stations, leases and the run queue.

All access goes through this module (SQLAlchemy Core) so the backend can become PostgreSQL
without touching the rest of Jigworks. The index is rebuildable from the results tree; records
and attachments stay in files.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    and_,
    create_engine,
    delete,
    event,
    func,
    insert,
    select,
    text,
    update,
)
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import Engine as SAEngine

from jigworks.records.models import CaseRecord, RunRecord, TestRecord
from jigworks.util.ids import new_id
from jigworks.util.timefmt import iso

INDEX_SCHEMA_VERSION = 2  # 2: attempt.emulated (decision 0009)
# columns added after a table was first created: (table, column, SQL type)
ADDED_COLUMNS = [("attempt", "emulated", "BOOLEAN")]

metadata = MetaData()

meta_t = Table("meta", metadata, Column("key", String, primary_key=True), Column("value", Text))

run_t = Table(
    "run",
    metadata,
    Column("id", String, primary_key=True),
    Column("project", String, index=True),
    Column("repo", String),
    Column("commit", String, index=True),
    Column("ref", String, index=True),
    Column("event", String),
    Column("trigger", String),
    Column("priority", String),
    Column("plan_hash", String),
    Column("outcome", String, index=True),
    Column("override", Text),
    Column("started_at", String, index=True),
    Column("finished_at", String),
    Column("baseline_run", String),
)

job_t = Table(
    "job",
    metadata,
    Column("id", String, primary_key=True),
    Column("run_id", String, index=True),
    Column("key", String),
    Column("kind", String),
    Column("test_id", String, index=True),
    Column("build_id", String),
    Column("variant", String),
    Column("variant_kind", String),
    Column("target", String),
    Column("station_id", String, index=True),
    Column("artifact", String),
    Column("status", String),
    Column("flaky", Boolean),
    Column("marginal", Boolean),
    Column("attempts", Integer),
    Column("reason", Text),
)

attempt_t = Table(
    "attempt",
    metadata,
    Column("job_id", String, primary_key=True),
    Column("n", Integer, primary_key=True),
    Column("run_id", String, index=True),
    Column("test_id", String, index=True),
    Column("variant", String),
    Column("target", String),
    Column("station_id", String, index=True),
    Column("dut_id", String),
    Column("artifact", String),
    Column("status", String),
    Column("flaky", Boolean),
    Column("started_at", String),
    Column("duration_ms", Integer),
    Column("emulated", Boolean),  # ran under emulation: its timing isn't native
)

measurement_t = Table(
    "measurement",
    metadata,
    Column("job_id", String, index=True),
    Column("attempt", Integer),
    Column("run_id", String, index=True),
    Column("test_id", String, index=True),
    Column("target", String),
    Column("variant", String),
    Column("phase", String),
    Column("name", String, index=True),
    Column("value", Float),
    Column("text_value", Text),
    Column("unit", String),
    Column("display_unit", String),
    Column("outcome", String),
    Column("marginal", Boolean),
)

diagnosis_t = Table(
    "diagnosis",
    metadata,
    Column("job_id", String, index=True),
    Column("attempt", Integer),
    Column("phase", String),
    Column("code", String, index=True),
    Column("kind", String),
    Column("message", Text),
)

artifact_t = Table(
    "artifact",
    metadata,
    Column("hash", String, primary_key=True),
    Column("build_id", String),
    Column("target", String),
    Column("commit", String),
    Column("rom_bytes", Integer),
    Column("ram_bytes", Integer),
)

case_t = Table(
    "case",
    metadata,
    Column("job_id", String, index=True),
    Column("attempt", Integer),
    Column("path", String),
    Column("status", String),
    Column("duration_ms", Integer),
    Column("message", Text),
)

case_group_t = Table(
    "case_group",
    metadata,
    Column("job_id", String, index=True),
    Column("attempt", Integer),
    Column("path", String),
    Column("passed", Integer),
    Column("failed", Integer),
    Column("broken", Integer),
    Column("skipped", Integer),
)

station_t = Table(
    "station",
    metadata,
    Column("id", String, primary_key=True),
    Column("state", String),
    Column("health", Float),
    Column("jobs_seen", Integer),
    Column("last_used", Float),
    Column("last_canary", Float),
    Column("canary_failures", Integer),
    Column("owner", String),
    Column("updated_at", String),
)

station_event_t = Table(
    "station_event",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("station_id", String, index=True),
    Column("at", String),
    Column("kind", String),
    Column("job_id", String),
    Column("detail", Text),
)

lease_t = Table(
    "lease",
    metadata,
    Column("id", String, primary_key=True),
    Column("job_id", String, index=True),
    Column("owner", String),
    Column("granted_at", Float),
    Column("expires_at", Float),
    Column("heartbeat_at", Float),
    Column("state", String, index=True),  # active | released | revoked
)

lease_station_t = Table(
    "lease_station",
    metadata,
    Column("lease_id", String, primary_key=True),
    Column("station_id", String, primary_key=True),
    Column("role", String),
)

queue_t = Table(
    "queue",
    metadata,
    Column("run_id", String, primary_key=True),
    Column("priority", Integer, index=True),
    Column("enqueued_at", Float),
    Column("state", String, index=True),  # queued | running | done
    Column("request", Text),
)

poll_t = Table(
    "poll_state",
    metadata,
    Column("repo", String, primary_key=True),
    Column("ref", String, primary_key=True),
    Column("sha", String),
    Column("seen_at", String),
)

HEARTBEAT_TIMEOUT_S = 60.0


def is_db_url(path: Path | str) -> bool:
    """A SQLAlchemy URL (e.g. ``postgresql+psycopg://...``) rather than a SQLite file path."""
    return "://" in str(path)


class Index:
    """The rebuildable index over the results tree.

    ``path`` is a SQLite file (the default, in the Jigworks home), ``":memory:"``, or a
    SQLAlchemy URL such as ``postgresql+psycopg://user@host/db``.
    """

    def __init__(self, path: Path | str):
        self.path = path
        if is_db_url(path):
            self.engine: SAEngine = create_engine(str(path), pool_pre_ping=True)
        else:
            if str(path) != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            url = "sqlite://" if str(path) == ":memory:" else f"sqlite:///{path}"
            self.engine = create_engine(
                url, connect_args={"check_same_thread": False, "timeout": 30}
            )

            @event.listens_for(self.engine, "connect")
            def _pragmas(dbapi_conn: Any, _: Any) -> None:
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA synchronous=NORMAL")
                cur.execute("PRAGMA foreign_keys=OFF")
                cur.close()

        self._lock = threading.RLock()
        metadata.create_all(self.engine)
        have = sa_inspect(self.engine)
        with self.engine.begin() as c:
            for table, column, sql_type in ADDED_COLUMNS:
                if column not in {col["name"] for col in have.get_columns(table)}:
                    c.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}"))
        with self.engine.begin() as c:
            c.execute(delete(meta_t).where(meta_t.c.key == "schema_version"))
            c.execute(insert(meta_t).values(key="schema_version", value=str(INDEX_SCHEMA_VERSION)))

    # ------------------------------------------------------------------ runs & records
    def upsert_run(self, run: RunRecord) -> None:
        row = {
            "id": run.run_id,
            "project": run.project,
            "repo": run.repo,
            "commit": run.commit,
            "ref": run.ref,
            "event": run.event,
            "trigger": run.trigger,
            "priority": run.priority,
            "plan_hash": run.plan_hash,
            "outcome": run.outcome,
            "override": json.dumps(run.override) if run.override else None,
            "started_at": run.started_at,
            "finished_at": run.finished_at,
            "baseline_run": run.baseline_run,
        }
        with self._lock, self.engine.begin() as c:
            c.execute(delete(run_t).where(run_t.c.id == run.run_id))
            c.execute(insert(run_t).values(**row))
            c.execute(delete(job_t).where(job_t.c.run_id == run.run_id))
            if run.jobs:
                c.execute(
                    insert(job_t),
                    [
                        {
                            "id": j.job_id,
                            "run_id": run.run_id,
                            "key": j.key,
                            "kind": j.kind,
                            "test_id": j.test_id,
                            "build_id": j.build_id,
                            "variant": j.variant,
                            "variant_kind": j.variant_kind,
                            "target": j.target,
                            "station_id": j.station_id,
                            "artifact": j.artifact,
                            "status": j.status,
                            "flaky": j.flaky,
                            "marginal": j.marginal,
                            "attempts": j.attempts,
                            "reason": j.reason,
                        }
                        for j in run.jobs
                    ],
                )

    def ingest_record(self, rec: TestRecord, commit: str | None = None) -> None:
        key = (rec.job_id, rec.attempt)
        test_id = rec.test_id
        with self._lock, self.engine.begin() as c:
            for t in (attempt_t,):
                c.execute(delete(t).where(and_(t.c.job_id == key[0], t.c.n == key[1])))
            for t in (measurement_t, diagnosis_t, case_t, case_group_t):
                c.execute(delete(t).where(and_(t.c.job_id == key[0], t.c.attempt == key[1])))
            c.execute(
                insert(attempt_t).values(
                    job_id=rec.job_id,
                    n=rec.attempt,
                    run_id=rec.run_id,
                    test_id=test_id,
                    variant=rec.variant,
                    target=rec.target,
                    station_id=rec.station_id,
                    dut_id=rec.dut_id,
                    artifact=rec.artifact,
                    status=rec.status,
                    flaky=rec.flaky,
                    started_at=rec.started_at,
                    duration_ms=rec.duration_ms,
                    emulated=bool((rec.environment.get("place") or {}).get("emulated")),
                )
            )
            ms = []
            for p in rec.phases:
                for m in p.measurements:
                    num = (
                        m.value
                        if isinstance(m.value, int | float) and not isinstance(m.value, bool)
                        else None
                    )
                    ms.append(
                        {
                            "job_id": rec.job_id,
                            "attempt": rec.attempt,
                            "run_id": rec.run_id,
                            "test_id": test_id,
                            "target": rec.target,
                            "variant": rec.variant,
                            "phase": p.name,
                            "name": m.name,
                            "value": num,
                            "text_value": None
                            if num is not None or m.value is None
                            else str(m.value),
                            "unit": m.unit,
                            "display_unit": m.display_unit,
                            "outcome": m.outcome,
                            "marginal": m.is_marginal,
                        }
                    )
            if ms:
                c.execute(insert(measurement_t), ms)
            if rec.diagnoses:
                c.execute(
                    insert(diagnosis_t),
                    [
                        {
                            "job_id": rec.job_id,
                            "attempt": rec.attempt,
                            "phase": d.phase,
                            "code": d.code,
                            "kind": d.kind,
                            "message": d.message,
                        }
                        for d in rec.diagnoses
                    ],
                )
            cases, groups = _flatten_cases(rec.cases)
            if cases:
                c.execute(
                    insert(case_t),
                    [{"job_id": rec.job_id, "attempt": rec.attempt, **x} for x in cases],
                )
            if groups:
                c.execute(
                    insert(case_group_t),
                    [{"job_id": rec.job_id, "attempt": rec.attempt, **g} for g in groups],
                )
            if rec.kind == "build" and rec.artifact:
                rom = rec.measurement("build", "rom_bytes")
                ram = rec.measurement("build", "ram_bytes")
                c.execute(delete(artifact_t).where(artifact_t.c.hash == rec.artifact))
                c.execute(
                    insert(artifact_t).values(
                        hash=rec.artifact,
                        build_id=test_id.split("build:", 1)[-1],
                        target=rec.target,
                        commit=commit,
                        rom_bytes=rom.value if rom else None,
                        ram_bytes=ram.value if ram else None,
                    )
                )

    def runs(self, limit: int = 50, project: str | None = None) -> list[dict[str, Any]]:
        q = select(run_t).order_by(run_t.c.id.desc()).limit(limit)
        if project:
            q = q.where(run_t.c.project == project)
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(q)]

    def jobs(self, run_id: str) -> list[dict[str, Any]]:
        with self.engine.connect() as c:
            return [
                dict(r._mapping) for r in c.execute(select(job_t).where(job_t.c.run_id == run_id))
            ]

    def job(self, job_id: str) -> dict[str, Any] | None:
        with self.engine.connect() as c:
            r = c.execute(select(job_t).where(job_t.c.id == job_id)).first()
            return dict(r._mapping) if r else None

    def awaiting_approval(self, commit_prefix: str | None = None) -> list[dict[str, Any]]:
        """Runs whose jobs wait for a maintainer's approval (newest first)."""
        q = select(run_t).where(run_t.c.outcome == "awaiting_approval")
        if commit_prefix:
            q = q.where(run_t.c.commit.like(f"{commit_prefix.lower()}%"))
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(q.order_by(run_t.c.id.desc()))]

    def find_runs(
        self,
        *,
        project: str,
        ref: str | None = None,
        commit: str | None = None,
        completed: bool = True,
        before: str | None = None,
    ) -> list[dict[str, Any]]:
        q = select(run_t).where(run_t.c.project == project)
        if ref is not None:
            q = q.where(run_t.c.ref == ref)
        if commit is not None:
            q = q.where(run_t.c.commit == commit)
        if completed:
            q = q.where(run_t.c.outcome.in_(["passed", "failed", "incomplete"]))
        if before is not None:
            q = q.where(run_t.c.id < before)
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(q.order_by(run_t.c.id.desc()))]

    def measurements(self, run_id: str, phase: str, name: str) -> list[dict[str, Any]]:
        q = select(measurement_t).where(
            and_(
                measurement_t.c.run_id == run_id,
                measurement_t.c.phase == phase,
                measurement_t.c.name == name,
            )
        )
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(q)]

    def measurement_series(
        self, test_id: str, phase: str, name: str, target: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        q = (
            select(
                measurement_t.c.run_id,
                measurement_t.c.target,
                measurement_t.c.value,
                measurement_t.c.display_unit,
                measurement_t.c.unit,
                run_t.c.commit,
                run_t.c.started_at,
                run_t.c.ref,
            )
            .join(run_t, run_t.c.id == measurement_t.c.run_id)
            .where(
                and_(
                    measurement_t.c.test_id == test_id,
                    measurement_t.c.phase == phase,
                    measurement_t.c.name == name,
                )
            )
            .order_by(measurement_t.c.run_id.desc())
            .limit(limit)
        )
        if target is not None:
            q = q.where(measurement_t.c.target == target)
        with self.engine.connect() as c:
            return list(reversed([dict(r._mapping) for r in c.execute(q)]))

    def attempts_for(
        self, test_id: str, variant: str | None, target: str | None, limit: int = 50
    ) -> list[dict[str, Any]]:
        q = select(attempt_t).where(attempt_t.c.test_id == test_id)
        q = (
            q.where(attempt_t.c.variant == variant)
            if variant is not None
            else q.where(attempt_t.c.variant.is_(None))
        )
        q = q.where(attempt_t.c.target == target) if target is not None else q
        with self.engine.connect() as c:
            return [
                dict(r._mapping)
                for r in c.execute(
                    q.order_by(attempt_t.c.run_id.desc(), attempt_t.c.n.desc()).limit(limit)
                )
            ]

    def job_history(
        self,
        test_id: str | None,
        variant: str | None,
        target: str | None,
        kind: str = "test",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Final job statuses for one history key, newest first, with run info."""
        q = (
            select(job_t, run_t.c.commit, run_t.c.ref, run_t.c.started_at, run_t.c.event)
            .join(run_t, run_t.c.id == job_t.c.run_id)
            .where(job_t.c.kind == kind)
            .order_by(job_t.c.run_id.desc())
            .limit(limit)
        )
        q = (
            q.where(job_t.c.test_id == test_id)
            if kind == "test"
            else q.where(job_t.c.build_id == test_id)
        )
        q = (
            q.where(job_t.c.variant == variant)
            if variant is not None
            else q.where(job_t.c.variant.is_(None))
        )
        q = (
            q.where(job_t.c.target == target)
            if target is not None
            else q.where(job_t.c.target.is_(None))
        )
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(q)]

    def history_keys(self) -> list[dict[str, Any]]:
        q = select(
            job_t.c.kind, job_t.c.test_id, job_t.c.build_id, job_t.c.variant, job_t.c.target
        ).distinct()
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(q)]

    def artifact_sizes(self, build_id: str, target: str, limit: int = 50) -> list[dict[str, Any]]:
        """ROM/RAM per run for one build target, oldest first."""
        q = (
            select(
                measurement_t.c.run_id,
                measurement_t.c.name,
                measurement_t.c.value,
                run_t.c.commit,
                run_t.c.ref,
                run_t.c.started_at,
            )
            .join(run_t, run_t.c.id == measurement_t.c.run_id)
            .join(job_t, job_t.c.id == measurement_t.c.job_id)
            .where(
                and_(
                    job_t.c.kind == "build",
                    job_t.c.build_id == build_id,
                    job_t.c.target == target,
                    measurement_t.c.phase == "build",
                    measurement_t.c.name.in_(["rom_bytes", "ram_bytes"]),
                    job_t.c.status == "passed",
                )
            )
            .order_by(measurement_t.c.run_id.desc())
            .limit(limit * 2)
        )
        rows: dict[str, dict[str, Any]] = {}
        with self.engine.connect() as c:
            for r in c.execute(q):
                d = rows.setdefault(
                    r.run_id,
                    {
                        "run_id": r.run_id,
                        "commit": r.commit,
                        "ref": r.ref,
                        "started_at": r.started_at,
                    },
                )
                d[r.name] = r.value
        return sorted(rows.values(), key=lambda d: d["run_id"])[-limit:]

    def diagnoses(self, job_id: str) -> list[dict[str, Any]]:
        with self.engine.connect() as c:
            return [
                dict(r._mapping)
                for r in c.execute(select(diagnosis_t).where(diagnosis_t.c.job_id == job_id))
            ]

    def failing_cases(self, job_id: str) -> list[dict[str, Any]]:
        with self.engine.connect() as c:
            return [
                dict(r._mapping) for r in c.execute(select(case_t).where(case_t.c.job_id == job_id))
            ]

    def attempts_of(self, job_ids: list[str]) -> list[dict[str, Any]]:
        """Every attempt of these jobs, with its diagnosis codes (``codes``)."""
        if not job_ids:
            return []
        with self.engine.connect() as c:
            rows = [
                dict(r._mapping)
                for r in c.execute(select(attempt_t).where(attempt_t.c.job_id.in_(job_ids)))
            ]
            codes: dict[tuple[str, int], list[str]] = {}
            for r in c.execute(
                select(diagnosis_t.c.job_id, diagnosis_t.c.attempt, diagnosis_t.c.code).where(
                    diagnosis_t.c.job_id.in_(job_ids)
                )
            ):
                codes.setdefault((r.job_id, r.attempt), []).append(r.code)
        for r in rows:
            r["codes"] = sorted(set(codes.get((r["job_id"], r["n"]), [])))
        return sorted(rows, key=lambda r: (r["job_id"], r["n"]))

    def measurements_of(self, job_ids: list[str]) -> list[dict[str, Any]]:
        """Every measurement of these jobs' attempts."""
        if not job_ids:
            return []
        q = select(measurement_t).where(measurement_t.c.job_id.in_(job_ids))
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(q)]

    def recent_attempts(self, limit: int = 2000) -> list[dict[str, Any]]:
        """The newest attempts (by run), with their job's kind, for the timeline."""
        q = (
            select(attempt_t, job_t.c.kind, job_t.c.variant_kind, job_t.c.build_id)
            .select_from(attempt_t.outerjoin(job_t, job_t.c.id == attempt_t.c.job_id))
            .where(attempt_t.c.started_at.is_not(None))
            .order_by(attempt_t.c.run_id.desc(), attempt_t.c.job_id, attempt_t.c.n)
            .limit(limit)
        )
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(q)]

    # ------------------------------------------------------------------ stations
    def station_states(self) -> dict[str, dict[str, Any]]:
        with self.engine.connect() as c:
            return {r.id: dict(r._mapping) for r in c.execute(select(station_t))}

    def save_station(self, sid: str, info: Any) -> None:
        row = {
            "id": sid,
            "state": info.state,
            "health": info.health,
            "jobs_seen": info.jobs_seen,
            "last_used": info.last_used,
            "last_canary": info.last_canary,
            "canary_failures": info.canary_failures,
            "owner": info.owner,
            "updated_at": iso(),
        }
        with self._lock, self.engine.begin() as c:
            c.execute(delete(station_t).where(station_t.c.id == sid))
            c.execute(insert(station_t).values(**row))

    def station_event(self, sid: str, kind: str, job_id: str | None, detail: str) -> None:
        with self._lock, self.engine.begin() as c:
            c.execute(
                insert(station_event_t).values(
                    station_id=sid, at=iso(), kind=kind, job_id=job_id, detail=detail
                )
            )

    def station_events(self, sid: str, limit: int = 50) -> list[dict[str, Any]]:
        q = (
            select(station_event_t)
            .where(station_event_t.c.station_id == sid)
            .order_by(station_event_t.c.id.desc())
            .limit(limit)
        )
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(q)]

    # ------------------------------------------------------------------ leases
    def grant_lease(self, job_id: str, station_ids: list[str], owner: str, ttl_s: float) -> str:
        lid = new_id("lease")
        now = time.time()
        with self._lock, self.engine.begin() as c:
            c.execute(
                insert(lease_t).values(
                    id=lid,
                    job_id=job_id,
                    owner=owner,
                    granted_at=now,
                    expires_at=now + ttl_s,
                    heartbeat_at=now,
                    state="active",
                )
            )
            c.execute(
                insert(lease_station_t),
                [{"lease_id": lid, "station_id": s, "role": "dut"} for s in station_ids],
            )
        return lid

    def heartbeat(self, lease_id: str) -> bool:
        """Refresh the lease; False if it was revoked or has expired."""
        now = time.time()
        with self._lock, self.engine.begin() as c:
            row = c.execute(select(lease_t).where(lease_t.c.id == lease_id)).first()
            if row is None or row.state != "active" or now > row.expires_at:
                return False
            c.execute(update(lease_t).where(lease_t.c.id == lease_id).values(heartbeat_at=now))
            return True

    def end_lease(self, lease_id: str) -> None:
        with self._lock, self.engine.begin() as c:
            c.execute(
                update(lease_t)
                .where(and_(lease_t.c.id == lease_id, lease_t.c.state == "active"))
                .values(state="released")
            )

    def revoke_stale_leases(
        self, now: float | None = None, timeout_s: float = HEARTBEAT_TIMEOUT_S
    ) -> list[str]:
        """Revoke active leases with no heartbeat for ``timeout_s`` or past their TTL."""
        now = now or time.time()
        with self._lock, self.engine.begin() as c:
            stale = (
                c.execute(
                    select(lease_t.c.id).where(
                        and_(
                            lease_t.c.state == "active",
                            (lease_t.c.heartbeat_at < now - timeout_s)
                            | (lease_t.c.expires_at < now),
                        )
                    )
                )
                .scalars()
                .all()
            )
            if stale:
                c.execute(update(lease_t).where(lease_t.c.id.in_(stale)).values(state="revoked"))
            return list(stale)

    def active_leases(self) -> list[dict[str, Any]]:
        q = (
            select(lease_t, lease_station_t.c.station_id)
            .join(lease_station_t, lease_station_t.c.lease_id == lease_t.c.id)
            .where(lease_t.c.state == "active")
        )
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(q)]

    def lease(self, lease_id: str) -> dict[str, Any] | None:
        with self.engine.connect() as c:
            r = c.execute(select(lease_t).where(lease_t.c.id == lease_id)).first()
            return dict(r._mapping) if r else None

    # ------------------------------------------------------------------ queue
    def enqueue(self, run_id: str, priority: int, request: dict[str, Any]) -> None:
        with self._lock, self.engine.begin() as c:
            c.execute(
                insert(queue_t).values(
                    run_id=run_id,
                    priority=priority,
                    enqueued_at=time.time(),
                    state="queued",
                    request=json.dumps(request),
                )
            )

    def claim_next(self) -> tuple[str, dict[str, Any]] | None:
        """Highest priority first; FIFO within a priority class."""
        with self._lock, self.engine.begin() as c:
            row = c.execute(
                select(queue_t)
                .where(queue_t.c.state == "queued")
                .order_by(queue_t.c.priority.desc(), queue_t.c.enqueued_at.asc())
                .limit(1)
            ).first()
            if row is None:
                return None
            c.execute(update(queue_t).where(queue_t.c.run_id == row.run_id).values(state="running"))
            return row.run_id, json.loads(row.request)

    def queue_done(self, run_id: str) -> None:
        with self._lock, self.engine.begin() as c:
            c.execute(update(queue_t).where(queue_t.c.run_id == run_id).values(state="done"))

    def queue(self, states: tuple[str, ...] = ("queued", "running")) -> list[dict[str, Any]]:
        q = (
            select(queue_t)
            .where(queue_t.c.state.in_(states))
            .order_by(queue_t.c.priority.desc(), queue_t.c.enqueued_at.asc())
        )
        with self.engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(q)]

    def requeue_running(self) -> int:
        """After a daemon restart, runs left ``running`` go back to the queue."""
        with self._lock, self.engine.begin() as c:
            return c.execute(
                update(queue_t).where(queue_t.c.state == "running").values(state="queued")
            ).rowcount

    # ------------------------------------------------------------------ poller state
    def poll_seen(self, repo: str) -> dict[str, str]:
        with self.engine.connect() as c:
            return {r.ref: r.sha for r in c.execute(select(poll_t).where(poll_t.c.repo == repo))}

    def poll_set(self, repo: str, ref: str, sha: str) -> None:
        with self._lock, self.engine.begin() as c:
            c.execute(delete(poll_t).where(and_(poll_t.c.repo == repo, poll_t.c.ref == ref)))
            c.execute(insert(poll_t).values(repo=repo, ref=ref, sha=sha, seen_at=iso()))

    # ------------------------------------------------------------------ maintenance
    def counts(self) -> dict[str, int]:
        out = {}
        with self.engine.connect() as c:
            for t in (
                run_t,
                job_t,
                attempt_t,
                measurement_t,
                diagnosis_t,
                case_t,
                case_group_t,
                artifact_t,
                station_event_t,
            ):
                out[t.name] = c.execute(select(func.count()).select_from(t)).scalar_one()
        return out

    @classmethod
    def rebuild(cls, path: Path | str, results_root: Path) -> Index:
        """Recreate the index from the results tree (records are the source of truth)."""
        from jigworks.records.writer import ResultsTree

        if is_db_url(path):
            engine = create_engine(str(path))
            metadata.drop_all(engine)
            engine.dispose()
        else:
            for suffix in ("", "-wal", "-shm"):
                Path(str(path) + suffix).unlink(missing_ok=True)
        idx = cls(path)
        tree = ResultsTree(results_root)
        for run_id in tree.run_ids():
            run = tree.read_run(run_id)
            idx.upsert_run(run)
            for rp in tree.records(run_id):
                idx.ingest_record(tree.read_record(rp), commit=run.commit)
        stations_dir = results_root / "stations"
        if stations_dir.exists():
            for f in sorted(stations_dir.glob("*/history.jsonl")):
                sid = f.parent.name.replace("__", "/")
                for line in f.read_text().splitlines():
                    e = json.loads(line)
                    kind = e["kind"] if e.get("from") == e.get("to") else f"{e['kind']}->{e['to']}"
                    with idx._lock, idx.engine.begin() as c:
                        c.execute(
                            insert(station_event_t).values(
                                station_id=sid,
                                at=e["at"],
                                kind=kind,
                                job_id=e.get("job_id"),
                                detail=e.get("detail", ""),
                            )
                        )
        return idx


def _flatten_cases(cases: list[CaseRecord]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Non-passing leaves, plus per-group counts (passing leaves stay in the record file)."""
    leaves: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []

    def walk(node: CaseRecord, prefix: str) -> dict[str, int]:
        path = f"{prefix}/{node.name}" if prefix else node.name
        if node.is_leaf:
            st = node.status or "skipped"
            if st != "passed":
                leaves.append(
                    {
                        "path": path,
                        "status": st,
                        "duration_ms": node.duration_ms,
                        "message": node.message,
                    }
                )
            return {"passed": 0, "failed": 0, "broken": 0, "skipped": 0, st: 1}
        counts = {"passed": 0, "failed": 0, "broken": 0, "skipped": 0}
        for ch in node.children:
            for k, v in walk(ch, path).items():
                counts[k] = counts.get(k, 0) + v
        groups.append({"path": path, **counts})
        return counts

    for c in cases:
        walk(c, "")
    return leaves, groups
