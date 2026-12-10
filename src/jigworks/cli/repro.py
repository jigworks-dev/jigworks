"""``jigworks repro``: rebuild a job's commit and rerun it, then compare with the original."""

from __future__ import annotations

import getpass
from pathlib import Path
from typing import Annotated, Any

import typer

from jigworks.cli import HomeOpt, JsonOpt, app
from jigworks.cli.output import emit_json
from jigworks.home import Home


@app.command("repro")
def repro(
    job_id: Annotated[str, typer.Argument(help="The job to reproduce (from a report or status).")],
    station: Annotated[
        str | None, typer.Option("--station", "-s", help="Run on this station instead.")
    ] = None,
    any_station: Annotated[
        bool, typer.Option("--any-station", help="Any matching station, not the original one.")
    ] = False,
    inventory: Annotated[
        Path | None, typer.Option("--inventory", "-i", help="Inventory file or directory.")
    ] = None,
    exact: Annotated[
        bool,
        typer.Option(
            "--exact",
            help="Simulated jobs: reproduced only if the record replays exactly (artifact, "
            "seed, outcome, measurements, consoles).",
        ),
    ] = False,
    home: HomeOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Rebuild a job's commit and rerun it (same station by default), then compare.

    A simulated job reruns with its original seed, and its record is compared too.
    Exit code: 0 reproduced (same outcome; with --exact, the same record), 1 not reproduced,
    2 couldn't rerun.
    """
    from jigworks.cli.run import human_listener
    from jigworks.records.writer import ResultsTree
    from jigworks.sched.client import DaemonClient, DaemonError
    from jigworks.sched.repro import ReproError, compare, find_job

    h = Home.resolve(home).ensure()
    tree = ResultsTree(h.results)
    by = getpass.getuser()
    listener = None if json_out else human_listener
    try:
        original, job = find_job(tree, job_id)
        if job.status == "skipped":
            raise ReproError(
                f"{job_id} never ran (skipped: {job.reason or 'no reason recorded'}): there's "
                "nothing to compare; reproduce the job it waited on"
            )
        client = DaemonClient(h)
        if client.alive():
            res = client.post(
                f"/jobs/{job_id}/repro",
                {"station": station, "any_station": any_station, "by": by},
            )
            client.follow(res["run_id"], listener)
            rerun = tree.read_run(res["run_id"])
        else:
            rerun = _offline(h, original, job, station, any_station, by, inventory, listener)
    except (ReproError, DaemonError) as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    c = compare(tree, original, job, rerun)
    if json_out:
        emit_json(
            "repro",
            {
                "original_run": original.run_id,
                "rerun": rerun.run_id,
                "reproduced": c.reproduced,
                "original": c.original.model_dump(),
                "rerun_job": c.rerun.model_dump() if c.rerun else None,
                "differences": c.differences,
                "replayed": c.replayed if c.replay is not None else None,
                "replay_differences": c.replay,
            },
        )
    else:
        typer.echo(f"\nrepro of {job_id} (run {original.run_id}) in run {rerun.run_id}")
        for line in c.lines():
            typer.echo(f"  {line}")
    ok = c.reproduced and (not exact or c.replay is None or c.replayed)
    raise typer.Exit(0 if ok else 1)


def _offline(
    h: Home,
    original: Any,
    job: Any,
    station: str | None,
    any_station: bool,
    by: str,
    inventory: Path | None,
    listener: Any,
) -> Any:
    from jigworks.cli.common import resolve_inventory
    from jigworks.plan.compile import Filters
    from jigworks.records.writer import ResultsTree
    from jigworks.sched.daemon import WriterBusy, WriterLock
    from jigworks.sched.engine import Engine, RunError, RunRequest
    from jigworks.sched.repro import (
        ReproError,
        checkout_for,
        job_environments,
        job_seed,
        request_body,
    )

    body = request_body(
        original,
        job,
        by=by,
        station=station,
        any_station=any_station,
        seed=job_seed(ResultsTree(h.results), original.run_id, job.job_id),
        environments=job_environments(ResultsTree(h.results), original.run_id),
    )
    try:
        writer = WriterLock(h).acquire("jigworks repro")
    except WriterBusy as e:
        raise ReproError(str(e)) from e
    mirror, root = checkout_for(h.work, original, job.job_id)
    try:
        from jigworks.records.index import Index

        inv = resolve_inventory(inventory, h, root)
        index = Index(h.index_location)
        engine = Engine(h, h.config(), inv, index=index, listener=listener or (lambda k, d: None))
        f = body["filters"]
        req = RunRequest(
            plan_root=root,
            event=body["event"],
            filters=Filters(**{k: v for k, v in f.items() if v is not None}),
            station=body["station"],
            requested_by=body["requested_by"],
            repo=body["repo"],
            ref=body["ref"],
            commit=body["commit"],
            trust=body["trust"],
            pr=body["pr"],
            author=body["author"],
            approval=body["approval"],
            seed=body["seed"],
            environments=body["environments"],
        )
        try:
            return engine.execute(engine.prepare(req))
        except RunError as e:
            raise ReproError(str(e)) from e
    finally:
        mirror.remove_checkout(root)
        writer.release()
