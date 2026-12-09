"""``jigworks report``: generate the static HTML report."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from jigworks.cli import HomeOpt, JsonOpt, app
from jigworks.cli.output import emit_json
from jigworks.home import Home


@app.command()
def report(
    out: Annotated[
        Path | None, typer.Option("--out", "-o", help="Output directory (default <home>/report).")
    ] = None,
    rebuild_index: Annotated[
        bool, typer.Option("--rebuild-index", help="Rebuild the index from results/ first.")
    ] = False,
    home: HomeOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Generate the static report: runs, tests, stations, timeline, size trends."""
    from jigworks.records.index import Index
    from jigworks.report.generate import generate

    h = Home.resolve(home).ensure()
    index = Index.rebuild(h.index_location, h.results) if rebuild_index else Index(h.index_location)
    path = generate(h, index, h.config(), out=out.resolve() if out else None)
    if json_out:
        emit_json("report", {"index": str(path)})
    else:
        typer.echo(f"report: {path}")
