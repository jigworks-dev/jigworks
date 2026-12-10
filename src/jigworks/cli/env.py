"""``jigworks env``: the environments builds use (decision 0010)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from jigworks.cli import HomeOpt, JsonOpt, app
from jigworks.cli.output import emit_json
from jigworks.home import Home

env_app = typer.Typer(
    help="Environments: the Zephyr or ESP-IDF a build resolves to, by key (decision 0010).",
    no_args_is_help=True,
)
app.add_typer(env_app, name="env")


@env_app.command("show")
def show(
    project: Annotated[Path, typer.Argument(help="Project directory (with jigworks.yaml).")] = Path(
        "."
    ),
    home: HomeOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Resolve what the project's builds would use on this machine, and check it against the
    plan's zephyr: / esp-idf:. Exit code 1 when the plan asks for something else."""
    from jigworks.build import environments as envs
    from jigworks.build.provenance import west_lock, west_workspace
    from jigworks.build.systems import idf_path
    from jigworks.plan.loader import load_plan

    lp = load_plan(project)
    if lp.plan is None:
        for d in lp.diagnostics:
            typer.echo(f"{d.code}: {d.message}", err=True)
        raise typer.Exit(2)
    h = Home.resolve(home).ensure()
    ws = west_workspace(lp.root)
    res = envs.resolve(
        lp.plan,
        [b for b in lp.plan.builds],
        lp.root,
        zephyr_workspace=ws,
        west_freeze=west_lock(ws) if ws is not None else None,
        idf_root=idf_path(),
        ref_cache=h.envs / "tags.json",
    )
    for env in res.environments.values():
        envs.remember(h.envs / "locks", env)
    if json_out:
        emit_json(
            "env.show",
            {
                "environments": {k: e.model_dump() for k, e in res.environments.items()},
                "builds": res.by_build,
                "problems": res.problems,
            },
        )
    else:
        if not res.environments and not res.problems and not res.unfound:
            typer.echo("no Zephyr or ESP-IDF builds in this plan")
        where = {
            "zephyr": "no west workspace (set ZEPHYR_BASE)",
            "esp-idf": "no ESP-IDF (set IDF_PATH)",
        }
        for kind, builds in res.unfound.items():
            typer.echo(
                f"{kind}: {where.get(kind, 'not found')}; builds: {', '.join(sorted(builds))}"
            )
        for env in res.environments.values():
            wanted = f"; the plan names {env.wanted}" if env.wanted else "; the plan names none"
            typer.echo(f"{env.kind} {env.key}  {envs.summary(env)}")
            typer.echo(f"  {env.source} at {env.path}{wanted}")
            builds = sorted(b for b, k in res.by_build.items() if k == env.key)
            typer.echo(f"  builds: {', '.join(builds)}")
        for p in res.problems:
            typer.echo(f"MISMATCH {p}")
    raise typer.Exit(1 if res.problems else 0)


@env_app.command("list")
def list_(home: HomeOpt = None, json_out: JsonOpt = False) -> None:
    """Environments this home has seen (most recently first)."""
    from jigworks.build import environments as envs

    h = Home.resolve(home).ensure()
    found = envs.known(h.envs / "locks")
    if json_out:
        emit_json("env.list", [e.model_dump(exclude={"lock"}) for e in found])
        return
    if not found:
        typer.echo("no environments yet: a run or `jigworks env show` records them")
    for e in found:
        typer.echo(f"{e.key}  {e.kind:<8} {envs.summary(e):<44} {e.source} {e.path or ''}")


def _lookup(h: Home, what: str):  # type: ignore[no-untyped-def]
    """An environment by key (or a unique prefix), or a run's (``r_...``; with ``:kind``
    when the run used more than one)."""
    from jigworks.build import environments as envs
    from jigworks.records.writer import ResultsTree
    from jigworks.sched.repro import read_provenance

    ref, _, kind = what.partition(":")
    if ref.startswith("r_"):
        prov = read_provenance(ResultsTree(h.results), ref)
        if prov is None:
            raise ValueError(f"no provenance for run {ref}")
        if not prov.environments:
            raise ValueError(f"run {ref} recorded no environment (a run from before 0.9?)")
        if kind:
            if kind not in prov.environments:
                raise ValueError(f"run {ref} has no {kind} environment")
            return prov.environments[kind]
        if len(prov.environments) > 1:
            raise ValueError(
                f"run {ref} used {', '.join(prov.environments)}: say which, e.g. {ref}:zephyr"
            )
        return next(iter(prov.environments.values()))
    matches = envs.find(h.envs / "locks", ref)
    if not matches:
        raise ValueError(f"no environment {ref!r} (see `jigworks env list`)")
    if len(matches) > 1:
        raise ValueError(f"{ref!r} matches {len(matches)} environments; give more of the key")
    return matches[0]


@env_app.command("diff")
def diff_(
    a: Annotated[str, typer.Argument(help="An environment key (or prefix), or a run id.")],
    b: Annotated[str, typer.Argument(help="Another one.")],
    home: HomeOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """What changed between two environments: version, SDK, requirements, projects.
    Exit code 0 when they're the same, 1 when they differ."""
    from jigworks.build import environments as envs

    h = Home.resolve(home).ensure()
    try:
        ea, eb = _lookup(h, a), _lookup(h, b)
    except ValueError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    lines = [] if ea.key == eb.key else envs.diff(ea, eb)
    if json_out:
        emit_json(
            "env.diff", {"a": ea.key, "b": eb.key, "same": ea.key == eb.key, "changes": lines}
        )
    else:
        typer.echo(f"{ea.key} {envs.summary(ea)}")
        typer.echo(f"{eb.key} {envs.summary(eb)}")
        if ea.key == eb.key:
            typer.echo("same environment")
        for line in lines:
            typer.echo(f"  {line}")
    raise typer.Exit(0 if ea.key == eb.key else 1)
