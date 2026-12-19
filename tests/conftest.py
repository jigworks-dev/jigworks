from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path

import pytest


def pytest_configure(config: pytest.Config) -> None:
    """Under ``-n``, tests in one ``xdist_group`` share a worker: they touch host-wide state.

    Not ``--dist loadgroup`` in ``addopts``, which stops pytest without xdist from starting. On
    the controller, xdist has turned ``-n`` into ``--dist load`` by now and makes the scheduler
    later. A worker re-reads the command line, so it learns from ``workerinput`` to name each
    test's group, which is what the scheduler groups by.
    """
    workerinput = getattr(config, "workerinput", None)
    if workerinput is not None:
        if workerinput.get("hillab_loadgroup"):
            config.option.loadgroup = True
    elif getattr(config.option, "dist", "no") == "load":
        config.option.dist = "loadgroup"


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node) -> None:
    """xdist: tell each worker whether tests are scheduled by group."""
    node.workerinput["hillab_loadgroup"] = node.config.getvalue("dist") == "loadgroup"


FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _isolated_station_locks(tmp_path: Path, tmp_path_factory, monkeypatch):
    """Station locks are host-wide; give every test its own lock directory."""
    monkeypatch.setenv("HILLAB_LOCK_DIR", str(tmp_path / "station-locks"))
    # so are the times uhubctl ports went off
    stamps = tmp_path_factory.mktemp("uhubctl-off")  # not in tmp_path: tests list that
    monkeypatch.setattr("hillab.station.drivers.uhubctl._stamp_dir", lambda: stamps)


@pytest.fixture(autouse=True)
def _fast_worker_polls(monkeypatch):
    """The coordinator asks a worker how its job is going every 5 s; a fake worker answers at
    once, so tests would mostly wait."""
    monkeypatch.setattr("hillab.remote.workerclient.POLL_S", 0.1)


@pytest.fixture(autouse=True)
def _index_backend(monkeypatch):
    """With HILLAB_TEST_PG_URL set (CI's PostgreSQL job), every test's index lives in its own
    PostgreSQL schema, so the whole suite runs on both backends."""
    base = os.environ.get("HILLAB_TEST_PG_URL")
    if not base:
        monkeypatch.delenv("HILLAB_INDEX_URL", raising=False)
        yield
        return
    from tests.helpers.pg import pg_schema

    with pg_schema(base) as url:
        monkeypatch.setenv("HILLAB_INDEX_URL", url)
        yield


@pytest.fixture
def fresh_index(monkeypatch):
    """Call to point ``HILLAB_INDEX_URL`` at a second, empty PostgreSQL schema (dropped at
    the end), for tests with two homes that must not share an index (backup, then restore into
    another home). On SQLite it does nothing: each home has its own ``index.db``."""
    base = os.environ.get("HILLAB_TEST_PG_URL")
    with contextlib.ExitStack() as made:

        def switch() -> None:
            if not base:
                return
            from tests.helpers.pg import pg_schema

            monkeypatch.setenv("HILLAB_INDEX_URL", made.enter_context(pg_schema(base)))

        yield switch


@pytest.fixture
def index_location(tmp_path: Path) -> Path | str:
    """A fresh index for tests that build one directly."""
    return os.environ.get("HILLAB_INDEX_URL") or tmp_path / "i.db"


@pytest.fixture
def spec_example() -> Path:
    return FIXTURES / "spec_example"


@pytest.fixture
def home(tmp_path: Path):
    from hillab.home import Home

    return Home.resolve(tmp_path / "home").ensure()


@pytest.fixture
def fake_dir(tmp_path: Path, monkeypatch):
    d = tmp_path / "fake"
    d.mkdir()
    monkeypatch.setenv("HILLAB_FAKE_DIR", str(d))
    return d


# HILLAB_TEST_REMOTE=1 runs the suite a second time with every fake-lab station behind a
# loopback `hillab agent` (M5): tests can't tell local from remote. =tunnel: the same, with
# the agent dialing out to a tunnel hub (D39), as `hillab agent` does without --advertise.
REMOTE = os.environ.get("HILLAB_TEST_REMOTE") in ("1", "tunnel")
TUNNEL = os.environ.get("HILLAB_TEST_REMOTE") == "tunnel"


@pytest.fixture
def fake_lab(fake_dir, tmp_path_factory):
    """The two-station fake lab with boards reset to healthy defaults."""
    from hillab.station.drivers.fake import FakeBoard
    from hillab.station.inventory import Inventory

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
    monkeypatch.setenv("HILLAB_QEMU_BIN", str(root / "qemu-system-fake"))
    from hillab.station.drivers.fake import FakeBoard

    for name in ("nrf-a", "nrf-b"):
        FakeBoard(name).update(boot_lines=["app ready"], responses={"ping": "pong"})
    return root


def _remote_changes(item: pytest.Item, sources: dict[Path, str]) -> bool:
    """Whether HILLAB_TEST_REMOTE changes what this test does: it uses the fake lab, or its
    module starts a loopback agent (which then dials out through a hub under =tunnel)."""
    if "fake_lab" in getattr(item, "fixturenames", ()):
        return True
    path = Path(item.path)
    if path not in sources:
        sources[path] = path.read_text(encoding="utf-8")
    return "loopback_agent" in sources[path]


def pytest_collection_modifyitems(config, items):
    """``@pytest.mark.plugin("audit")``: skip when that plug-in isn't loaded (the core-only CI
    job runs with ``HILLAB_PLUGINS=none``; decision 0020). ``@pytest.mark.posix_only``: skip
    on Windows (windows.yml runs the agent-side suite there).

    Under HILLAB_TEST_REMOTE, only the tests the remote mode changes run; the rest already ran
    in the ordinary job and would run the same here."""
    if REMOTE:
        sources: dict[Path, str] = {}
        keep, dropped = [], []
        for i in items:
            (keep if _remote_changes(i, sources) else dropped).append(i)
        if dropped:
            config.hook.pytest_deselected(items=dropped)
            items[:] = keep

    from hillab import plugins

    loaded = {p.name for p in plugins.installed()}
    windows = sys.platform == "win32"
    for item in items:
        if windows and item.get_closest_marker("posix_only"):
            item.add_marker(pytest.mark.skip(reason="needs Linux or macOS"))
        for mark in item.iter_markers("plugin"):
            name = mark.args[0]
            if name not in loaded:
                item.add_marker(pytest.mark.skip(reason=f"needs the {name} plug-in"))
