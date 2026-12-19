"""Whole jobs on a worker (decision 0011, section 4): a build, or a test that must run where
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

from hillab.home import Home
from hillab.records.models import DiagnosisRecord, TestRecord
from hillab.remote.protocol import JobError
from hillab.util.timefmt import iso

log = logging.getLogger("hillab.agent.jobs")

KEEP_JOBS = 100  # finished jobs whose results the agent keeps for the coordinator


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
        runs: Any = (),
        coordinator: str | None = None,
        sandbox: Any = None,
        untrusted_only: bool = False,
        no_secrets: bool = False,
    ):
        self.home = home
        self.offers = list(offers)
        # a worker (decision 0015): "tests" (test code for lab stations, through the
        # coordinator's station proxy) and "sims" (simulated and container tests)
        self.runs = sorted(set(runs))
        self.coordinator = coordinator  # its API URL: lab tests reach their stations there
        self.sandbox = sandbox  # remote/sandbox.Sandbox: untrusted attempts run in it
        self.untrusted_only = untrusted_only  # it refuses trusted runs' jobs
        self.no_secrets = no_secrets  # --no-secrets: it refuses jobs that come with secrets
        self.source_path = source_path
        self.cpus = cpus
        self.accept_licenses = tuple(accept_licenses)
        self.memory = memory
        self.root = home.root / "agent" / "jobs"
        self.sources = home.root / "agent" / "sources"
        self.jobs: dict[str, AgentJob] = {}
        self._lock = threading.Lock()
        self._build_slot = threading.Semaphore(1)

    def recover(self) -> list[Path]:
        """At start: what a killed worker left (secrets/leftovers.recover_worker): attempt
        directories with no record, which may hold unredacted output, and its secrets' temporary
        directories."""
        from hillab.secrets.leftovers import recover_worker

        return recover_worker(self.root)

    # ------------------------------------------------------------------ what it holds
    def holds(self) -> list[str]:
        """Its Yocto work dirs (``yocto.work_dir`` names): a coordinator prefers the agent
        that already holds a build's, whose next build is minutes, not hours."""
        d = self.home.work / "yocto"
        return sorted(p.name for p in d.iterdir() if p.is_dir()) if d.is_dir() else []

    def artifact(self, digest: str) -> Path | None:
        """A file of a build this agent ran (its store), for the coordinator to fetch."""
        from hillab.build.artifacts import ArtifactBlobs

        p = ArtifactBlobs(self.home.artifacts).path(digest)
        return p if p.is_file() else None

    # ------------------------------------------------------------------ secrets (decision 0016)
    def takes_secrets(self) -> bool:
        """Registered as ``secrets``: not with --untrusted-only, a sandbox for trusted runs too,
        or --no-secrets."""
        sandboxes_trusted = self.sandbox is not None and bool(self.sandbox.cfg.trusted)
        return not (self.no_secrets or self.untrusted_only or sandboxes_trusted)

    def _take_secrets(self, body: dict[str, Any]) -> list[Any]:
        """The values out of the body before anything keeps it (the job list, the attempt's
        spec, a traceback); refused (409 secrets_refused) for an untrusted or sandboxed job,
        whatever the coordinator decided."""
        from hillab.remote.protocol import SECRETS
        from hillab.secrets import REFUSED, Delivery

        raw = body.pop(SECRETS, None)
        if not raw:
            return []
        why = None
        if not body.get("trusted", False):
            why = "the job is from an untrusted run"
        elif self.sandbox is not None and self.sandbox.cfg.trusted:
            why = "this worker runs every job in its sandbox, and nothing secret goes in one"
        elif self.untrusted_only:
            why = "this worker takes only untrusted runs' jobs"
        elif self.no_secrets:
            why = "this worker was started with --no-secrets"
        if why is not None:
            raise JobError(409, f"secrets refused: {why}", code=REFUSED)
        try:
            return [Delivery.from_body(d) for d in (raw if isinstance(raw, list) else [raw])]
        except ValueError as e:
            raise JobError(400, f"bad secrets: {e}") from None

    # ------------------------------------------------------------------ jobs
    def start(self, body: dict[str, Any]) -> dict[str, Any]:
        kind = body.get("kind")
        if kind not in ("build", "test"):
            raise JobError(400, f"unknown job kind {kind!r}")
        secrets = self._take_secrets(body)
        if self.untrusted_only and body.get("trusted", True):
            raise JobError(409, "this worker takes only untrusted runs' jobs (--untrusted-only)")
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
        threading.Thread(
            target=self._run, args=(job, secrets), name=f"job-{jid}", daemon=True
        ).start()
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
        from hillab.remote.sources import unpack

        digest = str(body["source"])
        root = unpack(self.source_path(digest), self.sources / digest[:16])
        plan_file = (root / str(body.get("plan") or "hillab.yaml")).resolve()
        if not plan_file.is_relative_to(root.resolve()):
            raise JobError(400, "the plan file is outside the source")
        return plan_file, plan_file.parent

    def _run(self, job: AgentJob, secrets: list[Any] | None = None) -> None:
        body = job.body
        secrets = secrets or []
        slot = self._build_slot if job.kind == "build" else None
        pending: Path | None = None
        if secrets:
            # until the redaction pass ends: a worker killed in between has its attempt
            # removed at its next start (secrets.leftovers.recover_worker), record or not
            from hillab.secrets.leftovers import mark_worker_attempt

            pending = mark_worker_attempt(
                self.root, str(body.get("run_id")), str(body.get("job_id")), job.id
            )
        try:
            if slot is not None:
                slot.acquire()
            job.state = "running"
            log.info("job %s (%s) started", job.id, job.kind)
            record = self._build(job, secrets) if job.kind == "build" else self._test(job, secrets)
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
        if secrets:
            record = self._redact(job, record, secrets)
            secrets.clear()  # gone with the attempt
        if pending is not None:
            pending.unlink(missing_ok=True)
        job.record = json.loads(record.model_dump_json())
        job.finished = time.time()
        job.state = "done"
        log.info("job %s finished: %s", job.id, record.status)
        self._forget_old()

    def _redact(self, job: AgentJob, record: TestRecord, secrets: list[Any]) -> TestRecord:
        """The worker's redaction pass (decision 0016, section 5.3): its attachments and the
        record, before the coordinator fetches them; the record names the secrets it got."""
        from hillab.secrets import best_effort
        from hillab.secrets.redact import Redactor

        r = Redactor([(d.name, d.value) for d in secrets])
        found: set[str] = set()
        if job.attempt_dir is not None:
            found |= r.tree(job.attempt_dir)
        found |= r.scan(record.model_dump_json().encode())
        clean = TestRecord.model_validate(r.obj(record.model_dump(mode="json")))
        clean.environment["secrets"] = sorted({d.name for d in secrets})
        if job.attempt_dir is not None and (job.attempt_dir / "record.json").exists():
            from hillab.util.fs import atomic_write_text

            atomic_write_text(job.attempt_dir / "record.json", clean.model_dump_json(indent=2))
        # in the job's result: this worker's audit has no sink, the coordinator's records it
        from hillab.secrets import WORKER_REDACTED

        clean.environment[WORKER_REDACTED] = sorted(found)
        if found:
            best_effort(
                "secret.redacted",
                subject_id=str(job.body.get("job_id")),
                names=sorted(found),
                attempt=job.body.get("attempt"),
                where="worker",
            )
        return clean

    def _build(self, job: AgentJob, secrets: list[Any] | None = None) -> TestRecord:
        from hillab.build.artifacts import ArtifactBlobs
        from hillab.build.runner import BuildContext, run_build
        from hillab.plan.loader import load_plan
        from hillab.records.writer import ResultsTree
        from hillab.util.env import run_env

        body = job.body
        plan_file, root = self._source(body)
        lp = load_plan(plan_file)
        if lp.plan is None:
            raise JobError(400, f"the plan doesn't load here: {lp.diagnostics[:1]}")
        build = lp.plan.build_by_id(str(body["build_id"]))
        if build is None:
            raise JobError(400, f"the plan has no build {body['build_id']!r}")
        if build.system != "yocto" or build.command is not None:
            return self._build_here(job, lp, root, build, secrets or [])
        n = int(body.get("attempt") or 1)
        results = ResultsTree(self.root)
        job.attempt_dir = results.attempt_dir(str(body["run_id"]), str(body["job_id"]), n)
        job.attempt_dir.mkdir(parents=True, exist_ok=True)
        trusted = bool(body.get("trusted", True))
        runtime = lp.plan.build_runtime(build)
        wrap = None
        if not trusted or (self.sandbox is not None and self.sandbox.cfg.trusted):
            # an untrusted Yocto build: in the sandbox too, never as this worker (decision 0015)
            from hillab.service.workers.sandbox import SandboxError
            from hillab.station.container import owner_labels

            if self.sandbox is None:
                raise JobError(409, "an untrusted build needs a worker with a sandbox")
            try:
                runtime = self.sandbox.runtime_for(runtime, build.system)
            except SandboxError as e:
                return TestRecord(
                    kind="build",
                    test_id=f"{lp.plan.name}/build:{build.id}",
                    job_id=str(body["job_id"]),
                    attempt=n,
                    run_id=str(body["run_id"]),
                    target=str(body["target"]),
                    status="broken",
                    started_at=iso(),
                    message=str(e),
                    diagnoses=[DiagnosisRecord(code=e.code, kind="test", message=str(e))],
                )
            wrap = self.sandbox.build_wrap(
                {**owner_labels(), "job": str(body["job_id"])}, self.coordinator
            )
        ctx = BuildContext(
            plan=lp.plan,
            plan_root=root,
            store=ArtifactBlobs(self.home.artifacts),
            work=self.home.work,
            run_id=str(body["run_id"]),
            job_id=str(body["job_id"]),
            attempt=n,
            attempt_dir=job.attempt_dir,
            environment=dict(body.get("environment") or {}),
            timeout_s=float(body.get("timeout_s") or 6 * 3600),
            base_env=run_env(self.home.config(), trusted=trusted),
            runtime=runtime,
            home_root=self.home.root,
            cpus=self.cpus,
            memory=self.memory,
            accept_licenses=self.accept_licenses,
            source=str(body.get("source_name") or "") or None,
        )
        if wrap is not None:
            ctx.sandbox = wrap
            if self.sandbox is not None and self.sandbox.cfg.yocto_mirrors:
                ctx.yocto_mirrors = Path(self.sandbox.cfg.yocto_mirrors).expanduser()
        from hillab.secrets.deliver import delivered

        # never with a sandbox: secrets were refused at start for such a job
        with delivered([] if wrap is not None else list(secrets or [])) as ctx.secrets:
            record = run_build(ctx, build, str(body["target"]))
        from hillab import placement

        place = placement.container_place(ctx.runtime) if ctx.runtime else placement.host_place()
        record.environment["place"] = placement.record_of(place)
        results.write_record(record)
        return record

    def _build_here(
        self, job: AgentJob, lp: Any, root: Path, build: Any, secrets: list[Any]
    ) -> TestRecord:
        """A worker's build (decision 0015): its environment resolved and checked here, as the
        daemon does for its own builds, then built; the lock and variables go back with the
        record (``env_record``, ``env_vars``)."""
        from types import SimpleNamespace

        from hillab.build import environments as envs
        from hillab.build.runner import run_build
        from hillab.records.models import EnvironmentRecord
        from hillab.sched.engine import Engine, RunError, RunRequest

        body = job.body
        plan = lp.plan
        target = str(body["target"])
        run_id, job_id = str(body["run_id"]), str(body["job_id"])
        n = int(body.get("attempt") or 1)
        engine = Engine(self.home, self.home.config())
        job.attempt_dir = engine.results.attempt_dir(run_id, job_id, n)
        job.attempt_dir.mkdir(parents=True, exist_ok=True)
        runtime = plan.build_runtime(build)
        trusted = bool(body.get("trusted", True))
        wrap = None
        if not trusted or (self.sandbox is not None and self.sandbox.cfg.trusted):
            # untrusted code builds in a sandbox (decision 0015, section 4), in a container
            from hillab.service.workers.sandbox import SandboxError
            from hillab.station.container import owner_labels

            if self.sandbox is None:
                raise JobError(409, "an untrusted build needs a worker with a sandbox")
            try:
                runtime = self.sandbox.runtime_for(runtime, build.system)
            except SandboxError as e:
                return TestRecord(
                    kind="build",
                    test_id=f"{plan.name}/build:{build.id}",
                    job_id=job_id,
                    attempt=n,
                    run_id=run_id,
                    target=target,
                    status="broken",
                    started_at=iso(),
                    message=str(e),
                    diagnoses=[DiagnosisRecord(code=e.code, kind="test", message=str(e))],
                )
            wrap = self.sandbox.build_wrap({**owner_labels(), "job": job_id}, self.coordinator)
            if not trusted:
                # an environment it needs and nobody prepared: in an egress sandbox, into
                # this worker's untrusted environments (decision 0015, section 6)
                from hillab.service.workers.sandbox import preparer

                sb = self.sandbox
                h = self.home
                engine.env_sandbox = lambda: preparer(
                    sb,
                    rw=[h.envs_untrusted, h.toolchains_untrusted],
                    ro=[h.envs, h.toolchains],
                    labels={**owner_labels(), "job": job_id},
                    coordinator=self.coordinator,
                )
        pins: dict[str, str] = {}
        for raw in (body.get("env_pins") or {}).get(build.id, []):
            rec = EnvironmentRecord.model_validate(raw)
            envs.remember(self.home.envs / "locks", rec)
            pins[build.id] = rec.key
        graph = SimpleNamespace(
            jobs=[SimpleNamespace(kind="build", build_id=build.id, runtime=runtime, target=target)]
        )
        try:
            provenance, res = engine.environments(
                lp,
                plan,
                graph,
                RunRequest(
                    plan_root=root,
                    environments=pins or None,
                    trust="trusted" if body.get("trusted") else "untrusted",
                ),
            )
        except RunError as e:
            return TestRecord(
                kind="build",
                test_id=f"{plan.name}/build:{build.id}",
                job_id=job_id,
                attempt=n,
                run_id=run_id,
                target=target,
                status="broken",
                started_at=iso(),
                message=str(e),
                diagnoses=[DiagnosisRecord(code="environment_failed", kind="test", message=str(e))],
            )
        ctx = engine.build_context(
            plan=plan,
            plan_root=root,
            provenance=provenance,
            envs=res,
            build=build,
            run_id=run_id,
            job_id=job_id,
            attempt=n,
            timeout_s=float(body.get("timeout_s") or 3600),
            runtime=runtime,
            trusted=bool(body.get("trusted")),
            source=str(body.get("source_name") or "") or None,
        )
        ctx.sandbox = wrap
        if wrap is not None and self.sandbox is not None and self.sandbox.cfg.yocto_mirrors:
            ctx.yocto_mirrors = Path(self.sandbox.cfg.yocto_mirrors).expanduser()
        # the coordinator's provenance of the source (toolchain pin, its tools) beside this
        # machine's own, which the build ran with
        ctx.environment = {**dict(body.get("environment") or {}), **ctx.environment}
        from hillab.secrets.deliver import delivered

        # never with a sandbox: secrets were refused at start for such a job
        with delivered([] if wrap is not None else secrets) as ctx.secrets:
            record = run_build(ctx, build, target)
        from hillab import placement

        place = placement.container_place(runtime) if runtime else placement.host_place()
        record.environment["place"] = placement.record_of(place)
        key = res.by_build.get(build.id)
        if key is not None and key in res.environments:
            record.environment["env_record"] = res.environments[key].model_dump(mode="json")
            record.environment["env_vars"] = res.env_vars.get(build.id, {})
        engine.results.write_record(record)
        return record

    def _test(self, job: AgentJob, secrets: list[Any] | None = None) -> TestRecord:
        """An attempt laid out in this agent's home: its plan, work dir and images here."""
        from hillab.build.artifacts import ArtifactBlobs
        from hillab.records.writer import ResultsTree
        from hillab.runners.spec import AttemptSpec
        from hillab.sched.executor import run_attempt

        body = job.body
        _, root = self._source(body)
        spec = AttemptSpec.model_validate(body["spec"])
        results = ResultsTree(self.root)
        job.attempt_dir = results.attempt_dir(spec.run_id, spec.job_id, spec.attempt)
        work = self.home.work / "attempts" / f"{spec.job_id}-{spec.attempt}"
        store = ArtifactBlobs(self.home.artifacts)
        for artifact in body.get("artifacts") or []:  # sent by the coordinator (decision 0015)
            self._import_artifact(store, str(artifact))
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
        if spec.station_proxy == "coordinator":  # a lab test: its stations, through the proxy
            if not self.coordinator:
                raise JobError(409, "this worker has no coordinator URL to reach stations through")
            spec.station_proxy = self.coordinator.rstrip("/")
        env = {
            # only what the coordinator sends: the attempt token, its builds' variables
            **{str(k): str(v) for k, v in (body.get("env") or {}).items()},
            "HILLAB_ARTIFACTS": str(self.home.artifacts),
        }
        trusted = bool(body.get("trusted", True))
        if not trusted or (self.sandbox is not None and self.sandbox.cfg.trusted):
            if self.sandbox is None:
                raise JobError(409, "an untrusted attempt needs a worker with a sandbox")
            # nothing secret reaches a sandbox (refused at start; checked again here)
            if secrets:
                from hillab.secrets import REFUSED

                raise JobError(409, "secrets refused: the attempt would be sandboxed", REFUSED)
            return self._sandboxed(job, spec, results, env, Path(str(root)))
        from hillab.secrets.deliver import delivered
        from hillab.util.env import run_env

        # this machine's secrets (its own token to the coordinator) stay out, as on the daemon
        with delivered(list(secrets or [])) as given:
            result = run_attempt(
                spec,
                results,
                env={**env, **given.env},
                base_env=run_env(self.home.config(), trusted=True),
                cancelled=job.cancel,
                no_core=bool(secrets),
            )
        return result.record

    def _sandboxed(
        self, job: AgentJob, spec: Any, results: Any, env: dict[str, str], source: Path
    ) -> TestRecord:
        """The attempt in a container of its own (decision 0015, section 4): no network, no
        token (the relay on its one socket adds it), only its source (read-only), its images
        and its attempt directory."""
        from hillab.remote.client import unix_url
        from hillab.sched.attempt import base_record
        from hillab.sched.executor import run_attempt
        from hillab.service.workers.relay import Relay
        from hillab.service.workers.sandbox import SandboxError
        from hillab.station.container import owner_labels

        sb = self.sandbox
        attempt = f"{spec.job_id}-{spec.attempt}"
        try:
            prep = sb.prepare(spec.runtime_image, spec.build_system)
        except SandboxError as e:
            record = base_record(spec)
            record.status = "broken"
            record.message = str(e)
            record.diagnoses.append(DiagnosisRecord(code=e.code, kind="test", message=str(e)))
            return record
        token = env.pop("HILLAB_ATTEMPT_TOKEN", None)
        work = Path(spec.work_dir or spec.attempt_dir)
        import shutil
        import tempfile

        # short and private (0700): a socket's path has ~100 bytes at most
        relay_dir = Path(tempfile.mkdtemp(prefix="hl-relay-", dir="/tmp"))
        relay = None
        if spec.station_proxy is not None:
            if not token:
                raise JobError(409, "a lab attempt came without its token")
            relay = Relay(relay_dir / "coordinator.sock", spec.station_proxy, attempt, token)
            relay.start()
        name = f"hl-sandbox-{attempt}".lower()
        # in the sandbox: its simulators run in it (no container in a container), its
        # stations through the relay's socket
        spec = spec.model_copy(
            update={
                "runtime_image": None,
                "runtime_engine": None,
                "station_proxy": unix_url(sb.socket_inside(relay_dir))
                if relay is not None
                else None,
            }
        )
        network_admin = (spec.medium or {}).get("kind") in ("ip", "ethernet")
        labels = {**owner_labels(), "attempt": attempt, "sandbox": "1"}

        def wrap(inner: list[str]) -> list[str]:
            from hillab.station import children

            return sb.argv(
                prep,
                name,
                inner,
                rw=[Path(spec.attempt_dir), work],
                ro=[source],
                socket_dir=relay_dir if relay is not None else None,
                # its own ledger, never the host's: its pids are another namespace's, and
                # removing the container ends them all
                env={children.ENV: str(work / "sandbox-children.jsonl")},
                labels=labels,
                network_admin=network_admin,
            )

        try:
            result = run_attempt(
                spec,
                results,
                env={},
                cancelled=job.cancel,
                sandbox=(wrap, lambda ledger: sb.backend.register(name, ledger)),
            )
        finally:
            if relay is not None:
                relay.stop()
            shutil.rmtree(relay_dir, ignore_errors=True)
        record = result.record
        record.environment["sandbox"] = sb.backend.describe(prep)
        results.write_record(record)
        return record

    def _import_artifact(self, store: Any, artifact: str) -> None:
        """A build's manifest and files, sent ahead by hash, into this home's store."""

        def take(digest: str) -> Path:
            dst = Path(store.path(digest))
            if not dst.exists():
                src = Path(self.source_path(digest))
                if not src.is_file():
                    raise JobError(409, f"artifact file {digest[:12]} not sent: PUT it first")
                if store.put_file(src) != f"sha256:{digest}":
                    raise JobError(409, f"artifact file {digest[:12]} doesn't match its hash")
            return dst

        manifest = json.loads(take(artifact.removeprefix("sha256:")).read_text(encoding="utf-8"))
        for digest in (manifest.get("files") or {}).values():
            take(str(digest).removeprefix("sha256:"))

    def _forget_old(self) -> None:
        with self._lock:
            done = sorted(
                (j for j in self.jobs.values() if j.state == "done"),
                key=lambda j: j.finished or 0,
            )
            for j in done[: max(0, len(done) - KEEP_JOBS)]:
                del self.jobs[j.id]
