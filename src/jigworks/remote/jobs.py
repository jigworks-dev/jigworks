"""Whole jobs on a build agent (decision 0011, section 4): a build, or a test that must run where
its build did (ptest, oeqa).

The coordinator sends the plan's source once (``PUT /artifacts/<sha256>``, a tarball: see
``sources.py``), then ``POST /jobs`` with what to run. The agent unpacks the source, runs the job
in its own home (its store, work dirs and Yocto caches, its config's build limits) and keeps the
record, the attachments and the artifacts until the coordinator fetches them
(``GET /jobs/<id>``, ``GET /jobs/<id>/attachments``, ``GET /artifacts/<sha256>``).

Jobs outlive the coordinator's connection: a build that took hours isn't thrown away because the
coordinator restarted; it asks again for the job by id. One build runs at a time (a build uses
the machine); tests run as they come.
"""

from __future__ import annotations

import io
import json
import logging
import tarfile
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jigworks.home import Home
from jigworks.records.models import DiagnosisRecord, TestRecord
from jigworks.util.timefmt import iso

log = logging.getLogger("jigworks.agent.jobs")

KEEP_JOBS = 100  # finished jobs whose results the agent keeps for the coordinator


class JobError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class AgentJob:
    id: str
    kind: str
    body: dict[str, Any]
    state: str = "queued"  # queued | running | done
    record: dict[str, Any] | None = None
    attempt_dir: Path | None = None
    started: float = field(default_factory=time.time)
    finished: float | None = None
    cancel: threading.Event = field(default_factory=threading.Event)

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "state": self.state,
            "record": self.record,
            "elapsed_s": round((self.finished or time.time()) - self.started, 1),
        }


class AgentJobs:
    def __init__(
        self,
        home: Home,
        offers: list[str],
        source_path: Any,  # digest -> Path of the tarball the coordinator sent (agent.artifact_path)
        *,
        cpus: float | None = None,
        memory: str | None = None,
        accept_licenses: Any = (),
    ):
        self.home = home
        self.offers = list(offers)
        self.source_path = source_path
        self.cpus = cpus
        self.accept_licenses = tuple(accept_licenses)
        self.memory = memory
        self.root = home.root / "agent" / "jobs"
        self.sources = home.root / "agent" / "sources"
        self.jobs: dict[str, AgentJob] = {}
        self._lock = threading.Lock()
        self._build_slot = threading.Semaphore(1)

    # ------------------------------------------------------------------ what it holds
    def holds(self) -> list[str]:
        """Its Yocto work dirs (``yocto.work_dir`` names): a coordinator prefers the agent
        that already holds a build's, whose next build is minutes, not hours."""
        d = self.home.work / "yocto"
        return sorted(p.name for p in d.iterdir() if p.is_dir()) if d.is_dir() else []

    def artifact(self, digest: str) -> Path | None:
        """A file of a build this agent ran (its store), for the coordinator to fetch."""
        from jigworks.build.artifacts import ArtifactStore

        p = ArtifactStore(self.home.artifacts).path(digest)
        return p if p.is_file() else None

    # ------------------------------------------------------------------ jobs
    def start(self, body: dict[str, Any]) -> dict[str, Any]:
        kind = body.get("kind")
        if kind not in ("build", "test"):
            raise JobError(400, f"unknown job kind {kind!r}")
        jid = f"{body.get('job_id')}-{body.get('attempt')}"
        with self._lock:
            job = self.jobs.get(jid)
            if job is not None:  # the coordinator asking again (it restarted, or retried)
                return job.to_json()
            if kind == "build":
                system = body.get("system")
                if system not in self.offers:
                    raise JobError(
                        409, f"this agent doesn't build {system!r} (it offers {self.offers})"
                    )
            tarball = self.source_path(str(body.get("source") or ""))
            if not tarball.is_file():
                raise JobError(409, f"source {body.get('source')} not sent: PUT it first")
            job = AgentJob(jid, kind, body)
            self.jobs[jid] = job
        threading.Thread(target=self._run, args=(job,), name=f"job-{jid}", daemon=True).start()
        return job.to_json()

    def get(self, jid: str) -> AgentJob:
        job = self.jobs.get(jid)
        if job is None:
            raise JobError(404, f"no job {jid} on this agent (it restarted, or never had it)")
        return job

    def cancel(self, jid: str) -> dict[str, Any]:
        job = self.get(jid)
        job.cancel.set()
        return job.to_json()

    def attachments(self, jid: str) -> bytes:
        """The job's attachments directory as a tarball."""
        job = self.get(jid)
        if job.state != "done" or job.attempt_dir is None:
            raise JobError(409, f"job {jid} hasn't finished")
        buf = io.BytesIO()
        root = job.attempt_dir / "attachments"
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            if root.is_dir():
                for p in sorted(root.rglob("*")):
                    if p.is_file():
                        tar.add(p, arcname=p.relative_to(root).as_posix())
        return buf.getvalue()

    # ------------------------------------------------------------------ running
    def _source(self, body: dict[str, Any]) -> tuple[Path, Path]:
        """(the plan file, the plan's root) in the unpacked source."""
        from jigworks.remote.sources import unpack

        digest = str(body["source"])
        root = unpack(self.source_path(digest), self.sources / digest[:16])
        plan_file = (root / str(body.get("plan") or "jigworks.yaml")).resolve()
        if not plan_file.is_relative_to(root.resolve()):
            raise JobError(400, "the plan file is outside the source")
        return plan_file, plan_file.parent

    def _run(self, job: AgentJob) -> None:
        body = job.body
        slot = self._build_slot if job.kind == "build" else None
        try:
            if slot is not None:
                slot.acquire()
            job.state = "running"
            log.info("job %s (%s) started", job.id, job.kind)
            record = self._build(job) if job.kind == "build" else self._test(job)
        except Exception as e:  # never leave the coordinator without a record
            log.error("job %s: %s", job.id, traceback.format_exc())
            record = TestRecord(
                test_id=str(body.get("test_id") or body.get("build_id") or job.id),
                job_id=str(body.get("job_id")),
                attempt=int(body.get("attempt") or 1),
                run_id=str(body.get("run_id")),
                status="broken",
                started_at=iso(),
                message=f"the agent couldn't run the job: {e}",
                diagnoses=[
                    DiagnosisRecord(code="agent_error", kind="station", message=str(e)[:2000])
                ],
            )
        finally:
            if slot is not None:
                slot.release()
        job.record = json.loads(record.model_dump_json())
        job.finished = time.time()
        job.state = "done"
        log.info("job %s finished: %s", job.id, record.status)
        self._forget_old()

    def _build(self, job: AgentJob) -> TestRecord:
        from jigworks.build.artifacts import ArtifactStore
        from jigworks.build.runner import BuildContext, run_build
        from jigworks.plan.loader import load_plan
        from jigworks.records.writer import ResultsTree

        body = job.body
        plan_file, root = self._source(body)
        lp = load_plan(plan_file)
        if lp.plan is None:
            raise JobError(400, f"the plan doesn't load here: {lp.diagnostics[:1]}")
        build = lp.plan.build_by_id(str(body["build_id"]))
        if build is None:
            raise JobError(400, f"the plan has no build {body['build_id']!r}")
        n = int(body.get("attempt") or 1)
        results = ResultsTree(self.root)
        job.attempt_dir = results.attempt_dir(str(body["run_id"]), str(body["job_id"]), n)
        job.attempt_dir.mkdir(parents=True, exist_ok=True)
        ctx = BuildContext(
            plan=lp.plan,
            plan_root=root,
            store=ArtifactStore(self.home.artifacts),
            work=self.home.work,
            run_id=str(body["run_id"]),
            job_id=str(body["job_id"]),
            attempt=n,
            attempt_dir=job.attempt_dir,
            environment=dict(body.get("environment") or {}),
            timeout_s=float(body.get("timeout_s") or 6 * 3600),
            runtime=lp.plan.build_runtime(build),
            home_root=self.home.root,
            cpus=self.cpus,
            memory=self.memory,
            accept_licenses=self.accept_licenses,
            source=str(body.get("source_name") or "") or None,
        )
        record = run_build(ctx, build, str(body["target"]))
        from jigworks import placement

        place = placement.container_place(ctx.runtime) if ctx.runtime else placement.host_place()
        record.environment["place"] = placement.record_of(place)
        results.write_record(record)
        return record

    def _test(self, job: AgentJob) -> TestRecord:
        """An attempt laid out in this agent's home: its plan, work dir and images here."""
        from jigworks.build.artifacts import ArtifactStore
        from jigworks.records.writer import ResultsTree
        from jigworks.runners.spec import AttemptSpec
        from jigworks.sched.executor import run_attempt

        body = job.body
        _, root = self._source(body)
        spec = AttemptSpec.model_validate(body["spec"])
        results = ResultsTree(self.root)
        job.attempt_dir = results.attempt_dir(spec.run_id, spec.job_id, spec.attempt)
        work = self.home.work / "attempts" / f"{spec.job_id}-{spec.attempt}"
        store = ArtifactStore(self.home.artifacts)
        multi = len(spec.nodes) > 1
        for role, node in spec.nodes.items():
            if node.artifact:
                dest = work / "artifact" / role if multi else work / "artifact"
                node.files = {k: str(v) for k, v in store.materialize(node.artifact, dest).items()}
        first = next(iter(spec.nodes.values()), None)
        spec = spec.model_copy(
            update={
                "plan_root": str(root),
                "attempt_dir": str(job.attempt_dir),
                "results_root": str(self.root),
                "work_dir": str(work),
                "inventory": [],
                "artifact_files": first.files if first is not None else {},
                "build_dir": first.build_dir if first is not None else spec.build_dir,
            }
        )
        result = run_attempt(
            spec,
            results,
            env={"JIGWORKS_ARTIFACTS": str(self.home.artifacts)},
            cancelled=job.cancel,
        )
        return result.record

    def _forget_old(self) -> None:
        with self._lock:
            done = sorted(
                (j for j in self.jobs.values() if j.state == "done"),
                key=lambda j: j.finished or 0,
            )
            for j in done[: max(0, len(done) - KEEP_JOBS)]:
                del self.jobs[j.id]
