"""The ``pytest`` runner: tests written in pytest, run in the attempt's process against its node.

The plan entry names what pytest collects (a file, a directory, or a node id); ``args`` are
extra pytest arguments::

    - id: smoke-pytest
      runner: pytest
      entry: tests/hil/test_smoke.py
      args: ["-k", "not slow"]

Tests get the node through fixtures (session-scoped: one lease for the whole attempt):

* ``jigworks``: the test context, as ``t`` in the test kit (``artifact``, ``measure``,
  ``attach``, ``meter``, ``clock``, ``node(role)``);
* ``dut``: the device under test (``jigworks.dut``);
* ``station``: the station handle, for multi-node topologies.

Each collected test becomes a phase of the record, and a case under its file. Measurements are
recorded with ``jigworks.measure(name, value, unit, min=..., max=...)``; the plan's ``limits``
for that name win, as in the test kit. Failures are diagnosed by the same rules: an ``assert``
or ``pytest.fail`` is the code's fault (``failed``), a driver error the station's or the test's
(``broken``), a fixture or collection error the test's (``broken``).
"""

from __future__ import annotations

import contextlib
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jigworks.plan.models import Limit, Test
from jigworks.records.models import CaseRecord, DiagnosisRecord, PhaseRecord, TestRecord
from jigworks.runners.spec import AttemptSpec
from jigworks.station.drivers.base import FlashImage
from jigworks.station.handle import StationHandle
from jigworks.testkit.context import TestContext
from jigworks.testkit.diagnosers import diagnose_exception, status_from
from jigworks.testkit.measurement import Measurement
from jigworks.testkit.runner import TestOutcome, TestTimeout, _case_status, _record_measurements
from jigworks.util.quantity import parse_unit
from jigworks.util.timefmt import iso

LOG = "pytest.log"


class PytestContext(TestContext):
    """``jigworks``: the test kit's ``t``, with measurements declared where they're recorded."""

    def measure(  # type: ignore[override]
        self,
        name: str,
        value: Any,
        unit: str = "",
        *,
        min: Any = None,
        max: Any = None,
    ) -> None:
        """Record a measurement: numbers in SI base units, or strings with a unit (``"12uA"``).
        ``min``/``max`` are the test's limits; the plan's limits for ``name`` replace them."""
        m = self._declared.get(name)
        if m is None or unit or min is not None or max is not None:
            m = Measurement(name).with_unit(parse_unit(unit))
            if min is not None or max is not None:
                m.in_range(min, max)
            self._declared[name] = m
        self._values[name] = value

    def _folder(self) -> str:
        return re.sub(r"[^\w.\-\[\]]+", "_", self._phase or "test")


def _phase_name(item: pytest.Item) -> str:
    """``tests/hil/test_smoke.py::test_crc[a]`` -> ``test_smoke.py::test_crc[a]``."""
    path, _, rest = item.nodeid.partition("::")
    return f"{Path(path).name}::{rest}" if rest else Path(path).name


class JigworksPlugin:
    """Fixtures and hooks: one phase per test item, the record filled as pytest reports."""

    def __init__(self, t: PytestContext, limits: dict[str, Limit]):
        self.t = t
        self.limits = limits
        self.outcome = TestOutcome()
        self.cases: dict[str, CaseRecord] = {}
        self.collected = 0
        self._item: dict[str, Any] | None = None
        self._spoke = False

    # fixtures
    @pytest.fixture(scope="session")
    def jigworks(self) -> PytestContext:
        return self.t

    @pytest.fixture(scope="session")
    def dut(self) -> Any:
        return self.t.dut

    @pytest.fixture(scope="session")
    def station(self) -> StationHandle:
        return self.t.station

    # collection
    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self.outcome.diagnoses.append(
                DiagnosisRecord(
                    code="collection_error",
                    kind="test",
                    message=f"{report.nodeid or 'collection'}: {report.longreprtext[-2000:]}",
                )
            )

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.collected = len(session.items)  # after -k/-m deselection

    # one item = one phase
    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item: pytest.Item) -> None:
        name = _phase_name(item)
        self.t._begin_phase(name, {})
        self._item = {
            "name": name,
            "file": Path(item.nodeid.partition("::")[0]).name,
            "started_at": iso(),
            "t0": time.monotonic(),
            "err": None,
            "when": None,
            "skipped": None,
            "failed_report": None,
        }

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: pytest.CallInfo[Any]) -> Any:
        rep = (yield).get_result()
        cur = self._item
        if cur is None:
            return
        if rep.failed and cur["err"] is None:
            cur["err"] = call.excinfo.value if call.excinfo else None
            cur["when"] = rep.when
            cur["failed_report"] = rep
            if isinstance(cur["err"], TestTimeout):
                item.session.shouldstop = "the test exceeded its timeout and was stopped"
        elif rep.skipped and cur["skipped"] is None:
            reason = getattr(rep, "wasxfail", None)
            if reason is not None:
                cur["skipped"] = f"xfail: {reason}" if reason else "xfail"
            else:
                longrepr = rep.longrepr
                cur["skipped"] = (
                    str(longrepr[2]) if isinstance(longrepr, tuple) else str(longrepr or "skipped")
                )
        if rep.when == "teardown":
            self._finish()

    def _console_spoke(self) -> bool:
        for n in self.t.station.nodes.values():
            if n.has_console and n._console is not None and n._console.received_any:
                self._spoke = True
        return self._spoke

    def _finish(self) -> None:
        cur, self._item = self._item, None
        assert cur is not None
        t, out = self.t, self.outcome
        name = cur["name"]
        rec = PhaseRecord(name=name, kind="main", started_at=cur["started_at"])
        rec.duration_ms = int((time.monotonic() - cur["t0"]) * 1000)
        err: BaseException | None = cur["err"]
        failure = _record_measurements(
            SimpleNamespace(name=name),  # type: ignore[arg-type]
            dict(t._declared),
            t,
            rec,
            self.limits,
            out,
            allow_unset=True,
        )
        rec.attachments = list(t._attachments)
        if err is not None:
            if isinstance(err, pytest.fail.Exception):
                diag = DiagnosisRecord(
                    code="assertion_failed", kind="code", message=str(err), phase=name
                )
            elif isinstance(err, TestTimeout):
                diag = DiagnosisRecord(code="timeout", kind="code", message=str(err), phase=name)
            else:
                kind = "setup" if cur["when"] == "setup" else "main"
                diag = diagnose_exception(err, name, kind, self._console_spoke())
                if diag.code == "test_error" and cur["failed_report"] is not None:
                    # pytest's own report reads better than a raw traceback
                    text = cur["failed_report"].longreprtext
                    diag.message = f"{type(err).__name__}: {err}\n{text[-1500:]}"
            if diag.code == "assertion_failed" and cur["failed_report"] is not None:
                diag.message = _assert_message(err, cur["failed_report"].longreprtext)
            out.diagnoses.append(diag)
            rec.result = "error"
            rec.message = diag.message.splitlines()[0] if diag.message else type(err).__name__
        elif cur["skipped"] is not None:
            rec.result = "skip"
            rec.message = cur["skipped"]
        elif failure:
            rec.result = "fail"
            rec.message = failure
        else:
            rec.result = "continue"
        if rec.result in ("fail", "error"):
            out.any_failure = True
            out.message = out.message or f"{name}: {rec.message or rec.result}"
        out.phases.append(rec)
        group = self.cases.setdefault(cur["file"], CaseRecord(name=cur["file"]))
        group.children.append(
            CaseRecord(
                name=name.partition("::")[2] or name,
                status=_case_status(rec, out),
                duration_ms=rec.duration_ms,
                message=rec.message,
                measurements=rec.measurements,
                attachments=rec.attachments,
            )
        )
        group.duration_ms += rec.duration_ms


def _assert_message(err: BaseException | None, longrepr: str) -> str:
    """The assertion as pytest explains it (``assert 'pong' in 'pnog'``), without the source."""
    lines = [ln[2:] for ln in longrepr.splitlines() if ln.startswith("E ")]
    text = "\n".join(lines).strip() or str(err) or "assertion failed"
    return text[:2000]


def entry_args(plan_root: Path, entry: str) -> list[str]:
    """The entry as an absolute pytest argument (``path`` or ``path::node``)."""
    path, sep, node = entry.partition("::")
    return [str((plan_root / path).resolve()) + sep + node]


def run(spec: AttemptSpec, station: StationHandle, record: TestRecord) -> TestRecord:
    test = Test.model_validate(spec.test)
    plan_root = Path(spec.plan_root)
    attempt_dir = Path(spec.attempt_dir)
    attachments = attempt_dir / "attachments"
    image = None
    if spec.artifact_files:
        image = FlashImage(
            spec.artifact,
            {k: Path(v) for k, v in spec.artifact_files.items()},
            Path(spec.build_dir) if spec.build_dir else None,
        )
    t = PytestContext(
        station,
        image,
        attachments,
        target=spec.target,
        variant=spec.variant,
        provider=spec.provider,
        test_id=test.id,
        seed=spec.seed,
    )
    plugin = JigworksPlugin(t, test.limits)
    entry = entry_args(plan_root, test.entry or "")
    if not Path(entry[0].partition("::")[0]).exists():
        record.status = "broken"
        record.message = f"pytest entry {test.entry} not found"
        record.diagnoses.append(
            DiagnosisRecord(code="entry_error", kind="test", message=record.message)
        )
        return record
    argv = [
        *entry,
        *test.args,
        f"--rootdir={plan_root}",
        "-p",
        "no:cacheprovider",
        "--color=no",
        "-rfEs",
    ]
    log = attachments / LOG
    with log.open("w") as f, contextlib.redirect_stdout(f), contextlib.redirect_stderr(f):
        f.write(f"$ pytest {' '.join(argv)}\n")
        f.flush()
        code = pytest.main(argv, plugins=[plugin])
    record.attachments.append(f"attachments/{LOG}")
    out = plugin.outcome
    if code in (pytest.ExitCode.INTERRUPTED, pytest.ExitCode.INTERNAL_ERROR) and not out.phases:
        out.diagnoses.append(
            DiagnosisRecord(code="pytest_error", kind="test", message=f"pytest exited {code!s}")
        )
    elif code == pytest.ExitCode.USAGE_ERROR:
        out.diagnoses.append(
            DiagnosisRecord(
                code="pytest_usage_error",
                kind="test",
                message=f"pytest rejected its arguments (see {LOG}): {argv[len(entry) :]}",
            )
        )
    elif not plugin.collected and not any(d.code == "collection_error" for d in out.diagnoses):
        out.diagnoses.append(
            DiagnosisRecord(code="no_tests", kind="test", message=f"no tests in {test.entry}")
        )
    record.phases = out.phases
    record.cases = list(plugin.cases.values())
    record.diagnoses += out.diagnoses
    record.marginal = out.marginal
    record.message = out.message or next((d.message for d in out.diagnoses), None)
    record.status = status_from(record.diagnoses, out.any_failure)  # type: ignore[assignment]
    return record
