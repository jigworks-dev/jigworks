"""Decision 0010, M4d step 1: plans name environments; runs resolve and record them by key."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from jigworks.build import environments as envs
from jigworks.plan.models import Build, Defaults, Plan, ZephyrEnv, zephyr_env
from jigworks.records.models import EnvironmentRecord, Provenance


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def make_zephyr(path: Path, version=(4, 5, 0), sdk="1.0.1", req="pyelftools\n") -> str:
    path.mkdir(parents=True)
    (path / "VERSION").write_text(
        f"VERSION_MAJOR = {version[0]}\nVERSION_MINOR = {version[1]}\nPATCHLEVEL = {version[2]}\n"
        "VERSION_TWEAK = 0\nEXTRAVERSION =\n"
    )
    (path / "SDK_VERSION").write_text(sdk + "\n")
    (path / "scripts").mkdir()
    (path / "scripts" / "requirements-base.txt").write_text(req)
    git(path, "init", "-q")
    git(path, "add", ".")
    git(path, "commit", "-qm", "zephyr")
    return git(path, "rev-parse", "HEAD")


def freeze(zephyr_rev: str, extra: str = "") -> str:
    return f"""manifest:
  projects:
  - name: zephyr
    url: https://github.com/zephyrproject-rtos/zephyr
    revision: {zephyr_rev}
  - name: hal_nordic
    url: https://github.com/zephyrproject-rtos/hal_nordic
    revision: {"a" * 40}
    path: modules/hal/nordic
  - name: not_cloned
    url: https://example.com/x
    revision: {"b" * 40}
{extra}"""


@pytest.fixture
def workspace(tmp_path: Path):
    ws = tmp_path / "ws"
    rev = make_zephyr(ws / "zephyr")
    (ws / "modules" / "hal" / "nordic").mkdir(parents=True)
    return ws, rev


# ------------------------------------------------------------------------------------ plans


def test_plan_names_zephyr_by_version_or_manifest():
    assert zephyr_env("v4.5.0") == ZephyrEnv(version="v4.5.0")
    b = Build.model_validate({"id": "a", "targets": ["x"], "zephyr": "v4.5.0", "esp-idf": "v6.1"})
    assert b.zephyr == "v4.5.0" and b.esp_idf == "v6.1"
    d = Defaults.model_validate({"zephyr": {"version": "v4.5.0", "projects": ["hal_nordic"]}})
    assert d.zephyr.describe() == "v4.5.0 (1 projects)"
    # defaults.manifest is short for zephyr: { manifest: ... } (it used to be ignored)
    assert Defaults.model_validate({"manifest": "west.yml"}).zephyr == ZephyrEnv(
        manifest="west.yml"
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"zephyr": {"manifest": "west.yml", "version": "v4.5.0"}},
        {"zephyr": {}},
        {"zephyr": {"manifest": "west.yml", "projects": ["x"]}},
        {"manifest": "west.yml", "zephyr": "v4.5.0"},
        {"esp_idf": "v6.1"},  # the YAML key is esp-idf
    ],
)
def test_plan_rejects_ambiguous_environments(bad):
    with pytest.raises(ValidationError):
        Defaults.model_validate(bad)


# ---------------------------------------------------------------------------------- locks


def test_zephyr_lock_and_key(workspace):
    ws, rev = workspace
    amb = envs.zephyr_ambient(ws, freeze(rev))
    assert amb.lock["version"] == "4.5.0" and amb.lock["sdk"] == "1.0.1"
    # only projects checked out count: an inactive one isn't part of what a build sees
    assert set(amb.lock["projects"]) == {"zephyr", "hal_nordic"}
    assert amb.key == envs.zephyr_ambient(ws, freeze(rev)).key  # stable
    (ws / "zephyr" / "scripts" / "requirements-base.txt").write_text("pyelftools\nnew\n")
    assert envs.zephyr_ambient(ws, freeze(rev)).key != amb.key  # requirements are in it


def test_zephyr_as_the_manifest_repository(tmp_path):
    """west init's default layout: Zephyr is the manifest repo, so not in the frozen projects."""
    ws = tmp_path / "ws"
    rev = make_zephyr(ws / "zephyr")
    amb = envs.zephyr_ambient(ws, "manifest:\n  projects: []\n")
    assert amb.lock["projects"]["zephyr"]["revision"] == rev


def test_version_check(workspace, tmp_path):
    ws, rev = workspace
    git(ws / "zephyr", "tag", "v4.5.0")
    amb = envs.zephyr_ambient(ws, freeze(rev))
    assert envs.zephyr_problem(ZephyrEnv(version="v4.5.0"), amb, tmp_path) is None
    assert envs.zephyr_problem(ZephyrEnv(version=rev[:10]), amb, tmp_path) is None
    (ws / "zephyr" / "x").write_text("x")
    git(ws / "zephyr", "add", ".")
    git(ws / "zephyr", "commit", "-qm", "next")
    git(ws / "zephyr", "tag", "v4.6.0")
    problem = envs.zephyr_problem(ZephyrEnv(version="v4.6.0"), amb, tmp_path)
    assert "wants Zephyr v4.6.0" in problem and "has 4.5.0" in problem
    missing = envs.zephyr_problem(
        ZephyrEnv(version="v4.5.0", projects=["hal_nordic", "hal_espressif"]), amb, tmp_path
    )
    assert "doesn't have hal_espressif" in missing


def test_remote_tags_are_cached(tmp_path):
    """West fetches by commit, so a checkout rarely has tags: the remote is asked, and a tag's
    commit is kept (tags don't move), so the next run needs no network."""
    upstream = tmp_path / "upstream"
    rev = make_zephyr(upstream)
    git(upstream, "tag", "v4.5.0")
    clone = tmp_path / "clone"
    clone.mkdir()
    git(clone, "init", "-q")
    cache = tmp_path / "tags.json"
    assert envs.resolve_ref(clone, str(upstream), "v4.5.0", cache) == rev
    git(upstream, "tag", "-d", "v4.5.0")  # gone upstream: the cache answers
    assert envs.resolve_ref(clone, str(upstream), "v4.5.0", cache) == rev
    assert envs.resolve_ref(clone, str(upstream), "nope", cache) is None


def test_manifest_check(workspace, tmp_path, monkeypatch):
    ws, rev = workspace
    amb = envs.zephyr_ambient(ws, freeze(rev))
    project = tmp_path / "app"
    project.mkdir()
    (project / "west.yml").write_text("manifest: {}\n")
    config = {"manifest.path": "../app", "manifest.file": "west.yml"}

    def fake_run_quiet(argv, cwd=None, timeout=30):
        return config.get(argv[-1]) if argv[1:3] == ["config", argv[-1]] else None

    monkeypatch.setattr("jigworks.build.provenance.run_quiet", fake_run_quiet)
    config["manifest.path"] = str(project)  # the workspace's manifest repo is the app
    assert envs.zephyr_problem(ZephyrEnv(manifest="west.yml"), amb, project) is None
    config["manifest.path"] = "manifest"
    problem = envs.zephyr_problem(ZephyrEnv(manifest="west.yml"), amb, project)
    assert "uses" in problem and "manifest" in problem


def test_idf_check(tmp_path):
    amb = envs.Ambient("esp-idf", tmp_path, {"version": "6.1.1", "commit": "c" * 40})
    assert envs.idf_problem("v6.1", amb) is None
    assert envs.idf_problem("v6.1.1", amb) is None
    assert "wants ESP-IDF v6.0" in envs.idf_problem("v6.0", amb)
    assert envs.idf_problem("v6.1.10", amb) is not None


def plan_with(builds: list[dict], defaults: dict | None = None) -> Plan:
    return Plan.model_validate(
        {"schema_version": "1", "name": "p", "defaults": defaults or {}, "builds": builds}
    )


def test_resolve_per_build(workspace, tmp_path, monkeypatch):
    ws, rev = workspace
    monkeypatch.setattr(envs, "zephyr_sdks", lambda dirs: [("1.0.1", tmp_path / "sdk")])
    git(ws / "zephyr", "tag", "v4.5.0")
    plan = plan_with(
        [
            {"id": "a", "targets": ["x"]},
            {"id": "b", "targets": ["x"], "zephyr": "v4.5.0"},
            {"id": "c", "targets": ["x"], "command": "make"},  # not a framework build
        ]
    )
    res = envs.resolve(
        plan, plan.builds, tmp_path, zephyr_workspace=ws, west_freeze=freeze(rev), idf_root=None
    )
    assert not res.problems
    assert set(res.by_build) == {"a", "b"} and len(set(res.by_build.values())) == 1
    (env,) = res.environments.values()
    assert env.wanted == "v4.5.0"  # the named one is recorded
    assert "b" in res.env_vars and "a" not in res.env_vars  # a keeps the ambient one as is

    plan = plan_with(
        [{"id": "a", "targets": ["x"]}, {"id": "b", "targets": ["y"]}], {"zephyr": "v9.9"}
    )
    res = envs.resolve(
        plan, plan.builds, tmp_path, zephyr_workspace=ws, west_freeze=freeze(rev), idf_root=None
    )
    assert len(res.problems) == 1 and res.problems[0].startswith("builds a, b: can't resolve")
    assert "jigworks env adopt" in res.problems[0]

    plan = plan_with([{"id": "a", "targets": ["x"]}], {"zephyr": "v4.5.0"})
    res = envs.resolve(
        plan, plan.builds, tmp_path, zephyr_workspace=None, west_freeze=None, idf_root=None
    )
    assert res.problems == [
        "build a: wants zephyr v4.5.0, but none was found here; adopt one that does "
        "(jigworks env adopt <path>) or let Jigworks build it (environments.build: auto)"
    ]


def test_diff(workspace):
    ws, rev = workspace
    a = envs.zephyr_ambient(ws, freeze(rev)).record()
    b = a.model_copy(deep=True)
    b.lock["version"] = "4.6.0"
    b.lock["sdk"] = "1.1.0"
    b.lock["projects"]["hal_nordic"]["revision"] = "c" * 40
    b.lock["projects"]["cmsis_6"] = {"url": "u", "revision": "d" * 40}
    del b.lock["projects"]["zephyr"]
    assert envs.diff(a, b) == [
        "version: 4.5.0 -> 4.6.0",
        "SDK: 1.0.1 -> 1.1.0",
        f"+ cmsis_6 {'d' * 12}",
        f"~ hal_nordic {'a' * 12} -> {'c' * 12}",
        f"- zephyr {rev[:12]}",
    ]


def test_repro_compares_environments():
    from jigworks.sched.repro import environment_differences

    def prov(version: str, key: str) -> Provenance:
        lock = {"version": version, "projects": {}}
        return Provenance(environments={key: EnvironmentRecord(kind="zephyr", key=key, lock=lock)})

    assert environment_differences(prov("4.5.0", "k1"), prov("4.5.0", "k1")) == []
    assert environment_differences(prov("4.5.0", "k1"), prov("4.6.0", "k2")) == [
        "zephyr environment: k1 -> k2",
        "  version: 4.5.0 -> 4.6.0",
    ]
    # runs from before environments: the west lock, without printing all of it
    assert environment_differences(Provenance(west_lock="a"), Provenance(west_lock="b")) == [
        "west.lock: changed"
    ]


def test_env_cli_list_and_diff(home, workspace):
    from jigworks.cli import app

    ws, rev = workspace
    a = envs.zephyr_ambient(ws, freeze(rev)).record()
    b = a.model_copy(deep=True)
    b.lock["version"] = "4.6.0"
    b.key = envs.key_of("zephyr", b.lock)
    for e in (a, b):
        envs.remember(home.envs / "locks", e)
    run = CliRunner().invoke(app, ["env", "list", "--home", str(home.root)])
    assert run.exit_code == 0 and a.key in run.output and b.key in run.output
    run = CliRunner().invoke(app, ["env", "diff", a.key[:6], b.key, "--home", str(home.root)])
    assert run.exit_code == 1 and "version: 4.5.0 -> 4.6.0" in run.output
    run = CliRunner().invoke(app, ["env", "diff", a.key, a.key, "--home", str(home.root)])
    assert run.exit_code == 0 and "same environment" in run.output
    run = CliRunner().invoke(app, ["env", "diff", "ffff", a.key, "--home", str(home.root)])
    assert run.exit_code == 2


# ------------------------------------------------------------------- step 2: side by side


def second_workspace(tmp_path: Path, version=(4, 2, 0), sdk="0.17.4"):
    ws = tmp_path / "ws42"
    (ws / ".west").mkdir(parents=True)
    (ws / ".west" / "config").write_text("[manifest]\npath = manifest\n")
    rev = make_zephyr(ws / "zephyr", version=version, sdk=sdk)
    git(ws / "zephyr", "tag", f"v{'.'.join(map(str, version))}")
    (ws / "tools" / "bsim" / "components" / "common").mkdir(parents=True)
    (ws / "tools" / "bsim" / "components" / "common" / "Makefile").write_text("")
    return ws, rev


@pytest.fixture
def two(workspace, tmp_path, monkeypatch):
    """The ambient 4.5 workspace, an adopted 4.2 one, and SDKs 1.0.1 and 0.17.4."""
    ws45, rev45 = workspace
    git(ws45 / "zephyr", "tag", "v4.5.0")
    ws42, rev42 = second_workspace(tmp_path)
    freezes = {ws45: freeze(rev45), ws42: freeze(rev42)}
    monkeypatch.setattr("jigworks.build.provenance.west_lock", lambda ws: freezes.get(Path(ws)))
    toolchains = tmp_path / "toolchains"
    for v in ("1.0.1", "0.17.4", "0.16.8"):
        (toolchains / f"zephyr-sdk-{v}").mkdir(parents=True)
        (toolchains / f"zephyr-sdk-{v}" / "sdk_version").write_text(v)
    envs_dir = tmp_path / "envs"
    envs.adopt(envs_dir, ws42)
    return ws45, ws42, envs_dir, toolchains, freezes


def resolve_two(plan, two, tmp_path, **kw):
    ws45, _, envs_dir, toolchains, freezes = two
    return envs.resolve(
        plan,
        plan.builds,
        tmp_path,
        zephyr_workspace=ws45,
        west_freeze=freezes[ws45],
        idf_root=None,
        envs_dir=envs_dir,
        sdk_dirs=[toolchains],
        **kw,
    )


def test_two_zephyrs_side_by_side(two, tmp_path):
    ws45, ws42, *_ = two
    plan = plan_with(
        [
            {"id": "new", "targets": ["x"], "zephyr": "v4.5.0"},
            {"id": "old", "targets": ["x"], "zephyr": "v4.2.0"},
            {"id": "any", "targets": ["x"]},  # names nothing: the ambient one, untouched
        ]
    )
    res = resolve_two(plan, two, tmp_path)
    assert not res.problems, res.problems
    assert res.by_build["new"] == res.by_build["any"] != res.by_build["old"]
    assert len(res.environments) == 2
    assert res.workspaces == {"new": ws45, "old": ws42}
    assert res.sdks == {"new": "1.0.1", "old": "0.17.4"}  # what each Zephyr asks for
    old = res.env_vars["old"]
    assert old["ZEPHYR_BASE"] == str(ws42 / "zephyr")
    assert old["ZEPHYR_SDK_INSTALL_DIR"].endswith("zephyr-sdk-0.17.4")
    assert old["BSIM_OUT_PATH"] == str(ws42 / "tools" / "bsim")  # its own BabbleSim
    assert "BSIM_OUT_PATH" not in res.env_vars["new"]  # this one has no BabbleSim sources
    assert "any" not in res.env_vars
    recs = {e.key: e for e in res.environments.values()}
    assert recs[res.by_build["old"]].source == "adopted"


def test_container_builds_use_the_image_sdk(two, tmp_path):
    plan = plan_with([{"id": "old", "targets": ["x"], "zephyr": "v4.2.0"}])
    res = resolve_two(plan, two, tmp_path, host_builds=set())
    assert not res.problems and res.sdks == {}
    assert "ZEPHYR_SDK_INSTALL_DIR" not in res.env_vars["old"]


def test_sdk_problems(two, tmp_path):
    toolchains = two[3]
    plan = plan_with(
        [{"id": "old", "targets": ["x"], "zephyr": "v4.2.0"}], {"toolchain": "zephyr-sdk@1.0.1"}
    )
    res = resolve_two(plan, two, tmp_path)
    assert "toolchain zephyr-sdk@1.0.1 pinned, but Zephyr 4.2.0 gets SDK 0.17.4" in res.problems[0]
    import shutil

    for v in ("0.17.4", "0.16.8"):
        shutil.rmtree(toolchains / f"zephyr-sdk-{v}")
    plan = plan_with([{"id": "old", "targets": ["x"], "zephyr": "v4.2.0"}])
    res = resolve_two(plan, two, tmp_path)
    assert "asks for SDK 0.17.4 and no SDK of that major version" in res.problems[0]


def test_no_match_anywhere(two, tmp_path):
    plan = plan_with([{"id": "a", "targets": ["x"], "zephyr": "v4.6.0"}])
    res = resolve_two(plan, two, tmp_path)
    assert "can't resolve Zephyr 'v4.6.0'" in res.problems[0]
    assert "(and 1 other environments don't match either)" in res.problems[0]


def test_pick_sdk():
    sdks = [("1.0.1", Path("a")), ("0.17.4", Path("b")), ("0.17.0", Path("c"))]
    assert envs.pick_sdk("0.17.0", sdks) == ("0.17.0", Path("c"))  # exact first
    assert envs.pick_sdk("0.17.2", sdks) == ("0.17.4", Path("b"))  # else newest, same major
    assert envs.pick_sdk("1.0.0", sdks) == ("1.0.1", Path("a"))
    assert envs.pick_sdk("2.0.0", sdks) is None
    assert envs.pick_sdk(None, sdks) is None


def test_adopt_and_forget(two, tmp_path):
    _, ws42, envs_dir, *_ = two
    assert [e["path"] for e in envs.adopted(envs_dir)] == [str(ws42.resolve())]
    envs.adopt(envs_dir, ws42)  # again: no duplicate
    assert len(envs.adopted(envs_dir)) == 1
    with pytest.raises(ValueError, match="neither a west workspace"):
        envs.adopt(envs_dir, tmp_path)
    key = envs.instance("zephyr", ws42).key
    assert envs.forget(envs_dir, key[:8]) == [str(ws42.resolve())]
    assert envs.adopted(envs_dir) == [] and ws42.exists()  # its files stay
    envs.adopt(envs_dir, ws42)
    assert envs.forget(envs_dir, str(ws42)) == [str(ws42.resolve())]


def test_a_test_gets_its_builds_environment(two, tmp_path):
    """BabbleSim's phy for a bsim test comes from its builds' environment."""
    from jigworks.home import Home
    from jigworks.sched.engine import Engine, PreparedRun

    plan = plan_with([{"id": "old", "targets": ["x"], "zephyr": "v4.2.0"}])
    res = resolve_two(plan, two, tmp_path)
    engine = Engine(Home.resolve(tmp_path / "home"))
    p = PreparedRun.__new__(PreparedRun)
    p.envs = res
    p.request = type("R", (), {"trust": "trusted"})()
    env = engine._build_env(p, ["old"])
    assert env["BSIM_OUT_PATH"] == res.env_vars["old"]["BSIM_OUT_PATH"]


def test_a_workspace_with_uncloned_inactive_projects_still_has_a_lock(monkeypatch, tmp_path):
    """Unnarrowed Zephyr: the optional group is inactive and never cloned, so a plain freeze
    fails; the active projects make the lock. One that froze before keeps its lock."""
    from jigworks.build import provenance

    calls = []

    def fake(argv, cwd=None, timeout=30):
        calls.append(argv[1:])
        return "active" if "--active-only" in argv else None

    monkeypatch.setattr(provenance, "run_quiet", fake)
    assert provenance.west_lock(tmp_path) == "active"
    assert calls == [["manifest", "--freeze"], ["manifest", "--freeze", "--active-only"]]
    calls.clear()
    monkeypatch.setattr(provenance, "run_quiet", lambda argv, cwd=None, timeout=30: "all")
    assert provenance.west_lock(tmp_path) == "all"
