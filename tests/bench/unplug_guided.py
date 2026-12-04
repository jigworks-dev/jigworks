"""Guided unplug drill: real cable pulls, with the script telling you what to do and when.

Run it on the bench host in a terminal you can watch while standing at the hub::

    python tests/bench/unplug_guided.py --plan examples/zephyr-hil-demo --inventory ~/bench/lab

For each pull it starts a hardware run of the ``hold`` test (~3 min of pings), waits until the
test is running, then beeps, says "pull now" aloud (macOS) and tells you which board to unplug (by the label printed on the hub). It notices the pull,
tells you when to plug back in, checks what success criterion 3 asks, explains each result, and
requalifies the board. Default: 3 pulls per board type.

Hub labels: printed port numbers usually don't match the logical ports ``uhubctl`` uses. The
first time, the script offers to map them: it switches each station's port off in turn and asks
which board went dark, then saves ``label:`` in that station's ``power:`` entry. Run the mapping
again any time with ``--map-labels``.

Through a remote agent (M5): run it on the coordinator while ``jigworks daemon`` runs, without
``--inventory``; the boards are whatever the registered agents have (the runs go through the
daemon, and the pull is noticed from the attempt's driver log, since the ports aren't on this
machine). Hub labels then come from ``label:`` in the agent's own inventory.

The automated version, with power cuts instead of pulls, is ``power_drill.py``.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from power_drill import (
    evaluate,
    jigworks,
    load_inventory,
    requalify_not_ready,
    start_run,
    target_stations,
    through_daemon,
    wait_for_main_phase,
)

from jigworks.home import Home
from jigworks.station.drivers import make_power
from jigworks.station.drivers.base import ActionLog
from jigworks.station.inventory import Inventory, Station
from jigworks.station.lock import StationBusy, StationLock

CURRENT_RUN: list[subprocess.Popen] = []  # the jigworks run of the pull in progress
PULL_WINDOW_S = 150.0  # time to walk over and pull; the hold test pings for ~3 min after boot

BOARD_NAMES = {"nrf52840dk": "nRF52840 DK", "esp32c3_devkitc": "ESP32-C3 DevKitC"}

CHECK_TEXT = {
    "broken_not_failed": "The interrupted attempt is 'broken' (a lab problem), not 'failed'",
    "station_diagnosis": "It carries a station diagnosis (e.g. device_gone)",
    "requeued": "The job was retried",
    "sibling": "The retry ran on the other board of the same type",
    "station_suspect_or_quarantined": "The pulled board was marked suspect or quarantined",
    "port_powered_off": "Station teardown switched the hub port off",
}

BOLD, GREEN, RED, YELLOW, RESET = "\033[1m", "\033[32m", "\033[31m", "\033[33m", "\033[0m"


def say(msg: str = "") -> None:
    print(msg, flush=True)


def speak(msg: str) -> None:
    """Out loud too, for a laptop in the next room (macOS ``say``)."""
    if shutil.which("say"):
        subprocess.Popen(["say", msg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def shout(msg: str, spoken: str | None = None) -> None:
    bar = "=" * max(60, len(msg) + 4)
    say(f"\a\n{YELLOW}{BOLD}{bar}\n  {msg}\n{bar}{RESET}\n")
    if spoken:
        speak(spoken)


def ask(prompt: str) -> str:
    return input(f"{BOLD}{prompt}{RESET} ").strip()


def board_name(target: str) -> str:
    return BOARD_NAMES.get(target.split("/")[0], target)


def console_port(st: Station) -> str | None:
    dev = st.device()
    return dev.console.settings.get("port") if dev.console else None


def hub_label(st: Station) -> str | None:
    dev = st.device()
    label = dev.power.settings.get("label") if dev.power else None
    return str(label) if label is not None else None


def where(st: Station) -> str:
    on = f" (on {st.agent.name}'s host)" if st.agent else ""
    label = hub_label(st)
    if label:
        return f"hub label {label}{on}"
    p = st.device().power
    if p is None:
        return f"its USB cable{on}"
    return f"hub {p.settings.get('hub')} logical port {p.settings.get('port')}{on}"


# --- label mapping -------------------------------------------------------------------------------


def map_labels(inventory_path: Path, home: Home) -> None:
    from ruamel.yaml import YAML

    inventory = Inventory.load(inventory_path)
    stations = [s for s in inventory.stations if s.device().power is not None]
    say(f"\n{BOLD}Mapping hub labels{RESET}: each board's port is switched off for a moment.")
    say("Watch the boards' LEDs and type the label printed on the hub next to the one that went")
    say("dark (just Enter if you couldn't tell; it is switched back on either way).\n")
    found: dict[str, str] = {}
    for st in stations:
        dev = st.device()
        assert dev.power is not None
        try:
            with StationLock(home.locks, st.qualified_id):
                power = make_power(dev.power, dev, ActionLog())
                power.on()  # teardown leaves boards off; it has to be lit to go dark
                ask(f"Ready for {st.qualified_id} ({board_name(dev.target)})? Press Enter")
                power.off()
                label = ask("  Which hub label went dark?")
                power.on()
        except StationBusy:
            say(f"  {st.qualified_id} is in use right now; skipped")
            continue
        if label:
            found[st.qualified_id] = label

    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096  # keep each station entry on its lines
    by_file: dict[Path, list[Station]] = {}
    for st in stations:
        if st.qualified_id in found and st._source is not None:
            by_file.setdefault(st._source, []).append(st)
    for path, sts in by_file.items():
        doc = yaml.load(path.read_text())
        for entry in doc["stations"]:
            st = next((s for s in sts if s.id == entry["id"]), None)
            if st is None:
                continue
            for dev in entry["devices"]:
                if dev.get("role", "dut") == st.device().role and "power" in dev:
                    dev["power"]["label"] = found[st.qualified_id]
        with path.open("w") as f:
            yaml.dump(doc, f)
        say(f"saved labels in {path}")
    for sid, label in found.items():
        say(f"  {sid}: hub label {label}")


# --- one pull ------------------------------------------------------------------------------------


def jigworks_released(actions: Path) -> int:
    """How many times the attempt has released or powered off the board's port itself."""
    if not actions.exists():
        return 0
    marks = (".pause ", ".off ", ".sysfs_disable ", ".cycle ")
    return sum(1 for line in actions.read_text().splitlines() if any(m in line for m in marks))


def driver_failures(actions: Path) -> int:
    """How many driver actions of the attempt have failed so far.

    A failure after "PULL NOW" is the pull disrupting the test: the device vanished (USB
    disconnect) or, when the probe stays connected while the target loses power, the console
    went silent. Jigworks reacts within tens of ms (console paused, port switched off), before
    udev removes the port's /dev link, so the port's disappearance alone can't tell who went
    first.
    """
    if not actions.exists():
        return 0
    return sum(1 for line in actions.read_text().splitlines() if " FAILED " in line)


def wait_for_pull(
    inventory: Inventory, sid: str, attempt: Path, window: float = PULL_WINDOW_S
) -> tuple[str, float | None]:
    """Watch every station's console port until the right one disappears.

    Returns ("pulled", time), ("too_late", None) if the attempt ended first (including the
    test powering the board off itself), or ("timeout", None).
    """
    actions = attempt / "attachments" / "driver-actions.log"
    released_at_start = jigworks_released(actions)
    failures_at_start = driver_failures(actions)
    # Ports on this machine can be watched; a remote station's pull shows up as a failed
    # driver action in the attempt's log (the agent reports the device gone).
    ports = {s.qualified_id: console_port(s) for s in inventory.stations if s.agent is None}
    present = {k for k, p in ports.items() if p and os.path.exists(p)}
    warned: set[str] = set()
    deadline = time.time() + window
    while time.time() < deadline:
        if (attempt / "record.json").exists():
            return "too_late", None
        if driver_failures(actions) > failures_at_start:
            return "pulled", time.time()
        port = ports.get(sid)
        if port and not os.path.exists(port):
            # The test's own teardown (power off) also removes the port: that's not a pull.
            if jigworks_released(actions) > released_at_start:
                return "too_late", None
            return "pulled", time.time()
        for other in present - {sid} - warned:
            p = ports[other]
            if p and not os.path.exists(p):
                warned.add(other)
                say(
                    f"{RED}That was {other} ({where(inventory.get(other))}), not the board under "
                    f"test. Plug it back in and pull {where(inventory.get(sid))}.{RESET}"
                )
        time.sleep(0.1)
    return "timeout", None


def one_pull(
    args: argparse.Namespace, home: Home, inventory: Inventory, n: int, total: int
) -> dict:
    name = board_name(args.target)
    say(f"\n{BOLD}--- {name}: pull {n} of {total} ---{RESET}")
    requalified = requalify_not_ready(args, home, inventory)
    if requalified:
        say(f"(requalified first: {', '.join(requalified)})")
    say(f"Starting a run of the {args.extra[-1]} test. Building and flashing takes a minute or so.")
    say(f"When it's running I'll beep and say 'pull now'; you then have {args.pull_window:.0f} s")
    say("to get to the bench and pull the cable I name here.")
    proc, out_text, t0 = start_run(args)
    CURRENT_RUN[:] = [proc]
    out: dict = {"cut": None, "station": None}
    found = wait_for_main_phase(args, home, proc, t0)
    if not found:
        say(f"{RED}The test never got going (is a {name} station ready?).{RESET}")
        return evaluate(args, home, proc, out_text, out)

    attempt, sid = found
    st = inventory.get(sid)
    out.update(station=sid, attempt=str(attempt), label=hub_label(st))
    shout(
        f"PULL NOW: the {name} on {where(st)}   ({sid})\n"
        f"  You have {args.pull_window:.0f} s. Leave it out ~30 s, plug it back in, then come back.",
        spoken=f"Pull now: the {name} on {where(st)}",
    )
    status, at = wait_for_pull(inventory, sid, attempt, args.pull_window)
    if status == "pulled":
        out["cut"] = at
        say(f"{GREEN}Got it: unplugged at {time.strftime('%H:%M:%S')}. Leave it out.{RESET}")
    else:
        out["cut"] = time.time()
        out["finished_before_cut"] = True
        say(
            f"{RED}{'The test ended before the cable came out' if status == 'too_late' else f'No pull seen within {args.pull_window:.0f} s'}; "
            f"this one won't count.{RESET}"
        )

    if status == "pulled":
        say("Waiting for Jigworks to give up on the board...")
        while not (attempt / "record.json").exists() and proc.poll() is None:
            time.sleep(0.2)
        say("Jigworks has recorded the interrupted attempt and is retrying on the other board.")
        ask(f"Once the cable is back in {where(st)}, press Enter")
        say("Waiting for the retry to finish...")

    r = evaluate(args, home, proc, out_text, out)
    r["requalified_before"] = requalified
    if "checks" in r:
        say(f"\nResults (run {r['run_id']}):")
        for key, ok in r["checks"].items():
            mark = f"{GREEN}✓{RESET}" if ok else f"{RED}✗{RESET}"
            say(f"  {mark} {CHECK_TEXT[key]}")
        say(
            f"  diagnosis: {', '.join(r['diagnoses']) or '-'};  retry "
            f"{r['job_status']} on {r['final_station']}"
        )
    elif r.get("why"):
        say(f"{RED}{r['why']}{RESET}")
        rec = Path(out["attempt"]) / "record.json" if out.get("attempt") else None
        if rec is not None and rec.exists():
            d = json.loads(rec.read_text())
            diags = ", ".join(f"{x['code']} ({x['kind']})" for x in d.get("diagnoses", []))
            say(f"  the attempt on {sid} ended {d.get('status')}: {diags or 'no diagnosis'}")
            r["attempt_status"], r["attempt_diagnoses"] = d.get("status"), diags

    if status == "pulled":
        say(f"\nChecking the board you replugged ({sid}): 3 canary cycles, about a minute...")
        q = subprocess.run(
            jigworks(args, "lab", "requalify", sid),
            capture_output=True,
            text=True,
        )
        r["requalified_after"] = q.returncode == 0
        if q.returncode == 0:
            say(f"{GREEN}  {sid} is back to ready.{RESET}")
        else:
            say(f"{RED}  {sid} did not requalify:{RESET}\n{q.stdout}{q.stderr}")
            say("  Check the cable is fully seated; the next pull will try to requalify it again.")
    return r


# --- main ----------------------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--plan", required=True)
    ap.add_argument("--inventory", help="default: the agents registered with the daemon")
    ap.add_argument(
        "--target", action="append", help="board target(s); default: every target in the lab"
    )
    ap.add_argument("--repeat", type=int, default=3, help="pulls per board type")
    ap.add_argument("--test", default="hold", help="test to interrupt (runs ~3 min)")
    ap.add_argument(
        "--pull-window",
        type=float,
        default=PULL_WINDOW_S,
        help="seconds to get to the bench and pull (keep it below the test's length)",
    )
    ap.add_argument("--map-labels", action="store_true", help="(re)map hub labels, then exit")
    ap.add_argument("--home", type=Path, default=None)
    cli = ap.parse_args()
    home = Home.resolve(cli.home)
    inv_path = Path(cli.inventory).expanduser() if cli.inventory else None
    daemon = through_daemon(home)

    if cli.map_labels:
        if inv_path is None:
            say("--map-labels needs --inventory (a local lab); for an agent's boards, add")
            say("label: to their power entries in the agent's inventory.")
            return 2
        map_labels(inv_path, home)
        return 0
    # One drill at a time, and nothing else writing to this Jigworks home (a second copy of
    # this script, a soak, a daemon): every run it started would exit at once.
    from jigworks.sched.daemon import WriterBusy, WriterLock

    try:
        if not daemon:  # with a daemon, the runs go through it
            WriterLock(home).acquire("unplug_guided preflight").release()
    except WriterBusy as e:
        say(f"{RED}Another Jigworks process is using this home, so runs can't start:{RESET}")
        say(f"  {e}")
        say("  Wait for it to finish (or stop it), then start the drill again.")
        return 2

    inventory = load_inventory(inv_path, home)
    unlabelled = [
        s for s in inventory.stations if s.device().power and hub_label(s) is None and not s.agent
    ]
    if unlabelled and inv_path is not None:
        say("Some stations have no hub label yet, so I can only name their logical port.")
        if ask("Map the hub labels now (about a minute)? [Y/n]").lower() in ("", "y", "yes"):
            map_labels(inv_path, home)
            inventory = load_inventory(inv_path, home)

    targets = cli.target or sorted({s.device().target for s in inventory.stations})
    results: list[dict] = []
    for target in targets:
        args = argparse.Namespace(
            plan=cli.plan,
            inventory=str(inv_path) if inv_path else None,
            home=cli.home,
            target=target,
            wait=1200.0,
            after_expects=4,
            extra=["--test", cli.test],
            pull_window=cli.pull_window,
        )
        if len(target_stations(inventory, target)) < 2:
            say(f"{YELLOW}{target}: fewer than two stations, so no retry on a sibling.{RESET}")
        n = 0
        while n < cli.repeat:
            r = one_pull(args, home, inventory, n + 1, cli.repeat)
            r["target"] = target
            results.append(r)
            if r.get("finished_before_cut"):
                if ask("Try this pull again? [Y/n]").lower() not in ("", "y", "yes"):
                    n += 1
                continue
            n += 1
            if n < cli.repeat:
                ask("Press Enter for the next pull")

    counted = [r for r in results if not r.get("finished_before_cut")]
    say(f"\n{BOLD}Summary{RESET}")
    for r in counted:
        mark = f"{GREEN}PASS{RESET}" if r["ok"] else f"{RED}FAIL{RESET}"
        missing = [k for k, v in r.get("checks", {}).items() if not v]
        say(
            f"  {mark}  {r['target']:<26} pulled {r['station']} ({r.get('label') or '?'})"
            f"{'  missing: ' + ', '.join(missing) if missing else ''}"
        )
    passed = sum(r["ok"] for r in counted)
    say(f"{passed}/{len(counted)} pulls passed")
    out = Path(f"unplug-guided-{time.strftime('%Y%m%d-%H%M')}.json")
    out.write_text(json.dumps(results, indent=2, default=str))
    say(f"details: {out.resolve()}")
    return 0 if counted and passed == len(counted) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        # Ctrl-C also reaches the jigworks run of the current pull (same process group): it
        # stops its test and runs teardown. Wait for that, so a restart finds the bench free.
        proc = CURRENT_RUN[0] if CURRENT_RUN else None
        if proc is not None and proc.poll() is None:
            say("\nstopping the current run (test teardown, then the board is powered off)...")
            try:
                proc.wait(timeout=90)
            except KeyboardInterrupt:
                say("still stopping in the background; wait a minute before starting again")
                sys.exit(130)
            except subprocess.TimeoutExpired:
                say("the run is still stopping; wait a minute before starting again")
                sys.exit(130)
        say("stopped. You can start the drill again.")
        sys.exit(130)
