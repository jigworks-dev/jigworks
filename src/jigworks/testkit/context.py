"""``t``: what every phase receives."""

from __future__ import annotations

import logging
import mimetypes
import shutil
import time
from pathlib import Path
from typing import Any

from jigworks.records.models import CaseRecord
from jigworks.station.drivers.base import FlashImage
from jigworks.station.handle import Node, StationHandle
from jigworks.util.quantity import parse_unit


class MeasurementError(KeyError):
    pass


class TestContext:
    __test__ = False

    def __init__(
        self,
        station: StationHandle,
        artifact: FlashImage | None,
        attachments_dir: Path,
        *,
        target: str | None = None,
        variant: str | None = None,
        provider: str | None = None,
        test_id: str = "",
        seed: int | None = None,
        params: dict[str, Any] | None = None,
    ):
        self.station = station
        self.artifact = artifact
        self._meter_samples = 0
        self.attachments_dir = attachments_dir
        self.target = target
        self.variant = variant
        self.provider = provider
        self.test_id = test_id
        self.seed = seed
        self.params = params or {}
        self.log = logging.getLogger(f"jigworks.test.{test_id}")
        self._declared: dict[str, Any] = {}
        self._values: dict[str, Any] = {}
        self._attachments: list[str] = []
        self._phase: str | None = None
        self._cases: list[CaseRecord] = []

    # nodes
    @property
    def dut(self) -> Node:
        return self.station.dut

    def node(self, role: str) -> Node:
        return self.station.node(role)

    @property
    def network(self) -> Any:
        """The topology's simulated network (an ``ip``/``ethernet`` medium on native_sim):
        ``address(role)``, ``host_address``, ``run(argv)``."""
        net = self.station.extra.get("network")
        if net is None:
            raise AttributeError("this test's topology has no simulated ip medium")
        return net

    @property
    def meter(self) -> Any:
        """The dut's meter; every ``sample()`` is attached to the test as CSV."""
        return _AttachingMeter(self.dut.meter, self)

    # time
    def clock(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    # measurements
    def measure(self, name: str, value: Any) -> None:
        """Record a declared measurement. Numbers are SI base units; strings may carry units."""
        if name not in self._declared:
            raise MeasurementError(
                f"measurement {name!r} is not declared on phase {self._phase!r}; add @measures(Measurement({name!r}))"
            )
        self._values[name] = value

    # attachments
    def add_cases(self, group: str, cases: list[CaseRecord]) -> None:
        """Add results the test collected itself (e.g. ``testkit.unity``) to the record's
        results tree, as ``group``'s children."""
        self._cases.append(CaseRecord(name=group, children=list(cases)))

    def attach(self, name: str, data: bytes | str | Path, mime: str | None = None) -> str:
        """Attach a file (path) or content (bytes/str) to the current phase."""
        folder = self.attachments_dir / self._folder()
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / name
        if isinstance(data, Path):
            shutil.copyfile(data, dest)
        elif isinstance(data, bytes):
            dest.write_bytes(data)
        else:
            dest.write_text(data)
        mime = mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
        rel = str(dest.relative_to(self.attachments_dir.parent))
        self._attachments.append(rel)
        return rel

    def _folder(self) -> str:
        return self._phase or "test"

    # internal: the runner sets these per phase
    def _begin_phase(self, name: str, declared: dict[str, Any]) -> None:
        self._phase = name
        self._declared = declared
        self._values = {}
        self._attachments = []


def unit_of(declared: Any) -> Any:
    return getattr(declared, "unit", parse_unit(""))


class _AttachingMeter:
    """``t.meter``: the dut's meter, attaching each series (``meter-1.csv``, ...)."""

    def __init__(self, meter: Any, t: TestContext):
        self._meter = meter
        self._t = t

    def sample(self, rate: str | float = "10kHz", duration: str | float = "1s") -> Any:
        series = self._meter.sample(rate, duration)
        self._t._meter_samples += 1
        series.attachment = self._t.attach(
            f"meter-{self._t._meter_samples}.csv", series.csv(), "text/csv"
        )
        return series

    def __getattr__(self, item: str) -> Any:  # read(), and anything driver-specific
        return getattr(self._meter, item)
