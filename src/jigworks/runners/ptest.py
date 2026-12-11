"""The ``ptest`` runner: boot a Yocto image, run ``ptest-runner`` in it, and turn its output into
cases (decision 0011, sections 5 and 6).

The boot is verified in stages, each with its own timeout: the kernel (``Linux version``), then
userspace (a login prompt), then a shell (``root`` logs in without a password, as images with
``empty-root-password`` allow). A stage that doesn't arrive names itself (``kernel_timeout``,
``login_timeout``, ``shell_timeout``): station-kind, so a boot failure is ``broken``, never
``failed``.

``ptest-runner`` runs on the console with the test's ``args`` and ``packages`` (none: every
installed ptest). Per package it prints ``BEGIN:``, its cases as ``PASS:``/``FAIL:``/``SKIP:``,
``DURATION:`` and ``END:``; each package becomes a group ``ptest:<package>`` of its cases.
"""

from __future__ import annotations

import contextlib
import re
import shlex
import time
from dataclasses import dataclass
from pathlib import Path

from jigworks.plan.models import Test
from jigworks.records.models import (
    CaseRecord,
    DiagnosisRecord,
    MeasurementRecord,
    PhaseRecord,
    TestRecord,
)
from jigworks.runners.caseutil import rollup
from jigworks.runners.spec import AttemptSpec, node_images
from jigworks.station.drivers.base import DriverError, ExpectTimeout
from jigworks.station.handle import StationHandle
from jigworks.util.timefmt import iso


@dataclass(frozen=True)
class Stage:
    name: str
    pattern: str
    timeout_s: float
    code: str


# TCG emulation of aarch64 on x86-64 reaches the login prompt in 15-20 s (decision 0011,
# section 7); the limits leave room for a loaded machine
BOOT_STAGES = (
    Stage("kernel", r"Linux version \S+", 60, "kernel_timeout"),
    Stage("login", r"login: ?", 300, "login_timeout"),
)
PROMPT = "JW-SHELL# "
SHELL_TIMEOUT_S = 30
RC_RX = r"JW-PTEST-RC=(\d+)"


class BootFailed(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def boot_to_shell(station: StationHandle, role: str = "dut") -> float:
    """Power the node on and wait for each boot stage, then log in as root and set a known
    prompt. Returns the seconds to the shell; raises ``BootFailed`` naming the stage."""
    node = station.nodes[role]
    console = node.console
    t0 = time.monotonic()
    node.power.on()
    for stage in BOOT_STAGES:
        try:
            console.expect(stage.pattern, timeout=stage.timeout_s)
        except ExpectTimeout as e:
            raise BootFailed(
                stage.code, f"no {stage.name} within {stage.timeout_s:.0f}s ({e})"
            ) from e
    try:
        # a newline first: getty answers it with a fresh prompt, and whatever the console sent
        # before (its primer, line noise) isn't taken for the user name
        console.send("\n")
        console.expect(r"login: ?", timeout=SHELL_TIMEOUT_S)
        console.send("root\n")
        console.expect(r"# ", timeout=SHELL_TIMEOUT_S)
        # kernel messages stay off the console; a prompt nothing else prints
        console.send(f"dmesg -n 1; PS1='{PROMPT}'\n")
        console.expect(re.escape(PROMPT), timeout=SHELL_TIMEOUT_S)
    except ExpectTimeout as e:
        raise BootFailed(
            "shell_timeout", f"no shell within {SHELL_TIMEOUT_S}s of the login prompt ({e})"
        ) from e
    return time.monotonic() - t0


_LINE_RX = re.compile(r"^(BEGIN|END|PASS|FAIL|SKIP|DURATION|TIMEOUT|ERROR): ?(.*)$")


def _package(path: str) -> str:
    """``/usr/lib/zlib/ptest`` -> ``zlib``."""
    parts = [p for p in path.strip().split("/") if p]
    if len(parts) >= 2 and parts[-1] == "ptest":
        return parts[-2]
    return parts[-1] if parts else path.strip()


def parse(output: str) -> list[CaseRecord]:
    """ptest-runner's output -> a group ``ptest:<package>`` of cases per package."""
    groups: list[CaseRecord] = []
    current: CaseRecord | None = None
    status = {"PASS": "passed", "FAIL": "failed", "SKIP": "skipped"}
    for raw in output.splitlines():
        m = _LINE_RX.match(raw.strip("\r\x00 "))
        if not m:
            continue
        tag, rest = m.groups()
        rest = rest.strip()
        if tag == "BEGIN":
            current = CaseRecord(name=f"ptest:{_package(rest)}")
            groups.append(current)
        elif current is None:
            continue
        elif tag in status:
            current.children.append(CaseRecord(name=rest or "?", status=status[tag]))  # type: ignore[arg-type]
        elif tag == "DURATION":
            with contextlib.suppress(ValueError):
                current.duration_ms = int(float(rest) * 1000)
        elif tag in ("TIMEOUT", "ERROR"):
            current.children.append(
                CaseRecord(name=tag.lower(), status="failed", message=rest or tag)
            )
        elif tag == "END":
            if not current.children:
                current.status = "passed"  # a package that ran and printed no cases
            current = None
    if current is not None:  # cut off mid-package
        current.children.append(
            CaseRecord(name="incomplete", status="failed", message="no END: line")
        )
    return groups


def _seconds(name: str, value: float) -> MeasurementRecord:
    return MeasurementRecord(
        name=name, value=round(value, 3), unit="s", display_unit="s", outcome="pass"
    )


def run(spec: AttemptSpec, station: StationHandle, record: TestRecord) -> TestRecord:
    test = Test.model_validate(spec.test)
    attachments = Path(spec.attempt_dir) / "attachments"
    t0 = time.monotonic()
    role = next(iter(spec.nodes), "dut")
    node = station.nodes[role]
    image = node_images(spec, station)
    boot = PhaseRecord(name="boot", kind="setup", started_at=iso())
    record.phases.append(boot)
    try:
        if image is None:
            raise DriverError("the test has no image to boot", code="bad_config")
        node.flash(image)
        boot_s = boot_to_shell(station, role)
    except (BootFailed, DriverError) as e:
        if isinstance(e, BootFailed):
            diag = DiagnosisRecord(code=e.code, kind="station", message=str(e), phase="boot")
        else:
            from jigworks.testkit.diagnosers import diagnose_exception

            diag = diagnose_exception(e, "boot", "setup", node.console.received_any)
        record.status = "broken"
        record.message = boot.message = str(e)
        record.diagnoses.append(diag)
        boot.result = "error"
        boot.duration_ms = int((time.monotonic() - t0) * 1000)
        return record
    boot.duration_ms = int(boot_s * 1000)
    boot.measurements.append(_seconds("boot_time", boot_s))

    main = PhaseRecord(name="ptest", started_at=iso())
    record.phases.append(main)
    t1 = time.monotonic()
    console = node.console
    cmd = shlex.join(["ptest-runner", *test.args, *test.packages])
    start = len(console.output)
    console.send(f"{cmd}; echo JW-PTEST-RC=$?\n")
    remaining = max(30.0, spec.timeout_s - (time.monotonic() - t0) - 15)
    rc: int | None = None
    with contextlib.suppress(ExpectTimeout):
        rc = int(console.expect(RC_RX, timeout=remaining).group(1))
    output = console.output[start:]
    (attachments / "ptest.log").write_text(output)
    record.attachments.append("attachments/ptest.log")
    record.cases = parse(output)
    main.duration_ms = int((time.monotonic() - t1) * 1000)
    main.measurements.append(_seconds("ptest_time", time.monotonic() - t1))
    if rc is None:
        msg = f"ptest-runner didn't finish within {remaining:.0f}s"
        record.diagnoses.append(
            DiagnosisRecord(code="timeout", kind="code", message=msg, phase="ptest")
        )
        record.status, record.message, main.result = "failed", msg, "fail"
        return record
    if not record.cases:
        msg = f"ptest-runner ran no ptests (exit {rc}): are they installed? see ptest.log"
        record.diagnoses.append(
            DiagnosisRecord(code="no_results", kind="test", message=msg, phase="ptest")
        )
        record.status, record.message, main.result = "broken", msg, "error"
        return record
    status = rollup(record.cases)
    if rc != 0 and status != "failed":
        status = "failed"
        record.message = f"ptest-runner exited {rc}"
    record.status = status  # type: ignore[assignment]
    main.result = "fail" if status == "failed" else "continue"
    failed = [p for c in record.cases for p, leaf in c.leaves() if leaf.status == "failed"]
    if failed:
        more = "..." if len(failed) > 3 else ""
        record.message = f"{len(failed)} failed: {', '.join(failed[:3])}{more}"
    return record
