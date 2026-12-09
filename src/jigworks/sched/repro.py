"""``jigworks repro <job-id>``: rebuild a job's commit and rerun it, then compare (M4).

The rerun checks out the job's commit from the repo it came from, builds with the plan at that
commit (so the same build flags), and runs the one test variant (or build) again, on the
station the job used unless told otherwise. Afterwards the two runs' provenance is compared:
a different toolchain, west.lock or build flags is reported, since it can explain a
difference in outcome.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jigworks.records.models import JobSummary, Provenance, RunRecord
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
    }


def job_seed(tree: ResultsTree, run_id: str, job_id: str) -> int | None:
    """The seed the job's last attempt ran with (simulated providers), if any."""
    records = sorted(
        (tree.job_dir(run_id, job_id) / "attempts").glob("*/record.json"),
        key=lambda p: int(p.parent.name),
    )
    return tree.read_record(records[-1]).seed if records else None


def read_provenance(tree: ResultsTree, run_id: str) -> Provenance | None:
    path = tree.run_dir(run_id) / "provenance.json"
    if not path.exists():
        return None
    return Provenance.model_validate_json(path.read_text())


@dataclass
class Comparison:
    original: JobSummary
    rerun: JobSummary | None
    differences: list[str] = field(default_factory=list)

    @property
    def reproduced(self) -> bool:
        return self.rerun is not None and self.rerun.status == self.original.status

    def lines(self) -> list[str]:
        o, r = self.original, self.rerun

        def show(j: JobSummary) -> str:
            diag = f" [{', '.join(j.diagnoses)}]" if j.diagnoses else ""
            return f"{j.status}{diag} on {j.station_id or j.target or '-'}"

        out = [f"original: {show(o)}", f"rerun:    {show(r) if r else 'no matching job ran'}"]
        if r is not None:
            out.append("reproduced" if self.reproduced else "NOT reproduced: the outcome differs")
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
    a, b = read_provenance(tree, original.run_id), read_provenance(tree, rerun.run_id)
    if a is None or b is None:
        c.differences.append("provenance missing for one of the runs")
        return c
    for name in sorted(set(a.tools) | set(b.tools)):
        if a.tools.get(name) != b.tools.get(name):
            c.differences.append(f"{name}: {a.tools.get(name)} -> {b.tools.get(name)}")
    for attr in ("toolchain", "west_lock", "builder", "python"):
        if getattr(a, attr) != getattr(b, attr):
            c.differences.append(f"{attr}: {getattr(a, attr)} -> {getattr(b, attr)}")
    if a.build_flags != b.build_flags:
        c.differences.append(f"build flags: {a.build_flags} -> {b.build_flags}")
    return c


def checkout_for(home_work: Path, run: RunRecord, name: str) -> tuple[Any, Path]:
    """A worktree of the run's commit (for reruns without a daemon). Caller removes it."""
    from jigworks.triggers.git import Mirror

    assert run.repo and run.commit
    mirror = Mirror(home_work / "repos", run.repo).fetch(pull_requests=run.pr is not None)
    return mirror, mirror.checkout(run.commit, home_work / "repro" / name)
