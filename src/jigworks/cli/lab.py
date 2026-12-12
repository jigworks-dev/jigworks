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

CANARY_WAIT_S = 900.0  # daemon calls that run canaries: a few minutes through an agent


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
    wiring: Annotated[
        bool,
        typer.Option(
            "--wiring/--no-wiring",
            help="Switch each board's power off and on to prove it's wired to that switch.",
        ),
    ] = True,
    inventory: InvOpt = None,
    home: HomeOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Driver self-check per station, then (by default) power-cycle, flash the canary and expect its banner."""
    from jigworks.station.canary import run_canary
    from jigworks.station.drivers.base import DriverError
    from jigworks.station.handle import _power_up_for_console, check_power_wiring, open_station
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
                        if wiring:
                            try:
                                wired = check_power_wiring(node)
                            except DriverError as e:
                                wired = (False, str(e))
                            if wired is not None:
                                res["checks"].append(
                                    {
                                        "node": node.role,
                                        "capability": "wiring",
                                        "ok": wired[0],
                                        "message": wired[1],
                                    }
                                )
                finally:
                    # before the canary: a remote station's handle holds a lease, and the
                    # agent runs the canary under its own (it would find the station locked)
                    handle.close()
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
        # 3 canary cycles; through an agent each is ~20 s (hub power cycle, upload, flash)
        res = client.post(f"/stations/{sid.replace('/', '~')}/requalify", {}, timeout=CANARY_WAIT_S)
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


def _offline_book(h: Home, inv):
    """A station book over the index, for commands run while no daemon is up."""
    from jigworks.records.index import Index
    from jigworks.records.writer import ResultsTree
    from jigworks.sched.stations import StationBook

    index = Index(h.index_location)
    cfg = h.config()
    book = StationBook(
        inv,
        h.locks,
        ResultsTree(h.results),
        ewma_alpha=cfg.health.ewma_alpha,
        quarantine_threshold=cfg.health.quarantine_threshold,
        quarantine_min_jobs=cfg.health.quarantine_min_jobs,
        persist=index.save_station,
        record_event=index.station_event,
        initial=index.station_states(),
    )
    return index, book, cfg


def _writer(h: Home, who: str):
    from jigworks.sched.daemon import WriterBusy, WriterLock

    try:
        return WriterLock(h).acquire(who)
    except WriterBusy as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e


@lab_app.command("drain")
def lab_drain(
    station: str,
    reason: Annotated[str, typer.Option("--reason", "-r", help="Why; kept in its history.")] = "",
    inventory: InvOpt = None,
    home: HomeOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Take a station out of scheduling (a busy one finishes its job first)."""
    import getpass

    from jigworks.sched.client import DaemonClient

    h, inv = _inventory(inventory, home)
    h.ensure()
    sid = inv.get(station).qualified_id
    by = getpass.getuser()
    client = DaemonClient(h)
    if client.alive():
        res = client.post(f"/stations/{sid.replace('/', '~')}/drain", {"reason": reason, "by": by})
    else:
        writer = _writer(h, "lab drain")
        try:
            _, book, _ = _offline_book(h, inv)
            state = book.drain(sid, f"drained by {by}" + (f": {reason}" if reason else ""))
            res = {"station": sid, "state": state, "pending": False}
        finally:
            writer.release()
    if json_out:
        emit_json("lab.drain", res)
        return
    if res.get("pending"):
        typer.echo(f"{sid}: busy; drains when its current job or lease ends")
    else:
        typer.echo(f"{sid}: {res['state']}")


@lab_app.command("undrain")
def lab_undrain(
    station: str, inventory: InvOpt = None, home: HomeOpt = None, json_out: JsonOpt = False
) -> None:
    """Return a drained station to scheduling."""
    import getpass

    from jigworks.sched.client import DaemonClient, DaemonError

    h, inv = _inventory(inventory, home)
    h.ensure()
    sid = inv.get(station).qualified_id
    by = getpass.getuser()
    client = DaemonClient(h)
    try:
        if client.alive():
            res = client.post(
                f"/stations/{sid.replace('/', '~')}/undrain", {"by": by}, timeout=CANARY_WAIT_S
            )
        else:
            writer = _writer(h, "lab undrain")
            try:
                _, book, _ = _offline_book(h, inv)
                if book.state(sid) != "drained":
                    raise DaemonError(f"{sid} is {book.state(sid)}, not drained")
                res = {"station": sid, "state": book.undrain(sid, f"returned by {by}")}
            finally:
                writer.release()
    except DaemonError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from e
    if json_out:
        emit_json("lab.undrain", res)
        return
    typer.echo(f"{sid}: {res['state']}")


LEASE_BANNER = """\
Station {sid} is yours until {until} (lease {lid}).
  station      the station handle; station.dut, station.node("role")
  dut          the dut node: dut.power.cycle(), dut.console.expect("..."), dut.reset()
  flash(path)  flash a .hex/.bin/.elf on the dut (guardrails apply)
Exit (Ctrl-D) to give it back; it's reflashed with its canary before the next job."""


@lab_app.command("lease")
def lab_lease(
    selector: Annotated[str, typer.Argument(help="Station id, or labels: board=nrf52840dk")],
    duration: Annotated[str, typer.Option("--for", help="How long, e.g. 30m, 2h.")] = "30m",
    command: Annotated[
        str | None, typer.Option("--command", "-c", help="Run this Python instead of a shell.")
    ] = None,
    inventory: InvOpt = None,
    home: HomeOpt = None,
) -> None:
    """Lease a station and drop into a Python shell with its handle."""
    import getpass
    import threading
    import time

    from jigworks.sched.client import DaemonClient, DaemonError
    from jigworks.sched.operator import OperatorError, give_back, take
    from jigworks.util.timefmt import parse_duration

    h, inv = _inventory(inventory, home)
    h.ensure()
    seconds = parse_duration(duration)
    by = getpass.getuser()
    client = DaemonClient(h)
    stop = threading.Event()
    lost = threading.Event()

    if client.alive():
        try:
            res = client.post(  # may run an idle canary first
                "/leases",
                {"selector": selector, "seconds": seconds, "by": by},
                timeout=CANARY_WAIT_S,
            )
        except DaemonError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(1) from e
        lid, sid = res["lease_id"], res["station"]

        def beat() -> None:
            while not stop.wait(15):
                try:
                    client.post(f"/leases/{lid}/heartbeat", {})
                except DaemonError:
                    lost.set()
                    typer.echo(f"\nlease {lid} ended (out of time or revoked)", err=True)
                    return

        def end() -> str:
            try:
                # teardown, and the canary reflash for stations that have one
                return client.post(f"/leases/{lid}/end", {}, timeout=CANARY_WAIT_S).get(
                    "state", "?"
                )
            except DaemonError as e:
                return f"? ({e})"

        writer = None
    else:
        writer = _writer(h, "lab lease")
        try:
            _, book, cfg = _offline_book(h, inv)
            taken = take(book, inv, selector, f"lease:{by}")
        except OperatorError as e:
            writer.release()
            typer.echo(str(e), err=True)
            raise typer.Exit(1) from e
        lid, sid = "local", taken.sid
        deadline = time.monotonic() + seconds

        def beat() -> None:
            while not stop.wait(1):
                if time.monotonic() > deadline:
                    lost.set()
                    typer.echo(
                        "\nlease time is up; exit the shell to give the station back", err=True
                    )
                    return

        def end() -> str:
            from jigworks.sched.health import HealthKeeper

            keeper = HealthKeeper(book, inv, h, cfg.health)
            return give_back(
                book,
                keeper,
                taken.station,
                reflash=cfg.health.reflash_after_job,
                why="ended by the holder",
            )

    threading.Thread(target=beat, daemon=True).start()
    failed = False
    try:
        _lease_shell(h, inv.get(sid), lid, sid, seconds, command)
    except Exception as e:  # -c code, or the station wouldn't open: still give it back
        typer.echo(f"error: {type(e).__name__}: {e}", err=True)
        failed = True
    finally:
        stop.set()
        state = end()
        if writer is not None:
            writer.release()
    typer.echo(f"{sid}: lease ended, now {state}")
    if failed or (lost.is_set() and command is not None):
        raise typer.Exit(1)


def _lease_shell(h: Home, station, lid: str, sid: str, seconds: float, command) -> None:
    import code
    from datetime import datetime, timedelta

    from jigworks.station.drivers.base import FlashImage
    from jigworks.station.handle import open_station

    attachments = h.work / "leases" / lid
    attachments.mkdir(parents=True, exist_ok=True)
    handle = open_station(station, attachments=attachments)
    try:
        try:
            dut = handle.dut
        except KeyError:
            dut = None

        def flash(path: str) -> None:
            if dut is None:
                raise RuntimeError("this station has no dut node; use station.node(role)")
            dut.flash(FlashImage.from_file(Path(path).expanduser()))

        ns = {"station": handle, "dut": dut, "flash": flash, "FlashImage": FlashImage}
        if command is not None:
            exec(compile(command, "<lab lease -c>", "exec"), ns)
            return
        until = (datetime.now() + timedelta(seconds=seconds)).strftime("%H:%M")
        code.interact(
            banner=LEASE_BANNER.format(sid=sid, until=until, lid=lid), local=ns, exitmsg=""
        )
    finally:
        handle.close()
