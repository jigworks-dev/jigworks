"""``t``: what every phase receives."""

from __future__ import annotations

import logging
import mimetypes
import shutil
import time
from pathlib import Path
from typing import Any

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

    # nodes
    @property
    def dut(self) -> Node:
        return self.station.dut

    def node(self, role: str) -> Node:
        return self.station.node(role)

    @property
    def meter(self) -> Any:
        raise NotImplementedError("the meter capability arrives in Phase 2a")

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
    def attach(self, name: str, data: bytes | str | Path, mime: str | None = None) -> str:
        """Attach a file (path) or content (bytes/str) to the current phase."""
        folder = self.attachments_dir / (self._phase or "test")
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

    # internal: the runner sets these per phase
    def _begin_phase(self, name: str, declared: dict[str, Any]) -> None:
        self._phase = name
        self._declared = declared
        self._values = {}
        self._attachments = []


def unit_of(declared: Any) -> Any:
    return getattr(declared, "unit", parse_unit(""))
