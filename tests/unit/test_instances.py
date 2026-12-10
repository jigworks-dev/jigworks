"""Decision 0010, M4d step 3: environments Jigworks builds, SDKs it installs, retention."""

from __future__ import annotations

import os
import stat
import time
from pathlib import Path

import pytest

from jigworks.build import environments as envs
from jigworks.build import instances
from jigworks.build.instances import Builder, InstanceError
from jigworks.plan.models import Plan, ZephyrEnv
from jigworks.records.models import EnvironmentRecord, TestRecord
from tests.unit.test_environments import freeze, git, make_zephyr

FAKE_WEST = r"""#!/bin/sh
# a west that builds workspaces out of thin air: init writes .west, update makes zephyr/
echo "$@" >> "$FAKE_WEST_LOG"
case "$1" in
  init) mkdir -p .west && printf '[manifest]\npath = manifest\n' > .west/config ;;
  update)
    [ -n "$FAKE_WEST_FAIL" ] && { echo "boom: could not fetch" >&2; exit 1; }
    cp -R "$FAKE_ZEPHYR" zephyr ;;
  manifest) cat "$FAKE_FREEZE" ;;
  sdk) shift; while [ "$1" ]; do [ "$1" = "-b" ] && base="$2"; [ "$1" = "--version" ] && v="$2"; shift; done
       mkdir -p "$base/zephyr-sdk-$v" && echo "$v" > "$base/zephyr-sdk-$v/sdk_version" ;;
  boards) printf 'nrf52840dk|%s\nnrf52_bsim|%s\n' "$FAKE_BOARDS/nrf52840dk" "$FAKE_BOARDS/nrf52_bsim" ;;
esac
"""


@pytest.fixture
def fake_west(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    west = bindir / "west"
    west.write_text(FAKE_WEST)
    west.chmod(west.stat().st_mode | stat.S_IEXEC)
    zephyr = tmp_path / "upstream-zephyr"
    rev = make_zephyr(zephyr, version=(4, 2, 0), sdk="0.17.2")
    (tmp_path / "freeze.yml").write_text(freeze(rev))
    boards = tmp_path / "boards"
    (boards / "nrf52840dk").mkdir(parents=True)
    (boards / "nrf52840dk" / "nrf52840dk_nrf52840.yaml").write_text("identifier: x\narch: arm\n")
    (boards / "nrf52_bsim").mkdir()
    (boards / "nrf52_bsim" / "nrf52_bsim.yaml").write_text("arch: posix\n")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_WEST_LOG", str(tmp_path / "west.log"))
    monkeypatch.setenv("FAKE_ZEPHYR", str(zephyr))
    monkeypatch.setenv("FAKE_FREEZE", str(tmp_path / "freeze.yml"))
    monkeypatch.setenv("FAKE_BOARDS", str(boards))
    monkeypatch.setattr(Builder, "_venv", lambda self, inst, log: None)  # no PyPI in tests
    return tmp_path / "west.log", rev


def builder(tmp_path) -> Builder:
    return Builder(
        envs_dir=tmp_path / "home" / "envs",
        toolchains=tmp_path / "home" / "toolchains",
        min_free_gb=0,
    )


# ---------------------------------------------------------------------------------- specs


def test_spec_for_version_narrows_and_adds_babblesim():
    spec = instances.spec_for_version("a" * 40, "v4.2.0", ["hal_nordic", "cmsis_6"], bsim=True)
    text = spec.manifest
    assert "revision: " + "a" * 40 in text and "+babblesim" in text
    assert "nrf_hw_models" in text and "tools/bsim/components/*" in text
    assert (
        spec.id
        == instances.spec_for_version("a" * 40, "v4.2.0", ["cmsis_6", "hal_nordic"], True).id
    )
    assert spec.id != instances.spec_for_version("a" * 40, "v4.2.0", ["cmsis_6"], True).id
    full = instances.spec_for_version("a" * 40, "main", None, bsim=False)
    assert "import: true" in full.manifest and "babblesim" not in full.manifest


def test_spec_for_manifest_and_lock():
    spec = instances.spec_for_manifest(
        "manifest:\n  projects: [{name: zephyr, url: u, revision: v4.5.0, import: true}]\n"
        "  self: {path: app}\n",
        "west.yml",
    )
    assert "path: manifest" in spec.manifest
    with pytest.raises(InstanceError, match="imports from its own repository"):
        instances.spec_for_manifest("manifest:\n  self: {import: sub}\n", "west.yml")
    lock = {"projects": {"zephyr": {"url": "u", "revision": "r" * 40, "path": "zephyr"}}}
    text = instances.spec_for_lock(lock, "k").manifest
    assert "r" * 40 in text and "west-commands: scripts/west-commands.yml" in text
    with pytest.raises(InstanceError, match="without project paths"):
        instances.spec_for_lock({"projects": {"zephyr": {"url": "u", "revision": "r"}}}, "k")


# ------------------------------------------------------------------------------- building


def test_build_a_zephyr_instance_once(fake_west, tmp_path):
    log, rev = fake_west
    b = builder(tmp_path)
    spec = instances.spec_for_version(rev, "v4.2.0", ["hal_nordic"], bsim=False)
    inst = b.zephyr(spec)
    assert (inst / instances.MARKER).is_file() and (inst / "zephyr" / "VERSION").is_file()
    assert inst.parent == tmp_path / "home" / "envs" / "zephyr" and inst.name == spec.id
    calls = log.read_text().splitlines()
    assert calls[0] == "init -l manifest"
    assert "ZEPHYR_BASE" not in instances._clean_env(None)  # another workspace's would mislead west
    assert calls[1] == "update --narrow"  # nothing to clone from yet
    assert calls[2] == "list -f {name} {abspath}"  # its repositories into the git store
    assert b.zephyr(spec) == inst  # built once
    assert len(log.read_text().splitlines()) == 3
    # the next one clones from the store first, then the most recently used workspace (a full
    # clone: a shallow one isn't used)
    other = instances.spec_for_version(rev, "v4.2.0", None, bsim=False)
    b.zephyr(other, seed=instances._seed([inst, tmp_path]))
    store = tmp_path / "home" / "envs" / "git"
    assert log.read_text().splitlines()[-2] == (
        f"update --narrow --name-cache {store} --path-cache {inst}"
    )
    found = envs.instance("zephyr", inst, source="built")
    assert found.lock["version"] == "4.2.0" and found.lock["sdk"] == "0.17.2"


def test_a_failed_build_leaves_nothing_but_its_log(fake_west, tmp_path, monkeypatch):
    _, rev = fake_west
    b = builder(tmp_path)
    spec = instances.spec_for_version(rev, "v4.2.0", None, bsim=False)
    monkeypatch.setenv("FAKE_WEST_FAIL", "1")
    with pytest.raises(InstanceError, match="boom: could not fetch"):
        b.zephyr(spec)
    assert not (b.envs_dir / "zephyr" / spec.id).exists()
    assert "boom" in (b.envs_dir / "zephyr" / f"{spec.id}.failed.log").read_text()
    monkeypatch.delenv("FAKE_WEST_FAIL")
    assert (b.zephyr(spec) / instances.MARKER).is_file()  # tried again next time
    assert not (b.envs_dir / "zephyr" / f"{spec.id}.failed.log").exists()


def test_no_room_is_an_error(fake_west, tmp_path, monkeypatch):
    _, rev = fake_west
    b = builder(tmp_path)
    b.min_free_gb = 10
    asked = []
    b.prune = asked.append
    monkeypatch.setattr(instances, "free_gb", lambda path: 1.0)
    with pytest.raises(InstanceError, match="env_disk_full"):
        b.zephyr(instances.spec_for_version(rev, "v4.2.0", None, bsim=False))
    assert asked == [10]  # it tried to make room first


def test_sdk_install_and_toolchains(fake_west, tmp_path):
    log, _ = fake_west
    b = builder(tmp_path)
    zephyr = tmp_path / "upstream-zephyr"
    need, unknown = instances.board_toolchains(zephyr, ["nrf52840dk/nrf52840", "nrf52_bsim"])
    assert need == {"arm-zephyr-eabi"} and unknown == []  # posix needs none
    sdk = b.sdk("0.17.2", zephyr, need)
    assert (sdk / "sdk_version").read_text().strip() == "0.17.2"
    assert sdk.parent == b.toolchains and (sdk / instances.SDK_INSTALLED).is_file()
    assert "sdk install --version 0.17.2 -b" in log.read_text()
    assert "-t arm-zephyr-eabi" in log.read_text()


def test_idf_release(monkeypatch):
    out = "\n".join(
        [
            "a1\trefs/tags/v6.1",
            "b1\trefs/tags/v6.1^{}",
            "a2\trefs/tags/v6.1.1",
            "b2\trefs/tags/v6.1.1^{}",
            "a3\trefs/tags/v6.1.2",
            "a10\trefs/tags/v6.1.10",
            "x\trefs/tags/v6.1.1-rc1",
        ]
    )
    monkeypatch.setattr("jigworks.build.provenance.run_quiet", lambda *a, **k: out)
    assert instances.idf_release("v6.1") == ("v6.1", "b1")  # the tag itself, peeled
    assert instances.idf_release("v6.1.1") == ("v6.1.1", "b2")
    monkeypatch.setattr(
        "jigworks.build.provenance.run_quiet",
        lambda *a, **k: "\n".join(
            ln for ln in out.splitlines() if not ln.endswith(("/v6.1", "/v6.1^{}"))
        ),
    )
    assert instances.idf_release("v6.1") == ("v6.1.10", "a10")  # the newest patch
    with pytest.raises(InstanceError):
        instances.idf_release("v9.9")


# ---------------------------------------------------------------------------- resolution


class FakeMaker:
    """Records what resolution asks for; builds instances from a workspace it's given."""

    def __init__(self, ws: Path, sdk_dir: Path):
        self.ws, self.sdk_dir, self.calls = ws, sdk_dir, []
        self.made: list[envs.Ambient] = []

    def _inst(self):
        inst = envs.zephyr_ambient(self.ws, freeze(self.rev))
        inst.source = "built"
        self.made.append(inst)
        return inst

    def zephyr(self, want, project_root, bsim, seeds):
        self.calls.append(("zephyr", want.describe(), bsim))
        return self._inst()

    def zephyr_lock(self, rec, bsim, seeds):
        self.calls.append(("lock", rec.key))
        return self._inst()

    def esp_idf(self, want, chips):
        raise AssertionError

    def sdk(self, version, inst, targets):
        self.calls.append(("sdk", version, tuple(targets)))
        (self.sdk_dir / "sdk_version").parent.mkdir(parents=True, exist_ok=True)
        (self.sdk_dir / "sdk_version").write_text(version)
        return self.sdk_dir

    def toolchains_ok(self, sdk, inst, targets):
        self.calls.append(("toolchains", sdk.name))

    def built(self):
        return list(self.made)

    def idf_tools(self):
        return Path("/nowhere")


@pytest.fixture
def maker(tmp_path):
    ws = tmp_path / "built"
    rev = make_zephyr(ws / "zephyr", version=(4, 2, 0), sdk="0.17.2")
    git(ws / "zephyr", "tag", "v4.2.0")
    (ws / "tools" / "bsim" / "components").mkdir(parents=True)
    (ws / ".jigworks" / "venv" / "bin").mkdir(parents=True)
    (ws / ".jigworks" / "venv" / "bin" / "python").write_text("")
    m = FakeMaker(ws, tmp_path / "toolchains" / "zephyr-sdk-0.17.2")
    m.rev = rev
    return m


def plan_with(builds):
    return Plan.model_validate({"schema_version": "1", "name": "p", "builds": builds})


def test_resolution_builds_what_is_missing(maker, tmp_path, monkeypatch):
    monkeypatch.setattr(envs, "zephyr_sdks", lambda dirs: [])  # no SDK anywhere yet
    plan = plan_with([{"id": "a", "targets": ["nrf52_bsim"], "zephyr": "v4.2.0"}])
    res = envs.resolve(
        plan,
        plan.builds,
        tmp_path,
        zephyr_workspace=None,
        west_freeze=None,
        idf_root=None,
        maker=maker,
    )
    assert not res.problems, res.problems
    assert maker.calls[0] == ("zephyr", "v4.2.0", True)  # a *_bsim target: with BabbleSim
    assert ("sdk", "0.17.2", ("nrf52_bsim",)) in maker.calls
    assert res.environments[res.by_build["a"]].source == "built"
    assert res.env_vars["a"]["JIGWORKS_VENV"].endswith(".jigworks/venv")
    assert res.sdks == {"a": "0.17.2"}
    # the next resolution finds it built
    maker.calls.clear()
    res = envs.resolve(
        plan,
        plan.builds,
        tmp_path,
        zephyr_workspace=None,
        west_freeze=None,
        idf_root=None,
        maker=maker,
        sdk_dirs=[tmp_path / "toolchains"],
    )
    assert not any(c[0] == "zephyr" for c in maker.calls)


def test_pins_rebuild_from_the_lock(maker, tmp_path, monkeypatch):
    monkeypatch.setattr(envs, "zephyr_sdks", lambda dirs: [("0.17.2", tmp_path)])
    inst = envs.zephyr_ambient(maker.ws, freeze(maker.rev))
    pin = inst.record("v4.2.0")
    plan = plan_with([{"id": "a", "targets": ["x"]}])  # names nothing: the pin decides
    res = envs.resolve(
        plan,
        plan.builds,
        tmp_path,
        zephyr_workspace=None,
        west_freeze=None,
        idf_root=None,
        maker=maker,
        pins={"a": pin},
    )
    assert not res.problems, res.problems
    assert maker.calls[0] == ("lock", pin.key) and res.by_build["a"] == pin.key
    assert res.workspaces["a"] == maker.ws
    bad = pin.model_copy(update={"key": "0" * 16})
    res = envs.resolve(
        plan,
        plan.builds,
        tmp_path,
        zephyr_workspace=None,
        west_freeze=None,
        idf_root=None,
        maker=maker,
        pins={"a": bad},
    )
    assert "came out as" in res.problems[0]


# ----------------------------------------------------------------------------- retention


def test_prune_plan(tmp_path, monkeypatch):
    envs_dir, toolchains = tmp_path / "envs", tmp_path / "toolchains"
    now = time.time()

    def make(name, age_days):
        d = envs_dir / "zephyr" / name
        (d / ".jigworks").mkdir(parents=True)
        (d / instances.MARKER).write_text('{"kind": "zephyr"}')
        (d / "data").write_bytes(b"x" * 1000)
        instances.touch(d)
        t = now - age_days * 86400
        os.utime(d / instances.USED, (t, t))
        return d

    old, kept, recent, mid = (
        make("old", 100),
        make("kept", 200),
        make("recent", 0.1),
        make("mid", 10),
    )
    (envs_dir / "zephyr" / "half").mkdir()  # no marker: not an instance (a build going on)
    sdk = toolchains / "zephyr-sdk-0.17.4"
    sdk.mkdir(parents=True)
    (sdk / "sdk_version").write_text("0.17.4")
    (sdk / instances.SDK_INSTALLED).touch()
    os.utime(sdk / instances.SDK_INSTALLED, (now - 100 * 86400,) * 2)
    by_hand = toolchains / "zephyr-sdk-0.16.8"  # not Jigworks's: never pruned, however old
    by_hand.mkdir()
    (by_hand / "sdk_version").write_text("0.16.8")
    os.utime(by_hand, (now - 900 * 86400,) * 2)

    plan = instances.prune_plan(
        envs_dir, toolchains, keep_days=90, protected={kept}, in_use=set(), now=now
    )
    assert {r.path for r in plan} == {old, sdk}
    assert all(r.size >= 1000 for r in plan if r.path == old)

    monkeypatch.setattr(instances, "free_gb", lambda path: 0.0)
    plan = instances.prune_plan(
        envs_dir,
        toolchains,
        keep_days=90,
        protected={kept},
        in_use=set(),
        now=now,
        need_free_gb=1e-6 * 1.5,  # needs ~1.5 kB more than the old one frees
    )
    # the least recently used beyond the age limit goes; one used today never does
    assert {r.path for r in plan} == {old, mid, sdk}
    instances.remove(plan)
    assert not old.exists() and recent.exists() and kept.exists()


# --------------------------------------------------------------------------------- repro


def test_job_environments(tmp_path):
    from jigworks.records.writer import ResultsTree
    from jigworks.sched.repro import job_environments

    tree = ResultsTree(tmp_path)
    for build, key in (("hr-central-42", "k42"), ("hr-central", "k45")):
        rec = TestRecord(
            kind="build",
            test_id=f"demo/build:{build}",
            job_id=f"j_{build}",
            attempt=1,
            run_id="r_1",
            target="nrf52_bsim",
            runner="west",
            status="passed",
            started_at="2026-12-10T00:00:00Z",
            environment={"env": key},
        )
        path = tree.attempt_dir("r_1", rec.job_id, 1) / "record.json"
        path.parent.mkdir(parents=True)
        path.write_text(rec.model_dump_json())
    assert job_environments(tree, "r_1") == {"hr-central-42": "k42", "hr-central": "k45"}


def test_engine_puts_a_built_environments_python_first(tmp_path):
    from jigworks.build.environments import Resolution
    from jigworks.home import Home
    from jigworks.sched.engine import Engine, PreparedRun

    engine = Engine(Home.resolve(tmp_path / "home"))
    p = PreparedRun.__new__(PreparedRun)
    p.envs = Resolution({}, {}, [], env_vars={"a": {"JIGWORKS_VENV": "/v", "ZEPHYR_BASE": "/z"}})
    p.request = type("R", (), {"trust": "trusted"})()
    env = engine._build_env(p, ["a"])
    assert env["PATH"].startswith(f"/v/bin{os.pathsep}") and env["JIGWORKS_WEST"] == "/v/bin/west"
    assert env["VIRTUAL_ENV"] == "/v" and "JIGWORKS_VENV" not in env


def test_config_defaults():
    from jigworks.home import Config

    cfg = Config().environments
    assert (cfg.build, cfg.keep_days, cfg.min_free_gb) == ("auto", 90, 20)


def test_pinned_record_roundtrip():
    rec = EnvironmentRecord(kind="zephyr", key="k", source="built", lock={"projects": {}})
    assert EnvironmentRecord.model_validate_json(rec.model_dump_json()) == rec
    assert ZephyrEnv(version="v4.2.0").describe() == "v4.2.0"


def test_repro_compares_only_the_jobs_environments():
    from jigworks.records.models import Provenance
    from jigworks.sched.repro import environment_differences

    def env(key, version):
        return EnvironmentRecord(kind="zephyr", key=key, source="built", lock={"version": version})

    a = Provenance.model_construct(
        environments={"k42": env("k42", "4.2.0"), "k45": env("k45", "4.5.0")}, west_lock=None
    )
    b = Provenance.model_construct(environments={"k42": env("k42", "4.2.0")}, west_lock=None)
    assert environment_differences(a, b, {"k42"}) == []
    assert environment_differences(a, b)  # the whole run's: they differ


def test_the_git_store_shares_objects_and_forgets_pruned_environments(tmp_path, monkeypatch):
    """Each built workspace's repositories go into <envs>/git/<name> (hardlinked), for the next
    one's west update --name-cache; a shallow one can't be shared; pruning drops its ref."""
    import subprocess

    from jigworks.build import instances
    from jigworks.build.instances import Builder

    def git(*a, cwd=None):
        subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)

    up = tmp_path / "up"
    up.mkdir()
    git("init", "-q", "-b", "main", str(up))
    for i in range(3):  # some history
        (up / "f").write_text(str(i))
        git("add", "f", cwd=up)
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", f"c{i}", cwd=up)
    inst = tmp_path / "envs" / "zephyr" / "k1"
    full, shallow = inst / "zephyr", inst / "modules" / "hal"
    git("clone", "-q", "--no-local", str(up), str(full))
    git("clone", "-q", "--depth", "1", f"file://{up}", str(shallow))
    b = Builder(envs_dir=tmp_path / "envs", toolchains=tmp_path / "tc")
    monkeypatch.setattr(Builder, "_projects", lambda self, i: [("zephyr", full), ("hal", shallow)])
    log = tmp_path / "log"
    b._stash(inst, "k1", log)

    store = tmp_path / "envs" / "git"
    assert (store / "zephyr" / "HEAD").is_file() and not (store / "hal").exists()
    packs = list((store / "zephyr" / "objects").rglob("*.pack")) + [
        p for p in (store / "zephyr" / "objects").rglob("*") if p.is_file() and len(p.name) == 38
    ]
    assert packs and all(p.stat().st_nlink > 1 for p in packs)  # hardlinked, not copied
    refs = lambda: subprocess.run(  # noqa: E731
        ["git", "-C", str(store / "zephyr"), "for-each-ref", "--format=%(refname)", "refs/jigworks"],
        capture_output=True, text=True, check=True,
    ).stdout.split()  # fmt: skip
    assert refs() == ["refs/jigworks/k1"]
    b._stash(inst, "k2", log)  # a second environment: a fetch, its own ref
    assert refs() == ["refs/jigworks/k1", "refs/jigworks/k2"]
    instances.forget(store, ["k1"])
    assert refs() == ["refs/jigworks/k2"]


def test_a_mismatched_image_is_refused_before_the_environment_is_built(maker, tmp_path):
    """The image declares SDK 1.0.1; Zephyr 4.2 asks for 0.17.2 (from the git store, here
    faked): refused without building. Without a declaration, or matching, it's built."""
    plan = plan_with([{"id": "a", "targets": ["qemu_cortex_m3"], "zephyr": "v4.2.0"}])
    maker.wanted_sdk = lambda want: "0.17.2"

    def resolve(image_sdks):
        return envs.resolve(
            plan, plan.builds, tmp_path, zephyr_workspace=None, west_freeze=None,
            idf_root=None, maker=maker, host_builds=set(), image_sdks=image_sdks,
        )  # fmt: skip

    res = resolve({"a": ("1.0.1", "img:sdk1")})
    assert maker.calls == []  # nothing built
    assert (
        len(res.problems) == 1 and "asks for SDK 0.17.2 and the image img:sdk1" in (res.problems[0])
    )
    assert "before building the environment" in res.problems[0]
    assert not resolve({"a": ("0.17.4", "img:sdk0")}).problems  # same major: built
    assert maker.calls[0][0] == "zephyr"


def test_the_sdk_a_zephyr_wants_is_read_from_the_git_store(maker, tmp_path, monkeypatch):
    import subprocess

    m = instances.Maker(builder(tmp_path))
    want = envs.zephyr_env("v4.2.0")
    assert m.wanted_sdk(want) is None  # no store yet
    store = tmp_path / "home" / "envs" / "git" / "zephyr"
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(maker.ws / "zephyr"), str(store)], check=True
    )
    monkeypatch.setattr(envs, "resolve_ref", lambda *a: maker.rev)
    assert m.wanted_sdk(want) == "0.17.2"
    monkeypatch.setattr(envs, "resolve_ref", lambda *a: "f" * 40)  # not in the store
    assert m.wanted_sdk(want) is None
