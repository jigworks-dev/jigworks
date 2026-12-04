"""The native test kit runner: import ``entry`` and run its phases against the node handle."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

from jigworks.plan.models import Test
from jigworks.records.models import DiagnosisRecord, TestRecord
from jigworks.runners.spec import AttemptSpec
from jigworks.station.drivers.base import FlashImage
from jigworks.station.handle import StationHandle
from jigworks.testkit.api import TestDef
from jigworks.testkit.context import TestContext
from jigworks.testkit.diagnosers import status_from
from jigworks.testkit.runner import run_test


class EntryError(Exception):
    pass


def load_entry(plan_root: Path, entry: str) -> TestDef:
    """``tests/hil/smoke.py:test`` -> the ``TestDef`` object."""
    path_s, _, name = entry.rpartition(":")
    path = (plan_root / path_s).resolve()
    if not path.exists():
        raise EntryError(f"entry file {path} not found")
    mod_name = f"jigworks_entry_{abs(hash(str(path)))}"
    if mod_name in sys.modules:
        module = sys.modules[mod_name]
    else:
        spec = importlib.util.spec_from_file_location(mod_name, path)
        if spec is None or spec.loader is None:
            raise EntryError(f"cannot import {path}")
        module = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(path.parent))
        try:
            sys.modules[mod_name] = module
            spec.loader.exec_module(module)
        finally:
            sys.path.remove(str(path.parent))
    obj = getattr(module, name, None)
    if obj is None:
        raise EntryError(f"{path.name} has no {name!r}")
    if not isinstance(obj, TestDef):
        raise EntryError(f"{entry}: {name!r} is not a test(...) definition")
    return obj


def run(spec: AttemptSpec, station: StationHandle, record: TestRecord) -> TestRecord:
    test = Test.model_validate(spec.test)
    attempt_dir = Path(spec.attempt_dir)
    try:
        testdef = load_entry(Path(spec.plan_root), test.entry or "")
    except Exception as e:
        record.status = "broken"
        record.message = f"cannot load test entry: {e}"
        record.diagnoses.append(DiagnosisRecord(code="entry_error", kind="test", message=str(e)))
        return record
    image = None
    if spec.artifact_files:
        image = FlashImage(
            spec.artifact,
            {k: Path(v) for k, v in spec.artifact_files.items()},
            Path(spec.build_dir) if spec.build_dir else None,
        )
    params: dict[str, Any] = {}
    t = TestContext(
        station,
        image,
        attempt_dir / "attachments",
        target=spec.target,
        variant=spec.variant,
        provider=spec.provider,
        test_id=test.id,
        seed=spec.seed,
        params=params,
    )
    outcome = run_test(testdef, t, test.limits)
    record.phases = outcome.phases
    record.cases = outcome.cases
    record.diagnoses += outcome.diagnoses
    record.marginal = outcome.marginal
    record.message = outcome.message
    record.status = status_from(record.diagnoses, outcome.any_failure)  # type: ignore[assignment]
    return record
