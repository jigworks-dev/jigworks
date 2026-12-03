"""``jigworks lab``: inventory, station state and driver self-checks."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from jigworks.cli import HomeOpt, JsonOpt, app
from jigworks.cli.common import resolve_inventory
from jigworks.cli.output import emit_json
from jigworks.home import Home

lab_app = typer.Typer(help="Inventory, station state and driver self-checks.", no_args_is_help=True)
app.add_typer(lab_app, name="lab")

InvOpt = Annotated[
    Path | None, typer.Option("--inventory", "-i", help="Inventory file or directory.")
]


def _inventory(inventory: Path | None, home: Path | None):
    h = Home.resolve(home)
    inv = resolve_inventory(inventory, h, Path.cwd())
    if inv is None:
        typer.echo(
            "no inventory: pass --inventory, set 'inventory' in config.yaml, or run in a dir with lab/",
            err=True,
        )
        raise typer.Exit(2)
    return h, inv


def station_states(h: Home) -> dict[str, dict]:
    """Current state per station from the index, if one exists."""
    try:
        from jigworks.records.index import Index
    except ImportError:  # pragma: no cover
        return {}
    if not h.has_index():
        return {}
    return Index(h.index_location).station_states()


@lab_app.command("list")
def lab_list(inventory: InvOpt = None, home: HomeOpt = None, json_out: JsonOpt = False) -> None:
    """List stations, their labels and state."""
    h, inv = _inventory(inventory, home)
    states = station_states(h)
    rows = []
    for st in inv.stations:
        state = states.get(st.qualified_id, {})
        rows.append(
            {
                "id": st.qualified_id,
                "host": st.host,
                "state": state.get("state", "ready"),
                "health": state.get("health", 0.0),
                "targets": [d.target for d in st.devices],
                "labels": st.labels,
            }
        )
    if json_out:
        emit_json("lab.list", rows)
        return
    width = max((len(r["id"]) for r in rows), default=10)
    for r in rows:
        labels = " ".join(f"{k}={v}" for k, v in r["labels"].items())
        typer.echo(f"{r['id']:<{width}}  {r['state']:<11}  {', '.join(r['targets'])}  {labels}")


@lab_app.command("show")
def lab_show(
    station: str, inventory: InvOpt = None, home: HomeOpt = None, json_out: JsonOpt = False
) -> None:
    """Show one station: devices, drivers, state and recent events."""
    h, inv = _inventory(inventory, home)
    try:
        st = inv.get(station)
    except KeyError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    state = station_states(h).get(st.qualified_id, {})
    events: list[dict] = []
    if h.has_index():
        from jigworks.records.index import Index

        events = Index(h.index_location).station_events(st.qualified_id, limit=20)
    data = {"station": st.model_dump(), "state": state, "events": events}
    if json_out:
        emit_json("lab.show", data)
        return
    typer.echo(
        f"{st.qualified_id}  host={st.host}  state={state.get('state', 'ready')}  health={state.get('health', 0.0):.2f}"
    )
    typer.echo("  labels: " + " ".join(f"{k}={v}" for k, v in st.labels.items()))
    for d in st.devices:
        typer.echo(f"  device {d.role}: {d.target}  serial={d.serial}")
        for cap in ("flash", "console", "power"):
            cfg = getattr(d, cap)
            if cfg is not None:
                typer.echo(f"    {cap}: {cfg.driver} {cfg.settings}")
    for inst in st.instruments:
        typer.echo(f"  instrument {inst.id}: {inst.kind} via {inst.driver}")
    if st.canary:
        typer.echo(f"  canary: {st.canary.image} expects {st.canary.expect!r}")
    for ev in events:
        typer.echo(f"  {ev['at']}  {ev['kind']:<12} {ev.get('detail') or ''}")


@lab_app.command("check")
def lab_check(
    station: Annotated[str | None, typer.Argument(help="Station id; default all.")] = None,
    canary: Annotated[
        bool,
        typer.Option("--canary/--no-canary", help="Also flash the canary and expect its banner."),
    ] = True,
    inventory: InvOpt = None,
    home: HomeOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Driver self-check per station, then (by default) power-cycle, flash the canary and expect its banner."""
    from jigworks.station.canary import run_canary
    from jigworks.station.drivers.base import DriverError
    from jigworks.station.handle import _power_up_for_console, open_station
    from jigworks.station.lock import StationBusy, StationLock

    h, inv = _inventory(inventory, home)
    h.ensure()
    stations = [inv.get(station)] if station else inv.stations
    results = []
    all_ok = True
    for st in stations:
        res: dict = {"station": st.qualified_id, "checks": [], "canary": None}
        try:
            with StationLock(h.locks, st.qualified_id):
                handle = open_station(st, open_consoles=False)
                try:
                    for node in handle.nodes.values():
                        # A board left off by station teardown has no console port until powered.
                        try:
                            _power_up_for_console(node)
                        except DriverError as e:
                            res["checks"].append(
                                {
                                    "node": node.role,
                                    "capability": "power",
                                    "ok": False,
                                    "message": str(e),
                                }
                            )
                        for cap, ok, msg in node.self_check():
                            res["checks"].append(
                                {"node": node.role, "capability": cap, "ok": ok, "message": msg}
                            )
                    if canary and st.canary:
                        out = run_canary(
                            st,
                            h.work / "lab-check" / st.qualified_id.replace("/", "__"),
                            inventory_root=st.source_dir,
                        )
                        res["canary"] = {
                            "ok": out.ok,
                            "message": out.message,
                            "duration_s": out.duration_s,
                        }
                finally:
                    handle.close()
        except StationBusy as e:
            res["checks"].append(
                {"node": "-", "capability": "lock", "ok": False, "message": str(e)}
            )
        ok = all(c["ok"] for c in res["checks"]) and (res["canary"] is None or res["canary"]["ok"])
        res["ok"] = ok
        all_ok &= ok
        results.append(res)
        if not json_out:
            typer.echo(f"{st.qualified_id}: {'ok' if ok else 'FAILED'}")
            for c in res["checks"]:
                typer.echo(
                    f"  [{'ok' if c['ok'] else '!!'}] {c['node']}.{c['capability']}: {c['message']}"
                )
            if res["canary"]:
                c = res["canary"]
                typer.echo(
                    f"  [{'ok' if c['ok'] else '!!'}] canary: {c['message']} ({c['duration_s']:.1f}s)"
                )
            elif canary and not st.canary:
                typer.echo("  [--] canary: none configured")
    if json_out:
        emit_json("lab.check", results, ok=all_ok)
    raise typer.Exit(0 if all_ok else 1)


@lab_app.command("requalify")
def lab_requalify(
    station: str,
    cycles: Annotated[
        int | None, typer.Option("--cycles", help="Canary cycles that must all pass.")
    ] = None,
    inventory: InvOpt = None,
    home: HomeOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Return a quarantined (or suspect) station to ready after repeated canary cycles pass."""
    from jigworks.records.index import Index
    from jigworks.records.writer import ResultsTree
    from jigworks.sched.client import DaemonClient
    from jigworks.sched.daemon import WriterBusy, WriterLock
    from jigworks.sched.health import HealthKeeper
    from jigworks.sched.stations import StationBook

    h, inv = _inventory(inventory, home)
    h.ensure()
    sid = inv.get(station).qualified_id
    client = DaemonClient(h)
    if client.alive():
        res = client.post(f"/stations/{sid.replace('/', '~')}/requalify", {})
    else:
        try:
            writer = WriterLock(h).acquire("lab requalify")
        except WriterBusy as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(2) from e
        try:
            cfg = h.config()
            index = Index(h.index_location)
            book = StationBook(
                inv,
                h.locks,
                ResultsTree(h.results),
                persist=index.save_station,
                record_event=index.station_event,
                initial=index.station_states(),
            )
            keeper = HealthKeeper(book, inv, h, cfg.health)
            if not book.acquire(
                sid,
                "requalify",
                allow_states={"ready", "suspect", "quarantined", "drained", "leased"},
                lease=False,
            ):
                typer.echo(f"{sid} is busy", err=True)
                raise typer.Exit(2)
            try:
                r = keeper.requalify(sid, cycles)
            finally:
                book.release(sid)
            res = {
                "ok": r.ok,
                "state": book.state(sid),
                "cycles": [{"ok": c.ok, "message": c.message} for c in r.cycles],
            }
        finally:
            writer.release()
    if json_out:
        emit_json("lab.requalify", res, ok=res["ok"])
    else:
        for i, c in enumerate(res.get("cycles", []), 1):
            typer.echo(f"  cycle {i}: {'ok' if c['ok'] else 'FAILED'}  {c['message']}")
        typer.echo(
            f"{sid}: {'requalified, now ' if res['ok'] else 'not requalified, still '}{res.get('state')}"
        )
    raise typer.Exit(0 if res["ok"] else 1)
