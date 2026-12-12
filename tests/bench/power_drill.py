"""Unplug drill by power cut (success criterion 3), automated for stations with uhubctl power.

Each repetition starts a hardware run, waits until the test is past boot and into its main
phase, then cuts the power of whichever station the job landed on, as if its cable had been
pulled. It then checks what criterion 3 asks:

* the attempt is ``broken`` with a station-kind diagnosis (never ``failed``),
* the job is re-queued: a second attempt runs, on a sibling station when one matches,
* the station goes ``suspect`` (or ``quarantined``),
* station teardown left the port powered off.

Before each repetition the drill requalifies any station of the target that isn't ``ready``,
as an operator would after replugging: repeated cuts trip the health threshold (quarantine)
by design, and without it later repetitions would have no station, or no sibling, to use.

Usage (on the bench host, venv active, ZEPHYR_BASE set)::

    python tests/bench/power_drill.py --plan examples/zephyr-hil-demo --inventory ~/bench/lab \\
        --target nrf52840dk/nrf52840 --repeat 10 -- --test stability

The test must stay in its main phase for a few seconds (``uhubctl`` takes ~2 s to cut a port):
the example's ``stability`` test pings for ~20 s. A smoke test is over in a few hundred ms
after boot, so the cut would land in teardown and prove nothing; the drill reports that as
``cut after the attempt finished``.

Through a remote agent (M5): run it on the coordinator while ``jigworks daemon`` runs, without
``--inventory`` (the stations come from the agents registered with the daemon). The run goes
through the daemon, and the power is cut on the agent's host over SSH (``uhubctl``; ``--ssh``
names the host when the agent's URL doesn't), since the test holds the agent's lease::

    python tests/bench/power_drill.py --plan examples/zephyr-hil-demo \\
        --target nrf52840dk/nrf52840 --repeat 10 -- --test stability

A Linux board (decision 0012) is cut at a point of its write or boot instead, by a line on its
console: ``--after-console`` (a regex), its ``--nth`` match, then ``--delay`` seconds. On the
FRDM-IMX93 (the recovery driver: U-Boot, the recovery Linux, the write, a power cycle, U-Boot
again, the test image)::

    # mid-write: the write starts ~1 s after the recovery Linux is ready and takes ~11 s
    python tests/bench/power_drill.py --plan examples/yocto-qemu \\
        --target imx93-11x11-lpddr4x-frdm --after-console JW-RECOVERY-READY --delay 4 \\
        --repeat 3 -- --test ptest-frdm
    # mid-boot: the test image's kernel, after the second U-Boot
    python tests/bench/power_drill.py --plan examples/yocto-qemu \\
        --target imx93-11x11-lpddr4x-frdm --after-console "Starting kernel" --nth 2 \\
        --delay 3 --repeat 3 -- --test ptest-frdm

A target with one station (as the FRDM) has no sibling for the retry: that check is left out.

The power stays off for ``--off`` seconds; after that the board is powered again (the health
keeper's canary will also power it to check it). A real cable pull can't be undone by the lab,
so pair this with a few manual pulls (tests/bench/unplug_drill.md).
"""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from jigworks.home import Home
from jigworks.records.index import Index
from jigworks.records.writer import ResultsTree
from jigworks.station.drivers import make_power
from jigworks.station.drivers.base import ActionLog
from jigworks.station.inventory import Inventory, Station

POLL_S = 0.2
JIGWORKS = shutil.which("jigworks") or str(Path(sys.executable).with_name("jigworks"))


def through_daemon(home: Home) -> bool:
    from jigworks.sched.client import DaemonClient

    return DaemonClient(home).alive()


def jigworks(args: argparse.Namespace, *argv: str) -> list[str]:
    """A ``jigworks`` command line for the drill's home and inventory."""
    cmd = [JIGWORKS, *argv]
    if getattr(args, "inventory", None):
        cmd += ["-i", str(args.inventory)]
    if getattr(args, "home", None):
        cmd += ["--home", str(args.home)]
    return cmd


def load_inventory(path: str | Path | None, home: Home) -> Inventory:
    """``--inventory``, plus the stations of agents registered with this home's daemon."""
    from jigworks.cli.common import resolve_inventory

    inv = resolve_inventory(Path(path).expanduser() if path else None, home, None)
    if inv is None:
        raise SystemExit("no stations: pass --inventory, or start the agents and the daemon")
    return inv


def set_power(st: Station, on: bool, ssh: str | None = None) -> None:
    """Switch a station's hub port as a pulled cable would: here for a local station; for a
    remote one, on its agent's host over SSH (the test holds the agent's lease, so the agent
    won't take the request, and a real pull doesn't ask the agent either)."""
    dev = st.device()
    if dev.power is None:
        raise SystemExit(f"{st.qualified_id} has no power control to cut")
    if st.agent is None:
        power = make_power(dev.power, dev, ActionLog())
        power.on() if on else power.off()
        return
    s = dev.power.settings
    if dev.power.driver != "uhubctl":
        raise SystemExit(
            f"{st.qualified_id}: cutting {dev.power.driver} power remotely isn't supported"
        )
    host = ssh or urlparse(st.agent.url).hostname or ""
    cmd = (
        f"PATH=$PATH:/usr/sbin uhubctl -l {shlex.quote(str(s['hub']))} -p {int(s['port'])} "
        f"-a {'on' if on else 'off'}"
    )
    subprocess.run(["ssh", host, cmd], check=True, capture_output=True, timeout=60)


def newest_run(results: Path, after: float) -> Path | None:
    runs = [p for p in (results / "runs").glob("r_*") if p.stat().st_mtime >= after]
    return max(runs, key=lambda p: p.stat().st_mtime) if runs else None


def find_hw_attempt(run_dir: Path, target: str) -> tuple[Path, str] | None:
    """(attempt dir, station id) of attempt 1 of the hardware job for ``target``, once started."""
    for spec_path in run_dir.glob("jobs/*/attempts/1/attempt-spec.json"):
        spec = json.loads(spec_path.read_text())
        if (
            spec.get("provider") == "lab"
            and spec.get("station_id")
            and (spec.get("target") or "").startswith(target)
        ):
            return spec_path.parent, spec["station_id"]
    return None


def in_main_phase(attempt: Path, expects: int) -> bool:
    """True once the test has had ``expects`` successful console expects (boot, ready, ...)."""
    log = attempt / "attachments" / "driver-actions.log"
    if not log.exists():
        return False
    return sum(1 for line in log.read_text().splitlines() if ".expect ok" in line) >= expects


def console_matched(attempt: Path, pattern: str, nth: int) -> bool:
    """True once the attempt's console log has ``nth`` matches of ``pattern``."""
    import re

    logs = list((attempt / "attachments").glob("console-*.log"))
    text = "".join(p.read_text(errors="replace") for p in logs if p.exists())
    return len(re.findall(pattern, text)) >= nth


def target_stations(inventory: Inventory, target: str) -> list[str]:
    return [
        st.qualified_id
        for st in inventory.stations
        if any((d.target or "").startswith(target) for d in st.devices)
    ]


def requalify_not_ready(args: argparse.Namespace, home: Home, inventory: Inventory) -> list[str]:
    """Like an operator replugging a board after a pull: requalify any station of the target
    that the previous cut left suspect or quarantined (the health keeper quarantines a station
    after ~3 station-caused breaks in a short window, which a drill reaches by design)."""
    states = Index(home.index_location).station_states() if home.has_index() else {}
    done = []
    for sid in target_stations(inventory, args.target):
        if states.get(sid, {}).get("state", "ready") != "ready":
            cmd = jigworks(args, "lab", "requalify", sid)
            ok = subprocess.run(cmd, capture_output=True, text=True).returncode == 0
            done.append(f"{sid}:{'ok' if ok else 'FAILED'}")
    return done


def start_run(args: argparse.Namespace) -> tuple[subprocess.Popen, list[str], float]:
    """Start ``jigworks run`` for the target's hardware job; its JSON output is collected."""
    t0 = time.time()
    cmd = jigworks(
        args, "run", args.plan, "--only", "hardware", "--target", args.target, "--json", *args.extra
    )
    if not through_daemon(Home.resolve(getattr(args, "home", None))):
        cmd.append("--local")  # a daemon, when one runs, owns the home: submit to it
    # stderr goes to a file so an early exit (e.g. another Jigworks process holds the writer
    # lock) can be reported instead of looking like a run that never got going.
    err = tempfile.TemporaryFile(mode="w+")  # noqa: SIM115 - lives as long as the run
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, text=True)
    proc.stderr_file = err  # type: ignore[attr-defined]
    out_text: list[str] = []
    threading.Thread(
        target=lambda: out_text.append(proc.stdout.read() if proc.stdout else ""), daemon=True
    ).start()
    return proc, out_text, t0


def run_stderr(proc: subprocess.Popen) -> str:
    f = getattr(proc, "stderr_file", None)
    if f is None:
        return ""
    f.seek(0)
    return f.read().strip()


def wait_for_main_phase(
    args: argparse.Namespace, home: Home, proc: subprocess.Popen, t0: float
) -> tuple[Path, str] | None:
    """(attempt dir, station id) once attempt 1 of the hardware job is in its main phase."""
    deadline = time.time() + args.wait
    while time.time() < deadline and proc.poll() is None:
        run_dir = newest_run(home.results, t0)
        found = find_hw_attempt(run_dir, args.target) if run_dir else None
        if found and (
            console_matched(found[0], args.after_console, args.nth)
            if args.after_console
            else in_main_phase(found[0], args.after_expects)
        ):
            if args.delay:
                time.sleep(args.delay)
            return found
        time.sleep(POLL_S)
    return None


def evaluate(
    args: argparse.Namespace,
    home: Home,
    proc: subprocess.Popen,
    out_text: list[str],
    out: dict,
) -> dict:
    """Wait for the run to end, then check what criterion 3 asks of the interrupted attempt."""
    proc.wait(timeout=args.wait)
    for _ in range(50):  # the reader thread appends stdout once the process has exited
        if out_text:
            break
        time.sleep(0.2)
    if out["cut"] is None:
        why = "never reached the main phases (or no lab job ran)"
        if proc.returncode not in (0, 1):  # 0/1: the run itself passed/failed
            why = f"jigworks run exited with {proc.returncode}: {run_stderr(proc)[-300:]}"
        return {**out, "ok": False, "why": why}
    if out.get("finished_before_cut"):
        return {**out, "ok": False, "why": "cut after the attempt finished (test too short?)"}

    run = json.loads("".join(out_text))["data"]
    job = next(
        j
        for j in run["jobs"]
        if j["kind"] == "test" and (j.get("target") or "").startswith(args.target)
    )
    tree = ResultsTree(home.results)
    first = tree.read_record(Path(out["attempt"]) / "record.json")
    station_diag = [d.code for d in first.diagnoses if d.kind == "station"]
    events = Index(home.index_location).station_events(out["station"], limit=50)
    went_bad = any(
        ("->suspect" in e["kind"] or "->quarantined" in e["kind"])
        for e in events
        if e["at"] >= time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(out["cut"] - 1))
    )
    retries = [tree.read_record(p) for p in Path(out["attempt"]).parent.glob("*/record.json")]
    teardown = Path(out["attempt"]) / "attachments" / "station-teardown.log"
    port_off = teardown.exists() and ".off ok" in teardown.read_text()
    checks = {
        "broken_not_failed": first.status == "broken",
        "station_diagnosis": bool(station_diag),
        "requeued": job["attempts"] >= 2,
        # a retry ran elsewhere (it may itself break and a later one land back here)
        "sibling": any(
            r.attempt >= 2 and r.station_id not in (None, out["station"]) for r in retries
        ),
        # a one-station target (the FRDM) can only retry where it broke
        **({} if out.get("siblings", 2) > 1 else {"sibling": True}),
        "station_suspect_or_quarantined": went_bad,
        "port_powered_off": port_off,
    }
    # Every bench board type has two stations, and the drill requalifies both before each cut,
    # so the retry must land on the sibling.
    return {
        **out,
        "run_id": run["run_id"],
        "outcome": run["outcome"],
        "first_status": first.status,
        "job_status": job["status"],
        "final_station": job.get("station_id"),
        "diagnoses": station_diag,
        "checks": checks,
        "ok": all(checks.values()),
    }


def drill_once(args: argparse.Namespace, home: Home, inventory: Inventory) -> dict:
    proc, out_text, t0 = start_run(args)
    out: dict = {"cut": None, "station": None}
    found = wait_for_main_phase(args, home, proc, t0)
    if found:
        attempt, sid = found
        out["finished_before_cut"] = (attempt / "record.json").exists()
        st = inventory.get(sid)
        set_power(st, False, args.ssh)
        out.update(
            cut=time.time(),
            station=sid,
            attempt=str(attempt),
            siblings=len(target_stations(inventory, args.target)),
        )
        time.sleep(args.off)
        set_power(st, True, args.ssh)
    return evaluate(args, home, proc, out_text, out)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--plan", required=True)
    ap.add_argument("--inventory", help="default: the agents registered with the daemon")
    ap.add_argument("--target", required=True, help="board target whose hardware job to cut")
    ap.add_argument("--ssh", help="host to cut remote power on (default: the agent's host)")
    ap.add_argument("--repeat", type=int, default=10)
    ap.add_argument("--off", type=float, default=10.0, help="seconds the power stays off")
    ap.add_argument("--wait", type=float, default=1200.0, help="seconds to wait for a run")
    ap.add_argument(
        "--after-expects",
        type=int,
        default=4,
        help="cut once this many console expects succeeded (stability: boot, ready, prompt, pong)",
    )
    ap.add_argument(
        "--after-console",
        help="cut once the attempt's console shows this regex (a Linux board's write or boot)",
    )
    ap.add_argument("--nth", type=int, default=1, help="... its nth match (default 1)")
    ap.add_argument("--delay", type=float, default=0.0, help="seconds after the trigger")
    ap.add_argument("--home", type=Path, default=None)
    ap.add_argument("extra", nargs="*", help="extra jigworks run arguments (after --)")
    args = ap.parse_args()
    home = Home.resolve(args.home)
    inventory = load_inventory(args.inventory, home)
    results = []
    for i in range(1, args.repeat + 1):
        requalified = requalify_not_ready(args, home, inventory)
        r = drill_once(args, home, inventory)
        r["requalified_before"] = requalified
        results.append(r)
        failed = [k for k, v in r.get("checks", {}).items() if not v]
        print(
            f"drill {i}/{args.repeat}: {'PASS' if r['ok'] else 'FAIL'}  cut {r.get('station')}  "
            f"-> {r.get('job_status')} on {r.get('final_station')}  diag={r.get('diagnoses')}  "
            f"{'missing: ' + ', '.join(failed) if failed else ''}{r.get('why', '')}"
            f"{'  (requalified ' + ', '.join(requalified) + ')' if requalified else ''}",
            flush=True,
        )
    passed = sum(r["ok"] for r in results)
    print(f"DRILL {args.target}: {passed}/{len(results)} passed")
    out = Path(f"drill-{args.target.split('/')[0]}-{time.strftime('%Y%m%d-%H%M')}.json")
    out.write_text(json.dumps(results, indent=2, default=str))
    print(f"details: {out.resolve()}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
