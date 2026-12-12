"""The coordinator's side of a remote station (D20): the same handle a test gets locally.

:func:`open_remote_station` leases the station from its agent and returns a
:class:`~jigworks.station.handle.StationHandle` whose nodes call the agent over HTTP and whose
consoles stream over a WebSocket. ``expect`` runs here, on the coordinator's copy of the console.
A heartbeat thread keeps the lease; if the agent can't be reached for
:data:`~jigworks.remote.protocol.LOST_S`, every console and pending call fails with
``agent_unreachable`` (a station diagnosis), never a test failure.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from jigworks.remote import protocol
from jigworks.remote.protocol import AgentUnreachable, raise_error
from jigworks.station.drivers import meter_role
from jigworks.station.drivers.base import (
    ActionLog,
    Console,
    DriverError,
    ExpectTimeout,
    FlashImage,
)
from jigworks.station.handle import StationHandle
from jigworks.station.inventory import AgentRef, Device, Station
from jigworks.util.timefmt import parse_duration

# Console replay delay (D20): absorbs this much network jitter. JIGWORKS_CONSOLE_PLAYOUT_S tunes it.
PLAYOUT_S = float(os.environ.get("JIGWORKS_CONSOLE_PLAYOUT_S") or 0.25)
OP_TIMEOUT_S = 900.0  # a flash of a big image through a slow probe


class AgentClient:
    def __init__(self, ref: AgentRef, timeout: float = 15.0):
        self.ref = ref
        self.base = ref.url.rstrip("/")
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        token: str | None = None,
        raw: bytes | None = None,
        timeout: float | None = None,
    ) -> Any:
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        headers = {"Authorization": f"Bearer {token or self.ref.resolved_key()}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                text = resp.read()
                return json.loads(text) if text else None
        except urllib.error.HTTPError as e:
            if method == "HEAD":
                return e.code
            try:
                err = json.loads(e.read()).get("error") or {}
            except ValueError:
                err = {}
            if e.code == 410:
                raise DriverError(
                    f"agent {self.ref.name}: {err.get('message', 'lease gone')}",
                    code="lease_revoked",
                ) from None
            if err.get("type"):
                raise_error(err)
            raise DriverError(
                f"agent {self.ref.name}: HTTP {e.code} on {path}: {err.get('message', '')}",
                code="agent_error",
            ) from None
        except (TimeoutError, urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise AgentUnreachable(
                f"agent {self.ref.name} at {self.base} unreachable: {reason}"
            ) from None

    def has(self, digest: str, token: str) -> bool:
        return self.request("HEAD", f"/artifacts/{digest}", token=token) is None

    def info(self) -> dict[str, Any]:
        return self.request("GET", "/info")


SLOW_HEARTBEAT_S = 2.0  # a heartbeat answered slower than this means the link stalled
PROBE_TIMEOUT_S = 3.0  # asking the agent after an expect timed out


class _Lease:
    """A lease on the agent plus the heartbeat that keeps it."""

    def __init__(self, client: AgentClient, station: Station, holder: str):
        self.client = client
        r = client.request(
            "POST", "/leases", {"station": station.qualified_id, "holder": holder}, timeout=120
        )
        self.id: str = r["lease_id"]
        self.token: str = r["token"]
        self.lost: AgentUnreachable | None = None
        self.on_lost: list[Callable[[AgentUnreachable], None]] = []
        self._stop = threading.Event()
        self._last_ok = time.monotonic()
        # last time a heartbeat failed or crawled: the link, not the board, was in trouble
        self._trouble_at: float | None = None
        self._thread = threading.Thread(target=self._beat, name=f"heartbeat-{self.id}", daemon=True)
        self._thread.start()

    def _beat(self) -> None:
        while not self._stop.wait(protocol.HEARTBEAT_S / 2):
            try:
                self._heartbeat(protocol.HEARTBEAT_S)
            except AgentUnreachable as e:
                if time.monotonic() - self._last_ok > protocol.LOST_S:
                    self._lose(
                        AgentUnreachable(
                            f"{e} for {protocol.LOST_S:g}s: the agent tears the station down"
                        )
                    )
                    return
            except DriverError as e:  # 410: the agent ended the lease (expired, agent restarted)
                self._lose(AgentUnreachable(f"agent {self.client.ref.name}: {e}"))
                return

    def _heartbeat(self, timeout: float) -> None:
        t0 = time.monotonic()
        try:
            self.client.request(
                "POST", f"/leases/{self.id}/heartbeat", {}, token=self.token, timeout=timeout
            )
        except AgentUnreachable:
            self._trouble_at = time.monotonic()
            raise
        now = time.monotonic()
        if now - t0 > SLOW_HEARTBEAT_S:
            self._trouble_at = now  # answered, but late: the link stalled
        self._last_ok = now

    def link_trouble(self, since: float) -> AgentUnreachable | None:
        """Was the link to the agent down or stalled at any point since ``since``?

        Asked when a console ``expect`` times out: a network outage shorter than ``LOST_S``
        doesn't lose the lease, but it does hold up the console, and that must not read as the
        firmware going quiet. Checks the heartbeats seen since then, and asks the agent now.
        """
        if self.lost is not None:
            return self.lost
        if self._trouble_at is not None and self._trouble_at >= since:
            return AgentUnreachable(f"the link to agent {self.client.ref.name} stalled")
        try:
            self._heartbeat(min(PROBE_TIMEOUT_S, protocol.HEARTBEAT_S))
        except AgentUnreachable as e:
            return e
        except DriverError:
            return None  # the agent answered (the lease's fate is the heartbeat thread's call)
        if self._trouble_at is not None and self._trouble_at >= since:
            return AgentUnreachable(f"the link to agent {self.client.ref.name} is slow")
        return None

    def _lose(self, err: AgentUnreachable) -> None:
        if self.lost is None:
            self.lost = err
            for cb in list(self.on_lost):
                cb(err)

    def call(self, path: str, body: Any = None, timeout: float = OP_TIMEOUT_S) -> Any:
        """A node operation; fails as soon as the lease is lost instead of waiting out a timeout."""
        if self.lost is not None:
            raise self.lost
        box: dict[str, Any] = {}
        done = threading.Event()

        def run() -> None:
            try:
                box["r"] = self.client.request(
                    "POST",
                    f"/leases/{self.id}/{path}",
                    body or {},
                    token=self.token,
                    timeout=timeout,
                )
            except BaseException as e:
                box["e"] = e
            finally:
                done.set()

        threading.Thread(target=run, daemon=True).start()
        while not done.wait(0.2):
            if self.lost is not None:
                raise self.lost
        if "e" in box:
            raise box["e"]
        return (box.get("r") or {}).get("result")

    def end(self) -> dict[str, Any] | None:
        self._stop.set()
        if self.lost is not None:
            return None
        try:
            return self.client.request(
                "POST", f"/leases/{self.id}/end", {}, token=self.token, timeout=180
            )
        except DriverError:
            return None  # unreachable or already gone: the agent tears down on its own


class Playout:
    """Delivers console chunks with the spacing they had on the bench host (D20).

    Each chunk carries the agent's arrival time. The first one fixes the offset between the two
    clocks; each chunk is then delivered ``delay`` seconds after its agent time plus that offset. Network jitter below ``delay`` disappears, so a test
    timing two console lines with ``t.clock()`` measures the board, not the Wi-Fi.
    """

    def __init__(self, deliver: Callable[[str, Any], None], delay: float):
        self.deliver = deliver
        self.delay = delay
        self._offset: float | None = None
        self._last_due = 0.0
        self.delivering: float | None = None  # the due time of the item being delivered
        self._q: queue.Queue[tuple[float, str, Any] | None] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="console-playout", daemon=True)
        self._thread.start()

    def push(self, kind: str, payload: Any, at: float | None = None) -> None:
        now = time.monotonic()
        if at is None:
            due = now  # the backlog, or an event without a time: as soon as possible
        else:
            if self._offset is None:
                # Fixed for the life of the stream: re-estimating it (say, from the fastest chunk
                # so far) moves delivery times whenever latency changes, which bunches lines
                # together. A later, faster chunk just waits longer.
                self._offset = now - at
            due = at + self._offset + self.delay
        due = max(due, self._last_due)  # never reorder
        self._last_due = due
        self._q.put((due, kind, payload))

    def local_time(self, at: float | None) -> float | None:
        """An agent time on the delivery timeline (fixing the clocks' offset if nothing has)."""
        if at is None:
            return None
        if self._offset is None:
            self._offset = time.monotonic() - at
        return at + self._offset + self.delay

    def close(self) -> None:
        self._q.put(None)

    def flush(self) -> None:
        """Deliver everything received so far, now (before a ``mark()``)."""
        done = threading.Event()
        self._hurry = True
        self._q.put((0.0, "flushed", done))
        done.wait(5)
        self._hurry = False

    _hurry = False

    def _run(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            due, kind, payload = item
            if kind == "flushed":
                payload.set()
                continue
            while not self._hurry and (wait := due - time.monotonic()) > 0:
                time.sleep(min(wait, 0.01))
            self.delivering = due
            self.deliver(kind, payload)


class RemoteConsole(Console):
    """The coordinator's copy of a console on an agent."""

    name = "console"

    def __init__(self, lease: _Lease, role: str, log_path: Path | None, actions: ActionLog):
        super().__init__(log_path=log_path, actions=actions)
        self._lease = lease
        self._role = role
        self._ws: Any = None
        self._reader: threading.Thread | None = None
        self.port = f"agent://{lease.client.ref.name}/{role}"  # never a local path
        self._playout = Playout(self._deliver, PLAYOUT_S)
        lease.on_lost.append(self._set_gone)

    def _open(self) -> None:
        from websockets.sync.client import connect

        url = (
            self._lease.client.base.replace("http", "ws", 1)
            + f"/leases/{self._lease.id}/nodes/{self._role}/console"
        )
        try:
            self._stack = contextlib.ExitStack()
            self._ws = self._stack.enter_context(
                connect(
                    url,
                    additional_headers={"Authorization": f"Bearer {self._lease.token}"},
                    open_timeout=15,
                    max_size=None,
                )
            )
        except Exception as e:
            raise AgentUnreachable(
                f"console of {self._role} on agent {self._lease.client.ref.name}: {e}"
            ) from None
        self._reader = threading.Thread(
            target=self._read, name=f"console-{self._role}", daemon=True
        )
        self._reader.start()

    def _read(self) -> None:
        ws = self._ws
        try:
            for raw in ws:
                msg = json.loads(raw)
                if msg.get("t") == "data":
                    self._playout.push("data", msg["d"], msg.get("at"))
                elif msg.get("t") == "sent":
                    # the agent wrote it then: on the playout's timeline, like the output it answers
                    sent = self._playout.local_time(msg.get("at"))
                    if sent is not None:
                        self.sent_at = sent
                elif msg.get("t") == "gone":
                    try:
                        raise_error(msg["error"])
                    except DriverError as e:
                        self._playout.push("gone", e)  # after the output before it
        except Exception as e:
            if not self._closed:
                self._set_gone(
                    AgentUnreachable(
                        f"console stream from agent {self._lease.client.ref.name} dropped: {e}"
                    )
                )
            return
        if not self._closed:
            self._set_gone(
                AgentUnreachable(f"agent {self._lease.client.ref.name} closed the console stream")
            )

    def expect(self, pattern: str | re.Pattern[str], timeout: str | float = 10) -> re.Match[str]:
        start = time.monotonic()
        try:
            return super().expect(pattern, timeout)
        except ExpectTimeout as e:
            # Quiet because the board is, or because the network held its output up?
            trouble = self._lease.link_trouble(start)
            if trouble is None:
                raise
            raise AgentUnreachable(
                f"no {e.pattern!r} on the console of {self._role} within {e.timeout:g}s while "
                f"{trouble}"
            ) from e

    def mark(self) -> None:
        self._playout.flush()
        super().mark()

    def _deliver(self, kind: str, payload: Any) -> None:
        if kind == "data":
            # stamped with its slot on the timeline, not the moment the playout got to it
            self._feed(payload.encode("utf-8"), at=self._playout.delivering)
        else:
            self._set_gone(payload)

    def _write(self, data: bytes) -> None:
        if self._lease.lost is not None:
            raise self._lease.lost
        try:
            self._ws.send(data)
        except Exception as e:
            raise AgentUnreachable(
                f"sending to the console on agent {self._lease.client.ref.name}: {e}"
            ) from None

    def _close(self) -> None:
        self._playout.close()
        if self._ws is not None:
            with contextlib.suppress(Exception):
                self._stack.close()


class _RemotePower:
    def __init__(self, node: RemoteNode, driver: str):
        self._node = node
        self.name = driver

    def _op(self, op: str) -> None:
        with self._node.actions.track(f"agent:{self.name}", op):
            self._node._lease.call(f"nodes/{self._node.role}/power/{op}")

    def on(self) -> None:
        self._op("on")

    def off(self) -> None:
        self._op("off")

    def cycle(self) -> None:
        self._op("cycle")


class _RemoteGpio:
    """A node's gpio on the agent. Each call runs there; ``set`` and ``wait_edge`` return times
    on the agent's clock, so their differences measure the board, not the network (D20)."""

    def __init__(self, node: RemoteNode):
        self._node = node

    def _call(self, op: str, body: dict[str, Any], timeout: float = OP_TIMEOUT_S) -> Any:
        return self._node._lease.call(f"nodes/{self._node.role}/gpio/{op}", body, timeout)

    def set(self, name: str, value: int | bool) -> float:
        with self._node.actions.track("agent:gpio", "set", f"{name}={int(bool(value))}"):
            return float(self._call("set", {"line": name, "value": int(bool(value))}))

    def get(self, name: str) -> int:
        with self._node.actions.track("agent:gpio", "get", name):
            return int(self._call("get", {"line": name}))

    def wait_edge(
        self,
        name: str,
        edge: str = "both",
        timeout: str | float = 1.0,
        after: float | None = None,
    ) -> float:
        seconds = parse_duration(timeout)
        with self._node.actions.track("agent:gpio", "wait_edge", f"{name} {edge}"):
            return float(
                self._call(
                    "wait_edge",
                    {"line": name, "edge": edge, "timeout": seconds, "after": after},
                    timeout=seconds + OP_TIMEOUT_S,
                )
            )

    def close(self) -> None:
        pass  # the agent releases the lines when the lease ends


class _RemoteMeter:
    """A node's meter on the agent: ``sample`` runs there and the series comes back whole."""

    def __init__(self, node: RemoteNode, driver: str):
        self._node = node
        self.name = driver

    def sample(self, rate: str | float = "10kHz", duration: str | float = "1s") -> Any:
        from jigworks.station.drivers.meter import Series

        seconds = parse_duration(duration)
        with self._node.actions.track("agent:meter", "sample", f"{rate} {seconds:g}s"):
            wire = self._node._lease.call(
                f"nodes/{self._node.role}/meter/sample",
                {"rate": rate, "duration": seconds},
                seconds + OP_TIMEOUT_S,
            )
        return Series.from_wire(wire)

    def read(self, duration: str | float = "10ms") -> float:
        seconds = parse_duration(duration)
        return float(
            self._node._lease.call(
                f"nodes/{self._node.role}/meter/read",
                {"duration": seconds},
                seconds + OP_TIMEOUT_S,
            )
        )

    def close(self) -> None:
        pass


class RemoteNode:
    """A node on an agent: the interface of :class:`~jigworks.station.handle.Node`."""

    image: FlashImage | None = None

    def __init__(
        self,
        lease: _Lease,
        role: str,
        device: Device,
        labels: dict[str, str],
        actions: ActionLog,
        log_path: Path | None,
    ):
        self._lease = lease
        self.role = role
        self.target = device.target
        self.labels = labels
        self.actions = actions
        self.allow_protection_writes = device.allow_protection_writes
        from jigworks.station.linux import BOOTLOADER_FLASH

        self.flash_driver = device.flash.driver if device.flash is not None else None
        self.bootloader = self.flash_driver in BOOTLOADER_FLASH
        driver = device.power.driver if device.power else "none"
        self.power: Any = _RemotePower(self, driver)
        self._console = (
            RemoteConsole(lease, role, log_path, actions)
            if device.console and device.console.driver != "none"
            else None
        )
        self._dut_id: str | None = None
        self._gpio = _RemoteGpio(self) if device.gpio and device.gpio.driver != "none" else None
        self._meter: _RemoteMeter | None = None  # set by open_remote_station

    @property
    def meter(self) -> Any:
        if self._meter is None:
            raise DriverError(f"node {self.role!r} has no meter", code="no_meter")
        return self._meter

    @property
    def gpio(self) -> Any:
        if self._gpio is None:
            raise DriverError(f"node {self.role!r} has no gpio", code="no_gpio")
        return self._gpio

    @property
    def console(self) -> Console:
        if self._console is None:
            raise DriverError(f"node {self.role!r} has no console", code="no_console")
        if not self._console.is_open:
            self._console.open()
        return self._console

    @property
    def has_console(self) -> bool:
        return self._console is not None

    def flash(self, image: FlashImage) -> None:
        from jigworks.station.guard import guard

        # The agent checks too (it owns the board); checking here saves the upload.
        guard(image, allow=self.allow_protection_writes, where=f"node {self.role!r}")
        from jigworks.station.drivers import flash_files

        # only what the board's flash driver reads (a Linux artifact's kernels and FITs: no)
        files = self._upload(
            FlashImage(image.artifact, flash_files(self.flash_driver, dict(image.files)))
        )
        if self._console is not None and self._console.is_open:
            self._console.mark()
        with self.actions.track("agent:flash", "flash", image.artifact or ""):
            self._lease.call(
                f"nodes/{self.role}/flash", {"artifact": image.artifact, "files": files}
            )

    def _upload(self, image: FlashImage) -> dict[str, str]:
        files = {}
        with self.actions.track("agent", "upload", image.artifact or ""):
            for rel, path in image.files.items():
                data = Path(path).read_bytes()
                digest = hashlib.sha256(data).hexdigest()
                if not self._lease.client.has(digest, self._lease.token):
                    self._lease.client.request(
                        "PUT",
                        f"/artifacts/{digest}",
                        raw=data,
                        token=self._lease.token,
                        timeout=300,
                    )
                files[rel] = digest
        return files

    def oeqa(self, export: Path, suites: list[str], timeout: float) -> dict[str, Any]:
        """The agent runs Yocto's exported tests against the board: its link to it is there."""
        files = self._upload(FlashImage(None, {"testexport.tar.gz": export}))
        with self.actions.track("agent:oetest", "run", " ".join(suites)):
            return self._lease.call(
                f"nodes/{self.role}/oeqa",
                {"files": files, "suites": suites, "timeout": timeout},
                timeout=timeout + 120,
            )

    def erase(self) -> None:
        with self.actions.track("agent:flash", "erase"):
            self._lease.call(f"nodes/{self.role}/erase")

    def reset(self) -> None:
        if self._console is not None and self._console.is_open:
            self._console.mark()
        with self.actions.track("agent:flash", "reset"):
            self._lease.call(f"nodes/{self.role}/reset")

    @property
    def dut_id(self) -> str | None:
        if self._dut_id is None:
            try:
                self._dut_id = self._lease.call(f"nodes/{self.role}/device_id")
            except DriverError:
                return None
        return self._dut_id

    def close(self) -> None:
        if self._console is not None:
            self._console.close()

    def self_check(self) -> list[tuple[str, bool, str]]:
        return [tuple(c) for c in self._lease.call(f"nodes/{self.role}/self_check")]  # type: ignore[misc]


class RemoteStationHandle(StationHandle):
    lease: _Lease | None = None

    def close(self) -> None:
        super().close()
        if self.lease is not None:
            res = self.lease.end()
            self.lease = None
            if res and res.get("actions") and self.attachments is not None:
                with contextlib.suppress(OSError):
                    (self.attachments / "agent-actions.log").write_text(res["actions"])


def open_remote_station(
    station: Station,
    attachments: Path | None = None,
    actions: ActionLog | None = None,
    roles: dict[str, Device] | None = None,
    open_consoles: bool = True,
    holder: str = "coordinator",
    log_names: dict[str, str] | None = None,
) -> StationHandle:
    assert station.agent is not None
    actions = actions or ActionLog(path=attachments / "driver-actions.log" if attachments else None)
    client = AgentClient(station.agent)
    with actions.track(f"agent:{station.agent.name}", "lease", station.qualified_id):
        lease = _Lease(client, station, holder)
    nodes: dict[str, Any] = {}
    for role, device in (roles or {d.role: d for d in station.devices}).items():
        log_role = (log_names or {}).get(role, role)
        log = attachments / f"console-{log_role}.log" if attachments else None
        nodes[role] = RemoteNode(lease, role, device, station.device_labels(device), actions, log)
    for inst in station.instruments:
        if inst.kind == "meter" and meter_role(station, inst) in nodes:
            node = nodes[meter_role(station, inst)]
            node._meter = _RemoteMeter(node, inst.driver)
    handle = RemoteStationHandle(
        id=station.qualified_id,
        nodes=nodes,
        actions=actions,
        station=station,
        attachments=attachments,
    )
    handle.lease = lease
    if open_consoles:
        try:
            for n in nodes.values():
                if n.has_console:
                    n.console.open()
        except Exception:
            handle.close()
            raise
    return handle


def remote_teardown(station: Station, attachments: Path | None = None) -> tuple[bool, str]:
    """Station teardown through the agent: ends any lease the coordinator left, then tears down."""
    assert station.agent is not None
    try:
        r = AgentClient(station.agent).request(
            "POST", f"/stations/{station.qualified_id.replace('/', '~')}/teardown", {}, timeout=180
        )
    except DriverError as e:
        # Unreachable: the agent tears down on its own when the lease's heartbeats stop (D19).
        return False, str(e)
    if attachments is not None and r.get("actions"):
        attachments.mkdir(parents=True, exist_ok=True)
        (attachments / "station-teardown.log").write_text(r["actions"])
    return bool(r.get("ok")), r.get("message", "")


def remote_canary(station: Station, workdir: Path) -> tuple[bool, str, float, str | None]:
    """Run the station's canary on its agent (the image lives there)."""
    assert station.agent is not None
    try:
        r = AgentClient(station.agent).request(
            "POST", f"/stations/{station.qualified_id.replace('/', '~')}/canary", {}, timeout=600
        )
    except DriverError as e:
        return False, str(e), 0.0, e.code
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "driver-actions.log").write_text(r.get("actions") or "")
    return bool(r["ok"]), r["message"], float(r["duration_s"]), r.get("code")
