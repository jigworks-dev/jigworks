"""``jigworks mcp``: the daemon's API as MCP tools, for agents (D22)."""

from __future__ import annotations

import os
from typing import Annotated

import typer

from jigworks.cli import HomeOpt, app
from jigworks.home import Home


@app.command("mcp")
def mcp(
    url: Annotated[
        str | None,
        typer.Option(
            "--url",
            help="A daemon's TCP API (https://ci.example:8780); the token comes from "
            "JIGWORKS_TOKEN. Default: this machine's daemon, over its Unix socket.",
        ),
    ] = None,
    home: HomeOpt = None,
) -> None:
    """Serve MCP over stdio: run, status, records, attachments, repro and leases as tools.

    Add it to an MCP client as the command ``jigworks mcp``. Needs the ``mcp`` extra.
    """
    try:
        import mcp as _sdk  # noqa: F401
    except ImportError as e:
        typer.echo("jigworks mcp needs the mcp extra: pip install 'jigworks[mcp]'", err=True)
        raise typer.Exit(2) from e
    from jigworks.mcpserver import serve
    from jigworks.sched.client import DaemonClient

    if url:
        token = os.environ.get("JIGWORKS_TOKEN")
        if not token:
            typer.echo("--url needs a token in JIGWORKS_TOKEN (jigworks token create)", err=True)
            raise typer.Exit(2)
        client = DaemonClient(None, url=url, token=token)
    else:
        client = DaemonClient(Home.resolve(home).ensure())
    if not client.alive():
        where = url or "this machine (start it with: jigworks daemon)"
        typer.echo(
            f"jigworks mcp: no daemon answering at {where}; tools will fail until one does",
            err=True,
        )
    serve(client)
