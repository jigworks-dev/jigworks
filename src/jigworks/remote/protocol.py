"""The remote agent protocol (decision D18), shared by ``jigworks agent`` and the coordinator.

* **HTTP, one call per node operation**: ``POST /leases/{lease}/nodes/{role}/power/on``,
  ``.../flash``, ``.../reset``. The agent runs its own :class:`~jigworks.station.handle.Node`, so
  guardrails, console handover around power cycles and the shared-port dance happen where the
  board is.
* **A WebSocket per console** (``/leases/{lease}/nodes/{role}/console``): console text from the
  agent (everything since the lease began, then live), bytes to send from the coordinator. The
  coordinator's console keeps the buffer, so ``expect`` and the console log work as locally.
* **Artifacts by hash**: ``HEAD``/``PUT /artifacts/{sha256}``; a flash names files by hash, and the
  agent keeps a cache.
* **Leases and heartbeats**: the coordinator leases a station for a job and heartbeats it every
  :data:`HEARTBEAT_S`. With no heartbeat for :data:`LOST_S` the agent runs station teardown and
  frees the station on its own (D19). The agent registers with the coordinator (an ``agent``
  token) and re-registers every :data:`HEARTBEAT_S` as its own heartbeat.

Driver errors cross the wire as ``{"error": {"type", "code", "message", "detail", ...}}`` and are
raised again on the coordinator as the same exception types, so diagnoses don't change. A
coordinator that can't reach the agent raises ``agent_unreachable`` (a station diagnosis).
"""

from __future__ import annotations

import os
from typing import Any

from jigworks.station.drivers.base import (
    DeviceGone,
    DriverError,
    ExpectTimeout,
    NotSupported,
)

PROTOCOL_VERSION = 1
# D19: no heartbeat for LOST_S and the other side is gone. JIGWORKS_AGENT_LOST_S shortens it for
# tests (the test process is a child of the coordinator, so it has to be the environment).
LOST_S = float(os.environ.get("JIGWORKS_AGENT_LOST_S") or 15.0)
HEARTBEAT_S = min(5.0, LOST_S / 3)


def error_json(err: BaseException) -> dict[str, Any]:
    if isinstance(err, ExpectTimeout):
        kind = "ExpectTimeout"
    elif isinstance(err, DeviceGone):
        kind = "DeviceGone"
    elif isinstance(err, NotSupported):
        kind = "NotSupported"
    elif isinstance(err, DriverError):
        kind = "DriverError"
    else:
        kind = "Exception"
    return {
        "type": kind,
        "code": getattr(err, "code", "agent_error"),
        "message": str(err),
        "detail": getattr(err, "detail", None),
    }


def raise_error(e: dict[str, Any]) -> None:
    kind, code, message, detail = (
        e.get("type"),
        e.get("code"),
        e.get("message", ""),
        e.get("detail"),
    )
    if kind == "DeviceGone":
        raise DeviceGone(message, code=code or "device_gone", detail=detail)
    if kind == "NotSupported":
        raise NotSupported(message)
    if kind in ("DriverError", "ExpectTimeout"):
        raise DriverError(message, code=code, detail=detail)
    # An agent bug: not the station's fault, not the code's.
    raise DriverError(f"agent error: {message}", code="agent_error", detail=detail)


class AgentUnreachable(DriverError):
    code = "agent_unreachable"

    def __init__(self, message: str, detail: str | None = None):
        super().__init__(message, code="agent_unreachable", detail=detail)
