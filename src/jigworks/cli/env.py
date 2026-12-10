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
        envs_dir=h.envs,
        sdk_dirs=[h.toolchains],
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
            sdks = sorted({res.sdks[b] for b in builds if b in res.sdks})
            typer.echo(
                f"  builds: {', '.join(builds)}" + (f"; SDK {', '.join(sdks)}" if sdks else "")
            )
        for p in res.problems:
            typer.echo(f"MISMATCH {p}")
    raise typer.Exit(1 if res.problems else 0)


@env_app.command("list")
def list_(home: HomeOpt = None, json_out: JsonOpt = False) -> None:
    """Environments on this machine (the ambient ones and those adopted), then the others this
    home has seen in runs (most recent first)."""
    from jigworks.build import environments as envs
    from jigworks.build.provenance import west_lock, west_workspace
    from jigworks.build.systems import idf_path

    h = Home.resolve(home).ensure()
    here: list[envs.Ambient] = []
    ws = west_workspace(Path.cwd())
    if ws is not None:
        amb = envs.zephyr_ambient(ws, west_lock(ws))
        here += [amb] if amb else []
    idf = idf_path()
    if idf is not None:
        here.append(envs.idf_ambient(idf))
    for e in envs.adopted(h.envs):
        p = Path(e["path"])
        if p.resolve() in {a.path.resolve() for a in here}:
            continue
        inst = envs.instance(e["kind"], p) if p.exists() else None
        if inst is None:
            typer.echo(f"{'-' * 16}  {e['kind']:<8} {'missing or unreadable':<44} adopted {p}")
            continue
        here.append(inst)
    from jigworks.build import instances

    for kind, path in instances.built(h.envs):
        inst = envs.instance(kind, path, source="built")
        if inst is not None:
            here.append(inst)
    keys = {a.key for a in here}
    seen = [e for e in envs.known(h.envs / "locks") if e.key not in keys]
    if json_out:
        emit_json(
            "env.list",
            {
                "here": [a.record().model_dump(exclude={"lock"}) for a in here],
                "seen": [e.model_dump(exclude={"lock"}) for e in seen],
            },
        )
        return
    import time as _time

    for a in here:
        r = a.record()
        extra = ""
        if r.source == "built":
            days = (_time.time() - instances.last_used(a.path)) / 86400
            extra = f"  (used {days:.0f} days ago)"
        typer.echo(f"{r.key}  {r.kind:<8} {envs.summary(r):<44} {r.source} {r.path}{extra}")
    if seen:
        typer.echo("seen in runs, not here:")
        for e in seen:
            typer.echo(f"{e.key}  {e.kind:<8} {envs.summary(e):<44} {e.source} {e.path or ''}")
    if not here and not seen:
        typer.echo("no environments: set ZEPHYR_BASE or IDF_PATH, or jigworks env adopt <path>")


@env_app.command("adopt")
def adopt(
    path: Annotated[Path, typer.Argument(help="A west workspace or an ESP-IDF checkout.")],
    home: HomeOpt = None,
) -> None:
    """Let runs use this environment when a plan names it. Jigworks never changes or deletes
    an adopted environment; its key is read again on each use."""
    from jigworks.build import environments as envs

    h = Home.resolve(home).ensure()
    try:
        inst = envs.adopt(h.envs, path)
    except ValueError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    rec = inst.record()
    envs.remember(h.envs / "locks", rec)
    typer.echo(f"adopted {rec.kind} {rec.key}  {envs.summary(rec)}  {inst.path}")


@env_app.command("forget")
def forget(
    what: Annotated[str, typer.Argument(help="An adopted environment's path or key.")],
    home: HomeOpt = None,
) -> None:
    """Stop using an adopted environment (its files stay)."""
    from jigworks.build import environments as envs

    h = Home.resolve(home).ensure()
    gone = envs.forget(h.envs, what)
    if not gone:
        typer.echo(f"no adopted environment {what!r}", err=True)
        raise typer.Exit(2)
    for p in gone:
        typer.echo(f"forgot {p}")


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
        found = [e for e in prov.environments.values() if not kind or e.kind == kind]
        if not found:
            what_ = f"a {kind} environment" if kind else "an environment"
            raise ValueError(f"run {ref} recorded no {what_} (a run from before 0.9?)")
        if len(found) > 1:
            keys = ", ".join(e.key for e in found)
            raise ValueError(f"run {ref} used {keys}: give a key instead")
        return found[0]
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


@env_app.command("prune")
def prune(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", "-n", help="Only say what would be deleted.")
    ] = False,
    days: Annotated[
        float | None,
        typer.Option("--days", help="Unused for this long (default: environments.keep_days)."),
    ] = None,
    home: HomeOpt = None,
) -> None:
    """Delete environments (and SDKs) Jigworks built that haven't been used for a while, except
    those a release run built against. Adopted and ambient ones are never touched."""
    from jigworks.build import instances
    from jigworks.sched.engine import Engine

    h = Home.resolve(home).ensure()
    cfg = h.config()
    engine = Engine(h, cfg)
    removals = instances.prune_plan(
        h.envs,
        h.toolchains,
        keep_days=cfg.environments.keep_days if days is None else days,
        protected=engine._protected_environments(),
        in_use=set(),
    )
    if not removals:
        typer.echo("nothing to delete")
        return
    total = sum(r.size for r in removals) / 1e9
    for r in removals:
        typer.echo(
            f"{'would delete' if dry_run else 'deleting'} {r.path} ({r.size / 1e9:.1f} GB, {r.why})"
        )
    if not dry_run:
        instances.remove(removals)
    typer.echo(f"{'would free' if dry_run else 'freed'} {total:.1f} GB")
