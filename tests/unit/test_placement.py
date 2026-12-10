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
