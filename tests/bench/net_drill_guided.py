"""Guided network-pull drill (success criterion 5): unplug a bench host's network mid-test.

Run it on the coordinator, while ``jigworks daemon`` runs there and the bench host's
``jigworks agent`` is registered with it, in a terminal you can see from the bench host::

    python tests/bench/net_drill_guided.py --plan examples/mcx-ticker \\
        --target frdm_mcxa153 --test listen

It starts a hardware run through the daemon and waits until the test is running on a station
of a remote agent. Then it tells you to unplug that host's network cable, notices the agent
stop answering, waits for Jigworks to give up on the attempt, tells you to plug the cable back
in, and checks:

* the interrupted attempt is ``broken`` with a station diagnosis (``agent_unreachable``),
  never ``failed``;
* the station was marked ``suspect``;
* once the host is back, the agent answers again and the station returns to ``ready`` on its
  own (agent re-registration and the health keeper's canary), without a requalify.

The test must run for a while after boot: ``listen`` in examples/mcx-ticker watches 30 s of
ticks; the zephyr-hil-demo ``stability`` test pings for ~20 s. Jigworks gives up on an agent
after ``JIGWORKS_AGENT_LOST_S`` (15 s by default), so the cable stays out for about that long.

A host with Wi-Fi as well as Ethernet keeps answering over Wi-Fi when the cable comes out:
switch Wi-Fi off first (or pick a host that has only one link).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from power_drill import load_inventory, start_run, through_daemon, wait_for_main_phase
from unplug_guided import BOLD, GREEN, RED, RESET, ask, say, shout

from jigworks.home import Home
from jigworks.records.index import Index
from jigworks.records.writer import ResultsTree

PULL_WINDOW_S = 30.0
BACK_WITHIN_S = 300.0

CHECK_TEXT = {
    "broken_not_failed": "The interrupted attempt is 'broken' (a lab problem), not 'failed'",
    "station_diagnosis": "It carries a station diagnosis (e.g. agent_unreachable)",
    "station_suspect": "The station was marked suspect",
    "agent_back": "The agent answers again after the cable is back",
    "station_ready_again": "The station went back to ready by itself (no requalify)",
}


def reachable(url: str) -> bool:
    """Does the agent answer at all (any HTTP status counts: it's the network we're testing)?"""
    try:
        urllib.request.urlopen(url.rstrip("/") + "/info", timeout=1.5).close()
        return True
    except urllib.error.HTTPError:
        return True
    except Exception:
        return False


def wait_for_cut(url: str, attempt: Path) -> str:
    """ "pulled" once the agent misses two checks in a row; "too_late" if the attempt ended."""
    misses = 0
    deadline = time.time() + PULL_WINDOW_S
    while time.time() < deadline:
        if (attempt / "record.json").exists():
            return "too_late"
        misses = 0 if reachable(url) else misses + 1
        if misses >= 2:
            return "pulled"
        time.sleep(0.5)
    return "timeout"


def state_of(home: Home, sid: str) -> str:
    return Index(home.index_location).station_states().get(sid, {}).get("state", "?")


def one_pull(args: argparse.Namespace, home: Home, n: int) -> dict:
    inventory = load_inventory(None, home)
    say(f"\n{BOLD}--- network pull {n} of {args.repeat} ({args.target}) ---{RESET}")
    say("Starting a run through the daemon. Building and flashing takes a minute or so;")
    say("go stand by the bench host. I'll tell you when to pull its network cable.")
    proc, out_text, t0 = start_run(args)
    out: dict = {"cut": None, "station": None}
    found = wait_for_main_phase(args, home, proc, t0)
    if not found:
        proc.terminate()
        return {**out, "ok": False, "why": "the test never got going (is a station ready?)"}
    attempt, sid = found
    st = inventory.get(sid)
    if st.agent is None:
        proc.wait()
        return {**out, "ok": False, "why": f"{sid} is not behind an agent"}
    url, host = st.agent.url, st.agent.name
    out.update(station=sid, attempt=str(attempt), agent=host)

    shout(f"PULL NOW: the network cable of agent {host} ({url})")
    status = wait_for_cut(url, attempt)
    if status != "pulled":
        why = (
            "the test ended before the network went"
            if status == "too_late"
            else "the agent kept answering for 30 s (Wi-Fi still up?)"
        )
        say(f"{RED}{why}; this one won't count.{RESET}")
        proc.wait()
        return {**out, "ok": False, "finished_before_cut": True, "why": why}
    out["cut"] = time.time()
    say(f"{GREEN}Got it: {host} stopped answering at {time.strftime('%H:%M:%S')}.{RESET}")
    say("Leave it out. Waiting for Jigworks to give up on the attempt (about 15 s)...")
    while not (attempt / "record.json").exists() and proc.poll() is None:
        time.sleep(0.2)
    first = ResultsTree(home.results).read_record(attempt / "record.json")
    diags = [d.code for d in first.diagnoses if d.kind == "station"]
    say(f"The attempt ended {first.status} ({', '.join(diags) or 'no station diagnosis'}).")
    ask(f"Plug {host}'s network cable back in, then press Enter")

    t_back = time.time()
    back = False
    while time.time() - t_back < BACK_WITHIN_S:
        if reachable(url):
            back = True
            break
        time.sleep(1)
    if back:
        say(f"{GREEN}{host} answers again ({time.time() - t_back:.0f} s).{RESET}")
    say("Waiting for the run to finish and the station to come back to ready...")
    proc.wait(timeout=args.wait)
    ready = False
    while time.time() - t_back < BACK_WITHIN_S:
        if state_of(home, sid) == "ready":
            ready = True
            break
        time.sleep(2)

    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(out["cut"] - 1))
    events = Index(home.index_location).station_events(sid, limit=50)
    checks = {
        "broken_not_failed": first.status == "broken",
        "station_diagnosis": bool(diags),
        "station_suspect": any("->suspect" in e["kind"] for e in events if e["at"] >= since),
        "agent_back": back,
        "station_ready_again": ready,
    }
    run = json.loads("".join(out_text) or "{}").get("data", {})
    say(f"\nResults (run {run.get('run_id', '?')}):")
    for key, ok in checks.items():
        say(f"  {f'{GREEN}✓{RESET}' if ok else f'{RED}✗{RESET}'} {CHECK_TEXT[key]}")
    say(f"  station now: {state_of(home, sid)};  run outcome: {run.get('outcome', '?')}")
    return {
        **out,
        "run_id": run.get("run_id"),
        "outcome": run.get("outcome"),
        "first_status": first.status,
        "diagnoses": diags,
        "checks": checks,
        "ok": all(checks.values()),
    }


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--plan", required=True)
    ap.add_argument("--target", required=True, help="board target whose hardware job to cut")
    ap.add_argument("--test", default="listen", help="test to interrupt (must run ~20 s+)")
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument(
        "--after-expects",
        type=int,
        default=4,
        help="pull once this many console expects succeeded (listen: boot, banner, 2 ticks)",
    )
    ap.add_argument("--home", type=Path, default=None)
    cli = ap.parse_args()
    home = Home.resolve(cli.home)
    if not through_daemon(home):
        say(f"{RED}No daemon is running for this home: start `jigworks daemon` first.{RESET}")
        return 2
    args = argparse.Namespace(
        plan=cli.plan,
        inventory=None,
        home=cli.home,
        target=cli.target,
        repeat=cli.repeat,
        wait=1200.0,
        after_expects=cli.after_expects,
        extra=["--test", cli.test],
    )
    results: list[dict] = []
    n = 0
    while n < cli.repeat:
        r = one_pull(args, home, n + 1)
        results.append(r)
        if r.get("why"):
            say(f"{RED}{r['why']}{RESET}")
            if ask("Try this pull again? [Y/n]").lower() not in ("", "y", "yes"):
                n += 1
            continue
        n += 1
        if n < cli.repeat:
            ask("Press Enter for the next pull")
    counted = [r for r in results if not r.get("finished_before_cut")]
    passed = sum(r["ok"] for r in counted)
    say(f"\n{BOLD}NETWORK DRILL {cli.target}: {passed}/{len(counted)} passed{RESET}")
    out = Path(f"net-drill-{time.strftime('%Y%m%d-%H%M')}.json")
    out.write_text(json.dumps(results, indent=2, default=str))
    say(f"details: {out.resolve()}")
    return 0 if counted and passed == len(counted) else 1


if __name__ == "__main__":
    sys.exit(main())
