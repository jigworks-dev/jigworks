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

__version__ = "0.1.0.dev0"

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
