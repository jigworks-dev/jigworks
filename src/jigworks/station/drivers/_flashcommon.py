"""Shared plumbing for flash drivers that shell out to a tool."""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence

from jigworks.station.drivers.base import ActionLog, DeviceGone, DriverError, Exec, default_exec

# Output that means the probe or board isn't there, as opposed to a failed write.
GONE_PATTERNS = [
    r"no (debug )?probes? (were )?(found|connected)",
    r"no devices? (were )?found",
    r"could not find (the )?device",
    r"serial number .* not found",
    r"unable to connect to .*probe",
    r"failed to connect to esp32",
    r"could not open port",
    r"no such file or directory: '/dev/",
    r"No J-Link found",
    r"device not found",
]


class ToolFlash:
    name = "tool"

    def __init__(self, actions: ActionLog | None, exec_: Exec = default_exec, timeout: float = 180):
        self.actions = actions or ActionLog()
        self.exec = exec_
        self.timeout = timeout

    def run(self, action: str, argv: Sequence[str], code: str, timeout: float | None = None) -> str:
        with self.actions.track(self.name, action, shlex.join(argv)):
            res = self.exec(argv, timeout or self.timeout)
            if res.returncode != 0:
                out = res.output.strip()
                if any(re.search(p, out, re.IGNORECASE) for p in GONE_PATTERNS):
                    raise DeviceGone(
                        f"{self.name} {action}: probe or board not found", detail=out[-2000:]
                    )
                raise DriverError(
                    f"{self.name} {action} failed (exit {res.returncode})",
                    code=code,
                    detail=out[-2000:],
                )
            return res.output
