"""``jigworks daemon``, ``enqueue``, ``status`` and ``logs``."""

from __future__ import annotations

import logging
import signal
import time
from pathlib import Path
from typing import Annotated, Any

import typer

from jigworks.cli import HomeOpt, JsonOpt, app
from jigworks.cli.common import resolve_inventory
from jigworks.cli.output import emit_json
from jigworks.home import Home


@app.command()
def daemon(
    inventory: Annotated[
        Path | None, typer.Option("--inventory", "-i", help="Inventory file or directory.")
    ] = None,
    max_runs: Annotated[
        int, typer.Option("--max-runs", help="Runs executed at the same time.")
    ] = 4,
    no_poll: Annotated[
        bool, typer.Option("--no-poll", help="Don't poll configured repos.")
    ] = False,
    home: HomeOpt = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Start the queue, poller, scheduler and workers (foreground)."""
    from jigworks.sched.daemon import Daemon, WriterBusy

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    h = Home.resolve(home).ensure()
    config = h.config()
    inv = resolve_inventory(inventory, h, Path.cwd(), with_agents=False)
    d = Daemon(h, config, inv, max_runs=max_runs, poll=not no_poll)

    def on_signal(signum: int, frame: Any) -> None:
        d.stop_event.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    try:
        d.start()
    except WriterBusy as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    typer.echo(
        f"jigworks daemon: home {h.root}, socket {h.socket}, {len(inv.stations) if inv else 0} stations, {len(config.repos)} repos"
        + (f", API on http://{config.api.listen} (tokens required)" if config.api.listen else "")
    )
    try:
        while not d.stop_event.wait(0.5):
            pass
    finally:
        typer.echo("stopping: waiting for running jobs to finish their teardown")
        d.stop()


@app.command()
def enqueue(
    repo: Annotated[str, typer.Argument(help="Git URL or path.")],
    ref: Annotated[str, typer.Argument(help="Branch, tag or commit.")] = "HEAD",
    event: Annotated[str, typer.Option("--event", "-e")] = "manual",
    priority: Annotated[
        str, typer.Option("--priority", help="release, interactive, pr, nightly or background.")
    ] = "pr",
    home: HomeOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Add a run to the daemon's queue."""
    from jigworks.sched.client import DaemonClient

    h = Home.resolve(home)
    client = DaemonClient(h)
    if not client.alive():
        typer.echo("no daemon is running for this home; start one with `jigworks daemon`", err=True)
        raise typer.Exit(2)
    if Path(repo).exists():
        repo = str(Path(repo).resolve())
    run_id = client.submit(
        {
            "repo": repo,
            "ref": ref,
            "event": event,
            "trigger": "hook" if event in ("push", "tag") else "manual",
            "priority": priority,
        }
    )
    if json_out:
        emit_json("enqueue", {"run_id": run_id})
    else:
        typer.echo(run_id)


@app.command()
def status(
    run_id: Annotated[
        str | None, typer.Argument(help="A run id; default: queue and recent runs.")
    ] = None,
    home: HomeOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Queue, running jobs, or a run summary."""
    from jigworks.records.index import Index
    from jigworks.records.writer import ResultsTree
    from jigworks.sched.client import DaemonClient

    h = Home.resolve(home)
    if run_id:
        try:
            run = ResultsTree(h.results).read_run(run_id)
        except FileNotFoundError:
            typer.echo(f"no run {run_id}", err=True)
            raise typer.Exit(2) from None
        if json_out:
            emit_json("status.run", run)
            return
        typer.echo(
            f"run {run.run_id}  {run.project}  {run.event}  {run.ref or ''}@{(run.commit or '')[:10]}  {run.outcome}"
        )
        for j in run.jobs:
            extra = f"  [{', '.join(j.diagnoses)}]" if j.diagnoses else ""
            flaky = " flaky" if j.flaky else ""
            where = f" on {j.station_id}" if j.station_id else ""
            typer.echo(f"  {j.status:<8} {j.key}{where}{flaky}{extra}  {j.job_id}")
        for g in run.gates:
            typer.echo(f"  gate {g.id}: {g.result}  {'; '.join(g.details)}")
        return
    data: dict[str, Any] = {"daemon": False}
    client = DaemonClient(h)
    if client.alive():
        data = {"daemon": True, **client.get("/status")}
    if h.has_index():
        data["recent"] = Index(h.index_location).runs(limit=10)
    if json_out:
        emit_json("status", data)
        return
    typer.echo(f"daemon: {'running' if data['daemon'] else 'not running'}")
    for q in data.get("queue", []):
        typer.echo(f"  {q['state']:<8} {q['run_id']}  priority {q['priority']}")
    for sid, st in sorted(data.get("stations", {}).items()):
        typer.echo(
            f"  station {sid:<28} {st['state']:<11} health {st['health']:.2f}"
            + (f"  owner {st['owner']}" if st.get("owner") else "")
        )
    for n, ag in sorted(data.get("agents", {}).items()):
        typer.echo(
            f"  agent   {n:<28} {ag['link']:<11} {ag['url']}  seen {ag['last_seen_s']:g}s ago"
            f"  {len(ag['stations'])} stations"
        )
        if ag.get("profile"):
            from jigworks.placement import describe_profile

            typer.echo(f"          {describe_profile(ag['profile'])}")
    for r in data.get("recent", []):
        typer.echo(
            f"  {r['id']}  {r['project']:<16} {r['event']:<8} {(r['ref'] or ''):<12} {r['outcome']}"
        )


@app.command()
def logs(
    job_id: Annotated[str, typer.Argument(help="A job id (j_...).")],
    follow: Annotated[
        bool, typer.Option("--follow", "-f", help="Keep printing until the job finishes.")
    ] = False,
    home: HomeOpt = None,
) -> None:
    """Print a job's console and runner logs (latest attempt)."""
    h = Home.resolve(home)
    matches = list((h.results / "runs").glob(f"*/jobs/{job_id}"))
    if not matches:
        typer.echo(f"no job {job_id}", err=True)
        raise typer.Exit(2)
    job_dir = matches[0]
    offsets: dict[Path, int] = {}

    def dump() -> None:
        attempts = (
            sorted((job_dir / "attempts").glob("*"), key=lambda p: int(p.name))
            if (job_dir / "attempts").exists()
            else []
        )
        if not attempts:
            return
        att = attempts[-1] / "attachments"
        files = sorted([*att.glob("console-*.log"), *att.glob("*.log")]) if att.exists() else []
        for f in dict.fromkeys(files):
            data = f.read_bytes()
            start = offsets.get(f, 0)
            if len(data) > start:
                if start == 0:
                    typer.echo(f"==> {f.relative_to(job_dir)} <==")
                typer.echo(data[start:].decode(errors="replace"), nl=False)
                offsets[f] = len(data)

    dump()
    if follow:
        while not any((job_dir / "attempts").glob("*/record.json")) or _job_running(h, job_dir):
            time.sleep(0.5)
            dump()
        dump()


def _job_running(h: Home, job_dir: Path) -> bool:
    from jigworks.records.writer import ResultsTree

    run_id = job_dir.parent.parent.name
    try:
        run = ResultsTree(h.results).read_run(run_id)
    except FileNotFoundError:
        return False
    return any(j.job_id == job_dir.name and j.status in ("queued", "running") for j in run.jobs)


@app.command()
def githook(
    install: Annotated[
        Path | None, typer.Option("--install", help="Bare repo to install post-receive into.")
    ] = None,
    home: HomeOpt = None,
) -> None:
    """Print (or install) a post-receive hook that enqueues a run for each pushed branch or tag."""
    from jigworks.triggers.githook import install as do_install
    from jigworks.triggers.githook import render

    if install is None:
        typer.echo(render(home), nl=False)
        return
    typer.echo(f"installed {do_install(install.resolve(), home)}")
