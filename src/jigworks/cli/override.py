"""``jigworks override`` and ``jigworks triage``: decisions about results, recorded with who and why."""

from __future__ import annotations

import getpass
from typing import Annotated

import typer

from jigworks.cli import HomeOpt, JsonOpt, app
from jigworks.cli.output import emit_json
from jigworks.home import Home


@app.command("override")
def override(
    run_id: Annotated[str, typer.Argument(help="The run to publish as success.")],
    reason: Annotated[str, typer.Option("--reason", "-r", help="Why; shown on the PR.")],
    home: HomeOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Publish a run the lab blocked as success, with who and why.

    Refused unless every failed or broken job has only station diagnoses: a code or test
    diagnosis, a job without one, or a failed size gate is about the code.
    """
    from jigworks.records.index import Index
    from jigworks.records.override import OverrideRefused, apply_override
    from jigworks.records.writer import ResultsTree
    from jigworks.sched.client import DaemonClient, DaemonError
    from jigworks.sched.daemon import WriterBusy, WriterLock

    h = Home.resolve(home).ensure()
    by = getpass.getuser()
    client = DaemonClient(h)
    try:
        if client.alive():
            run = client.post(f"/runs/{run_id}/override", {"reason": reason, "by": by})
        else:
            try:
                writer = WriterLock(h).acquire("override")
            except WriterBusy as e:
                typer.echo(str(e), err=True)
                raise typer.Exit(2) from e
            try:
                from jigworks.adapters.publish import Publisher

                index = Index(h.index_location) if h.has_index() else None
                rec = apply_override(ResultsTree(h.results), index, run_id, by=by, reason=reason)
                pub = Publisher(h, h.config())
                pub.finished(rec)
                for err in pub.errors:
                    typer.echo(f"warning: publish: {err}", err=True)
                run = rec.model_dump()
            finally:
                writer.release()
    except OverrideRefused as e:
        typer.echo("override refused:", err=True)
        for r in e.reasons:
            typer.echo(f"  - {r}", err=True)
        raise typer.Exit(1) from e
    except FileNotFoundError as e:
        typer.echo(f"no such run: {run_id}", err=True)
        raise typer.Exit(2) from e
    except DaemonError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from e
    if json_out:
        emit_json("override", run)
        return
    o = run["override"]
    typer.echo(f"{run_id} ({run['outcome']}) now publishes as success: by {o['by']}: {o['reason']}")


# ------------------------------------------------------------------ triage
triage_app = typer.Typer(
    help="Known issues: link a diagnosis code or a test to an issue.", no_args_is_help=True
)
app.add_typer(triage_app, name="triage")


@triage_app.command("link")
def triage_link(
    key: Annotated[
        str,
        typer.Argument(help="A diagnosis code (console_silent) or test id (blinky, blinky:hw)."),
    ],
    url: Annotated[str, typer.Argument(help="The issue's URL.")],
    note: Annotated[str, typer.Option("--note", "-n", help="A short title.")] = "",
    home: HomeOpt = None,
) -> None:
    """Show this issue next to matching failures in reports and PR comments."""
    from jigworks.report.summary import TriageStore

    if not url.startswith(("https://", "http://")):
        typer.echo("the URL must start with https:// or http://", err=True)
        raise typer.Exit(2)
    TriageStore(Home.resolve(home).ensure().triage).link(key, url, note, getpass.getuser())
    typer.echo(f"{key} -> {url}")


@triage_app.command("unlink")
def triage_unlink(key: str, home: HomeOpt = None) -> None:
    """Remove a known-issue link."""
    from jigworks.report.summary import TriageStore

    if not TriageStore(Home.resolve(home).ensure().triage).unlink(key):
        typer.echo(f"no link for {key}", err=True)
        raise typer.Exit(1)
    typer.echo(f"unlinked {key}")


@triage_app.command("list")
def triage_list(home: HomeOpt = None, json_out: JsonOpt = False) -> None:
    """List known-issue links."""
    from jigworks.report.summary import TriageStore

    links = TriageStore(Home.resolve(home).ensure().triage).load()
    if json_out:
        emit_json("triage.list", links)
        return
    for k, v in sorted(links.items()):
        typer.echo(f"{k:<28} {v['url']}  {v.get('note', '')}")


@app.command("approve")
def approve(
    commit: Annotated[str, typer.Argument(help="The commit to approve (7+ hex digits).")],
    home: HomeOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Approve an untrusted commit (a fork PR's head): re-run it with its hardware jobs.

    Review the commit first: approved code runs on your boards. Approval is for this commit
    only; a new push to the PR needs a new approval. Needs the daemon.
    """
    from jigworks.sched.client import DaemonClient, DaemonError

    h = Home.resolve(home).ensure()
    client = DaemonClient(h)
    if not client.alive():
        typer.echo("the daemon isn't running: approvals start runs, so start it first", err=True)
        raise typer.Exit(2)
    try:
        res = client.post("/approvals", {"commit": commit, "by": getpass.getuser()})
    except DaemonError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from e
    if json_out:
        emit_json("approve", res)
        return
    typer.echo(f"approved {res['commit'][:10]}: run {res['run_id']} queued")
