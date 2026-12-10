"""Decision 0009, M4c step 1: what tools need, what places have, one matcher."""

from __future__ import annotations

import pytest

from jigworks import placement
from jigworks.placement import Place, Requirement, fit
from jigworks.plan.check import check_plan
from jigworks.plan.compile import compile_plan
from jigworks.plan.loader import load_plan
from jigworks.plan.models import ContainerRuntime

LINUX = Requirement("os", "linux", "bsim", hint="a container runtime runs it")
X86_64 = Requirement("arch", "x86_64", "BabbleSim", hint="use an amd64 image")
X86 = Requirement("arch", "x86", "native_sim")
TUN = Requirement("access", "tun", "the ip medium")


def place(os_="linux", arch="x86_64", **kw) -> Place:
    return Place("p", kw.pop("kind", "host"), os_, arch, **kw)


def test_os_arch_access():
    assert fit([LINUX, X86_64, X86], place()).ok  # x86-64 runs 32-bit x86 too
    f = fit([LINUX], place("darwin", "arm64"))
    assert f.unmet == [LINUX] and "bsim needs Linux: a container runtime runs it" in f.explain()
    assert fit([X86], place(arch="arm64")).unmet == [X86]
    assert fit([TUN], place()).unmet == [TUN]  # access is only what the place declares
    assert fit([TUN], place(access=frozenset({"tun"}))).ok


def test_emulation_meets_arch_never_access():
    emu = place(arch="arm64", emulates=frozenset({"x86_64", "x86"}))
    f = fit([X86_64, TUN], emu)
    assert f.emulated == [X86_64] and f.unmet == [TUN]
    # an amd64 image on an arm64 engine: the whole place is emulated
    img = place(arch="x86_64", native_arch="arm64", kind="container")
    f = fit([], img)
    assert f.ok and f.runs_emulated and "slower under emulation" in f.explain()
    assert "linux/x86_64 emulated on arm64" in img.describe()


def test_unknown_isnt_refused():
    """An image that isn't here yet: its architecture is unknown until it's pulled."""
    f = fit([X86_64, Requirement("tool", "west", "a build")], place(arch=None, tools=None))
    assert f.ok and len(f.unknown) == 2


def test_wrong_os_says_only_that_and_groups():
    reqs = [
        Requirement("os", "linux", "native_sim", hint="h"),
        Requirement("os", "linux", "the ip medium", hint="h"),
        Requirement("tool", "tc", "the ip medium"),
    ]
    f = fit(reqs, place("darwin", "arm64", tools=lambda n: False))
    assert f.reasons() == "native_sim and the ip medium need Linux: h"


def test_providers_and_systems_declare():
    from jigworks.build.systems import SYSTEMS
    from jigworks.station.network import requirements as ip

    zephyr = SYSTEMS["zephyr"]
    assert {(r.axis, r.value) for r in zephyr.requirements("nrf52_bsim", False)} == {
        ("tool", "west"),
        ("os", "linux"),
        ("arch", "x86_64"),
    }
    assert {r.axis for r in zephyr.requirements("native_sim/native/64", True)} == {"os"}
    assert ("arch", "x86") in {
        (r.axis, r.value) for r in zephyr.requirements("native_sim", True)
    }  # 32-bit
    assert zephyr.requirements("nrf52840dk/nrf52840", True) == []
    assert SYSTEMS["esp-idf"].requirements("esp32c3", False) == []
    assert {r.value for r in ip(in_container=True)} == {"net_admin", "tun"}
    assert {"nsenter", "ip", "tc", "linux"} <= {r.value for r in ip(in_container=False)}


def test_drivers_declare():
    from jigworks.station.drivers.esptool import EsptoolFlash
    from jigworks.station.drivers.west import WestFlash

    west = WestFlash.__new__(WestFlash)
    west.runner = "nrfutil"  # flashes .hex images itself: west isn't needed
    assert {(r.axis, r.value) for r in west.requirements()} == {
        ("access", "probe"),
        ("tool", "nrfutil"),
    }
    west.runner = "linkserver"  # through west
    assert ("tool", "west") in {(r.axis, r.value) for r in west.requirements()}
    esp = EsptoolFlash.__new__(EsptoolFlash)
    assert {r.value for r in esp.requirements()} == {"serial", "esptool"}


def test_container_place(monkeypatch):
    monkeypatch.setattr(placement, "_engine_arch", lambda engine, which: "arm64")
    seen = []

    def image_arch(cli, ref):
        seen.append(ref)
        return "x86_64"

    monkeypatch.setattr(placement, "_image_arch", image_arch)
    rt = ContainerRuntime(image="ghcr.io/x/zephyr:posix@sha256:" + "a" * 64)
    p = placement.container_place(rt, which=lambda n: f"/usr/bin/{n}")
    assert seen == [rt.image]  # the digest once, not twice
    assert p.os == "linux" and p.arch == "x86_64" and p.emulated
    assert p.name == "runtime ghcr.io/x/zephyr:posix@sha256:" + "a" * 12
    assert placement.container_place(rt, which=lambda n: None).arch is None


BSIM_PLAN = """\
schema_version: "1"
name: demo
defaults:
  runtime: { image: "ghcr.io/x/zephyr:posix@sha256:%s" }
builds:
  - { id: a, source: ., targets: [nrf52_bsim] }
  - { id: b, source: ., targets: [nrf52_bsim] }
topologies:
  pair:
    nodes: [{ role: central, build: a }, { role: peripheral, build: b }]
    medium: { kind: ble }
tests:
  - id: link
    topology: pair
    entry: tests/link.py:test
    variants:
      sim: { provider: bsim }
"""


@pytest.fixture
def bsim_project(tmp_path):
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "link.py").write_text("")
    (root / "jigworks.yaml").write_text(BSIM_PLAN % ("0" * 64))
    return root


@pytest.mark.parametrize("image_arch", ["arm64", "x86_64"])
def test_check_and_engine_use_the_matcher(bsim_project, home, monkeypatch, image_arch):
    """An arm64 image can't run BabbleSim: check warns, and a run refuses before building. An
    amd64 one on an arm64 engine runs it, emulated: one warning for the place."""
    from jigworks.sched.engine import Engine, RunError, RunRequest

    monkeypatch.setattr(placement, "_engine_arch", lambda engine, which: "arm64")
    monkeypatch.setattr(placement, "_image_arch", lambda cli, ref: image_arch)
    monkeypatch.setattr(placement.shutil, "which", lambda n: f"/usr/bin/{n}")
    lp = load_plan(bsim_project)
    check_plan(lp)
    codes = [d.code for d in lp.diagnostics]
    graph = compile_plan(lp.plan, "manual")
    (test,) = [j for j in graph.jobs if j.kind == "test"]
    f = placement.job_fit(test, lp.plan)
    if image_arch == "arm64":
        assert not f.ok and "BabbleSim needs x86-64" in f.explain()
        assert codes.count("placement") == 3  # both builds and the test
        with pytest.raises(
            RunError, match=r"link:sim can't run in runtime .*BabbleSim needs x86-64"
        ):
            Engine(home).prepare(RunRequest(plan_root=bsim_project))
    else:
        assert f.ok and f.runs_emulated
        assert codes.count("emulated") == 1 and "placement" not in codes


# ------------------------------------------------------------------------------- step 2


def test_record_of():
    assert placement.record_of(None) == {}
    assert placement.record_of(place()) == {"kind": "host", "os": "linux", "arch": "x86_64"}
    img = place(arch="x86_64", native_arch="arm64", kind="container", engine="docker")
    assert placement.record_of(img) == {
        "kind": "container",
        "os": "linux",
        "arch": "x86_64",
        "emulated": True,
        "host_arch": "arm64",
        "emulator": "docker",
    }


def test_index_gets_the_emulated_column(tmp_path):
    """An index made before decision 0009's step 2 gains attempt.emulated when opened."""
    import sqlalchemy as sa

    from jigworks.records.index import Index
    from jigworks.records.models import TestRecord

    rec = TestRecord(
        test_id="d/t", job_id="j_1", attempt=1, run_id="r_1", status="passed",
        started_at="2026-12-10T00:00:00Z", environment={"place": {"emulated": True}},
    )  # fmt: skip
    old = tmp_path / "old.db"
    eng = sa.create_engine(f"sqlite:///{old}")
    from jigworks.records.index import attempt_t

    cols = [sa.Column(c.name, c.type) for c in attempt_t.columns if c.name != "emulated"]
    sa.Table("attempt", sa.MetaData(), *cols).create(eng)
    eng.dispose()
    Index(old).ingest_record(rec)
    assert Index(old).attempts_of(["j_1"])[0]["emulated"] is True


def test_repro_says_when_emulation_changed():
    from jigworks.sched.repro import _place

    native = {"kind": "host", "os": "linux", "arch": "x86_64"}
    emu = {
        **native,
        "kind": "container",
        "emulated": True,
        "host_arch": "arm64",
        "emulator": "docker",
    }
    assert _place(native) == "natively (linux/x86_64)"
    assert _place(emu) == "emulated (linux/x86_64 on arm64, docker)"


def test_records_carry_their_place(tmp_path, home, fake_lab):
    """A build's record and a simulated test's say where they ran."""
    from tests.integration.test_run import records, run

    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "jigworks.yaml").write_text(
        'schema_version: "1"\nname: demo\nbuilds:\n'
        '  - { id: app, source: ., targets: [x], command: "true", artifacts: [] }\n'
        'tests:\n  - id: unit\n    runner: command\n    args: ["true"]\n'
        "    variants:\n      host: { provider: native_sim, target: native_sim }\n"
    )
    record, _, _ = run(root, home, fake_lab)
    places = {r.kind: r.environment.get("place") for r in records(home, record.run_id)}
    assert places["build"]["kind"] == "host" and "emulated" not in places["build"]
    assert places["build"]["arch"] == placement.host_place().arch


# ------------------------------------------------------------------------------- step 3


def _station(agent: str | None = None):
    from jigworks.station.inventory import InventoryFile

    doc: dict = {
        "schema_version": "1",
        "lab": "bench",
        "stations": [
            {
                "id": "nrf-a",
                "devices": [
                    {
                        "role": "dut",
                        "target": "nrf52840dk/nrf52840",
                        "flash": {"driver": "west", "runner": "jlink"},
                        "console": {"driver": "serial", "port": "/dev/ttyACM0"},
                        "power": {"driver": "uhubctl", "hub": "1-1", "port": 2},
                    }
                ],
            }
        ],
    }
    if agent is not None:
        doc["agent"] = {"name": agent, "url": "http://x", "key": "k"}
    parsed = InventoryFile.model_validate(doc)
    st = parsed.stations[0]
    st.lab, st._agent = parsed.lab, parsed.agent
    return st


def test_station_requirements_come_from_its_configuration():
    from jigworks.station.drivers import station_requirements

    got = {(r.axis, r.value) for r in station_requirements(_station())}
    assert got == {
        ("access", "probe"), ("tool", "JLinkExe"),  # jlink flashes directly: no west
        ("access", "serial"), ("access", "usb"), ("tool", "uhubctl"),
    }  # fmt: skip


def test_a_station_against_its_agents_profile():
    pi = {
        "os": "linux",
        "arch": "aarch64",
        "access": ["usb", "probe"],  # not in dialout
        "tools": {"west": "v1.5.0", "JLinkExe": "", "uhubctl": None},
    }
    st = _station("pi")
    f = placement.station_fit(st, {"pi": pi})
    assert sorted(r.value for r in f.unmet) == ["serial", "uhubctl"]
    assert placement.station_fit(st, {}).ok  # no profile yet: not refused
    assert placement.describe_profile(pi) == (
        "linux/aarch64; reaches usb, probe; has west 1.5.0, JLinkExe; no uhubctl"
    )
    msg = placement.explain_lab([f])
    assert msg.startswith("can't run on any station: bench/nrf-a (agent pi):") and "uhubctl" in msg
    pi["access"].append("serial")
    pi["tools"]["uhubctl"] = "uhubctl 2.5.0"
    assert (
        placement.explain_lab([placement.station_fit(st, {"pi": pi})])
        == "runs on bench/nrf-a (agent pi)"
    )


def test_probe_profile_is_plain_data():
    import json

    pr = placement.probe_profile(["no-such-tool-here"])
    assert pr["os"] and pr["arch"] and pr["tools"]["no-such-tool-here"] is None
    json.dumps(pr)


# --------------------------------------------------------------- containers and environments


def test_a_container_builds_with_its_images_sdk(monkeypatch):
    """Decision 0010: in a container the chosen environment gives the sources and the image
    the toolchain; they must agree, checked before anything builds."""
    from types import SimpleNamespace as NS

    from jigworks.build.environments import Resolution
    from jigworks.records.models import EnvironmentRecord
    from jigworks.sched import engine as eng
    from jigworks.station import container

    sdk = {"img:sdk1": "1.0.1", "img:sdk0": "0.17.2", "img:none": None}

    class FakeEngine:
        def __init__(self, runtime):
            self.image = runtime.image

        def zephyr_sdk(self):
            return sdk[self.image]

    monkeypatch.setattr(container, "ContainerEngine", FakeEngine)

    def check(image, zephyr_sdk="0.17.4", toolchain=None):
        res = Resolution({}, {"app": "k1"}, [])
        res.environments["k1"] = EnvironmentRecord(
            kind="zephyr", key="k1", lock={"version": "4.2.0", "sdk": zephyr_sdk}
        )
        job = NS(kind="build", build_id="app", runtime=ContainerRuntime(image=image))
        plan = NS(defaults=NS(toolchain=toolchain))
        eng.Engine._check_image_sdks(None, plan, NS(jobs=[job]), res)  # type: ignore[arg-type]
        return res.sdks.get("app")

    assert check("img:sdk0") == "0.17.2"  # same major: the record names the image's SDK
    with pytest.raises(
        eng.RunError, match=r"asks for SDK 0.17.4 and the image img:sdk1 carries SDK 1.0.1"
    ):
        check("img:sdk1")
    with pytest.raises(eng.RunError, match="has no Zephyr SDK"):
        check("img:none")
    with pytest.raises(eng.RunError, match=r"zephyr-sdk@0\.17\.4 pinned"):
        check("img:sdk0", toolchain="zephyr-sdk@0.17.4")


def test_babblesim_built_in_a_runtime_lives_with_a_built_environment(tmp_path):
    from jigworks.build.instances import MARKER
    from jigworks.build.runner import bsim_runtime_root

    ws = tmp_path / "ws"
    comps = ws / "tools" / "bsim" / "components"
    comps.mkdir(parents=True)
    work = tmp_path / "work"
    assert bsim_runtime_root(comps, work) == work / "bsim"  # the user's: not written to
    (ws / MARKER).parent.mkdir()
    (ws / MARKER).write_text("{}")
    assert bsim_runtime_root(comps, work) == ws / ".jigworks" / "bsim"  # pruned with it


def test_check_warns_about_lab_hosts_only_when_an_agent_described_them():
    """A station this machine is said to serve is often checked elsewhere (CI, a laptop): its
    placement is shown, not warned about. An agent's profile is its host, so that one warns."""
    from pathlib import Path

    from jigworks.station.inventory import AgentRef, Inventory

    root = Path(__file__).parents[2] / "examples" / "zephyr-hil-demo"

    def codes(agent: bool) -> list[str]:
        inv = Inventory.load(root / "lab")
        if agent:
            for st in inv.stations:
                st._agent = AgentRef(name="pi", url="http://pi:8790", key="k" * 16)
        lp = load_plan(root)
        bare = {"os": "linux", "arch": "arm64", "access": ["usb", "probe", "serial"], "tools": {}}
        tools = {t: None for t in ("nrfutil", "uhubctl", "esptool", "west", "JLinkExe")}
        check_plan(lp, inv, profiles={"pi": {**bare, "tools": tools}})
        return [d.code for d in lp.diagnostics if d.code == "placement"]

    assert codes(agent=False) == []
    assert codes(agent=True)  # nrfutil, uhubctl and esptool missing on the agent's host


def test_what_an_image_declares_about_its_sdk(monkeypatch):
    """Read from the image's config without running it: the label, Zephyr CI's ZSDK_VERSION,
    or the version in ZEPHYR_SDK_INSTALL_DIR, in that order."""
    import json
    import subprocess
    from types import SimpleNamespace as NS

    from jigworks.station.container import ContainerEngine, sdk_from_config

    label = {"org.zephyrproject.sdk.version": "1.0.1"}
    assert sdk_from_config({"Labels": label, "Env": ["ZSDK_VERSION=0.17.0"]}) == (
        "1.0.1", "label org.zephyrproject.sdk.version",
    )  # fmt: skip
    assert sdk_from_config({"Env": ["ZSDK_VERSION=1.0.1"]}) == ("1.0.1", "ZSDK_VERSION")
    assert sdk_from_config(
        {"Env": ["ZEPHYR_SDK_INSTALL_DIR=/opt/toolchains/zephyr-sdk-0.17.2"]}
    ) == ("0.17.2", "ZEPHYR_SDK_INSTALL_DIR")
    assert sdk_from_config({"Env": ["VIRTUAL_ENV=/opt/venv"], "Labels": None}) is None

    # not pulled: the registry's config for this machine's platform
    index = {
        "linux/amd64": {"config": {"Env": ["ZSDK_VERSION=1.0.1"]}},
        "linux/arm64": {"config": {"Env": ["ZSDK_VERSION=0.17.4"]}},
    }

    def run(argv, **kw):
        if argv[1:3] == ["image", "inspect"]:
            return NS(returncode=1, stdout="")
        return NS(returncode=0, stdout=json.dumps(index))

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr("platform.machine", lambda: "aarch64")
    eng = object.__new__(ContainerEngine)
    eng.name, eng.cli, eng.image = "docker", "docker", "img"
    assert eng.declared_sdk() == ("0.17.4", "ZSDK_VERSION")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    assert eng.declared_sdk() == ("1.0.1", "ZSDK_VERSION")
