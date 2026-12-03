"""Jigworks: purpose-built CI/CD for embedded software.

The test kit API is importable from the top level::

    from jigworks import test, phase, measures, Measurement, units
"""

from jigworks.testkit import units
from jigworks.testkit.api import (
    PhaseResult,
    checkpoint,
    diagnoses,
    measures,
    monitors,
    phase,
    subtest,
    test,
)
from jigworks.testkit.diagnosers import Diagnosis
from jigworks.testkit.measurement import Measurement

try:
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as _dist_version

    __version__ = _dist_version("jigworks")
except PackageNotFoundError:  # running from a source tree that isn't installed
    __version__ = "0.0.0+unknown"

__all__ = [
    "Diagnosis",
    "Measurement",
    "PhaseResult",
    "__version__",
    "checkpoint",
    "diagnoses",
    "measures",
    "monitors",
    "phase",
    "subtest",
    "test",
    "units",
]
