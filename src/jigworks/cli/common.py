"""Helpers shared by CLI commands."""

from __future__ import annotations

from pathlib import Path

import typer

from jigworks.home import Home
from jigworks.station.inventory import Inventory, InventoryError


def resolve_inventory(
    path: Path | None, home: Home | None, plan_root: Path | None
) -> Inventory | None:
    """``--inventory``, else ``config.yaml: inventory``, else ``./lab`` (decision D2)."""
    candidate: Path | None = path
    if candidate is None and home is not None and home.config_path.exists():
        cfg = home.config()
        if cfg.inventory:
            candidate = Path(cfg.inventory).expanduser()
    if candidate is None and plan_root is not None and (plan_root / "lab").is_dir():
        candidate = plan_root / "lab"
    if candidate is None:
        return None
    try:
        return Inventory.load(candidate)
    except InventoryError as e:
        for line in e.errors:
            typer.echo(line, err=True)
        raise typer.Exit(2) from e
