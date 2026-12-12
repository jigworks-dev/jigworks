"""``jigworks agent``: serve a bench host's stations to a coordinator over the network (M5).

The agent owns its stations' host-wide locks, opens them for a coordinator's lease, runs every
node operation through its own :class:`~jigworks.station.handle.Node`, streams consoles, keeps
flashed artifacts by hash, and runs station teardown itself when a lease ends or its heartbeats
stop (D19). Canaries run here too. See :mod:`jigworks.remote.protocol`.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import secrets
import shutil
import threading
import time
import traceback
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response

from jigworks.remote.protocol import HEARTBEAT_S, LOST_S, PROTOCOL_VERSION, error_json
from jigworks.station.drivers.base import ActionLog, DriverError, FlashImage
from jigworks.station.handle import StationHandle, open_station
from jigworks.station.inventory import Inventory, Station
from jigworks.station.lock import StationBusy, StationLock
from jigworks.util.ids import new_id

log = logging.getLogger("jigworks.agent")

SHA256 = 64


@dataclass
class Lease:
    id: str
    token: str
    station: Station
    lock: StationLock
    handle: StationHandle
    workdir: Path
    beat: float = field(default_factory=time.monotonic)
    # One board operation (power, flash, reset...) at a time. gpio and meter calls run alongside
    # them, as on a local station (a monitor reads the meter while the phase uses the console).
    ops: threading.Lock = field(default_factory=threading.Lock)
    _inflight: int = 0
    _idle: threading.Condition = field(default_factory=threading.Condition)

    @contextlib.contextmanager
    def operation(self, op: str) -> Iterator[None]:
        concurrent = op.startswith(("gpio/", "meter/"))
        with contextlib.nullcontext() if concurrent else self.ops:
            with self._idle:
                self._inflight += 1
            try:
                yield
            finally:
                with self._idle:
                    self._inflight -= 1
                    self._idle.notify_all()

    def wait_idle(self, timeout: float = 60.0) -> None:
        """Wait for operations in flight (the caller holds ``ops``, so no board op starts)."""
        with self._idle:
            self._idle.wait_for(lambda: self._inflight == 0, timeout)


PROFILE_S = 600.0  # how often an agent probes its host again


class AgentError(Exception):
    def __init__(self, status: int, message: str, error: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.error = error or {"type": "AgentError", "code": "agent_error", "message": message}


class Agent:
    def __init__(
        self,
        inventory: Inventory,
        home: Path,
        locks: Path,
        *,
        name: str,
        key: str | None = None,
        lost_s: float = LOST_S,
        jobs: Any = None,  # AgentJobs: whole jobs, for an agent that offers builds
    ):
        self.inventory = inventory
        self.home = home
        self.locks = locks
        self.name = name
        self.key = key or secrets.token_urlsafe(32)  # the coordinator's key for calling us
        self.lost_s = lost_s
        self.leases: dict[str, Lease] = {}
        self._closing: set[str] = set()  # stations whose lease is being torn down
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.artifacts = home / "artifacts"
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.started_at = time.time()
        self._profile: dict[str, Any] | None = None
        self._profiled_at = 0.0
        self.jobs = jobs

    # ------------------------------------------------------------------ auth
    def check_key(self, presented: str | None) -> None:
        if not presented or not hmac.compare_digest(presented, self.key):
            raise AgentError(401, "bad or missing agent key")

    def lease_for(self, lease_id: str, presented: str | None) -> Lease:
        lease = self.leases.get(lease_id)
        if lease is None:
            raise AgentError(
                410,
                f"no lease {lease_id} (ended, or expired after {self.lost_s:g}s without heartbeats)",
            )
        ok = presented is not None and (
            hmac.compare_digest(presented, lease.token) or hmac.compare_digest(presented, self.key)
        )
        if not ok:
            raise AgentError(401, "bad or missing lease token")
        return lease

    # ------------------------------------------------------------------ info
    def info(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "protocol": PROTOCOL_VERSION,
            "version": _version(),
            "stations": [station_json(s) for s in self.inventory.stations],
            "leases": {lid: lz.station.qualified_id for lid, lz in self.leases.items()},
            "busy": self.busy(),
            "profile": self.profile(),
            # a build agent (decision 0011): the systems it builds, the work dirs it holds
            **(
                {"builds": self.jobs.offers, "holds": self.jobs.holds()}
                if self.jobs is not None
                else {}
            ),
        }

    def profile(self) -> dict[str, Any]:
        """What this host has (decision 0009): probed at start and every PROFILE_S, so a tool
        installed or a probe plugged in shows up without a restart."""
        if self._profile is None or time.monotonic() - self._profiled_at > PROFILE_S:
            from jigworks import placement
            from jigworks.station.drivers import station_requirements

            tools = [
                r.value
                for st in self.inventory.stations
                for r in station_requirements(st)
                if r.axis == "tool"
            ]
            try:
                self._profile = placement.probe_profile(tools)
            except Exception as e:  # a probe must never stop registration
                log.warning("can't probe this host's profile: %s", e)
                self._profile = self._profile or {}
            self._profiled_at = time.monotonic()
        return self._profile

    def busy(self) -> list[str]:
        """Stations locked by something else on this host (its own daemon, `lab lease`)."""
        mine = {lz.station.qualified_id for lz in list(self.leases.values())} | set(self._closing)
        out = []
        for st in self.inventory.stations:
            if st.qualified_id in mine:
                continue
            try:
                StationLock(self.locks, st.qualified_id).acquire().release()
            except StationBusy:
                out.append(st.qualified_id)
        return out

    # ------------------------------------------------------------------ leases
    def lease(self, station: str, holder: str = "coordinator") -> dict[str, Any]:
        try:
            st = self.inventory.get(station)
        except KeyError as e:
            raise AgentError(404, str(e)) from e
        lock = StationLock(self.locks, st.qualified_id)
        try:
            lock.acquire()
        except StationBusy as e:
            raise AgentError(
                409, str(e), {"type": "DriverError", "code": "station_busy", "message": str(e)}
            ) from e
        lid = new_id("lease")
        workdir = self.home / "leases" / lid
        workdir.mkdir(parents=True, exist_ok=True)
        try:
            handle = open_station(
                st, attachments=workdir, actions=ActionLog(path=workdir / "driver-actions.log")
            )
        except DriverError as e:
            lock.release()
            raise AgentError(424, str(e), error_json(e)) from e
        except Exception as e:
            lock.release()
            raise AgentError(500, f"opening {st.qualified_id}: {e}") from e
        lease = Lease(lid, secrets.token_urlsafe(24), st, lock, handle, workdir)
        with self._lock:
            self.leases[lid] = lease
        log.info("lease %s: %s for %s", lid, st.qualified_id, holder)
        return {"lease_id": lid, "token": lease.token, "station": st.qualified_id}

    def heartbeat(self, lease: Lease) -> None:
        lease.beat = time.monotonic()

    def end(self, lease_id: str, why: str) -> dict[str, Any]:
        """Close the station, run station teardown, free the lock."""

        with self._lock:
            lease = self.leases.pop(lease_id, None)
            if lease is not None:
                self._closing.add(lease.station.qualified_id)  # ours until the lock is free
        if lease is None:
            raise AgentError(410, f"no lease {lease_id}")
        try:
            return self._end(lease, lease_id, why)
        finally:
            self._closing.discard(lease.station.qualified_id)

    def _end(self, lease: Lease, lease_id: str, why: str) -> dict[str, Any]:
        from jigworks.sched.executor import station_teardown

        with lease.ops:  # wait for operations in flight
            lease.wait_idle()
            try:
                lease.handle.close()
            except Exception:  # pragma: no cover - closing must not stop teardown
                log.warning("lease %s: close: %s", lease_id, traceback.format_exc())
            ok, message = station_teardown(lease.station, lease.workdir)
            lease.lock.release()
        log.info(
            "lease %s on %s ended (%s): teardown %s",
            lease_id,
            lease.station.qualified_id,
            why,
            "ok" if ok else message,
        )
        actions = ""
        for name in ("driver-actions.log", "station-teardown.log"):
            with contextlib.suppress(OSError):
                actions += (lease.workdir / name).read_text(errors="replace")
        shutil.rmtree(lease.workdir, ignore_errors=True)
        return {"ok": ok, "message": message, "actions": actions}

    def teardown_station(self, station: str) -> dict[str, Any]:
        """End whatever lease holds the station (the coordinator gave up on it), or tear it down."""
        from jigworks.sched.executor import station_teardown

        try:
            st = self.inventory.get(station)
        except KeyError as e:
            raise AgentError(404, str(e)) from e
        for lid, lz in list(self.leases.items()):
            if lz.station.qualified_id == st.qualified_id:
                return self.end(lid, "teardown requested")
        try:
            lock = StationLock(self.locks, st.qualified_id).acquire()
        except StationBusy as e:
            raise AgentError(409, str(e)) from e
        workdir = self.home / "teardown" / new_id("lease")
        try:
            ok, message = station_teardown(st, workdir)
            actions = ""
            with contextlib.suppress(OSError):
                actions = (workdir / "station-teardown.log").read_text(errors="replace")
        finally:
            lock.release()
            shutil.rmtree(workdir, ignore_errors=True)
        return {"ok": ok, "message": message, "actions": actions}

    def expire(self) -> list[str]:
        now = time.monotonic()
        stale = [lid for lid, lz in list(self.leases.items()) if now - lz.beat > self.lost_s]
        for lid in stale:
            log.warning("lease %s: no heartbeat for %.0fs: tearing down", lid, self.lost_s)
            with contextlib.suppress(AgentError):
                self.end(lid, "heartbeats stopped")
        return stale

    # ------------------------------------------------------------------ node operations
    def node_op(self, lease: Lease, role: str, op: str, body: dict[str, Any]) -> Any:
        try:
            node = lease.handle.node(role)
        except KeyError as e:
            raise AgentError(404, str(e)) from e
        with lease.operation(op):
            lease.beat = time.monotonic()  # an operation is as good as a heartbeat
            try:
                if op in ("power/on", "power/off", "power/cycle"):
                    getattr(node.power, op.split("/")[1])()
                    return None
                if op == "flash":
                    node.flash(self._image(lease, body))
                    return None
                if op == "erase":
                    node.erase()
                    return None
                if op == "reset":
                    node.reset()
                    return None
                if op == "device_id":
                    return node.dut_id
                if op == "oeqa":  # Yocto's exported tests, run here: the board's link is here
                    image = self._image(lease, body)
                    export = image.files.get("testexport.tar.gz")
                    if export is None:
                        raise AgentError(400, "oeqa needs testexport.tar.gz")
                    return node.oeqa(
                        export,
                        [str(s) for s in body.get("suites") or []],
                        float(body.get("timeout") or 1800),
                        lease.workdir / "oetest",
                    )
                if op == "self_check":
                    return [list(c) for c in node.self_check()]
                # gpio runs here, next to the board: times are this host's clock (D20)
                if op == "gpio/set":
                    return node.gpio.set(str(body["line"]), int(body.get("value", 1)))
                if op == "gpio/get":
                    return node.gpio.get(str(body["line"]))
                if op == "meter/sample":  # sampled here; samples cross as float32
                    return node.meter.sample(
                        body.get("rate", "10kHz"), body.get("duration", 1.0)
                    ).to_wire()
                if op == "meter/read":
                    return node.meter.read(body.get("duration", "10ms"))
                if op == "gpio/wait_edge":
                    return node.gpio.wait_edge(
                        str(body["line"]),
                        str(body.get("edge", "both")),
                        body.get("timeout", 1.0),
                        body.get("after"),
                    )
            except DriverError as e:
                raise AgentError(424, str(e), error_json(e)) from e
            finally:
                lease.beat = time.monotonic()
        raise AgentError(404, f"no operation {op!r}")

    def _image(self, lease: Lease, body: dict[str, Any]) -> FlashImage:
        files: dict[str, Path] = {}
        dest = lease.workdir / "artifact"
        for rel, digest in (body.get("files") or {}).items():
            src = self.artifact_path(digest)
            if not src.exists():
                raise AgentError(409, f"artifact {digest[:12]} ({rel}) not uploaded")
            out = (dest / rel).resolve()
            if dest.resolve() not in out.parents:
                raise AgentError(400, f"bad artifact path {rel!r}")
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, out)
            files[rel] = out
        return FlashImage(artifact=body.get("artifact"), files=files)

    # ------------------------------------------------------------------ artifacts
    def artifact_path(self, digest: str) -> Path:
        if len(digest) != SHA256 or any(c not in "0123456789abcdef" for c in digest):
            raise AgentError(400, "artifacts are named by their sha256 (64 hex digits)")
        return self.artifacts / digest[:2] / digest

    def put_artifact(self, digest: str, data: bytes) -> None:
        if hashlib.sha256(data).hexdigest() != digest:
            raise AgentError(400, "content doesn't match its sha256")
        path = self.artifact_path(digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)

    # ------------------------------------------------------------------ stations
    def canary(self, station: str) -> dict[str, Any]:
        """Run the canary (and station teardown) on a free station."""
        from jigworks.sched.executor import station_teardown
        from jigworks.station.canary import run_canary

        try:
            st = self.inventory.get(station)
        except KeyError as e:
            raise AgentError(404, str(e)) from e
        try:
            lock = StationLock(self.locks, st.qualified_id).acquire()
        except StationBusy as e:
            raise AgentError(409, str(e)) from e
        try:
            workdir = (
                self.home
                / "canary"
                / st.qualified_id.replace("/", "__")
                / str(int(time.time() * 1000))
            )
            res = run_canary(st, workdir)
            station_teardown(st, workdir)
            actions = ""
            for name in ("driver-actions.log", "station-teardown.log"):
                with contextlib.suppress(OSError):
                    actions += (workdir / name).read_text(errors="replace")
        finally:
            lock.release()
        shutil.rmtree(workdir, ignore_errors=True)
        return {
            "ok": res.ok,
            "message": res.message,
            "duration_s": res.duration_s,
            "code": res.code,
            "actions": actions,
        }

    # ------------------------------------------------------------------ loops
    def start_expiry(self) -> None:
        def loop() -> None:
            while not self._stop.wait(1.0):
                try:
                    self.expire()
                except Exception:  # pragma: no cover
                    log.error("expiry: %s", traceback.format_exc())

        threading.Thread(target=loop, name="lease-expiry", daemon=True).start()

    def start_registration(
        self, coordinator: str, token: str, advertise: str, http: Any = None
    ) -> None:
        """Register with the coordinator now and every HEARTBEAT_S (that's the agent's heartbeat)."""
        from jigworks.adapters.http import call, urllib_http

        send = http or urllib_http
        url = coordinator.rstrip("/") + "/agents/register"

        def loop() -> None:
            ok_before: bool | None = None
            while True:
                body = {"name": self.name, "url": advertise, "key": self.key, **self.info()}
                try:
                    call(send, "POST", url, {"Authorization": f"Bearer {token}"}, body)
                    if ok_before is not True:
                        log.info("registered with %s as %s (%s)", coordinator, self.name, advertise)
                    ok_before = True
                except Exception as e:
                    if ok_before is not False:
                        log.warning("can't register with %s: %s (retrying)", coordinator, e)
                    ok_before = False
                if self._stop.wait(HEARTBEAT_S):
                    return

        threading.Thread(target=loop, name="register", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        for lid in list(self.leases):
            with contextlib.suppress(AgentError):
                self.end(lid, "agent stopping")


def station_json(st: Station) -> dict[str, Any]:
    d = st.model_dump(mode="json")
    d["lab"] = st.lab
    return d


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("jigworks")
    except PackageNotFoundError:  # pragma: no cover
        return "0.0.0"


# ---------------------------------------------------------------------- HTTP
def create_agent_app(agent: Agent) -> Any:
    app = FastAPI(title="Jigworks agent", version=str(PROTOCOL_VERSION))

    @app.exception_handler(AgentError)
    def _agent_error(_: Request, e: AgentError) -> JSONResponse:
        return JSONResponse({"error": e.error}, status_code=e.status)

    def bearer(request: Request | WebSocket) -> str | None:
        h = request.headers.get("authorization") or ""
        return h[7:] if h.lower().startswith("bearer ") else None

    @app.get("/info")
    def info(request: Request) -> dict[str, Any]:
        agent.check_key(bearer(request))
        return agent.info()

    @app.post("/leases", status_code=201)
    async def lease(request: Request) -> dict[str, Any]:
        agent.check_key(bearer(request))
        body = await request.json()
        return await asyncio.to_thread(
            agent.lease, body["station"], body.get("holder", "coordinator")
        )

    @app.post("/leases/{lease_id}/heartbeat")
    def heartbeat(lease_id: str, request: Request) -> dict[str, Any]:
        agent.heartbeat(agent.lease_for(lease_id, bearer(request)))
        return {"ok": True}

    @app.post("/leases/{lease_id}/end")
    def end(lease_id: str, request: Request) -> dict[str, Any]:
        agent.lease_for(lease_id, bearer(request))
        return agent.end(lease_id, "ended by the coordinator")

    @app.post("/leases/{lease_id}/nodes/{role}/{op:path}")
    async def node_op(lease_id: str, role: str, op: str, request: Request) -> dict[str, Any]:
        lease = agent.lease_for(lease_id, bearer(request))
        raw = await request.body()
        body = json.loads(raw) if raw else {}
        result = await asyncio.to_thread(agent.node_op, lease, role, op, body)
        return {"result": result}

    @app.head("/artifacts/{digest}")
    def has_artifact(digest: str, request: Request) -> Response:
        agent.check_key(bearer(request)) if not _lease_token_ok(agent, bearer(request)) else None
        return Response(status_code=200 if agent.artifact_path(digest).exists() else 404)

    @app.put("/artifacts/{digest}", status_code=201)
    async def put_artifact(digest: str, request: Request) -> dict[str, Any]:
        if not _lease_token_ok(agent, bearer(request)):
            agent.check_key(bearer(request))
        agent.put_artifact(digest, await request.body())
        return {"ok": True}

    @app.get("/artifacts/{digest}")
    def get_artifact(digest: str, request: Request) -> Response:
        """A file of a build this agent ran, for the coordinator's store."""
        agent.check_key(bearer(request))
        agent.artifact_path(digest)  # checks the name
        path = agent.jobs.artifact(digest) if agent.jobs is not None else None
        if path is None:
            raise AgentError(404, f"no artifact {digest[:12]} here")
        return FileResponse(path, media_type="application/octet-stream")

    def _jobs() -> Any:
        if agent.jobs is None:
            raise AgentError(404, "this agent runs no jobs (start it with --builds)")
        return agent.jobs

    def _job_call(fn: Any, *args: Any) -> Any:
        from jigworks.remote.jobs import JobError

        try:
            return fn(*args)
        except JobError as e:
            raise AgentError(e.status, str(e)) from None

    @app.post("/jobs", status_code=201)
    async def start_job(request: Request) -> dict[str, Any]:
        agent.check_key(bearer(request))
        return _job_call(_jobs().start, await request.json())

    @app.get("/jobs/{job_id}")
    def get_job(job_id: str, request: Request) -> dict[str, Any]:
        agent.check_key(bearer(request))
        return _job_call(lambda: _jobs().get(job_id).to_json())

    @app.post("/jobs/{job_id}/cancel")
    def cancel_job(job_id: str, request: Request) -> dict[str, Any]:
        agent.check_key(bearer(request))
        return _job_call(_jobs().cancel, job_id)

    @app.get("/jobs/{job_id}/attachments")
    async def job_attachments(job_id: str, request: Request) -> Response:
        agent.check_key(bearer(request))
        data = await asyncio.to_thread(_job_call, _jobs().attachments, job_id)
        return Response(data, media_type="application/gzip")

    @app.post("/stations/{station_id}/canary")
    async def canary(station_id: str, request: Request) -> dict[str, Any]:
        agent.check_key(bearer(request))
        return await asyncio.to_thread(agent.canary, station_id.replace("~", "/"))

    @app.post("/stations/{station_id}/teardown")
    async def teardown(station_id: str, request: Request) -> dict[str, Any]:
        agent.check_key(bearer(request))
        return await asyncio.to_thread(agent.teardown_station, station_id.replace("~", "/"))

    @app.websocket("/leases/{lease_id}/nodes/{role}/console")
    async def console(ws: WebSocket, lease_id: str, role: str) -> None:
        try:
            lease = agent.lease_for(lease_id, bearer(ws))
            node = lease.handle.node(role)
            con = node.console  # opens it if needed
        except (AgentError, KeyError, DriverError) as e:
            await ws.close(code=4404, reason=str(e)[:120])
            return
        await ws.accept()
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        def tap(kind: str, payload: Any) -> None:
            msg = (
                {"t": "data", "d": payload, "at": time.monotonic()}  # when it left the board
                if kind == "data"
                else {"t": "gone", "error": error_json(payload)}
            )
            loop.call_soon_threadsafe(queue.put_nowait, msg)

        backlog = con.subscribe(tap)
        if backlog:
            await ws.send_text(json.dumps({"t": "data", "d": backlog}))

        async def pump_out() -> None:
            while True:
                await ws.send_text(json.dumps(await queue.get()))

        sender = asyncio.create_task(pump_out())
        try:
            while True:
                data = await ws.receive_bytes()
                lease.beat = time.monotonic()
                sent = await asyncio.to_thread(_send, con, data)
                if sent is not None:  # in order with the output, for the coordinator's sent_at
                    queue.put_nowait({"t": "sent", "at": sent})
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            con.unsubscribe(tap)
            sender.cancel()

    return app


def _send(con: Any, data: bytes) -> float | None:
    """Write to the console; when it went out (the agent's clock), or None if it didn't."""
    try:
        con.send(data)
    except DriverError:
        return None  # the "gone" message tells the coordinator
    return con.sent_at


def _lease_token_ok(agent: Agent, presented: str | None) -> bool:
    return presented is not None and any(
        hmac.compare_digest(presented, lz.token) for lz in list(agent.leases.values())
    )
