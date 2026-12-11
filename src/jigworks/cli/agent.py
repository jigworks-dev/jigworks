"""``jigworks agent``: serve this host's stations to a coordinator (M5)."""

from __future__ import annotations

import logging
import os
import secrets
import signal
import socket
from pathlib import Path
from typing import Annotated, Any

import typer

from jigworks.cli import HomeOpt, app
from jigworks.cli.common import resolve_inventory
from jigworks.home import Home


@app.command()
def agent(
    coordinator: Annotated[
        str | None,
        typer.Option(
            "--coordinator",
            "-c",
            envvar="JIGWORKS_COORDINATOR",
            help="The daemon's API URL (its api.listen), e.g. http://ci-host:8780.",
        ),
    ] = None,
    inventory: Annotated[
        Path | None, typer.Option("--inventory", "-i", help="This host's inventory.")
    ] = None,
    listen: Annotated[
        str, typer.Option("--listen", help="host:port to serve the agent API on.")
    ] = "0.0.0.0:8790",
    advertise: Annotated[
        str | None,
        typer.Option(
            "--advertise",
            help="URL the coordinator uses to reach this agent (default http://<hostname>:<port>).",
        ),
    ] = None,
    name: Annotated[
        str | None, typer.Option("--name", help="Agent name (default: the host name).")
    ] = None,
    builds: Annotated[
        list[str] | None,
        typer.Option(
            "--builds",
            help="Offer builds of this system to the coordinator (repeatable; e.g. yocto). "
            "They run in this home with its config.yaml's build limits.",
        ),
    ] = None,
    home: HomeOpt = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Serve this host's stations to a coordinator daemon (foreground).

    The coordinator token (scope `agent`) is read from JIGWORKS_AGENT_TOKEN, never the command
    line. Without --coordinator the agent only serves: a coordinator can still use it through an
    inventory file with an `agent:` block (name, url, key: env:NAME).
    """
    import uvicorn

    from jigworks.remote.agent import Agent, create_agent_app

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    h = Home.resolve(home).ensure()
    inv = resolve_inventory(inventory, h, Path.cwd(), with_agents=False)
    offers = sorted(set(builds or []))
    if (inv is None or not inv.stations) and not offers:
        typer.echo(
            "no inventory: pass --inventory (or set `inventory:` in config.yaml), "
            "or offer builds (--builds yocto)",
            err=True,
        )
        raise typer.Exit(2)
    if inv is None:
        from jigworks.station.inventory import Inventory

        inv = Inventory()
    unknown = [s for s in offers if s != "yocto"]
    if unknown:
        typer.echo(f"can't offer builds of {', '.join(unknown)}: only yocto, for now", err=True)
        raise typer.Exit(2)
    host, _, port_s = listen.rpartition(":")
    port = int(port_s)
    agent_name = name or socket.gethostname().split(".")[0]
    url = advertise or f"http://{socket.gethostname()}:{port}"
    jobs = None
    if offers:
        from jigworks.remote.jobs import AgentJobs

        limits = h.config().builds
        jobs = AgentJobs(
            h,
            offers,
            lambda d: a.artifact_path(d),
            cpus=limits.cpus,
            memory=limits.memory,
            accept_licenses=limits.accept_licenses,
        )
    a = Agent(inv, h.root / "agent", h.locks, name=agent_name, key=_key(h), jobs=jobs)
    a.start_expiry()
    token = os.environ.get("JIGWORKS_AGENT_TOKEN")
    if coordinator:
        if not token:
            typer.echo(
                "set JIGWORKS_AGENT_TOKEN to a coordinator token with scope `agent`", err=True
            )
            raise typer.Exit(2)
        a.start_registration(coordinator, token, url)
    server = uvicorn.Server(
        uvicorn.Config(create_agent_app(a), host=host or "0.0.0.0", port=port, log_level="warning")
    )

    def on_signal(signum: int, frame: Any) -> None:
        server.should_exit = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    typer.echo(
        f"jigworks agent {agent_name}: {len(inv.stations)} stations"
        + (f", builds of {', '.join(offers)}" if offers else "")
        + f", serving on {listen} as {url}"
        + (f", registering with {coordinator}" if coordinator else "")
    )
    try:
        server.run()
    finally:
        typer.echo("stopping: tearing down leased stations")
        a.stop()


def _key(h: Home) -> str:
    """The agent's own key, kept across restarts so the coordinator's copy stays valid."""
    path = h.root / "agent" / "key"
    if path.exists():
        return path.read_text().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key)
    return key
