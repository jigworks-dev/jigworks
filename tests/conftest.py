from __future__ import annotations

from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _isolated_station_locks(tmp_path: Path, monkeypatch):
    """Station locks are host-wide; give every test its own lock directory."""
    monkeypatch.setenv("JIGWORKS_LOCK_DIR", str(tmp_path / "station-locks"))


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


@pytest.fixture
def project(tmp_path: Path, monkeypatch, fake_lab):
    from tests.helpers.project import make_project

    root = make_project(tmp_path / "proj")
    monkeypatch.setenv("JIGWORKS_QEMU_BIN", str(root / "qemu-system-fake"))
    from jigworks.station.drivers.fake import FakeBoard

    for name in ("nrf-a", "nrf-b"):
        FakeBoard(name).update(boot_lines=["app ready"], responses={"ping": "pong"})
    return root
