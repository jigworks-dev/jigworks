"""The run lifecycle, shared by ``jigworks run`` (in-process) and the daemon.

1. Resolve: load and check the plan, pin the commit, record provenance, check the toolchain.
2. Compile: plan + event -> job graph.
3. Build, 4. Run: dispatch every job whose inputs are ready, as slots and stations allow.
5. Diagnose and retry: ``broken`` + station diagnosis -> another station; ``failed`` -> ``retries``.
6. Gate, 7. Report (hooks; see ``records/``).
"""

from __future__ import annotations

import os
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from jigworks import placement
from jigworks.build import provenance as prov
from jigworks.build.artifacts import ArtifactStore
from jigworks.build.environments import Resolution
from jigworks.build.runner import BuildContext, prune_build_dirs, run_build
from jigworks.home import Config, Home
from jigworks.plan.check import check_plan
from jigworks.plan.compile import (
    CompileError,
    Filters,
    Job,
    JobGraph,
    compile_plan,
    parse_selection,
)
from jigworks.plan.loader import LoadedPlan, load_plan
from jigworks.plan.models import Build, Plan
from jigworks.records.models import (
    DiagnosisRecord,
    JobSummary,
    Provenance,
    RunRecord,
    TestRecord,
    Trust,
)
from jigworks.records.writer import ResultsTree
from jigworks.runners.spec import AttemptSpec, NodeImage
from jigworks.sched.executor import run_attempt
from jigworks.sched.health import HealthKeeper
from jigworks.sched.matcher import (
    Candidate,
    assign,
    assignable,
    choose,
    could_match,
    role_candidates,
)
from jigworks.sched.stations import StationBook
from jigworks.station.inventory import Inventory
from jigworks.util.env import run_env
from jigworks.util.ids import new_id
from jigworks.util.timefmt import iso, parse_duration

Priority = Literal["release", "interactive", "pr", "nightly", "background"]
PRIORITY_VALUE: dict[str, int] = {
    "release": 100,
    "interactive": 80,
    "pr": 50,
    "nightly": 20,
    "background": 10,
}


# Station-kind diagnoses that a firmware that doesn't boot also produces.
BOOT_FAILURE_CODES = {"boot_banner_missing", "console_silent"}
# ... and that a firmware that hangs mid-test also produces (decision 0004).
HANG_CODES = {"console_went_silent"}
CONFIRM_CODES = BOOT_FAILURE_CODES | HANG_CODES


# tests that run where their build did, when it ran on a build agent (they use its work dir);
# in QEMU only: on a lab station they run here, as any test on a board does
REMOTE_RUNNERS = ("ptest", "oeqa")


class RunError(Exception):
    pass


@dataclass
class RunRequest:
    plan_root: Path
    event: str = "manual"
    filters: Filters = field(default_factory=Filters)
    station: str | None = None
    trigger: str = "manual"
    priority: Priority = "interactive"
    repo: str | None = None
    ref: str | None = None
    commit: str | None = None
    run_id: str | None = None
    requested_by: str | None = None
    trust: Trust = "trusted"
    pr: int | None = None
    author: str | None = None
    approval: dict[str, str] | None = None
    baseline_run: str | None = None  # PR runs: the base branch's latest run
    seed: int | None = None  # repro: the simulation seed the original attempt ran with
    # repro: build id -> the environment key the original built against (decision 0010)
    environments: dict[str, str] | None = None


@dataclass
class JobState:
    job: Job
    job_id: str
    summary: JobSummary
    status: str = "queued"  # queued | running | passed | failed | broken | skipped
    attempts: list[TestRecord] = field(default_factory=list)
    excluded_stations: set[str] = field(default_factory=set)
    retries_left: int = 0
    broken_retries_left: int = 0
    not_before: float = 0.0
    station_id: str | None = None
    artifact: str | None = None
    build_dir: str | None = None
    agent: str | None = None  # the build agent it ran on (its build_dir is there)
    first_seen_fail: bool = False
    queued_at: float = field(default_factory=time.time)
    waiting_since: float | None = None
    boot_failures: list[tuple[str, float]] = field(default_factory=list)  # (station, when)
    confirming: bool = False
    slots: int = 1  # worker slots held while running (a simulated job: one per node)
    # A multi-node topology on the lab: role -> (station, device's inventory role), leased together.
    lab_nodes: dict[str, tuple[str, str]] = field(default_factory=dict)

    @property
    def done(self) -> bool:
        return self.status in ("passed", "failed", "broken", "skipped")


@dataclass
class PreparedRun:
    request: RunRequest
    loaded: LoadedPlan
    plan: Plan
    graph: JobGraph
    run: RunRecord
    provenance: Provenance
    jobs: dict[str, JobState]
    # decision 0010: each build's environment (key, variables, workspace, SDK)
    envs: Resolution = field(default_factory=lambda: Resolution({}, {}, []))


Listener = Callable[[str, dict[str, Any]], None]


class Engine:
    def __init__(
        self,
        home: Home,
        config: Config | None = None,
        inventory: Inventory | None = None,
        *,
        index: Any = None,
        listener: Listener | None = None,
        stations: StationBook | None = None,
        health: HealthKeeper | None = None,
        build_agents: Callable[[], list[Any]] | None = None,
    ):
        # the build agents connected now (remote/buildclient.BuildAgent; the daemon's)
        self.build_agents = build_agents or (lambda: [])
        self._sources: dict[str, tuple[bytes, str]] = {}  # run id -> its packed plan dir
        self.home = home.ensure()
        self.config = config or Config()
        self.inventory = inventory
        self.index = index
        self.results = ResultsTree(home.results)
        self.store = ArtifactStore(home.artifacts)
        self.listener = listener or (lambda kind, data: None)
        h = self.config.health
        self.stations = stations or StationBook(
            inventory,
            home.locks,
            self.results,
            ewma_alpha=h.ewma_alpha,
            quarantine_threshold=h.quarantine_threshold,
            quarantine_min_jobs=h.quarantine_min_jobs,
            persist=getattr(index, "save_station", None),
            record_event=getattr(index, "station_event", None),
            initial=index.station_states() if index is not None else None,
        )
        self._cv = threading.Condition()
        # With a health keeper, suspect stations come back (or go to quarantine) on their own.
        self._own_health = health is None and stations is None and inventory is not None
        self.publish_http: Any = None  # tests replay recorded forge/chat responses here
        self._start_publish: threading.Thread | None = None
        self.health = health or (
            HealthKeeper(
                self.stations,
                inventory,
                home,
                h,
                on_quarantine=lambda sid, detail: self.publisher().quarantined(sid, detail),
            )
            if self._own_health
            else None
        )
        self.recoverable_states: tuple[str, ...] = ("suspect",) if self.health is not None else ()
        self._cancel = threading.Event()
        # Simulators and the like left by an attempt whose process died with an earlier engine.
        from jigworks.station.children import sweep_stale

        left = sweep_stale(self.home.work / "attempts")
        if left:
            self.listener("orphans_killed", {"processes": left})

    def _sweep_container_orphans(self, runtimes: list[Any]) -> None:
        """Containers left by a Jigworks process that died (decision 0008), on the engines this
        run uses: a build's container is in no ledger, and a ledger can be lost with its home."""
        from jigworks.station.container import ContainerEngine, RuntimeUnavailable

        removed: list[str] = []
        for cli in {r.engine for r in runtimes}:
            try:
                engine = ContainerEngine(next(r for r in runtimes if r.engine == cli))
            except RuntimeUnavailable:
                continue  # the run reports it where it's needed
            removed += [f"container:{n}" for n in engine.sweep_orphans()]
        if removed:
            self.listener("orphans_killed", {"processes": removed})

    # ------------------------------------------------------------------ prepare
    def prepare(self, req: RunRequest) -> PreparedRun:
        lp = load_plan(req.plan_root)
        if lp.plan is not None:
            check_plan(lp, self.inventory)
        errors = [d for d in lp.diagnostics if d.severity == "error"]
        # "No device for this lab variant" only blocks a run that selects that variant: a bench
        # may lack hardware for tests this run doesn't ask for.
        per_variant = [d for d in errors if d.code == "lab_no_target" and d.subject]
        hard = [d for d in errors if d not in per_variant]
        if hard or lp.plan is None:
            raise RunError("plan has errors:\n" + "\n".join(str(d) for d in hard))
        plan = lp.plan
        try:
            graph = compile_plan(
                plan, req.event, self.inventory, req.filters, plan_hash=lp.plan_hash
            )
        except CompileError as e:
            raise RunError(str(e)) from e
        selection = parse_selection(plan, plan.event(req.event).run)
        if req.filters.tests:
            selection = {t: v for t, v in selection.items() if t in req.filters.tests}
        selected = {
            f"{t}:{v}"
            for t, vs in selection.items()
            for v in vs
            if not req.filters.variants or v in req.filters.variants
        }
        blocking = [d for d in per_variant if d.subject in selected]
        if blocking:
            raise RunError("plan has errors:\n" + "\n".join(str(d) for d in blocking))
        for d in per_variant:
            self.listener("warning", {"message": f"{d} (not selected by this run)"})
        # where each simulated test runs, against what its simulator needs (decision 0009)
        cannot = []
        for j in graph.jobs:
            if j.kind != "test" or j.runner != "jigworks":
                continue
            f = placement.job_fit(j, plan)
            if f is not None and f.unmet:
                cannot.append(f"{j.test_id}:{j.variant} {f.explain()}")
        if cannot:
            raise RunError(
                "\n".join(sorted(set(cannot))) + "\n(or leave those variants out: --variant)"
            )
        # M4b in progress: in a container runtime, builds run and test-kit native_sim tests
        # do, and oeqa tests (which run kas in their build's runtime themselves); the rest
        # doesn't yet.
        in_container = sorted(
            j.key
            for j in graph.jobs
            if j.runtime is not None
            and j.kind == "test"
            and not (j.provider in ("native_sim", "bsim") and j.runner == "jigworks")
            and j.runner != "oeqa"
        )
        if in_container:
            raise RunError(
                f"{', '.join(in_container)}: in a container runtime, only test-kit native_sim and bsim "
                "tests run yet (decision 0008, M4b)"
            )
        self._sweep_container_orphans([j.runtime for j in graph.jobs if j.runtime is not None])
        if any(j.variant_kind == "hardware" for j in graph.jobs) and self.inventory is None:
            raise RunError(
                "the selected jobs need hardware but no inventory is configured (--inventory)"
            )

        provenance = prov.collect(lp.root, plan.defaults.toolchain, plan.defaults.manifest)
        # The host's toolchain matters to the builds that run on the host; a container
        # build's is the image's (its digest is in the record).
        host_builds = {
            j.build_id for j in graph.jobs if j.kind == "build" and j.runtime is None and j.build_id
        }
        resolution = self._resolve_environments(lp, plan, graph, provenance, host_builds, req)
        self._check_image_sdks(plan, graph, resolution)
        # a host build of a named Zephyr got the SDK that Zephyr asks for, checked against the
        # pin already; the others use whatever SDK is found, as before environments
        if any(
            b.command is None and b.id in host_builds and b.id not in resolution.sdks
            for b in plan.builds
        ):
            tc = prov.check_toolchain(plan.defaults.toolchain, provenance.tools)
            if not tc.ok:
                raise RunError(f"toolchain check failed: {tc.message}")
        selected = {j.build_id for j in graph.jobs if j.kind == "build"}
        if selected and any(b.command is None for b in plan.builds):
            from jigworks.build.systems import system_for

            systems: dict[str, list[Build]] = {}
            for b in plan.builds:
                if b.command is None and b.id in selected:
                    systems.setdefault(system_for(b).name, []).append(b)
            for builds in systems.values():
                if all(b.id in resolution.env_vars for b in builds):
                    continue  # an environment was chosen for each: nothing to find
                problem = system_for(builds[0]).preflight(lp.root)
                if problem:
                    raise RunError(problem)
        provenance.build_flags = {b.id: list(b.extra_args) for b in plan.builds}

        run_id = req.run_id or new_id("run")
        run = RunRecord(
            run_id=run_id,
            project=plan.name,
            repo=req.repo or str(lp.root),
            commit=req.commit or provenance.commit,
            ref=req.ref or provenance.ref,
            event=req.event,
            trigger=req.trigger,  # type: ignore[arg-type]
            requested_by=req.requested_by,
            priority=req.priority,
            plan_hash=lp.plan_hash,
            outcome="queued",
            trust=req.trust,
            pr=req.pr,
            author=req.author,
            approval=req.approval,
            baseline_run=req.baseline_run,
            partial=_partial(req.filters),
        )
        jobs: dict[str, JobState] = {}
        for job in graph.topo_order():
            jid = new_id("job")
            summary = JobSummary(
                job_id=jid,
                key=job.key,
                kind=job.kind,
                test_id=job.test_id,
                build_id=job.build_id,
                variant=job.variant,
                variant_kind=job.variant_kind,
                target=job.target,
            )
            jobs[job.key] = JobState(
                job=job,
                job_id=jid,
                summary=summary,
                retries_left=job.retries,
                broken_retries_left=self.config.health.retry_budget,
            )
            run.jobs.append(summary)
        prepared = PreparedRun(req, lp, plan, graph, run, provenance, jobs, resolution)
        self.results.write_run(run)
        self.results.write_provenance(run_id, provenance)
        for js in jobs.values():
            self._write_repro(prepared, js)
        if self.index is not None:
            self.index.upsert_run(run)
        return prepared

    def _resolve_environments(
        self,
        lp: Any,
        plan: Plan,
        graph: Any,
        provenance: Provenance,
        host_builds: set[str],
        req: RunRequest,
    ) -> Resolution:
        """Decision 0010: choose the environment of each selected build (the ambient one, or
        an adopted one when the plan names an environment), record them with their locks
        (kept by key under ``<home>/envs/locks``)."""
        from jigworks.build import environments as envs
        from jigworks.build.systems import idf_path

        selected = {j.build_id for j in graph.jobs if j.kind == "build"}
        builds = [b for b in plan.builds if b.id in selected]
        if not any(envs.wanted(b, plan) for b in builds):
            return Resolution({}, {}, [])
        pins: dict[str, Any] = {}
        for build_id, key in (req.environments or {}).items():
            found = envs.find(self.home.envs / "locks", key)
            if len(found) != 1:
                raise RunError(f"environment {key} (build {build_id}) isn't known here")
            pins[build_id] = found[0]
        maker = self._maker()
        res = envs.resolve(
            plan,
            builds,
            lp.root,
            zephyr_workspace=prov.west_workspace(lp.root),
            west_freeze=provenance.west_lock,
            idf_root=idf_path(),
            ref_cache=self.home.envs / "tags.json",
            envs_dir=self.home.envs,
            host_builds=host_builds,
            sdk_dirs=[self.home.toolchains],
            maker=maker,
            pins=pins,
            image_sdks=self._declared_image_sdks(graph),
        )
        if res.problems:
            raise RunError("environment check failed: " + "; ".join(res.problems))
        provenance.environments = res.environments
        for env in res.environments.values():
            envs.remember(self.home.envs / "locks", env)
        return res

    def _declared_image_sdks(self, graph: Any) -> dict[str, tuple[str, str]]:
        """What each container build's image declares about its Zephyr SDK, read from its
        config (no container started, nothing pulled): for refusing a mismatch before an
        environment is built. Images that declare nothing are checked after resolution."""
        from jigworks.station.container import ContainerEngine, RuntimeUnavailable

        out: dict[str, tuple[str, str]] = {}
        seen: dict[str, tuple[str, str] | None] = {}
        for j in graph.jobs:
            if j.kind != "build" or j.runtime is None or j.build_id is None:
                continue
            image = j.runtime.image
            if image not in seen:
                try:
                    seen[image] = ContainerEngine(j.runtime).declared_sdk()
                except RuntimeUnavailable:
                    seen[image] = None
            if seen[image] is not None:
                out[j.build_id] = (seen[image][0], image)  # type: ignore[index]
        return out

    def _check_image_sdks(self, plan: Plan, graph: Any, res: Resolution) -> None:
        """Decision 0010: a container build gets its sources from the chosen environment and
        its toolchain from the image, so the two must agree. The image's SDK against the one
        that Zephyr asks for (same major) and the plan's ``zephyr-sdk@`` pin, refused before
        anything builds; the build's record names the image's SDK."""
        from jigworks.build.environments import image_sdk_problem
        from jigworks.station.container import ContainerEngine, RuntimeUnavailable

        pin = (plan.defaults.toolchain or "").partition("@")
        problems: dict[str, list[str]] = {}
        for j in graph.jobs:
            if j.kind != "build" or j.runtime is None or j.build_id not in res.by_build:
                continue
            env = res.environments.get(res.by_build[j.build_id])
            wants = env.lock.get("sdk") if env is not None and env.kind == "zephyr" else None
            if env is None or not wants:
                continue
            try:
                has = ContainerEngine(j.runtime).zephyr_sdk()
            except RuntimeUnavailable as e:
                raise RunError(str(e)) from e
            image = j.runtime.image
            problem = image_sdk_problem(env.lock.get("version"), wants, has, image)
            if problem is None and pin[0] == "zephyr-sdk" and pin[2] and pin[2] != has:
                problem = (
                    f"toolchain zephyr-sdk@{pin[2]} pinned, but the image {image} carries SDK {has}"
                )
            if problem is None and has is not None:
                res.sdks[j.build_id] = has
                continue
            problem = problem or f"the image {image} has no Zephyr SDK"
            if j.build_id not in problems.setdefault(problem, []):
                problems[problem].append(j.build_id)
        if problems:
            raise RunError(
                "environment check failed: "
                + "; ".join(
                    f"{'build' if len(ids) == 1 else 'builds'} {', '.join(ids)}: {p}"
                    for p, ids in problems.items()
                )
            )

    def _maker(self) -> Any:
        """What builds missing environments (decision 0010), or None when it's off. Runs at most
        one age-based clean-up a day first."""
        cfg = self.config.environments
        if cfg.build == "off":
            return None
        from jigworks.build.instances import Builder, Maker

        self._prune_environments(daily=True)
        builder = Builder(
            envs_dir=self.home.envs,
            toolchains=self.home.toolchains,
            min_free_gb=cfg.min_free_gb,
            progress=lambda msg: self.listener("environment", {"message": msg}),
            prune=lambda need: self._prune_environments(need_free_gb=need),
        )
        return Maker(builder, ref_cache=self.home.envs / "tags.json")

    def _prune_environments(
        self, *, daily: bool = False, need_free_gb: float | None = None
    ) -> list[Any]:
        from jigworks.build import instances

        stamp = self.home.envs / ".last-prune"
        if daily and stamp.exists() and time.time() - stamp.stat().st_mtime < 86400:
            return []
        removals = instances.prune_plan(
            self.home.envs,
            self.home.toolchains,
            keep_days=self.config.environments.keep_days,
            protected=self._protected_environments(),
            in_use=set(),
            need_free_gb=need_free_gb,
        )
        for r in removals:
            self.listener("environment", {"message": f"removing {r.path} ({r.why})"})
        instances.remove(removals)
        if daily:
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.touch()
        return removals

    def _protected_environments(self) -> set[Path]:
        """Built environments a release run (event ``tag``) still in the results built against:
        kept regardless of age, so a release can be rebuilt as it was."""
        from jigworks.build import instances
        from jigworks.sched.repro import read_provenance

        keys: set[str] = set()
        for rid in self.results.run_ids():
            try:
                run = self.results.read_run(rid)
            except (OSError, ValueError):
                continue
            if run.event != "tag":
                continue
            prov_ = read_provenance(self.results, rid)
            keys |= set(prov_.environments) if prov_ else set()
        if not keys:
            return set()
        from jigworks.build import environments as envs

        out = set()
        for kind, path in instances.built(self.home.envs):
            inst = envs.instance(kind, path, source="built")
            if inst is not None and inst.key in keys:
                out.add(path)
        return out

    def _build_env(self, p: PreparedRun, build_ids: list[str]) -> dict[str, str]:
        """The base environment, with the variables of these builds' environments (a test gets
        its builds': BabbleSim's, say)."""
        env = self.env(p)
        added: dict[str, str] = {}
        for b in build_ids:
            for k, v in p.envs.env_vars.get(b, {}).items():
                added.setdefault(k, v)  # the first build's wins (a test's builds normally agree)
        venv = added.pop("JIGWORKS_VENV", None)
        env |= added
        if venv:
            # a built environment's own Python and west, first on PATH
            env["VIRTUAL_ENV"] = venv
            env["PATH"] = os.pathsep.join([str(Path(venv) / "bin"), env.get("PATH", "")])
            env["JIGWORKS_WEST"] = str(Path(venv) / "bin" / "west")
        return env

    def _test_builds(self, p: PreparedRun, js: JobState) -> list[str]:
        return [
            dep.job.build_id
            for key in js.job.depends_on
            if (dep := p.jobs.get(key)) is not None
            and dep.job.kind == "build"
            and dep.job.build_id is not None
        ]

    def _write_repro(self, p: PreparedRun, js: JobState) -> None:
        argv = ["jigworks", "run", "--event", p.run.event]
        j = js.job
        if j.kind == "build":
            argv += ["--builds-only", "--target", j.target or ""]
        else:
            argv += ["--test", j.test_id or "", "--variant", j.variant or ""]
            if j.target:
                argv += ["--target", j.target]
        if js.station_id or p.request.station:
            argv += ["--station", js.station_id or p.request.station or ""]
        header = f"# commit {p.run.commit or 'unknown'} ({p.run.ref or '-'}); git checkout that commit first"
        path = self.results.write_repro(p.run.run_id, js.job_id, argv, str(p.loaded.root))
        text = path.read_text().replace("set -e\n", f"set -e\n{header}\n", 1)
        path.write_text(text)

    # ------------------------------------------------------------------ execute
    def cancel(self) -> None:
        self._cancel.set()
        with self._cv:
            self._cv.notify_all()

    def execute(self, p: PreparedRun) -> RunRecord:
        if self._own_health and self.health is not None:
            self.health.start()
        try:
            return self._execute(p)
        finally:
            if self._own_health and self.health is not None:
                self.health.stop()

    def _execute(self, p: PreparedRun) -> RunRecord:
        run = p.run
        run.outcome = "running"
        run.started_at = iso()
        self._save_run(p)
        self.listener("run_started", {"run_id": run.run_id, "jobs": len(p.jobs)})
        # In the background: an unreachable forge mustn't hold up the jobs.
        self._start_publish = threading.Thread(
            target=self._publish, args=(p,), kwargs={"started": True}, daemon=True
        )
        self._start_publish.start()
        self._hold_untrusted(p)
        slots = {
            "build": max(1, self.config.workers.build),
            "host": max(1, self.config.workers.host),
            "emulated": max(1, self.config.workers.emulated),
        }
        in_use = {k: 0 for k in slots}
        threads: list[threading.Thread] = []

        def finished(js: JobState) -> None:
            with self._cv:
                self._cv.notify_all()

        while True:
            with self._cv:
                if self._cancel.is_set():
                    for js in p.jobs.values():
                        if js.status == "queued":
                            self._finish(p, js, "skipped", reason="cancelled")
                pending = [js for js in p.jobs.values() if not js.done]
                if not pending:
                    break
                progressed = False
                for js in pending:
                    if js.status != "queued" or time.monotonic() < js.not_before:
                        continue
                    if js.confirming:
                        self._check_confirm(p, js)
                        continue
                    blocked = self._blocked(p, js)
                    if blocked == "wait":
                        continue
                    if blocked is not None:
                        self._finish(p, js, "skipped", reason=blocked)
                        progressed = True
                        continue
                    kind = "build" if js.job.kind == "build" else (js.job.variant_kind or "host")
                    if kind == "hardware" and (roles := self._lab_roles(p, js)):
                        picked = self._pick_stations(p, js, roles)
                        if picked is None:
                            continue
                        js.lab_nodes = {
                            r: (c.station.qualified_id, c.device.role) for r, c in picked.items()
                        }
                        js.station_id = next(iter(js.lab_nodes.values()))[0]
                    elif kind == "hardware":
                        cand = self._pick_station(p, js)
                        if cand is None:
                            continue
                        js.station_id = cand.station.qualified_id
                    else:
                        js.slots = min(self._sim_nodes(p, js), slots[kind])
                        if in_use[kind] + js.slots > slots[kind]:
                            continue
                        in_use[kind] += js.slots
                    js.status = "running"
                    js.summary.status = "running"
                    if js.station_id:
                        js.summary.station_id = js.station_id
                    self._save_run(p)
                    t = threading.Thread(
                        target=self._run_job,
                        args=(p, js, kind, in_use, finished),
                        daemon=True,
                        name=js.job.key,
                    )
                    threads.append(t)
                    t.start()
                    progressed = True
                if not progressed:
                    self._cv.wait(timeout=0.5)
        for t in threads:
            t.join(timeout=5)
        self._complete(p)
        return run

    def _sim_nodes(self, p: PreparedRun, js: JobState) -> int:
        """Simulated nodes this job starts: each takes a worker slot (spec: worker slots)."""
        if js.job.kind != "test" or js.job.provider not in ("native_sim", "bsim"):
            return 1
        test = p.plan.test_by_id(js.job.test_id or "")
        if test is None or test.runner in ("twister", "command"):
            return 1
        return len(p.plan.topology_for(test)[1].nodes)

    def _hold_untrusted(self, p: PreparedRun) -> None:
        """Untrusted runs (D17): hardware jobs wait for approval; in ``trust.untrusted: wait``
        mode every job does. Twister hardware variants flash with Twister's own tooling, past the
        guardrails, so they only run for trusted code (not even approved fork commits)."""
        trust = p.request.trust
        if trust == "trusted":
            return
        hold_all = trust == "untrusted" and self.config.trust.untrusted == "wait"
        with self._cv:
            for js in p.jobs.values():
                j = js.job
                hardware = j.kind == "test" and j.variant_kind == "hardware"
                if hardware and j.runner == "twister":
                    self._finish(p, js, "skipped", reason="trusted_only")
                elif trust == "untrusted" and (hold_all or hardware):
                    self._finish(p, js, "skipped", reason="pending_approval")

    def env(self, p: PreparedRun) -> dict[str, str]:
        """The base environment for this run's builds and tests (util/env.py)."""
        return run_env(self.config, trusted=p.request.trust == "trusted")

    def _blocked(self, p: PreparedRun, js: JobState) -> str | None:
        """None if runnable, 'wait' if inputs pending, else a skip reason."""
        for dep_key in js.job.depends_on:
            dep = p.jobs.get(dep_key)
            if dep is None:
                continue
            if not dep.done:
                return "wait"
            if dep.status != "passed":
                if dep_key in js.job.needs:
                    return "needs_not_met"
                return "build_failed" if dep.job.kind == "build" else "dependency_failed"
        return None

    def _pick_station(self, p: PreparedRun, js: JobState) -> Candidate | None:
        assert self.inventory is not None
        cands = could_match(self.inventory, js.job.requires, js.job.target)
        if p.request.station:
            cands = [
                c for c in cands if p.request.station in (c.station.id, c.station.qualified_id)
            ]
        if not cands:
            self._finish(
                p,
                js,
                "broken",
                reason="unschedulable",
                diagnosis=DiagnosisRecord(
                    code="unschedulable",
                    kind="station",
                    message=f"no station in inventory matches {js.job.requires} for target {js.job.target}",
                ),
            )
            return None
        self.stations.want(
            js.job_id,
            [c.station.qualified_id for c in cands],
            PRIORITY_VALUE.get(p.request.priority, 50),
            js.queued_at,
        )
        alive = ("ready", "leased", "resetting", *self.recoverable_states)
        # Prefer stations this job hasn't failed on; fall back to the same station once its
        # canary has passed if no other matching station can ever free up.
        others = [
            c
            for c in cands
            if c.station.qualified_id not in js.excluded_stations
            and self.stations.state(c.station.qualified_id) in alive
        ]
        pool = others if others else cands
        for _ in range(len(pool)):
            c = choose(
                pool,
                is_available=self.stations.available,
                health=self.stations.health,
                last_used=self.stations.last_used,
            )
            if c is None:
                break
            if self.stations.acquire(c.station.qualified_id, js.job_id):
                js.waiting_since = None
                return c
            pool = [x for x in pool if x is not c]
        if self._unrecoverable(js, cands):
            self._finish(p, js, "broken", reason="no_healthy_station")
            return None
        now = time.monotonic()
        if js.waiting_since is None:
            js.waiting_since = now
        elif js.attempts and now - js.waiting_since > js.job.timeout_s:
            self._finish(p, js, "broken", reason="no healthy station before the job timeout")
        return None

    def _check_confirm(self, p: PreparedRun, js: JobState) -> None:
        """Two boot failures, or consoles gone silent mid-test, where every station involved
        then passed its canary: it's the code, not the lab (decisions 0002 and 0004). Any
        involved station quarantined instead: the lab."""
        record = js.attempts[-1]
        involved = {sid for sid, _ in js.boot_failures}
        if any(self.stations.state(sid) in ("quarantined", "drained") for sid in involved):
            js.confirming = False
            self._finish(
                p,
                js,
                "broken",
                record=record,
                reason="boot failures on stations that then failed their canary",
            )
            return
        if all(self.stations.info[sid].last_canary_ok > when for sid, when in js.boot_failures):
            js.confirming = False
            record.status = "failed"
            hang = any(d.code in HANG_CODES for a in js.attempts for d in a.diagnoses)
            what = "went silent mid-test" if hang else "failed to boot"
            record.diagnoses.append(
                DiagnosisRecord(
                    code="hang_confirmed" if hang else "boot_failure_confirmed",
                    kind="code",
                    message=f"the image {what} {len(js.boot_failures)} times on stations whose canary then passed: {', '.join(sorted(involved))}",
                )
            )
            self.results.write_record(record)
            self._finish(p, js, "failed", record=record)
            return
        if js.waiting_since is not None and time.monotonic() - js.waiting_since > js.job.timeout_s:
            js.confirming = False
            self._finish(
                p,
                js,
                "broken",
                record=record,
                reason="station canaries did not finish before the job timeout",
            )

    def _lab_roles(self, p: PreparedRun, js: JobState) -> list[str] | None:
        """The roles of a multi-node topology this lab job needs a station each for."""
        if js.job.kind != "test" or js.job.provider != "lab":
            return None
        test = p.plan.test_by_id(js.job.test_id or "")
        if test is None:
            return None
        topo = p.plan.topology_for(test)[1]
        return topo.roles if len(topo.nodes) > 1 else None

    def _pick_stations(
        self, p: PreparedRun, js: JobState, roles: list[str]
    ) -> dict[str, Candidate] | None:
        """One station per role, acquired together or not at all (M4)."""
        assert self.inventory is not None
        by_role = role_candidates(self.inventory, js.job.requires, js.job.target, roles)
        if not assignable(by_role):
            short = [r for r, c in by_role.items() if not c]
            why = (
                f"no station matches role(s) {', '.join(short)}"
                if short
                else f"not enough distinct stations for roles {', '.join(roles)}"
            )
            self._finish(
                p,
                js,
                "broken",
                reason="unschedulable",
                diagnosis=DiagnosisRecord(
                    code="unschedulable",
                    kind="station",
                    message=f"{why} (requires {js.job.requires}, target {js.job.target})",
                ),
            )
            return None
        every = sorted({c.station.qualified_id for cs in by_role.values() for c in cs})
        self.stations.want(
            js.job_id, every, PRIORITY_VALUE.get(p.request.priority, 50), js.queued_at
        )
        alive = ("ready", "leased", "resetting", *self.recoverable_states)

        def rank(c: Candidate) -> tuple[bool, float, float, str]:
            sid = c.station.qualified_id
            fresh = sid not in js.excluded_stations and self.stations.state(sid) in alive
            return (not fresh, self.stations.health(sid), self.stations.last_used(sid), sid)

        # Stations free now, best first; one each, by matching (a role's best may be the only
        # station another role can use).
        free = {
            r: sorted((c for c in cs if self.stations.available(c.station.qualified_id)), key=rank)
            for r, cs in by_role.items()
        }
        plan = assign(free)
        picked: dict[str, Candidate] = {}
        for role, c in (plan or {}).items():
            # Held, not leased, until every role has one: a partial grab goes back as it was.
            if not self.stations.acquire(c.station.qualified_id, js.job_id, lease=False):
                break
            picked[role] = c
        if plan is None or len(picked) < len(roles):
            for got in picked.values():  # all or nothing
                self.stations.release(got.station.qualified_id)
            self.stations.want(
                js.job_id, every, PRIORITY_VALUE.get(p.request.priority, 50), js.queued_at
            )
            if any(self._unrecoverable(js, by_role[r]) for r in roles):
                self._finish(p, js, "broken", reason="no_healthy_station")
                return None
            now = time.monotonic()
            if js.waiting_since is None:
                js.waiting_since = now
            elif js.attempts and now - js.waiting_since > js.job.timeout_s:
                self._finish(p, js, "broken", reason="no healthy stations before the job timeout")
            return None
        self.stations.unwant(js.job_id)  # it holds what it needs; don't hold others back
        for c in picked.values():
            self.stations.mark_leased(c.station.qualified_id, js.job_id)
        js.waiting_since = None
        return {r: picked[r] for r in roles}

    def _unrecoverable(self, js: JobState, cands: list[Candidate]) -> bool:
        """True when no matching station is ready, leased or resetting (so none will free up)."""
        waiting = ("ready", "leased", "resetting", *self.recoverable_states)
        return not any(self.stations.state(c.station.qualified_id) in waiting for c in cands)

    def _run_job(
        self,
        p: PreparedRun,
        js: JobState,
        kind: str,
        in_use: dict[str, int],
        done: Callable[[JobState], None],
    ) -> None:
        try:
            if js.job.kind == "build":
                self._run_build(p, js)
            else:
                self._run_test(p, js)
        except Exception as e:  # an engine bug must never hang the run
            self.listener("error", {"job": js.job.key, "error": traceback.format_exc()})
            with self._cv:
                self._finish(
                    p,
                    js,
                    "broken",
                    reason="engine_error",
                    diagnosis=DiagnosisRecord(code="engine_error", kind="test", message=str(e)),
                )
        finally:
            with self._cv:
                if kind in in_use:
                    in_use[kind] -= js.slots
            done(js)

    # builds ------------------------------------------------------------------------------------
    def _run_build(self, p: PreparedRun, js: JobState) -> None:
        build = p.plan.build_by_id(js.job.build_id or "")
        assert build is not None and js.job.target is not None
        n = len(js.attempts) + 1
        agent = self._build_agent_for(p, build, js.job.target)
        if agent is not None:
            self._run_build_remote(p, js, build, agent, n)
            return
        self.listener("job_started", {"job": js.job.key, "attempt": n})
        ctx = BuildContext(
            plan=p.plan,
            plan_root=p.loaded.root,
            store=self.store,
            work=self.home.work,
            run_id=p.run.run_id,
            job_id=js.job_id,
            attempt=n,
            attempt_dir=self.results.attempt_dir(p.run.run_id, js.job_id, n),
            environment={
                "toolchain": p.plan.defaults.toolchain or "",
                **{f"tool.{k}": v for k, v in p.provenance.tools.items()},
                **({"env": p.envs.by_build[build.id]} if build.id in p.envs.by_build else {}),
                **({"zephyr-sdk": p.envs.sdks[build.id]} if build.id in p.envs.sdks else {}),
            },
            timeout_s=js.job.timeout_s,
            base_env=self._build_env(p, [build.id]),
            runtime=js.job.runtime,
            workspace=p.envs.workspaces.get(build.id),
            home_root=self.home.root,
            cpus=self.config.builds.cpus,
            memory=self.config.builds.memory,
            accept_licenses=tuple(self.config.builds.accept_licenses),
        )
        record = run_build(ctx, build, js.job.target)
        # where it ran (decision 0009): after the build, when a runtime's image is surely here
        record.environment["place"] = placement.record_of(placement.place_of(js.job))
        self.results.write_record(record)
        with self._cv:
            js.attempts.append(record)
            js.artifact = record.artifact
            js.build_dir = record.environment.get("build_dir")
            js.summary.artifact = record.artifact
            self._finish(p, js, record.status, record=record)
        prune_build_dirs(self.home.work, self.config.build_cache_size)

    # build agents (decision 0011, section 4) ---------------------------------------------------
    def _source_name(self, p: PreparedRun) -> str:
        """What names this plan to an agent's work dirs: its repo, or this host and path."""
        import socket

        return p.request.repo or f"{socket.gethostname()}:{p.loaded.root.resolve()}"

    def _build_agent_for(self, p: PreparedRun, build: Build, target: str) -> Any:
        """A connected agent that builds this build's system, preferring one that holds its
        work dir; None to build here."""
        if build.command is not None:
            return None
        offering = [a for a in self.build_agents() if build.system in a.builds]
        if not offering:
            return None
        from jigworks.build import yocto

        wd = yocto.work_dir(Path("/"), p.loaded.root, build.id, target, self._source_name(p))
        return sorted(offering, key=lambda a: (wd.name not in a.holds, a.name))[0]

    def _packed_source(self, p: PreparedRun) -> tuple[bytes, str]:
        with self._cv:
            if p.run.run_id not in self._sources:
                from jigworks.remote.sources import pack

                self._sources[p.run.run_id] = pack(p.loaded.root)
            return self._sources[p.run.run_id]

    def _remote(
        self, p: PreparedRun, js: JobState, agent: Any, body: dict[str, Any], n: int
    ) -> TestRecord | str:
        """Run a job on ``agent``: its record (with attachments and artifacts fetched), or why
        it couldn't."""
        from jigworks.remote.buildclient import (
            RemoteJobFailed,
            fetch_artifact,
            fetch_attachments,
            run_job,
            send_source,
        )
        from jigworks.remote.protocol import AgentUnreachable
        from jigworks.remote.sources import SourceTooLarge
        from jigworks.station.drivers.base import DriverError

        try:
            blob, digest = self._packed_source(p)
            send_source(agent, blob, digest)
            body = {
                **body,
                "run_id": p.run.run_id,
                "job_id": js.job_id,
                "attempt": n,
                "source": digest,
                "plan": p.loaded.path.name,
            }
            raw = run_job(
                agent, body, time.monotonic() + js.job.timeout_s + 900, cancelled=self._cancel
            )
            record = TestRecord.model_validate(raw)
            got = fetch_attachments(
                agent,
                f"{js.job_id}-{n}",
                self.results.attempt_dir(p.run.run_id, js.job_id, n) / "attachments",
            )
            record.attachments = sorted(set(record.attachments) | {f"attachments/{g}" for g in got})
            if record.artifact:
                fetch_artifact(agent, record.artifact, self.store)
        except (RemoteJobFailed, AgentUnreachable, DriverError, SourceTooLarge, OSError) as e:
            return f"agent {agent.name}: {e}"
        record.environment["agent"] = agent.name
        return record

    def _agent_broken(
        self, p: PreparedRun, js: JobState, kind: str, test_id: str, n: int, why: str
    ) -> TestRecord:
        return TestRecord(
            kind=kind,  # type: ignore[arg-type]
            test_id=test_id,
            job_id=js.job_id,
            attempt=n,
            run_id=p.run.run_id,
            target=js.job.target,
            status="broken",
            started_at=iso(),
            message=why,
            diagnoses=[DiagnosisRecord(code="agent_error", kind="station", message=why)],
        )

    def _run_build_remote(
        self, p: PreparedRun, js: JobState, build: Build, agent: Any, n: int
    ) -> None:
        self.listener("job_started", {"job": js.job.key, "attempt": n, "agent": agent.name})
        body = {
            "kind": "build",
            "system": build.system,
            "source_name": self._source_name(p),
            "build_id": build.id,
            "target": js.job.target,
            "timeout_s": js.job.timeout_s,
            "environment": {
                "toolchain": p.plan.defaults.toolchain or "",
                **{f"tool.{k}": v for k, v in p.provenance.tools.items()},
            },
        }
        got = self._remote(p, js, agent, body, n)
        record = (
            got
            if isinstance(got, TestRecord)
            else self._agent_broken(p, js, "build", f"{p.plan.name}/build:{build.id}", n, got)
        )
        self.results.write_record(record)
        with self._cv:
            js.attempts.append(record)
            js.artifact = record.artifact
            js.build_dir = record.environment.get("build_dir")
            js.agent = agent.name
            js.summary.artifact = record.artifact
            self._finish(p, js, record.status, record=record)

    def _run_test_remote(self, p: PreparedRun, js: JobState, agent_name: str, n: int) -> None:
        """A test that runs where its build did (ptest, oeqa: the build's work dir is there)."""
        agent = next((a for a in self.build_agents() if a.name == agent_name), None)
        spec = self._spec(p, js, n)
        self.listener("job_started", {"job": js.job.key, "attempt": n, "agent": agent_name})
        if agent is None:
            got: TestRecord | str = f"agent {agent_name}, which built the image, isn't connected"
        else:
            got = self._remote(
                p, js, agent, {"kind": "test", "spec": spec.model_dump(mode="json")}, n
            )
        record = (
            got
            if isinstance(got, TestRecord)
            else self._agent_broken(p, js, "test", f"{p.plan.name}/{js.job.test_id}", n, got)
        )
        if isinstance(got, TestRecord):
            record.variant, record.provider = spec.variant, spec.provider
        self.results.write_record(record)
        with self._cv:
            js.attempts.append(record)
            self._after_attempt(p, js, record)

    # tests -------------------------------------------------------------------------------------
    def _spec(self, p: PreparedRun, js: JobState, n: int) -> AttemptSpec:
        test = p.plan.test_by_id(js.job.test_id or "")
        assert test is not None
        target = js.job.target
        topo_name, topo = p.plan.topology_for(test)
        builds = [p.jobs[k] for k in js.job.depends_on if p.jobs[k].job.kind == "build"]
        if target is None and js.station_id and self.inventory is not None and builds:
            # A lab job resolved at schedule time: the build target the leased device runs.
            device = self.inventory.get(js.station_id).device()
            match = next(
                (b for b in builds if b.job.target and device.target.startswith(b.job.target)),
                None,
            )
            target = match.job.target if match else None
        nodes: dict[str, NodeImage] = {}
        for node in topo.nodes:
            dep = next(
                (
                    b
                    for b in builds
                    if b.job.build_id == node.build and (target is None or b.job.target == target)
                ),
                None,
            )
            image = NodeImage(build=node.build)
            if dep is not None and dep.artifact:
                target = target or dep.job.target
                manifest = self.store.manifest(dep.artifact)
                laid_out = self.store.materialize(
                    dep.artifact,
                    self.home.work / "attempts" / f"{js.job_id}-{n}" / "artifact" / node.role
                    if len(topo.nodes) > 1
                    else self.home.work / "attempts" / f"{js.job_id}-{n}" / "artifact",
                )
                image = NodeImage(
                    build=node.build,
                    artifact=dep.artifact,
                    files={rel: str(path) for rel, path in laid_out.items()},
                    build_dir=dep.build_dir,
                    qemu_command=manifest.get("meta", {}).get("qemu_command"),
                )
            nodes[node.role] = image
        first = next(iter(nodes.values()), NodeImage())
        medium = None
        if topo.medium is not None:
            medium = topo.medium.model_dump(mode="json")
        variant = test.variants[js.job.variant or ""]
        if medium is not None and variant.impairments is not None:
            medium["impairments"] = [i.model_dump(mode="json") for i in variant.impairments]
        attempt_dir = self.results.attempt_dir(p.run.run_id, js.job_id, n)
        return AttemptSpec(
            run_id=p.run.run_id,
            job_id=js.job_id,
            job_key=js.job.key,
            attempt=n,
            attempt_dir=str(attempt_dir),
            results_root=str(self.results.root),
            plan_root=str(p.loaded.root),
            plan_name=p.plan.name,
            test=test.model_dump(mode="json"),
            variant=js.job.variant or "",
            provider=variant.provider,
            target=target,
            artifact=first.artifact,
            artifact_files=first.files,
            build_dir=first.build_dir,
            qemu_command=first.qemu_command,
            topology=topo_name,
            nodes=nodes,
            medium=medium,
            station_id=js.station_id,
            stations=dict(js.lab_nodes),
            inventory=list(self.inventory.sources) if self.inventory else [],
            timeout_s=js.job.timeout_s,
            env=dict(p.plan.defaults.env),
            seed=_first(p.request.seed, variant.seed, _sim_seed(variant.provider)),
            sim_length_s=parse_duration(variant.sim_length) if variant.sim_length else None,
            runtime_image=js.job.runtime.image if js.job.runtime else None,
            runtime_engine=js.job.runtime.engine if js.job.runtime else None,
            environment={
                "toolchain": p.plan.defaults.toolchain or "",
                "lab": js.station_id.split("/")[0]
                if js.station_id and "/" in js.station_id
                else None,
                # where it runs (decision 0009); a lab test: its station's host
                **(
                    {"place": placement.record_of(place)}
                    if (place := placement.place_of(js.job)) is not None
                    else {}
                ),
            },
            work_dir=str(self.home.work / "attempts" / f"{js.job_id}-{n}"),
        )

    def _run_test(self, p: PreparedRun, js: JobState) -> None:
        n = len(js.attempts) + 1
        test = p.plan.test_by_id(js.job.test_id or "")
        if test is not None and test.runner in REMOTE_RUNNERS and js.job.provider != "lab":
            on = next(
                (
                    p.jobs[k].agent
                    for k in js.job.depends_on
                    if p.jobs[k].job.kind == "build" and p.jobs[k].agent
                ),
                None,
            )
            if on is not None:
                self._run_test_remote(p, js, on, n)
                return
        spec = self._spec(p, js, n)
        if js.station_id and not js.job.target:
            js.summary.target = spec.target
        self.listener("job_started", {"job": js.job.key, "attempt": n, "station": js.station_id})
        if js.lab_nodes and self.inventory is not None:
            leased = [self.inventory.get(sid) for sid, _ in js.lab_nodes.values()]
        elif js.station_id and self.inventory is not None:
            leased = [self.inventory.get(js.station_id)]
        else:
            leased = []
        for station in leased:
            if self.health is not None and self.health.needs_canary(station.qualified_id):
                self.listener("canary", {"station": station.qualified_id, "why": "idle"})
                res = self.health.pre_lease_canary(station.qualified_id)
                if not res.ok:
                    # The station failed its canary before the job touched it: not the job's
                    # attempt. (Every station of a multi-station lease goes back.)
                    for st in leased:
                        self.stations.release(st.qualified_id)
                    with self._cv:
                        js.excluded_stations.add(station.qualified_id)
                        self._requeue(
                            p,
                            js,
                            f"station {station.qualified_id} failed its canary: {res.message}",
                        )
                    return
        env = {"JIGWORKS_ARTIFACTS": str(self.home.artifacts)}
        heartbeat: Callable[[], bool] | None = None
        lease_id = None
        index = self.index
        if leased and index is not None:
            lease_id = index.grant_lease(
                js.job_id,
                [st.qualified_id for st in leased],
                owner=f"run {p.run.run_id}",
                ttl_s=js.job.timeout_s + 120,
            )

            def beat() -> bool:
                return index.heartbeat(lease_id)

            heartbeat = beat

        try:
            result = run_attempt(
                spec,
                self.results,
                station=leased if len(leased) > 1 else (leased[0] if leased else None),
                env=env,
                base_env=self._build_env(p, self._test_builds(p, js)),
                heartbeat=heartbeat,
                cancelled=self._cancel,
            )
        finally:
            if lease_id is not None and index is not None:
                index.end_lease(lease_id)
        record = result.record
        for station in leased:
            sid = station.qualified_id
            # A station diagnosis on a multi-station attempt counts against every station in
            # it: the record doesn't say which board misbehaved.
            ok = result.teardown.get(sid, result.teardown_ok)
            state = self.stations.report_job(sid, record, ok)
            if (
                state == "ready"
                and station.canary is not None
                and self.health is not None
                and self.config.health.reflash_after_job
                and not self._cancel.is_set()
            ):
                self.listener("canary", {"station": sid, "why": "teardown"})
                self.health.teardown_reflash(sid)
            self.stations.release(sid)
        with self._cv:
            js.attempts.append(record)
            self._after_attempt(p, js, record)

    def _after_attempt(self, p: PreparedRun, js: JobState, record: TestRecord) -> None:
        if self._cancel.is_set():  # interrupted: no retries, no confirmation canaries
            reason = "cancelled" if record.status == "skipped" else None
            self._finish(p, js, record.status, record=record, reason=reason)
            return
        if record.station_id and any(d.code in CONFIRM_CODES for d in record.diagnoses):
            js.boot_failures.append((record.station_id, time.time()))
        if len(js.boot_failures) >= 2 and self.health is not None:
            # Wait for the involved stations' canaries before deciding lab vs. code.
            js.confirming = True
            js.status = "queued"
            js.summary.status = "queued"
            js.waiting_since = time.monotonic()
            self.listener(
                "job_retry",
                {
                    "job": js.job.key,
                    "why": "boot failed or console went silent twice; waiting for station canaries to decide lab vs. code",
                },
            )
            return
        station_diag = any(d.kind == "station" for d in record.diagnoses)
        if record.status == "broken" and station_diag and js.broken_retries_left > 0:
            js.broken_retries_left -= 1
            if js.station_id:
                js.excluded_stations.add(js.station_id)
            for sid, _ in js.lab_nodes.values():
                js.excluded_stations.add(sid)
            self._requeue(
                p,
                js,
                f"retry after station failure ({', '.join(d.code for d in record.diagnoses if d.kind == 'station')})",
            )
            return
        if record.status == "failed" and js.retries_left > 0:
            js.retries_left -= 1
            js.first_seen_fail = True
            self._requeue(p, js, "retry after failure (test sets retries)")
            return
        flaky = record.status == "passed" and any(a.status == "failed" for a in js.attempts[:-1])
        if flaky:
            record.flaky = True
            self.results.write_record(record)
        self._finish(p, js, record.status, record=record)

    def _requeue(self, p: PreparedRun, js: JobState, why: str) -> None:
        js.status = "queued"
        js.summary.status = "queued"
        js.summary.attempts = len(js.attempts)
        js.station_id = None
        js.lab_nodes = {}
        js.not_before = time.monotonic() + 0.1
        self._save_run(p)
        self.listener("job_retry", {"job": js.job.key, "why": why})
        self._cv.notify_all()

    def _finish(
        self,
        p: PreparedRun,
        js: JobState,
        status: str,
        *,
        record: TestRecord | None = None,
        reason: str | None = None,
        diagnosis: DiagnosisRecord | None = None,
    ) -> None:
        self.stations.unwant(js.job_id)
        js.status = status
        s = js.summary
        s.status = status  # type: ignore[assignment]
        s.attempts = len(js.attempts)
        s.reason = reason
        if record is not None:
            s.flaky = record.flaky
            s.marginal = record.marginal
            s.diagnoses = sorted({d.code for d in record.diagnoses})
            s.station_id = record.station_id or s.station_id
            s.target = record.target or s.target
            s.artifact = record.artifact or s.artifact
            if reason is None and record.message:
                s.reason = record.message[:300]
        elif js.attempts:
            s.diagnoses = sorted({d.code for d in js.attempts[-1].diagnoses})
        if diagnosis is not None:
            s.diagnoses = sorted({*s.diagnoses, diagnosis.code})
            if record is None and js.job.kind == "test":
                self._synthetic_record(p, js, status, diagnosis, reason)
        if record is None and status == "skipped" and js.job.kind == "test":
            self._synthetic_record(p, js, status, None, reason)
        self._save_run(p)
        if self.index is not None:
            for rec in js.attempts:
                self.index.ingest_record(rec, commit=p.run.commit)
            self.index.upsert_run(p.run)
        self.listener(
            "job_finished",
            {
                "job": js.job.key,
                "status": status,
                "reason": s.reason,
                "station": s.station_id,
                "flaky": s.flaky,
            },
        )
        self._cv.notify_all()

    def _synthetic_record(
        self,
        p: PreparedRun,
        js: JobState,
        status: str,
        diagnosis: DiagnosisRecord | None,
        reason: str | None,
    ) -> None:
        """Skipped and unschedulable jobs still get a record, so history and reports see them."""
        test = p.plan.test_by_id(js.job.test_id or "")
        rec = TestRecord(
            test_id=f"{p.plan.name}/{js.job.test_id}",
            job_id=js.job_id,
            attempt=1,
            run_id=p.run.run_id,
            variant=js.job.variant,
            provider=js.job.provider,
            runner=js.job.runner,
            target=js.job.target,
            status=status,  # type: ignore[arg-type]
            started_at=iso(),
            message=reason,
            diagnoses=[diagnosis] if diagnosis else [],
            labels={
                k: v for k in ("owner", "severity") if test is not None and (v := getattr(test, k))
            },
        )
        self.results.write_record(rec)
        js.attempts.append(rec)

    def _save_run(self, p: PreparedRun) -> None:
        self.results.write_run(p.run)

    def _complete(self, p: PreparedRun) -> None:
        from jigworks.records.gates import evaluate_gates

        run = p.run
        run.finished_at = iso()
        if self._cancel.is_set() and any(
            js.summary.reason == "cancelled" for js in p.jobs.values()
        ):
            run.message = "cancelled"
        evaluate_gates(self, p)
        self._save_run(p)
        if self.index is not None:
            self.index.upsert_run(run)
        self.listener("run_finished", {"run_id": run.run_id, "outcome": run.outcome})
        self._after_run(p)

    def publisher(self) -> Any:
        from jigworks.adapters.publish import Publisher

        return Publisher(self.home, self.config, self.publish_http)

    def _publish(self, p: PreparedRun, *, started: bool) -> None:
        """Forge statuses, the PR comment and chat; only for configured repos."""
        from jigworks.adapters.publish import repo_config

        run = p.run
        cfg = repo_config(self.config, run)
        if cfg is None or (cfg.forge is None and not self.config.notify) or run.partial:
            return
        pub = self.publisher()
        if started:
            pub.started(run, [g.id for g in p.plan.gates] or ["all-jobs"])
        else:
            previous = None
            if self.index is not None and run.ref:
                rows = [
                    r
                    for r in self.index.find_runs(
                        project=run.project, ref=run.ref, before=run.run_id
                    )
                    if r["trigger"] != "repro"
                ]
                previous = rows[0]["outcome"] if rows else None
            pub.finished(run, previous)
        for err in pub.errors:
            self.listener("error", {"error": f"publish: {err}"})

    def _after_run(self, p: PreparedRun) -> None:
        """Report and adapters; failures here never change the run's outcome."""
        try:
            if self._start_publish is not None:  # "pending" must never land after the final status
                self._start_publish.join(timeout=120)
            self._publish(p, started=False)
        except Exception as e:
            self.listener("error", {"error": f"publish: {e}"})
        if self.config.adapters.git_notes:
            try:
                from jigworks.adapters.gitnotes import publish

                publish(p.loaded.root, p.run)
            except Exception as e:
                self.listener("error", {"error": f"git notes adapter: {e}"})
        if self.config.report.auto and self.index is not None:
            try:
                from jigworks.report.generate import generate

                generate(
                    self.home,
                    self.index,
                    self.config,
                    out=Path(self.config.report.out).expanduser()
                    if self.config.report.out
                    else None,
                )
            except Exception as e:
                self.listener("error", {"error": f"report: {e}"})


def _first(*values: int | None) -> int | None:
    return next((v for v in values if v is not None), None)


def _sim_seed(provider: str) -> int | None:
    """A fresh seed for a simulated attempt without one, recorded so it can be replayed."""
    if provider not in ("native_sim", "bsim"):
        return None
    import secrets

    return secrets.randbelow(2**31 - 1) + 1


def _partial(f: Filters) -> bool:
    return bool(f.tests or f.variants or f.kinds or f.targets or f.builds_only)


def describe_job(js: JobState) -> str:
    j = js.job
    if j.kind == "build":
        return f"build {j.build_id} @ {j.target}"
    return f"{j.test_id}:{j.variant} @ {js.summary.target or j.target or '?'}"
