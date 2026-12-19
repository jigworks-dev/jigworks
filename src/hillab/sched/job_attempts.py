"""A test job's attempts: their spec, here or on a worker (through the station proxy), and what
follows each.

Functions of the engine (``eng``), split from ``engine.py`` (decision 0020, section 6)."""

from __future__ import annotations

import logging
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hillab import placement
from hillab.records.models import (
    DiagnosisRecord,
    TestRecord,
)
from hillab.remote.protocol import SECRETS
from hillab.runners.ptest import IMAGE_WRITES
from hillab.runners.spec import AttemptSpec, NodeImage
from hillab.sched import attempt_secrets, builds, environments, holds
from hillab.sched.executor import AttemptResult, run_attempt, teardown_stations
from hillab.sched.runstate import (
    CONFIRM_CODES,
    REMOTE_RUNNERS,
    JobState,
    PreparedRun,
    audit_lease,
    build_offer,
    first_set,
    sim_seed,
)
from hillab.station.canary import CanaryResult
from hillab.station.inventory import Station
from hillab.util.timefmt import parse_duration

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from hillab.sched.engine import Engine


def run_test_remote(eng: Engine, p: PreparedRun, js: JobState, agent_name: str, n: int) -> None:
    """A test that runs where its build did (ptest, oeqa: the build's work dir is there)."""
    agent = next((a for a in eng.connected_workers() if a.name == agent_name), None)
    spec = attempt_spec(eng, p, js, n)
    eng.listener("job_started", {"job": js.job.key, "attempt": n, "agent": agent_name})
    secrets: Any = []
    if agent is None:
        got: TestRecord | str = f"agent {agent_name}, which built the image, isn't connected"
    elif not attempt_secrets.takes(eng, p, js, agent):
        # it can run only there (the build's work dir is there): no other worker will do
        from hillab.secrets import NOT_BOUND

        got = attempt_secrets.broken(
            eng,
            p,
            js,
            "test",
            n,
            DiagnosisRecord(
                code=NOT_BOUND,
                kind="info",
                message=(
                    f"its build ran on {agent_name}, where it must run, and {agent_name} "
                    "doesn't take its secrets (not registered with secrets, or not in "
                    "their workers)"
                ),
            ),
        )
    elif isinstance(
        secrets := attempt_secrets.secrets_for(eng, p, js, n, agent_name), DiagnosisRecord
    ):
        got = attempt_secrets.broken(eng, p, js, "test", n, secrets)
    else:
        body: dict[str, Any] = {
            "kind": "test",
            "spec": spec.model_dump(mode="json"),
            "trusted": p.request.trust == "trusted",
        }
        if secrets:
            body[SECRETS] = [d.to_body() for d in secrets]
        got = builds.remote(eng, p, js, agent, body, n)
        body.pop(SECRETS, None)
    record = (
        got
        if isinstance(got, TestRecord)
        else builds.worker_broken(eng, p, js, "test", f"{p.plan.name}/{js.job.test_id}", n, got)
    )
    if isinstance(secrets, list):
        attempt_secrets.after(eng, p, js, n, secrets, record)
    if isinstance(got, TestRecord):
        record.variant, record.provider = spec.variant, spec.provider
    eng.results.write_record(record)
    with eng._cv:
        js.attempts.append(record)
        after_attempt(eng, p, js, record)


# tests -------------------------------------------------------------------------------------
# lease reuse (D33, decision 0012 section 7) ------------------------------------------------
def reflash(
    eng: Engine, sid: str, station: Station, *, job_id: str | None = None
) -> CanaryResult | None:
    """The known-good image back on a station after its job; its canary's result if
    written, else None. With ``job_id`` (the ordinary path, not a hold's end, which logs its
    own ``hold_end``), the station's history gets ``restore`` before and ``known_good``
    after: the timeline's restoring band."""
    if (
        station.canary is None
        or eng.health is None
        or not eng.config.health.reflash_after_job
        # the daemon stopping: no time for it (a person's cancel keeps it: decision 0023)
        or (eng._cancel.is_set() and eng.cancelled_by is None)
    ):
        return None
    eng.listener("canary", {"station": sid, "why": "teardown"})
    if job_id is None:
        return eng.health.teardown_reflash(sid)
    eng.stations.note(sid, "restore", "known-good image after the job", job_id=job_id)
    try:
        written = eng.health.teardown_reflash(sid)
    except Exception as e:
        eng.stations.note(sid, "known_good", f"error: {e}")
        raise
    if written is not None:
        eng.stations.note(sid, "known_good", "ok" if written.ok else written.message)
    return written


def count(js: JobState, name: str, n: int) -> None:
    setattr(js.summary, name, (getattr(js.summary, name) or 0) + n)


def runner_settings(name: str, given: dict[str, Any]) -> dict[str, Any]:
    """A test's ``with:`` for its runner (decision 0030): checked, with the defaults filled in,
    when the runner is installed here (``hillab check`` reported any error before the run); as
    given when it isn't, for the worker that has it to check."""
    from hillab.plan import extension_settings
    from hillab.runners import registry

    runner = registry.get(name)
    if runner is None:
        return dict(given)
    checked = extension_settings.check(runner, given)
    return checked.as_json() if checked.ok else dict(given)


def _sim_length_s(settings: dict[str, Any]) -> float | None:
    """bsim's ``sim_length`` in seconds, for a worker older than provider settings, which reads
    ``AttemptSpec.sim_length_s``."""
    try:
        return parse_duration(settings["sim_length"]) if settings.get("sim_length") else None
    except (TypeError, ValueError):
        return None  # not checked: the worker's provider reports it


def attempt_spec(eng: Engine, p: PreparedRun, js: JobState, n: int) -> AttemptSpec:
    from hillab.station.providers import registry as providers

    test = p.plan.test_by_id(js.job.test_id or "")
    assert test is not None
    target = js.job.target
    topo_name, topo = p.plan.topology_for(test)
    builds = [p.jobs[k] for k in js.job.depends_on if p.jobs[k].job.kind == "build"]
    if target is None and js.station_id and eng.inventory is not None and builds:
        # A lab job resolved at schedule time: the build target the leased device runs.
        device = eng.inventory.get(js.station_id).device()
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
            manifest = eng.store.manifest(dep.artifact)
            laid_out = eng.store.materialize(
                dep.artifact,
                eng.home.work / "attempts" / f"{js.job_id}-{n}" / "artifact" / node.role
                if len(topo.nodes) > 1
                else eng.home.work / "attempts" / f"{js.job_id}-{n}" / "artifact",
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
    attempt_dir = eng.results.attempt_dir(p.run.run_id, js.job_id, n)
    provider_settings = providers.settings_json(variant)
    return AttemptSpec(
        run_id=p.run.run_id,
        job_id=js.job_id,
        job_key=js.job.key,
        attempt=n,
        attempt_dir=str(attempt_dir),
        results_root=str(eng.results.root),
        plan_root=str(p.loaded.root),
        plan_name=p.plan.name,
        # Fields left at their defaults stay out: an agent or worker a version behind, on the
        # same protocol, forbids fields it doesn't know (params, flaky) even when empty. The
        # runner's and providers' with: go in settings and provider_settings instead.
        test={
            **test.model_dump(
                mode="json",
                exclude_defaults=True,
                exclude={"with_": True, "variants": {"__all__": {"with_"}}},
            ),
            "id": test.id,
            "runner": test.runner,
        },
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
        inventory=list(eng.inventory.sources) if eng.inventory else [],
        timeout_s=js.job.timeout_s,
        env=dict(p.plan.defaults.env),
        seed=first_set(p.request.seed, variant.seed, sim_seed(variant.provider)),
        params={**test.params, **variant.params},
        settings=runner_settings(test.runner, test.with_),
        provider_settings=provider_settings,
        # for workers older than provider settings (bsim's sim_length)
        sim_length_s=_sim_length_s(provider_settings),
        runtime_image=js.job.runtime.image if js.job.runtime else None,
        build_system=next((b.system for b in p.plan.builds if b.id == first.build), None),
        runtime_engine=js.job.runtime.engine if js.job.runtime else None,
        environment={
            "toolchain": p.plan.defaults.toolchain or "",
            "lab": js.station_id.split("/")[0] if js.station_id and "/" in js.station_id else None,
            # where it runs (decision 0009); a lab test: its station's host
            **(
                {"place": placement.record_of(place)}
                if (place := placement.place_of(js.job)) is not None
                else {}
            ),
        },
        work_dir=str(eng.home.work / "attempts" / f"{js.job_id}-{n}"),
    )


def run_test(eng: Engine, p: PreparedRun, js: JobState) -> None:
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
            run_test_remote(eng, p, js, on, n)
            return
    spec = attempt_spec(eng, p, js, n)
    if js.station_id and not js.job.target:
        js.summary.target = spec.target
    eng.listener("job_started", {"job": js.job.key, "attempt": n, "station": js.station_id})
    if js.lab_nodes and eng.inventory is not None:
        leased = [eng.inventory.get(sid) for sid, _ in js.lab_nodes.values()]
    elif js.station_id and eng.inventory is not None:
        leased = [eng.inventory.get(js.station_id)]
    else:
        leased = []
    for station in leased:
        if eng.health is not None and eng.health.needs_canary(station.qualified_id):
            js.reuse_image = False  # the canary writes its own image over the held one
            eng.listener("canary", {"station": station.qualified_id, "why": "idle"})
            # the canary is charged to nobody (decision 0017, section 1.2)
            eng.stations.pause_charge(station.qualified_id)
            try:
                res = eng.health.pre_lease_canary(station.qualified_id)
            except BaseException:
                eng.stations.resume_charge(station.qualified_id)  # still the job's
                raise
            if res.ok:  # the job keeps the station
                eng.stations.resume_charge(station.qualified_id)
            if not res.ok:
                # The station failed its canary before the job touched it: not the job's
                # attempt. (Every station of a multi-station lease goes back.)
                for st in leased:
                    eng.stations.release(st.qualified_id)
                with eng._cv:
                    js.excluded_stations.add(station.qualified_id)
                    eng._requeue(
                        p,
                        js,
                        f"station {station.qualified_id} failed its canary: {res.message}",
                    )
                return
    env = {"HILLAB_ARTIFACTS": str(eng.home.artifacts)}
    heartbeat: Callable[[], bool] | None = None
    lease_id = None
    sched_state = eng.state
    if leased and sched_state is not None:
        lease_id = sched_state.grant_lease(
            js.job_id,
            [st.qualified_id for st in leased],
            owner=f"run {p.run.run_id}",
            ttl_s=js.job.timeout_s + 120,
        )
        audit_lease("lease.granted", lease_id, leased, p, js, n, eng.config)

        def beat() -> bool:
            return sched_state.heartbeat(lease_id)

        heartbeat = beat

    # after any canary above, which may have written over a held lease's image
    spec.reuse_image, js.reuse_image = js.reuse_image, False  # a retry writes again
    attempt_key = f"{js.job_id}-{n}"
    proxied = bool(leased) and proxy(eng, spec, env, attempt_key, leased)
    worker = worker_for(eng, p, js, leased, proxied)
    if worker is not None:  # where its code runs (decision 0026): the lab view shows it there
        eng.listener("job_worker", {"job": js.job.key, "attempt": n, "agent": worker.name})
    try:
        if worker is not None:
            result = on_worker(eng, p, js, worker, spec, n, leased, env, attempt_key)
        elif p.request.trust != "trusted":
            # the sandboxed worker it waited for went away: untrusted code never runs here
            from hillab.sched.attempt import base_record

            record = base_record(spec)
            record.status = "broken"
            record.diagnoses.append(
                DiagnosisRecord(
                    code="no_worker",
                    # not the station's fault: no retry, nothing against the board
                    kind="info",
                    message=(
                        "untrusted code reaches boards only through an agent, from a "
                        "sandboxed worker; this station is on the coordinator's host"
                        if leased and not proxied
                        else "no connected worker with a sandbox took this untrusted attempt"
                    ),
                )
            )
            eng.results.write_record(record)
            result = AttemptResult(record)
        elif not eng.config.execution.local and (proxied or not leased):
            # execution.local is false: no test code runs here. _needs_worker saw a worker,
            # but none takes this attempt (it went away, or serves only other labs)
            from hillab.sched.attempt import base_record

            record = base_record(spec)
            record.status = "broken"
            labs = sorted({st.lab for st in leased})
            record.diagnoses.append(
                DiagnosisRecord(
                    code="no_worker",
                    kind="info",
                    message=(
                        "no connected worker took this attempt"
                        + (f" for lab(s) {', '.join(labs)}" if labs else "")
                        + " (execution.local is false)"
                    ),
                )
            )
            eng.results.write_record(record)
            result = AttemptResult(record)
        elif isinstance(
            secrets := attempt_secrets.secrets_for(eng, p, js, n, None), DiagnosisRecord
        ):
            from hillab.sched.attempt import base_record

            record = base_record(spec)
            record.status = "broken"
            record.message = secrets.message
            record.diagnoses.append(secrets)
            eng.results.write_record(record)
            result = AttemptResult(record)
        else:
            from hillab.secrets.deliver import delivered

            with delivered(secrets) as given:
                result = run_attempt(
                    spec,
                    eng.results,
                    station=leased if len(leased) > 1 else (leased[0] if leased else None),
                    env={**env, **given.env},
                    base_env=environments.build_env(eng, p, eng._test_builds(p, js)),
                    heartbeat=heartbeat,
                    cancelled=eng._cancel,
                    # before station teardown: test code that outlives its attempt reaches
                    # nothing
                    after_child=(lambda: end_grant(eng, spec, attempt_key)) if proxied else None,
                    no_core=bool(secrets),
                    # redacted before its record.json exists: nothing is served unredacted
                    before_record=(lambda rec: attempt_secrets.after(eng, p, js, n, secrets, rec))
                    if secrets
                    else None,
                )
    finally:
        if proxied:
            end_grant(eng, spec, attempt_key)
        if lease_id is not None and sched_state is not None:
            sched_state.end_lease(lease_id)
            audit_lease("lease.released", lease_id, leased, p, js, n, eng.config)
    record = result.record
    if stamp_link(eng, record, leased):
        eng.results.write_record(record)
    writes = [
        m.value
        for ph in record.phases
        for m in ph.measurements
        if m.name == IMAGE_WRITES and isinstance(m.value, int)
    ]
    if writes:
        count(js, "image_writes", sum(writes))
    if eng.link_fault is not None and any(d.scope == "link" for d in record.diagnoses):
        for name in {st.agent.name for st in leased if st.agent is not None}:
            eng.link_fault(name)
    for station in leased:
        sid = station.qualified_id
        # A station diagnosis on a multi-station attempt counts against every station in
        # it: the record doesn't say which board misbehaved.
        ok = result.teardown.get(sid, result.teardown_ok)
        state = eng.stations.report_job(sid, record, ok)
        if state == "ready" and len(leased) == 1 and holds.hold(eng, p, js, station, record):
            continue
        if state == "ready" and reflash(eng, sid, station, job_id=js.job_id) is not None:
            count(js, "known_good_writes", 1)
        eng.stations.release(sid)
    with eng._cv:
        js.attempts.append(record)
        after_attempt(eng, p, js, record)


def stamp_link(eng: Engine, record: TestRecord, leased: list[Station]) -> bool:
    """The links to the attempt's agents while it ran, in ``environment.link`` (by agent), and
    a ``link_jitter`` note when one jittered past the console's playout buffer (decision 0022,
    section 4: a note, the verdict stands). False if no link was measured."""
    if eng.links is None:
        return False
    from hillab.remote.client import PLAYOUT_S
    from hillab.remote.link import jitter_note

    start = time.monotonic() - record.duration_ms / 1000
    seen: dict[str, Any] = {}
    for st in leased:
        if st.agent is None or st.agent.name in seen:
            continue
        stats = eng.links(st.agent.name)
        got = stats.since(start) if stats is not None else None
        if got is not None:
            seen[st.agent.name] = got
    if not seen:
        return False
    record.environment["link"] = seen
    for name, got in seen.items():
        if (note := jitter_note(got, PLAYOUT_S)) is not None:
            record.diagnoses.append(
                DiagnosisRecord(code="link_jitter", kind="info", message=f"agent {name}: {note}")
            )
    return True


def proxy(
    eng: Engine, spec: AttemptSpec, env: dict[str, str], attempt: str, leased: list[Station]
) -> bool:
    """Grant the attempt its stations through the daemon's proxy (decision 0015, section
    3): its spec gets the stations and the proxy's URL, its environment the token. Only
    when every station is an agent's (a station on this host is opened directly)."""
    if eng.grants is None or eng.proxy_url is None:
        return False
    if not all(st.agent is not None for st in leased):
        return False
    token = eng.grants.grant(
        attempt, {st.qualified_id: st for st in leased}, ttl_s=spec.timeout_s + 300
    )
    spec.station_proxy = eng.proxy_url
    spec.station_defs = {
        st.qualified_id: {
            "station": st.model_dump(mode="json"),
            "agent": st.agent.name if st.agent else "",
            "lab_labels": dict(st._lab_labels),
        }
        for st in leased
    }
    env["HILLAB_ATTEMPT_TOKEN"] = token
    return True


# workers (decision 0015) ------------------------------------------------------------------
def worker_for(
    eng: Engine, p: PreparedRun, js: JobState, leased: list[Station], proxied: bool
) -> Any:
    """A connected worker that takes this test (``tests`` for a lab test reaching its
    stations through the proxy, ``sims`` for any other), or None to run it here. A worker
    that is also the station's agent comes first: the console's shortest path."""
    if leased and not proxied:
        return None  # a station on this host: only this host reaches it
    wants = "tests" if leased else "sims"
    workers = [w for w in eng.connected_workers() if wants in w.runs]
    if leased:  # a lab-restricted token's worker: only tests on its labs' stations (R-S2)
        labs = {st.lab for st in leased}
        workers = [w for w in workers if getattr(w, "labs", None) is None or labs <= set(w.labs)]
    if p.request.trust != "trusted":  # untrusted code: in a sandbox, never here
        workers = [w for w in workers if w.sandbox]
    else:
        workers = [w for w in workers if not w.untrusted_only]
        workers = [w for w in workers if attempt_secrets.takes(eng, p, js, w)]
    if not workers:
        return None
    near = {st.agent.name for st in leased if st.agent is not None}
    # where its builds ran: their environments (BabbleSim, say) are on that worker
    built_on = {p.jobs[k].agent for k in js.job.depends_on if p.jobs[k].agent}
    return sorted(workers, key=lambda w: (w.name not in built_on, w.name not in near, w.name))[0]


def needs_worker(eng: Engine, p: PreparedRun, js: JobState) -> str | None:
    """What kind of worker this job waits for, or None if it may start: with
    ``execution.local: false`` every job needs a worker; an untrusted run's tests always
    need one with a sandbox (decision 0015)."""
    job = js.job
    untrusted = p.request.trust != "trusted"
    if untrusted and job.kind == "build":
        build = p.plan.build_by_id(job.build_id or "")
        if build is None or builds.worker_for_build(eng, p, build, job.target or "") is not None:
            return None
        return f"with a sandbox that builds {build_offer(build)} (the run is untrusted)"
    if (
        untrusted
        and job.kind == "test"
        and not (job.runner in REMOTE_RUNNERS and job.provider != "lab")
    ):
        wants = "tests" if job.variant_kind == "hardware" else "sims"
        if any(wants in w.runs and w.sandbox for w in eng.connected_workers()):
            return None
        return f"with a sandbox that runs {wants} (the run is untrusted)"
    if (
        not untrusted
        and eng.secrets.pinned(p, js)
        and not any(attempt_secrets.takes(eng, p, js, w) for w in eng.connected_workers())
    ):
        # its secrets go only to the workers they're pinned to: never run here
        return "that takes its secrets (they're pinned to workers)"
    if eng.config.execution.local:
        return None
    if job.kind == "build":
        build = p.plan.build_by_id(job.build_id or "")
        if build is None or builds.worker_for_build(eng, p, build, job.target or "") is not None:
            return None
        return f"that builds {build_offer(build)}"
    if job.runner in REMOTE_RUNNERS and job.provider != "lab":
        # it runs where its build did: there, if that worker takes its secrets
        on = next((p.jobs[k].agent for k in job.depends_on if p.jobs[k].agent), None)
        agent = next((a for a in eng.connected_workers() if a.name == on), None)
        if agent is None or attempt_secrets.takes(eng, p, js, agent):
            return None
        return f"that takes its secrets where its build ran ({on})"
    wants = "tests" if job.variant_kind == "hardware" else "sims"
    if any(
        wants in w.runs and not w.untrusted_only and attempt_secrets.takes(eng, p, js, w)
        for w in eng.connected_workers()
    ):
        return None
    return f"that runs {wants}" + (
        " and takes secrets" if attempt_secrets.job_secrets(eng, p, js) else ""
    )


def waits_for_worker(eng: Engine, p: PreparedRun, js: JobState) -> bool:
    """True while the job waits for a worker (``execution.local: false``); past
    ``execution.wait`` it is finished as unschedulable."""
    why = needs_worker(eng, p, js)
    if why is None:
        js.worker_wait_since = None
        return False
    now = time.monotonic()
    if js.worker_wait_since is None:
        js.worker_wait_since = now
        eng.listener("waiting", {"job": js.job.key, "for": f"a worker {why}"})
    wait = eng.config.execution.wait
    if now - js.worker_wait_since > parse_duration(wait):
        eng._finish(
            p,
            js,
            "broken",
            reason="unschedulable",
            diagnosis=DiagnosisRecord(
                code="no_worker",
                kind="station",
                message=f"no connected worker {why} within {wait}"
                + ("" if "untrusted" in why else " (execution.local is false)"),
            ),
        )
    return True


def on_worker(
    eng: Engine,
    p: PreparedRun,
    js: JobState,
    worker: Any,
    spec: AttemptSpec,
    n: int,
    leased: list[Station],
    env: dict[str, str],
    attempt: str,
) -> AttemptResult:
    """The attempt on a worker: its images and the plan's source go there by hash, its
    stations through this daemon's proxy; station teardown stays here, after the token is
    revoked."""
    from hillab.remote.workerclient import send_source
    from hillab.station.drivers.base import DriverError

    artifacts = sorted({node.artifact for node in spec.nodes.values() if node.artifact})
    built_on = {
        p.jobs[k].job.build_id: p.jobs[k].agent
        for k in js.job.depends_on
        if p.jobs[k].job.kind == "build"
    }
    vars_ = {
        k: v
        for b in eng._test_builds(p, js)
        # an environment's paths hold where it was resolved: here, or that worker
        if built_on.get(b) in (None, worker.name)
        for k, v in p.envs.env_vars.get(b, {}).items()
        if k != "HILLAB_VENV"  # its Python, for builds
    }
    if "HILLAB_ATTEMPT_TOKEN" in env:
        vars_["HILLAB_ATTEMPT_TOKEN"] = env["HILLAB_ATTEMPT_TOKEN"]
    body = {
        "kind": "test",
        "spec": spec.model_copy(
            update={"station_proxy": "coordinator"} if spec.station_proxy else {}
        ).model_dump(mode="json"),
        "artifacts": artifacts,
        "env": vars_,
        "trusted": p.request.trust == "trusted",
    }
    why: str | None = None
    secrets = attempt_secrets.secrets_for(eng, p, js, n, worker.name)
    if isinstance(secrets, DiagnosisRecord):
        record = attempt_secrets.broken(eng, p, js, "test", n, secrets)
        if spec.work_dir:
            shutil.rmtree(spec.work_dir, ignore_errors=True)
        end_grant(eng, spec, attempt)
        eng.results.write_record(record)
        return AttemptResult(record)
    if secrets:  # the job body's own field, never env or the spec (decision 0016)
        body[SECRETS] = [d.to_body() for d in secrets]
    try:
        for artifact in artifacts:
            manifest = eng.store.manifest(artifact)
            for digest in [artifact, *manifest.get("files", {}).values()]:
                h = str(digest).removeprefix("sha256:")
                send_source(worker, eng.store.path(h).read_bytes(), h)
    except (DriverError, OSError) as e:
        why = f"worker {worker.name}: can't send the images: {e}"
    if spec.work_dir:  # the images laid out here for a local attempt: the worker has its own
        shutil.rmtree(spec.work_dir, ignore_errors=True)
    got = why if why is not None else builds.remote(eng, p, js, worker, body, n)
    body.pop(SECRETS, None)
    grant = end_grant(eng, spec, attempt)
    if isinstance(got, TestRecord):
        record = got
        record.variant, record.provider = spec.variant, spec.provider
        record.environment["worker"] = worker.name
        if p.request.trust != "trusted":
            as_data(p, js, n, record, grant.seen_errors if grant else set())
    else:
        record = builds.worker_broken(eng, p, js, "test", f"{p.plan.name}/{js.job.test_id}", n, got)
        if eng.link_fault is not None:
            eng.link_fault(worker.name)  # the worker's link, not the station's agent's
    # station teardown first: its console captures go in the attempt's files too
    result = teardown_stations(record, leased, Path(spec.attempt_dir))
    attempt_secrets.after(eng, p, js, n, secrets, record)
    eng.results.write_record(record)
    return result


def end_grant(eng: Engine, spec: AttemptSpec, attempt: str) -> Any:
    """Revoke the attempt's token (its grant, or None if it had none or it's gone); what
    the proxy refused goes with its attachments."""
    grant = eng.grants.revoke(attempt) if eng.grants is not None else None
    if grant is not None and grant.log:
        path = Path(spec.attempt_dir) / "attachments" / "station-proxy.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write("\n".join(grant.log) + "\n")
    return grant


def as_data(p: PreparedRun, js: JobState, n: int, record: TestRecord, seen: set[str]) -> None:
    """A record written by untrusted code is data (decision 0015, section 4): its identity
    is this daemon's, and a station diagnosis counts against a shared station only if the
    station proxy saw that error; otherwise it's the test's."""
    record.run_id, record.job_id, record.attempt = p.run.run_id, js.job_id, n
    for d in record.diagnoses:
        if d.kind == "station" and d.code not in seen:
            d.kind = "test"
            d.message = f"{d.message} (reported from the sandbox; the coordinator didn't see it)"


def after_attempt(eng: Engine, p: PreparedRun, js: JobState, record: TestRecord) -> None:
    if eng._cancel.is_set():  # interrupted: no retries, no confirmation canaries
        reason = "cancelled" if record.status == "skipped" else None
        eng._finish(p, js, record.status, record=record, reason=reason)
        return
    if record.station_id and any(d.code in CONFIRM_CODES for d in record.diagnoses):
        js.boot_failures.append((record.station_id, time.time()))
    if len(js.boot_failures) >= 2 and eng.health is not None:
        # Wait for the involved stations' canaries before deciding lab vs. code.
        js.confirming = True
        js.status = "queued"
        js.summary.status = "queued"
        js.waiting_since = time.monotonic()
        eng.listener(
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
        eng._requeue(
            p,
            js,
            f"retry after station failure ({', '.join(d.code for d in record.diagnoses if d.kind == 'station')})",
        )
        return
    if record.status == "failed" and js.retries_left > 0:
        js.retries_left -= 1
        js.first_seen_fail = True
        eng._requeue(p, js, "retry after failure (test sets retries)")
        return
    if js.job.kind == "test" and (judge_flaky(eng, p, js, record) | apply_mute(p, js, record)):
        eng.results.write_record(record)
    eng._finish(p, js, record.status, record=record)


def apply_mute(p: PreparedRun, js: JobState, record: TestRecord) -> bool:
    """Mark a failure the plan's known_issues: mutes (decision 0024, section 3); True if the
    record changed. It stays ``failed``: gates count it neither way."""
    from hillab.records.mutes import find_mute

    issue = find_mute(
        p.plan.known_issues,
        record,
        test_id=js.job.test_id or "",
        variant=js.job.variant,
        target=record.target or js.job.target,
        station=record.station_id,
    )
    muted = issue.issue if issue is not None else None
    if muted == record.muted:
        return False
    record.muted = muted
    return True


def judge_flaky(eng: Engine, p: PreparedRun, js: JobState, record: TestRecord) -> bool:
    """Store the flaky verdict on the job's last attempt (decision 0024, section 2); True if
    the record changed. A history the index can't give is no evidence: the in-job one stays."""
    from hillab.records.flaky import assess

    test = p.plan.test_by_id(js.job.test_id or "")
    window = test.flaky if test is not None and test.flaky is not None else p.plan.flaky
    kw: dict[str, Any] = {
        "plan": p.plan.name,
        "test_id": js.job.test_id or "",
        "repo": p.run.repo,
        "commit": p.run.commit,
        "dirty": p.run.dirty,
        "window": window,
    }
    earlier = js.attempts[:-1]
    try:
        v = assess(record, earlier, index=eng.index, results=eng.results, **kw)
    except Exception:  # pragma: no cover - a broken index read must not fail the job
        log.warning("flaky look-back for %s failed", js.job.key, exc_info=True)
        v = assess(record, earlier, index=None, **kw)
    before = (record.flaky, record.flaky_evidence, record.flaky_cases, record.retried_pass)
    record.flaky, record.flaky_evidence = v.flaky, v.evidence
    record.flaky_cases, record.retried_pass = v.cases, v.retried_pass
    return before != (record.flaky, record.flaky_evidence, record.flaky_cases, v.retried_pass)
