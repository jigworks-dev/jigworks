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


@pytest.fixture
def fake_dir(tmp_path: Path, monkeypatch):
    d = tmp_path / "fake"
    d.mkdir()
    monkeypatch.setenv("JIGWORKS_FAKE_DIR", str(d))
    return d


@pytest.fixture
def fake_lab(fake_dir):
    """The two-station fake lab with boards reset to healthy defaults."""
    from jigworks.station.drivers.fake import FakeBoard
    from jigworks.station.inventory import Inventory

    for name in ("nrf-a", "nrf-b"):
        FakeBoard(name).reset(banners={"canaries/": "canary ok"})
    return Inventory.load(FIXTURES / "fake_lab")
