"""Diagnoses: structured explanations that decide ``broken`` (not the code's fault) vs ``failed``.

Built-in diagnosers map driver errors to station-kind diagnoses. Projects add their own with
``@diagnoses(fn)`` on a phase or ``test(..., diagnosers=[fn])``.
"""

from __future__ import annotations

import traceback
from dataclasses import dataclass

from jigworks.records.models import DiagnosisRecord
from jigworks.station.drivers.base import DeviceGone, DriverError, ExpectTimeout

# driver error code -> (diagnosis code, kind)
STATION_CODES: dict[str, tuple[str, str]] = {
    "flash_failed": ("flash_failed", "station"),
    "erase_failed": ("flash_failed", "station"),
    # Linux boards (decision 0012): the write to the eMMC, or U-Boot before it
    "image_write_failed": ("image_write_failed", "station"),
    "bootloader_timeout": ("bootloader_timeout", "station"),
    "recovery_timeout": ("recovery_timeout", "station"),
    "unexpected_reset": ("unexpected_reset", "station"),
    "reset_failed": ("reset_failed", "station"),
    "power_failed": ("power_failed", "station"),
    "device_gone": ("device_gone", "station"),
    "port_not_enumerating": ("port_not_enumerating", "station"),
    "console_open_failed": ("console_open_failed", "station"),
    "tool_missing": ("tool_missing", "station"),
    "tool_timeout": ("tool_timeout", "station"),
    "lease_revoked": ("lease_revoked", "station"),
    # Remote agent (D19): the network or the agent, never the code.
    "agent_unreachable": ("agent_unreachable", "station"),
    "agent_error": ("agent_error", "station"),
    "station_busy": ("station_busy", "station"),
    "sim_setup_failed": ("sim_setup_failed", "station"),
    "network_setup_failed": ("network_setup_failed", "station"),
    "unknown_driver": ("unknown_driver", "test"),
    "bad_config": ("bad_config", "test"),
    "not_supported": ("unsupported_driver_call", "test"),
    "no_console": ("no_console", "test"),
    "no_gpio": ("no_gpio", "test"),
    "gpio_failed": ("gpio_failed", "station"),
    "no_meter": ("no_meter", "test"),
    "meter_failed": ("meter_failed", "station"),
    # No edge from the board: like an expect timeout, the firmware didn't answer.
    "edge_timeout": ("edge_timeout", "code"),
    # The image would lock the part (station/guard.py): the code asked for it.
    "guardrail_refused": ("guardrail_refused", "code"),
}


@dataclass
class Diagnosis:
    """What a project diagnoser returns."""

    code: str
    kind: str  # station | code | test | info
    message: str = ""

    def record(self, phase: str | None) -> DiagnosisRecord:
        return DiagnosisRecord(code=self.code, kind=self.kind, message=self.message, phase=phase)  # type: ignore[arg-type]


def diagnose_exception(
    err: BaseException, phase: str, phase_kind: str, console_ever_spoke: bool
) -> DiagnosisRecord:
    """Built-in diagnosis of an exception raised by a phase."""
    if isinstance(err, ExpectTimeout):
        if not err.received_any and not console_ever_spoke:
            return DiagnosisRecord(
                code="console_silent", kind="station", message=str(err), phase=phase
            )
        if phase_kind == "setup":
            return DiagnosisRecord(
                code="boot_banner_missing", kind="station", message=str(err), phase=phase
            )
        if err.silent:
            # The console spoke earlier and then went completely silent: a hung firmware looks
            # the same as a target that lost power behind a connected probe. Station-kind, so
            # the job is retried; twice with healthy canaries -> hang_confirmed (decision 0004).
            return DiagnosisRecord(
                code="console_went_silent", kind="station", message=str(err), phase=phase
            )
        return DiagnosisRecord(code="expect_timeout", kind="code", message=str(err), phase=phase)
    if isinstance(err, DeviceGone):
        return DiagnosisRecord(code=err.code, kind="station", message=str(err), phase=phase)
    if isinstance(err, DriverError):
        code, kind = STATION_CODES.get(err.code, (err.code, "station"))
        msg = str(err) + (f"\n{err.detail}" if err.detail else "")
        return DiagnosisRecord(code=code, kind=kind, message=msg, phase=phase)  # type: ignore[arg-type]
    if isinstance(err, AssertionError):
        return DiagnosisRecord(
            code="assertion_failed",
            kind="code",
            message=str(err) or "assertion failed",
            phase=phase,
        )
    if isinstance(err, TimeoutError):
        kind = "station" if phase_kind == "setup" else "code"
        return DiagnosisRecord(
            code="timeout", kind=kind, message=str(err) or "test timed out", phase=phase
        )  # type: ignore[arg-type]
    tb = "".join(traceback.format_exception(type(err), err, err.__traceback__)[-6:])
    return DiagnosisRecord(
        code="test_error", kind="test", message=f"{type(err).__name__}: {err}\n{tb}", phase=phase
    )


def status_from(diagnoses: list[DiagnosisRecord], any_failure: bool) -> str:
    """``broken`` if any station or test diagnosis, else ``failed`` if anything failed, else ``passed``."""
    if any(d.kind in ("station", "test") for d in diagnoses):
        return "broken"
    if any_failure or any(d.kind == "code" for d in diagnoses):
        return "failed"
    return "passed"
