"""``jigworks mcp`` (D22): the daemon's API as MCP tools, over stdio.

Each tool is one API call (or a short poll of one), so the MCP server holds no state of its own
except the leases it took, which it keeps alive with heartbeats and ends when it exits. It talks
to the daemon over its Unix socket (``--home``), or over TCP with a token (``--url``, with
``JIGWORKS_TOKEN`` in the environment); over TCP the daemon's own rules apply (runs only of its
configured repos, scopes per token).

Needs the ``mcp`` extra: ``pip install 'jigworks[mcp]'``.
"""

from __future__ import annotations

import contextlib
import getpass
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from jigworks.sched.client import DaemonClient, DaemonError

INSTRUCTIONS = """\
Jigworks runs embedded firmware tests on QEMU and on lab hardware, and records the results.

A run has jobs (builds and test attempts). Outcomes: passed; failed (the code or the test is
wrong); incomplete (the lab failed: a broken board, a lost agent, never the code's fault).
A test record's diagnoses say why, each with a kind: code, test, station or info.

Typical use: start_run (a local plan directory, or a repo and ref), then wait_for_run, then
get_test_record for failed or broken jobs, and read_attachment for their logs (console logs,
runner logs, series CSVs). repro_job reruns a job's commit on the same station.
"""

HEARTBEAT_S = 15


class Leases:
    """Leases this server took: heartbeats while it runs, ended when it stops."""

    def __init__(self, client: DaemonClient):
        self.client = client
        self.active: dict[str, str] = {}  # lease id -> station
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def add(self, lease_id: str, station: str) -> None:
        with self._lock:
            self.active[lease_id] = station
            if self._thread is None:
                self._thread = threading.Thread(target=self._beat, daemon=True, name="leases")
                self._thread.start()

    def drop(self, lease_id: str) -> None:
        with self._lock:
            self.active.pop(lease_id, None)

    def _beat(self) -> None:
        while not self._stop.wait(HEARTBEAT_S):
            with self._lock:
                ids = list(self.active)
            for lid in ids:
                try:
                    self.client.post(f"/leases/{lid}/heartbeat", {})
                except (DaemonError, OSError):
                    self.drop(lid)  # ended, revoked or out of time

    def close(self) -> None:
        self._stop.set()
        for lid in list(self.active):
            with contextlib.suppress(DaemonError, OSError):
                self.client.post(f"/leases/{lid}/end", {}, timeout=300)


def _q(s: str) -> str:
    return quote(s, safe="")


def build_server(client: DaemonClient) -> tuple[Any, Leases]:
    from anyio import to_thread
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    leases = Leases(client)
    server = MCPServer(name="jigworks", instructions=INSTRUCTIONS)
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)
    writes = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)

    async def call(fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
        try:
            return await to_thread.run_sync(lambda: fn(*args, **kw))
        except DaemonError as e:
            raise ToolError(str(e)) from e
        except OSError as e:
            raise ToolError(f"can't reach the Jigworks daemon: {e}") from e

    @server.tool(annotations=read_only)
    async def status() -> dict[str, Any]:
        """The daemon's state: queued and running jobs, stations (state, health, owner), active
        leases and remote agents."""
        return await call(client.get, "/status")

    @server.tool(annotations=read_only)
    async def list_stations() -> list[dict[str, Any]]:
        """Lab stations: id, state (ready, busy, leased, suspect, quarantined, drained),
        health, owner, and the labels tests select them by (board=..., gpio=true, ...)."""
        return await call(client.get, "/stations")

    @server.tool(annotations=read_only)
    async def list_runs(limit: int = 10, project: str | None = None) -> list[dict[str, Any]]:
        """Recent runs, newest first: id, project, commit, ref, event, outcome, times."""
        path = f"/runs?limit={max(1, min(limit, 500))}"
        if project:
            path += f"&project={_q(project)}"
        return await call(client.get, path)

    @server.tool(annotations=read_only)
    async def get_run(run_id: str) -> dict[str, Any]:
        """A run: outcome, commit, its jobs (id, kind, test, target, station, status) and gates."""
        return await call(client.get, f"/runs/{_q(run_id)}")

    @server.tool(annotations=writes)
    async def start_run(
        plan_dir: str | None = None,
        repo: str | None = None,
        ref: str | None = None,
        commit: str | None = None,
        tests: list[str] | None = None,
        targets: list[str] | None = None,
        kinds: list[str] | None = None,
        variants: list[str] | None = None,
        station: str | None = None,
        event: str = "manual",
        builds_only: bool = False,
        wait_seconds: float = 0,
    ) -> dict[str, Any]:
        """Start a run of a plan: a local plan directory (``plan_dir``, the folder holding
        jigworks.yaml; only on the daemon's own machine), or one of the daemon's repos at a
        ``ref`` or ``commit``. Filters narrow it: ``tests`` (test ids), ``targets``, ``kinds``
        (host, emulated, hardware), ``variants``; ``station`` pins hardware jobs to one
        station. Returns the run id; with ``wait_seconds`` > 0, waits up to that long and
        returns the run as it stands."""
        if (plan_dir is None) == (repo is None):
            raise ToolError("give plan_dir or repo (not both)")
        body: dict[str, Any] = {
            "event": event,
            "trigger": "manual",
            "filters": {
                "tests": tests,
                "targets": targets,
                "kinds": kinds,
                "variants": variants,
                "builds_only": builds_only,
            },
        }
        if plan_dir is not None:
            body["plan_root"] = plan_dir
        else:
            body.update(repo=repo, ref=ref, commit=commit)
        if station:
            body["station"] = station
        if client.url is not None:
            body.pop("trigger")
        run_id = (await call(client.post, "/runs", body))["run_id"]
        if wait_seconds > 0:
            return await wait_for_run(run_id, wait_seconds)
        return {"run_id": run_id}

    def _wait(run_id: str, timeout: float) -> dict[str, Any]:
        """Long-poll the run's events, and check its record between polls: the record decides
        (a run that ended before this daemon's event log existed has none)."""
        deadline = time.monotonic() + timeout
        after = 0
        while True:
            run = client.get(f"/runs/{_q(run_id)}")
            if run.get("outcome") not in ("queued", "running"):
                return {"done": True, "run": run}
            left = deadline - time.monotonic()
            if left <= 0:
                return {"done": False, "run": run}
            wait = max(1.0, min(5.0, left))
            try:
                res = client.get(
                    f"/runs/{_q(run_id)}/events?after={after}&wait={wait:.0f}", timeout=wait + 30
                )
                after = res["next"]
            except DaemonError:
                time.sleep(wait)  # no event log: poll the record

    @server.tool(annotations=read_only)
    async def wait_for_run(run_id: str, timeout_seconds: float = 300) -> dict[str, Any]:
        """Wait until the run finishes, or at most ``timeout_seconds`` (up to 1800); returns
        ``done`` and the run."""
        return await call(_wait, run_id, max(1.0, min(timeout_seconds, 1800.0)))

    @server.tool(annotations=read_only)
    async def get_test_record(job_id: str, attempt: int | None = None) -> dict[str, Any]:
        """A job's test record (its last attempt unless ``attempt`` is given): status, phases
        with their measurements and limits, cases, diagnoses (code, kind, message), the station
        and the attachments' names."""
        path = f"/jobs/{_q(job_id)}/record" + (f"?attempt={attempt}" if attempt else "")
        return await call(client.get, path)

    @server.tool(annotations=read_only)
    async def list_attachments(job_id: str, attempt: int | None = None) -> dict[str, Any]:
        """A job attempt's files: console logs, runner and build logs, series CSVs, ..."""
        path = f"/jobs/{_q(job_id)}/attachments" + (f"?attempt={attempt}" if attempt else "")
        return await call(client.get, path)

    @server.tool(annotations=read_only)
    async def read_attachment(
        job_id: str,
        name: str,
        attempt: int | None = None,
        max_bytes: int = 20000,
        from_end: bool = True,
    ) -> str:
        """An attachment's text (``name`` as list_attachments gives it, e.g.
        ``attachments/console-dut.log``), at most ``max_bytes`` of it: the end by default,
        where a failure usually is."""
        path = f"/jobs/{_q(job_id)}/attachments/{quote(name)}" + (
            f"?attempt={attempt}" if attempt else ""
        )
        data: bytes = await call(client.get_bytes, path)
        limit = max(100, min(max_bytes, 1_000_000))
        if len(data) <= limit:
            return data.decode(errors="replace")
        part = data[-limit:] if from_end else data[:limit]
        note = f"[{len(data) - limit} of {len(data)} bytes not shown]"
        text = part.decode(errors="replace")
        return f"{note}\n{text}" if from_end else f"{text}\n{note}"

    @server.tool(annotations=writes)
    async def repro_job(
        job_id: str, station: str | None = None, any_station: bool = False
    ) -> dict[str, Any]:
        """Rebuild a job's commit and rerun it: on the same station by default, on ``station``,
        or on any matching one. Returns the new run's id; then wait_for_run."""
        body: dict[str, Any] = {"station": station, "any_station": any_station}
        if client.url is None:
            body["by"] = f"{getpass.getuser()} (mcp)"
        return await call(client.post, f"/jobs/{_q(job_id)}/repro", body, timeout=120)

    @server.tool(annotations=writes)
    async def lease_station(selector: str, minutes: float = 30) -> dict[str, Any]:
        """Reserve a station for a person working on the bench, so the scheduler keeps off it:
        a station id, or labels (``board=nrf52840dk``). Held while this MCP server runs (it
        sends the heartbeats), for at most ``minutes``; end it with end_lease."""
        body: dict[str, Any] = {"selector": selector, "seconds": max(60.0, minutes * 60)}
        if client.url is None:
            body["by"] = f"{getpass.getuser()} (mcp)"
        res = await call(client.post, "/leases", body, timeout=300)
        leases.add(res["lease_id"], res["station"])
        return res

    @server.tool(annotations=writes)
    async def end_lease(lease_id: str) -> dict[str, Any]:
        """End a lease: the station's teardown runs, and it returns to the scheduler."""
        res = await call(client.post, f"/leases/{_q(lease_id)}/end", {}, timeout=300)
        leases.drop(lease_id)
        return res

    return server, leases


def serve(client: DaemonClient) -> None:
    server, leases = build_server(client)
    try:
        server.run("stdio")
    finally:
        leases.close()
