from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _isolated_station_locks(tmp_path: Path, monkeypatch):
    """Station locks are host-wide; give every test its own lock directory."""
    monkeypatch.setenv("JIGWORKS_LOCK_DIR", str(tmp_path / "station-locks"))


@pytest.fixture(autouse=True)
def _index_backend(monkeypatch, request):
    """With JIGWORKS_TEST_PG_URL set (CI's PostgreSQL job), every test's index lives in its own
    PostgreSQL schema, so the whole suite runs on both backends."""
    base = os.environ.get("JIGWORKS_TEST_PG_URL")
    if not base:
        monkeypatch.delenv("JIGWORKS_INDEX_URL", raising=False)
        yield
        return
    from sqlalchemy import create_engine, text

    schema = "t_" + uuid.uuid4().hex[:12]
    admin = create_engine(base)
    with admin.begin() as c:
        c.execute(text(f"CREATE SCHEMA {schema}"))
    sep = "&" if "?" in base else "?"
    monkeypatch.setenv("JIGWORKS_INDEX_URL", f"{base}{sep}options=-csearch_path%3D{schema}")
    yield
    with admin.begin() as c:
        # Indexes the test made keep pooled connections; close them so they don't pile up.
        c.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE pid <> pg_backend_pid() AND datname = current_database()"
            )
        )
        c.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    admin.dispose()


@pytest.fixture
def index_location(tmp_path: Path) -> Path | str:
    """A fresh index for tests that build one directly."""
    return os.environ.get("JIGWORKS_INDEX_URL") or tmp_path / "i.db"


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


# JIGWORKS_TEST_REMOTE=1 runs the suite a second time with every fake-lab station behind a
# loopback `jigworks agent` (M5): tests can't tell local from remote.
REMOTE = os.environ.get("JIGWORKS_TEST_REMOTE") == "1"


@pytest.fixture
def fake_lab(fake_dir, tmp_path_factory):
    """The two-station fake lab with boards reset to healthy defaults."""
    from jigworks.station.drivers.fake import FakeBoard
    from jigworks.station.inventory import Inventory

    for name in ("nrf-a", "nrf-b"):
        FakeBoard(name).reset(banners={"canaries/": "canary ok"})
    local = Inventory.load(FIXTURES / "fake_lab")
    if not REMOTE:
        yield local
        return
    from tests.helpers.agent import loopback_agent

    with loopback_agent(local, tmp_path_factory.mktemp("agent")) as lb:
        yield lb.inventory


@pytest.fixture
def project(tmp_path: Path, monkeypatch, fake_lab):
    from tests.helpers.project import make_project

    root = make_project(tmp_path / "proj")
    monkeypatch.setenv("JIGWORKS_QEMU_BIN", str(root / "qemu-system-fake"))
    from jigworks.station.drivers.fake import FakeBoard

    for name in ("nrf-a", "nrf-b"):
        FakeBoard(name).update(boot_lines=["app ready"], responses={"ping": "pong"})
    return root
