"""Run an ESP-IDF Unity test app from a Jigworks test (Phase 2b D28).

ESP-IDF's unit test apps (``unity_run_menu()``) wait on the console for a selection: ``*``
for every test, ``[tag]`` (``![tag]`` for the rest), or ``"name"``. ``run`` makes the selection,
reads each ``file:line:name:PASS|FAIL|IGNORE`` result, records them as cases of the test
record, and fails the phase when any Unity test fails::

    from jigworks.testkit import phase, test, unity

    @phase
    def unit_tests(t):
        unity.run(t, "[nvs]", timeout="30s")

    TEST = test(phases=[unit_tests])

The test app's own menu does the selecting, so tests that reset the chip (``[leaks]`` and
multi-stage tests) and ``[multi_device]`` tests aren't supported: select them out with a tag.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from jigworks.records.models import CaseRecord, Status
from jigworks.station.drivers.base import ExpectTimeout
from jigworks.util.timefmt import parse_duration

if TYPE_CHECKING:
    from jigworks.testkit.context import TestContext

_COLOR = r"(?:\x1b\[[0-9;]*m)?"
_RESULT = (
    rf"^(?P<file>[^\r\n:]+):(?P<line>\d+):(?P<name>[^\r\n]+?):{_COLOR}"
    rf"(?P<status>PASS|FAIL|IGNORE){_COLOR}(?::(?P<message>[^\r\n]*))?\r?$"
)
_SUMMARY = r"^(?P<tests>\d+) Tests (?P<failures>\d+) Failures (?P<ignored>\d+) Ignored"
_RUNNING = r"^Running (?P<running>[^\r\n]+?)\.\.\.\r?$"
_CRASH = (
    r"(?P<crash>Guru Meditation Error[^\r\n]*|abort\(\) was called[^\r\n]*"
    r"|\*\*\*ERROR\*\*\* A stack overflow[^\r\n]*|Rebooting\.\.\.)"
)
_EVENT = re.compile("|".join([_RESULT, _SUMMARY, _RUNNING, _CRASH]), re.MULTILINE)
_MENU_END = re.compile(r"Enter test for running\.")
_STATUS: dict[str, Status] = {"PASS": "passed", "FAIL": "failed", "IGNORE": "skipped"}


@dataclass
class UnityCase:
    name: str
    status: Status
    file: str = ""
    line: int = 0
    message: str | None = None
    duration_ms: int = 0


@dataclass
class UnityResult:
    cases: list[UnityCase] = field(default_factory=list)
    crashed: str | None = None  # the crash line, when the app crashed mid-test

    @property
    def failed(self) -> list[UnityCase]:
        return [c for c in self.cases if c.status == "failed"]

    @property
    def ok(self) -> bool:
        return not self.failed and self.crashed is None


class UnityError(AssertionError):
    """Unity tests failed or the app crashed; the phase fails (code, not station)."""


def wait_for_menu(console: Any, timeout: str | float = "30s", nudge: float = 2.0) -> None:
    """Press enter until the test menu is printed. Works after boot ("Press ENTER to see the
    list of tests.") and between runs ("Enter next test, or 'enter' to see menu")."""
    deadline = time.monotonic() + parse_duration(timeout)
    while True:
        console.send("\n")
        try:
            console.expect(_MENU_END, timeout=min(nudge, max(0.1, deadline - time.monotonic())))
            return
        except ExpectTimeout:
            if time.monotonic() >= deadline:
                raise


def run(
    t: TestContext,
    select: str = "*",
    *,
    timeout: str | float = "60s",
    menu_timeout: str | float = "30s",
    group: str = "unity",
    node: str | None = None,
    allow_empty: bool = False,
) -> UnityResult:
    """Run the Unity tests ``select`` picks; record them as cases under ``group``.

    ``timeout`` is per test: the longest wait for the next result. Raises ``UnityError`` if a
    test failed or the app crashed, after recording what ran, and when the selection ran no
    tests (a misspelt tag, or test cases the linker dropped) unless ``allow_empty``."""
    console = (t.node(node) if node else t.dut).console
    wait_for_menu(console, menu_timeout)
    result = collect(console, select, timeout)
    t.add_cases(group, [_case_record(c) for c in result.cases])
    if result.crashed:
        raise UnityError(f"the test app crashed: {result.crashed}")
    if not result.cases and not allow_empty:
        raise UnityError(
            f"no Unity test matched {select!r}: check the selection, and that the test "
            "app's components are linked whole (WHOLE_ARCHIVE), or TEST_CASEs are dropped"
        )
    if result.failed:
        names = ", ".join(f"{c.name!r}" for c in result.failed[:5])
        more = f" and {len(result.failed) - 5} more" if len(result.failed) > 5 else ""
        first = result.failed[0].message
        raise UnityError(
            f"{len(result.failed)} of {len(result.cases)} Unity tests failed: {names}{more}"
            + (f" ({first})" if first else "")
        )
    return result


def collect(console: Any, select: str, timeout: str | float = "60s") -> UnityResult:
    """Send the selection and read results until Unity's summary (or a crash)."""
    console.mark()
    console.send(select.rstrip("\n") + "\n")
    result = UnityResult()
    running: str | None = None
    started = time.monotonic()
    while True:
        try:
            m = console.expect(_EVENT, timeout=timeout)
        except ExpectTimeout as e:
            what = f"in {running!r}" if running else "before any result"
            raise UnityError(f"no Unity result for {parse_duration(timeout):g}s {what}") from e
        if m.group("running"):
            running, started = m.group("running"), time.monotonic()
        elif m.group("status"):
            name = m.group("name")
            message = (m.group("message") or "").strip() or None
            result.cases.append(
                UnityCase(
                    name=name,
                    status=_STATUS[m.group("status")],
                    file=m.group("file"),
                    line=int(m.group("line")),
                    message=message,
                    duration_ms=int((time.monotonic() - started) * 1000) if running else 0,
                )
            )
            running = None
        elif m.group("crash"):
            result.crashed = m.group("crash").strip()
            if running:
                result.cases.append(
                    UnityCase(name=running, status="failed", message=result.crashed)
                )
            return result
        else:  # the summary
            return result


def _case_record(c: UnityCase) -> CaseRecord:
    message = c.message
    if c.file and c.status == "failed":
        message = f"{c.file}:{c.line}: {message}" if message else f"{c.file}:{c.line}"
    return CaseRecord(name=c.name, status=c.status, duration_ms=c.duration_ms, message=message)
