"""A ledger of an attempt's long-lived children, so nothing outlives the attempt.

Simulated nodes, BabbleSim's PHY, QEMU and the network holder each start in a session of their
own (so a signal to the test doesn't reach them half-way through teardown). That also means
nothing stops them if the attempt process is killed before its teardown runs: the executor's
SIGKILL after the grace period, or the daemon itself dying. So each one is written to a ledger
as it starts (pid, its start time, paths to remove), and the executor sweeps the ledger when
the attempt ends, whatever the ending; the engine sweeps ledgers left by a process that died.

The start time guards against pid reuse: an entry whose pid now belongs to another process is
skipped. Each child leads its own process group (``start_new_session``), so the group is killed.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ENV = "JIGWORKS_CHILD_LEDGER"
LEDGER = "children.jsonl"


def process_start(pid: int) -> str | None:
    """An identifier of when ``pid`` started (None if there's no such process)."""
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            return None
        return stat.rsplit(")", 1)[1].split()[19]  # field 22: start time in clock ticks
    try:
        out = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out or None


def register_container(name: str, engine_cli: str) -> None:
    """Note a container this attempt started (decision 0008): the sweep removes it, since
    killing the engine's client leaves the container running."""
    ledger = os.environ.get(ENV)
    if not ledger:
        return
    entry = {
        "container": name,
        "engine": engine_cli,
        "kind": "container",
        "owner": os.getpid(),
        "owner_start": process_start(os.getpid()),
    }
    with open(ledger, "a") as f:
        f.write(json.dumps(entry) + "\n")


def _remove_container(e: dict) -> bool:
    """Remove a ledger's container; True if it was there."""
    try:
        res = subprocess.run(
            [e["engine"], "rm", "-f", e["container"]],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    # Docker prints the name of a container it removed; for a missing one `rm -f` says
    # nothing and exits 0 (Docker 29), so the exit code alone doesn't tell
    return res.returncode == 0 and e["container"] in res.stdout.split()


def register(pid: int, kind: str, paths: list[Path] | None = None) -> None:
    """Note a child of this attempt (no-op outside an attempt)."""
    ledger = os.environ.get(ENV)
    if not ledger:
        return
    entry = {
        "pid": pid,
        "start": process_start(pid),
        "kind": kind,
        "paths": [str(p) for p in paths or []],
        "owner": os.getpid(),
        "owner_start": process_start(os.getpid()),
    }
    with open(ledger, "a") as f:
        f.write(json.dumps(entry) + "\n")


def _alive(pid: int, start: str | None) -> bool:
    return start is not None and process_start(pid) == start


def owner_gone(pid: int, start: str | None) -> bool:
    """Is the process that recorded (pid, start) gone? Without a start time, only a pid that
    doesn't exist counts as gone."""
    if start:
        return not _alive(pid, start)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _entries(ledger: Path) -> list[dict]:
    out = []
    with contextlib.suppress(OSError):
        for line in ledger.read_text().splitlines():
            with contextlib.suppress(ValueError):
                out.append(json.loads(line))
    return out


def owner_alive(ledger: Path) -> bool:
    """Is the attempt process that wrote this ledger still running?"""
    entries = _entries(ledger)
    return any(_alive(e["owner"], e.get("owner_start")) for e in entries if "owner" in e)


def sweep(ledger: Path) -> list[str]:
    """Kill what the ledger lists that is still running, remove its paths, delete the ledger.

    Returns what was still running (``kind:pid``), for the record."""
    killed = []
    entries = _entries(ledger)
    for e in [e for e in entries if "container" in e]:
        if _remove_container(e):
            killed.append(f"container:{e['container']}")
    entries = [e for e in entries if "pid" in e]
    for e in entries:
        pid = int(e["pid"])
        if _alive(pid, e.get("start")):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)
            killed.append(f"{e.get('kind', '?')}:{pid}")
    deadline = time.monotonic() + 5
    for e in entries:
        while _alive(int(e["pid"]), e.get("start")) and time.monotonic() < deadline:
            with contextlib.suppress(ChildProcessError, OSError):
                os.waitpid(int(e["pid"]), os.WNOHANG)  # ours to reap only if we started it
            time.sleep(0.05)
    for e in entries:
        for p in e.get("paths", []):
            shutil.rmtree(p, ignore_errors=True)
    ledger.unlink(missing_ok=True)
    return killed


def sweep_stale(root: Path) -> list[str]:
    """Sweep ledgers under ``root`` (one level of attempt directories) whose attempt process
    is gone: an engine or daemon that died mid-attempt."""
    killed: list[str] = []
    if not root.is_dir():
        return killed
    for ledger in root.glob(f"*/{LEDGER}"):
        if not owner_alive(ledger):
            killed += sweep(ledger)
    return killed
