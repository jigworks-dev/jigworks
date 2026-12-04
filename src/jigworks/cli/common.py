"""Helpers shared by CLI commands."""

from __future__ import annotations

from pathlib import Path

import typer

from jigworks.home import Home
from jigworks.station.inventory import Inventory, InventoryError


def resolve_inventory(
    path: Path | None, home: Home | None, plan_root: Path | None, *, with_agents: bool = True
) -> Inventory | None:
    """``--inventory``, else ``config.yaml: inventory``, else ``./lab`` (decision D2); plus the
    stations of agents registered with this home's daemon (``<home>/agents``)."""
    candidate: Path | None = path
    if candidate is None and home is not None and home.config_path.exists():
        cfg = home.config()
        if cfg.inventory:
            candidate = Path(cfg.inventory).expanduser()
    if candidate is None and plan_root is not None and (plan_root / "lab").is_dir():
        candidate = plan_root / "lab"
    agent_files = (
        sorted((home.root / "agents").glob("*--*.yaml"))
        if (with_agents and home is not None)
        else []
    )
    if candidate is None and not agent_files:
        return None
    try:
        inv = Inventory.load(candidate) if candidate is not None else Inventory()
        if agent_files:
            known = {s.qualified_id for s in inv.stations}
            remote = Inventory.load_many(agent_files)
            inv.stations += [s for s in remote.stations if s.qualified_id not in known]
            inv.sources += remote.sources
        return inv
    except InventoryError as e:
        for line in e.errors:
            typer.echo(line, err=True)
        raise typer.Exit(2) from e
