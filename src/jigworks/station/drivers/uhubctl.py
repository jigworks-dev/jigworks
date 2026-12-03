"""``uhubctl`` power driver: per-port USB power switching."""

from __future__ import annotations

import re
import shutil
import time

from jigworks.station.drivers.base import ActionLog, DriverError, Exec, default_exec


def uhubctl_path() -> str | None:
    """uhubctl, also where distros install it outside a normal user's PATH (Debian: /usr/sbin)."""
    return shutil.which("uhubctl") or shutil.which(
        "uhubctl", path="/usr/local/sbin:/usr/sbin:/sbin"
    )


class UhubctlPower:
    name = "uhubctl"

    def __init__(
        self,
        hub: str,
        port: int | str,
        actions: ActionLog | None = None,
        exec_: Exec = default_exec,
        sudo: bool = False,
        off_time: float = 5.0,  # 2s left an nRF52840 DK's J-Link in the wrong mode in 4 of 8 cycles
        **_: object,
    ):
        self.hub = str(hub)
        self.port = str(port)
        self.actions = actions or ActionLog()
        self.exec = exec_
        self.sudo = sudo
        self.off_time = float(off_time)

    def _argv(self, action: str | None) -> list[str]:
        argv = [uhubctl_path() or "uhubctl", "-l", self.hub, "-p", self.port]
        if action:
            argv += ["-a", action]
        return (["sudo", "-n"] if self.sudo else []) + argv

    def _do(self, action: str) -> None:
        with self.actions.track(self.name, action, f"hub {self.hub} port {self.port}"):
            res = self.exec(self._argv(action), 20)
            if res.returncode != 0:
                raise DriverError(
                    f"uhubctl {action} failed on hub {self.hub} port {self.port}: {res.output.strip()[-300:]}",
                    code="power_failed",
                )
            state = self._parse_state(res.output)
            want = {"on": True, "off": False}.get(action)
            if want is not None and state is not None and state != want:
                raise DriverError(
                    f"uhubctl reports hub {self.hub} port {self.port} still {'on' if state else 'off'}",
                    code="power_failed",
                )

    def _parse_state(self, output: str) -> bool | None:
        # uhubctl prints "New status ..." followed by "  Port 3: 0000 off"
        rows = re.findall(rf"^\s*Port {re.escape(self.port)}:\s+\w+\s+(\w+)", output, re.MULTILINE)
        if not rows:
            return None
        return rows[-1] != "off"

    def on(self) -> None:
        self._do("on")

    def off(self) -> None:
        self._do("off")

    def cycle(self) -> None:
        self.off()
        time.sleep(self.off_time)
        self.on()

    def is_on(self) -> bool | None:
        res = self.exec(self._argv(None), 20)
        return self._parse_state(res.output) if res.returncode == 0 else None

    def self_check(self) -> list[tuple[bool, str]]:
        if uhubctl_path() is None:
            return [(False, "uhubctl is not installed")]
        res = self.exec(self._argv(None), 20)
        if res.returncode != 0 or "No compatible devices" in res.output:
            hint = ""
            if "ermission" in res.output or "No compatible devices" in res.output:
                hint = " (needs root or a udev rule for the hub, or sudo: true with passwordless sudo for uhubctl)"
            return [
                (False, f"uhubctl cannot see hub {self.hub}: {res.output.strip()[-200:]}{hint}")
            ]
        if self._parse_state(res.output) is None:
            return [(False, f"hub {self.hub} has no port {self.port}")]
        return [(True, f"power via uhubctl hub {self.hub} port {self.port}")]
