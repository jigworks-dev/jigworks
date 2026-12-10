"""``jigworks repro <job-id>``: rebuild a job's commit and rerun it, then compare (M4).

The rerun checks out the job's commit from the repo it came from, builds with the plan at that
commit (so the same build flags), and runs the one test variant (or build) again, on the
station the job used unless told otherwise. Afterwards the two runs' provenance is compared:
a different toolchain, west.lock or build flags is reported, since it can explain a
difference in outcome.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jigworks.records.models import JobSummary, Provenance, RunRecord, TestRecord
from jigworks.records.writer import ResultsTree


class ReproError(Exception):
    pass


def find_job(tree: ResultsTree, job_id: str) -> tuple[RunRecord, JobSummary]:
    for jobs_dir in sorted(tree.root.glob(f"runs/*/jobs/{job_id}")):
        run = tree.read_run(jobs_dir.parents[1].name)
        for j in run.jobs:
            if j.job_id == job_id:
                return run, j
    raise ReproError(f"no job {job_id} in the results")


def request_body(
    run: RunRecord,
    job: JobSummary,
    *,
    by: str,
    station: str | None = None,
    any_station: bool = False,
    seed: int | None = None,
    environments: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A submit body (daemon-internal: it carries the original run's trust) for the rerun.
    ``seed``: the original attempt's simulation seed, so a simulated failure replays."""
    if not run.repo or not run.commit:
        raise ReproError(f"run {run.run_id} has no repo and commit to rebuild from")
    if run.trust == "untrusted" and job.variant_kind == "hardware":
        raise ReproError(
            f"run {run.run_id} is untrusted: approve {run.commit[:10]} first "
            f"(jigworks approve {run.commit[:10]})"
        )
    if job.kind == "build":
        filters: dict[str, Any] = {
            "builds_only": True,
            "targets": [job.target] if job.target else None,
        }
    else:
        filters = {"tests": [job.test_id], "variants": [job.variant] if job.variant else None}
    if station is None and not any_station and job.variant_kind == "hardware":
        station = job.station_id
    return {
        "repo": run.repo,
        "ref": run.ref,
        "commit": run.commit,
        "event": run.event,
        "filters": filters,
        "station": station,
        "trigger": "repro",
        "priority": "interactive",
        "requested_by": f"{by} (repro of {job.job_id})",
        "trust": run.trust,
        "pr": run.pr,
        "author": run.author,
        "approval": run.approval,
        "project": run.project,
        "seed": seed,
        "environments": environments or None,
    }


def job_environments(tree: ResultsTree, run_id: str) -> dict[str, str]:
    """Build id -> the environment key each build of the run used (decision 0010), so a repro
    builds against exactly those, rebuilt from their locks if they're gone."""
    out: dict[str, str] = {}
    for path in tree.records(run_id):
        try:
            rec = tree.read_record(path)
        except (OSError, ValueError):
            continue
        key = rec.environment.get("env")
        if rec.kind == "build" and key:
            build_id = rec.test_id.rsplit("build:", 1)[-1]
            out.setdefault(build_id, key)
    return out


def job_seed(tree: ResultsTree, run_id: str, job_id: str) -> int | None:
    """The seed the job's last attempt ran with (simulated providers), if any."""
    last = last_attempt(tree, run_id, job_id)
    return last[0].seed if last else None


def read_provenance(tree: ResultsTree, run_id: str) -> Provenance | None:
    path = tree.run_dir(run_id) / "provenance.json"
    if not path.exists():
        return None
    return Provenance.model_validate_json(path.read_text())


HOST_STAMP = re.compile(r"^\[[0-9T:.\-]+Z\] ")  # when the host read the line: not replayed


def last_attempt(tree: ResultsTree, run_id: str, job_id: str) -> tuple[TestRecord, Path] | None:
    paths = sorted(
        (tree.job_dir(run_id, job_id) / "attempts").glob("*/record.json"),
        key=lambda p: int(p.parent.name),
    )
    return (tree.read_record(paths[-1]), paths[-1].parent) if paths else None


def _measurements(rec: TestRecord) -> dict[str, Any]:
    return {f"{p.name}.{m.name}": m.value for p in rec.phases for m in p.measurements}


def _console(path: Path) -> list[str]:
    return [HOST_STAMP.sub("", ln) for ln in path.read_text(errors="replace").splitlines()]


def replay_differences(a: tuple[TestRecord, Path], b: tuple[TestRecord, Path]) -> list[str]:
    """How a simulated attempt's rerun differs from it (criterion 4: the same artifacts and seed
    give the same record): artifact, seed, outcome, measurements and each node's console, host
    timestamps aside. Empty when it replayed exactly."""
    (ra, da), (rb, db) = a, b
    out = []
    for attr in ("artifact", "seed", "status"):
        if getattr(ra, attr) != getattr(rb, attr):
            out.append(f"{attr}: {getattr(ra, attr)} -> {getattr(rb, attr)}")
    ma, mb = _measurements(ra), _measurements(rb)
    for name in sorted(set(ma) | set(mb)):
        if ma.get(name) != mb.get(name):
            out.append(f"measurement {name}: {ma.get(name)} -> {mb.get(name)}")
    consoles = sorted({p.name for d in (da, db) for p in (d / "attachments").glob("console*.log")})
    for name in consoles:
        fa, fb = da / "attachments" / name, db / "attachments" / name
        if not (fa.exists() and fb.exists()):
            out.append(f"{name}: only in the {'original' if fa.exists() else 'rerun'}")
            continue
        la, lb = _console(fa), _console(fb)
        if la != lb:
            n = next((i for i, (x, y) in enumerate(zip(la, lb, strict=False)) if x != y), None)
            where = f"from line {n + 1}" if n is not None else f"{len(la)} vs {len(lb)} lines"
            out.append(f"{name} differs {where}")
    return out


def environment_differences(
    a: Provenance, b: Provenance, only_a: set[str] | None = None
) -> list[str]:
    """How the environments two runs built against differ (decision 0010): per kind, what
    ``jigworks env diff`` would say. ``only_a``: of the first run's, only these keys (a repro
    rebuilds one job's builds, not the whole run). Runs from before environments compare west
    locks."""
    from jigworks.build.environments import diff

    out: list[str] = []
    envs_a = [e for k, e in a.environments.items() if only_a is None or k in only_a]
    kinds = sorted({e.kind for e in [*envs_a, *b.environments.values()]})
    for kind in kinds:
        ea = [e for e in envs_a if e.kind == kind]
        eb = [e for e in b.environments.values() if e.kind == kind]
        ka, kb = sorted(e.key for e in ea), sorted(e.key for e in eb)
        if ka == kb:
            continue
        out.append(f"{kind} environment: {', '.join(ka) or 'none'} -> {', '.join(kb) or 'none'}")
        if len(ea) == 1 and len(eb) == 1:
            out += [f"  {line}" for line in diff(ea[0], eb[0])]
    if not (a.environments and b.environments) and a.west_lock != b.west_lock:
        out.append("west.lock: changed")
    return out


@dataclass
class Comparison:
    original: JobSummary
    rerun: JobSummary | None
    differences: list[str] = field(default_factory=list)
    # simulated jobs: how the rerun's record differs (empty: replayed exactly); None otherwise
    replay: list[str] | None = None

    @property
    def reproduced(self) -> bool:
        return (
            not self.never_ran
            and self.rerun is not None
            and self.rerun.status == self.original.status
        )

    @property
    def never_ran(self) -> bool:
        """The original was skipped (its build failed, say): no outcome or record to compare."""
        return self.original.status == "skipped"

    @property
    def replayed(self) -> bool:
        return self.replay == []

    def lines(self) -> list[str]:
        o, r = self.original, self.rerun

        def show(j: JobSummary) -> str:
            diag = f" [{', '.join(j.diagnoses)}]" if j.diagnoses else ""
            return f"{j.status}{diag} on {j.station_id or j.target or '-'}"

        out = [f"original: {show(o)}", f"rerun:    {show(r) if r else 'no matching job ran'}"]
        if self.never_ran:
            out.append(
                "nothing to compare: the original never ran (skipped); rerun the job it waited on"
            )
        elif r is not None:
            out.append("reproduced" if self.reproduced else "NOT reproduced: the outcome differs")
        if self.replay is not None:
            out.append(
                "replayed exactly: same artifact, seed, outcome, measurements and consoles"
                if self.replayed
                else "NOT replayed exactly:"
            )
            out += [f"  {d}" for d in self.replay]
        out += [f"  differs: {d}" for d in self.differences] or [
            "  same toolchain, west.lock and build flags"
        ]
        return out


def compare(
    tree: ResultsTree, original: RunRecord, job: JobSummary, rerun: RunRecord
) -> Comparison:
    match = next(
        (
            j
            for j in rerun.jobs
            if j.kind == job.kind
            and j.test_id == job.test_id
            and j.build_id == job.build_id
            and j.variant == job.variant
            and (job.kind != "build" or j.target == job.target)
        ),
        None,
    )
    c = Comparison(job, match)
    if match is not None:
        a = last_attempt(tree, original.run_id, job.job_id)
        b = last_attempt(tree, rerun.run_id, match.job_id)
        if job.kind == "test" and a is not None and b is not None and a[0].seed is not None:
            c.replay = replay_differences(a, b)
        places = [
            _place(p) for r in (a, b) if r is not None and (p := r[0].environment.get("place"))
        ]
        if len(places) == 2 and places[0] != places[1]:
            c.differences.append(f"ran {places[0]} -> {places[1]}")
    a, b = read_provenance(tree, original.run_id), read_provenance(tree, rerun.run_id)
    if a is None or b is None:
        c.differences.append("provenance missing for one of the runs")
        return c
    for name in sorted(set(a.tools) | set(b.tools)):
        if a.tools.get(name) != b.tools.get(name):
            c.differences.append(f"{name}: {a.tools.get(name)} -> {b.tools.get(name)}")
    for attr in ("toolchain", "builder", "python"):
        if getattr(a, attr) != getattr(b, attr):
            c.differences.append(f"{attr}: {getattr(a, attr)} -> {getattr(b, attr)}")
    original_envs = job_environments(tree, original.run_id)
    rerun_builds = set(job_environments(tree, rerun.run_id))
    only = {k for bid, k in original_envs.items() if bid in rerun_builds} or None
    c.differences += environment_differences(a, b, only)
    if a.build_flags != b.build_flags:
        c.differences.append(f"build flags: {a.build_flags} -> {b.build_flags}")
    return c


def _place(p: dict[str, Any]) -> str:
    """Where a record ran, for comparisons (decision 0009)."""
    where = f"{p.get('os')}/{p.get('arch')}"
    if p.get("emulated"):
        return f"emulated ({where} on {p.get('host_arch')}, {p.get('emulator')})"
    return f"natively ({where})"


def checkout_for(home_work: Path, run: RunRecord, name: str) -> tuple[Any, Path]:
    """A worktree of the run's commit (for reruns without a daemon). Caller removes it."""
    from jigworks.triggers.git import Mirror

    assert run.repo and run.commit
    mirror = Mirror(home_work / "repos", run.repo).fetch(pull_requests=run.pr is not None)
    return mirror, mirror.checkout(run.commit, home_work / "repro" / name)
