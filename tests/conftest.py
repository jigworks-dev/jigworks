from __future__ import annotations

from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def spec_example() -> Path:
    return FIXTURES / "spec_example"


@pytest.fixture
def home(tmp_path: Path):
    from jigworks.home import Home

    return Home.resolve(tmp_path / "home").ensure()
