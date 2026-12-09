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


# Output that means the chip refuses the debugger (a new nRF5340, or one locked by firmware):
# nothing flashes until it's unlocked, which erases it. Nordic's tools say "recover".
LOCKED_PATTERNS = [
    r"AP-?Protect",
    r"readback protection",
    r"NotAvailableBecauseProtection",
    r"access port is (currently )?closed",
]
UNLOCK_HINT = (
    "the chip is protected (AP-Protect): unlock it once with `nrfutil device recover"
    "{serial}`, which erases it"
)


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
                tool = argv[0].rsplit("/", 1)[-1] if argv else self.name
                if any(re.search(p, out, re.IGNORECASE) for p in LOCKED_PATTERNS):
                    serial = getattr(self, "serial", None)
                    hint = UNLOCK_HINT.format(serial=f" --serial-number {serial}" if serial else "")
                    raise DriverError(
                        f"{self.name} {action} failed ({tool}): {hint}",
                        code=code,
                        detail=out[-2000:],
                    )
                last = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip()), "")
                raise DriverError(
                    f"{self.name} {action} failed ({tool}, exit {res.returncode})"
                    + (f": {last[:200]}" if last else ""),
                    code=code,
                    detail=out[-2000:],
                )
            return res.output
