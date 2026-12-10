"""``jigworks check``: validate the plan and print the job graph."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer

from jigworks.cli import HomeOpt, JsonOpt, app
from jigworks.cli.common import resolve_inventory
from jigworks.cli.output import emit_json
from jigworks.home import Home
from jigworks.plan.check import check_plan
from jigworks.plan.compile import CompileError, JobGraph, compile_plan
from jigworks.plan.loader import load_plan


def format_graph(
    graph: JobGraph,
    plan: Any = None,
    inventory: Any = None,
    profiles: dict[str, Any] | None = None,
) -> str:
    """The jobs in order, each with where it runs when ``plan`` is given (decision 0009)."""
    from jigworks import placement

    lines = [f"event {graph.event}: {len(graph.jobs)} jobs"]
    for job in graph.topo_order():
        if job.kind == "build":
            label = f"build  {job.build_id} @ {job.target}"
        else:
            target = job.target or "(resolved at schedule time)"
            label = (
                f"test   {job.test_id}:{job.variant} [{job.variant_kind}/{job.provider}] @ {target}"
            )
        lines.append(f"  {label}")
        if plan is not None:
            f = placement.job_fit(job, plan)
            if f is not None:
                lines.append(f"      {f.explain()}")
            elif inventory is not None:
                fits = placement.lab_fits(job, plan, inventory, profiles or {})
                lines.append(f"      {placement.explain_lab(fits)}")
            else:
                lines.append("      runs on its station's host (no inventory given)")
        for dep in job.depends_on:
            tag = "needs" if dep in job.needs else "after"
            lines.append(f"      {tag} {dep}")
    for note in graph.notes:
        lines.append(f"  note: {note}")
    return "\n".join(lines)


@app.command()
def check(
    path: Annotated[Path, typer.Argument(help="Plan file or directory.")] = Path("."),
    event: Annotated[str | None, typer.Option("--event", "-e", help="Only this event.")] = None,
    inventory: Annotated[
        Path | None, typer.Option("--inventory", "-i", help="Inventory file or directory.")
    ] = None,
    home: HomeOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Validate the plan and print the job graph per event."""
    lp = load_plan(path)
    inv = resolve_inventory(inventory, Home.resolve(home), lp.root) if lp.plan else None
    from jigworks.remote.registry import read_profiles

    profiles = read_profiles(Home.resolve(home).root / "agents")
    check_plan(lp, inv, profiles=profiles)
    if lp.plan is not None and any(b.command is None for b in lp.plan.builds):
        from jigworks.build.systems import SYSTEMS

        for name in sorted({b.system for b in lp.plan.builds if b.command is None}):
            system = SYSTEMS.get(name)
            problem = system.preflight(Path(lp.root).resolve()) if system else None
            if problem:
                code = "no_west_workspace" if name == "zephyr" else f"no_{name.replace('-', '_')}"
                lp.diag("warning", code, problem)
    graphs: list[JobGraph] = []
    if lp.ok and lp.plan is not None:
        names = [event] if event else (list(lp.plan.events) or ["manual"])
        for name in names:
            try:
                graphs.append(compile_plan(lp.plan, name, inv, plan_hash=lp.plan_hash))
            except CompileError as e:
                lp.diag("error", "compile", f"event {name!r}: {e}")
    if json_out:
        emit_json("check", {"diagnostics": lp.diagnostics, "graphs": graphs}, ok=lp.ok)
    else:
        for d in lp.diagnostics:
            typer.echo(str(d), err=True)
        for g in graphs:
            typer.echo(format_graph(g, lp.plan, inv, profiles))
        if lp.ok:
            n_warn = sum(d.severity == "warning" for d in lp.diagnostics)
            typer.echo(f"plan ok ({n_warn} warning{'s' if n_warn != 1 else ''})")
    raise typer.Exit(0 if lp.ok else 1)
