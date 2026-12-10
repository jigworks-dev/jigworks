from __future__ import annotations

import os
import sys
from pathlib import Path

from jigworks.build import size
from jigworks.build.artifacts import ArtifactStore
from jigworks.build.provenance import check_toolchain
from jigworks.build.runner import BuildContext, run_build
from jigworks.plan.models import Build, Plan
from tests.helpers.elf import write_elf

MEMORY_REPORT = """\
[150/150] Linking C executable zephyr/zephyr.elf
Memory region         Used Size  Region Size  %age Used
           FLASH:       19876 B         1 MB      1.90%
             RAM:        4432 B       256 KB      1.69%
        IDT_LIST:          0 GB        32 KB      0.00%
Generating files from zephyr.elf
"""


def test_memory_report():
    assert size.from_memory_report(MEMORY_REPORT) == (19876, 4432)
    assert size.from_memory_report("nothing here") == (None, None)


def test_elf_fallback(tmp_path):
    elf = tmp_path / "z.elf"
    write_elf(elf, text=1000, rodata=200, data=64, bss=512)
    assert size.measure("", elf) == (1264, 576, "elf")


def test_artifact_store_is_content_addressed(tmp_path):
    store = ArtifactStore(tmp_path / "artifacts")
    a = tmp_path / "a.bin"
    a.write_bytes(b"hello")
    h1 = store.put_file(a)
    h2 = store.put_file(a)
    assert h1 == h2 and store.path(h1).read_bytes() == b"hello"
    art, _manifest = store.put_build({"zephyr/zephyr.bin": a})
    art2, _ = store.put_build({"zephyr/zephyr.bin": a})
    assert art == art2
    assert store.file(art, "zephyr.bin").read_bytes() == b"hello"


def test_toolchain_check():
    assert check_toolchain(None, {}).ok
    assert check_toolchain("zephyr-sdk@0.17.4", {"zephyr-sdk": "0.17.4"}).ok
    bad = check_toolchain("zephyr-sdk@0.17.4", {"zephyr-sdk": "0.16.8"})
    assert not bad.ok and "0.16.8" in bad.message
    assert not check_toolchain("zephyr-sdk@0.17.4", {}).ok
    assert check_toolchain("image@sha256:abc", {}).ok


FAKE_BUILD = """\
import os, sys
from pathlib import Path
sys.path.insert(0, {root!r})
from tests.helpers.elf import write_elf
out = Path(os.environ["JIGWORKS_BUILD_DIR"]) / "zephyr"
out.mkdir(parents=True, exist_ok=True)
write_elf(out / "zephyr.elf")
(out / "zephyr.hex").write_text(":00000001FF\\n")
print("built", os.environ["JIGWORKS_TARGET"])
sys.exit(int(os.environ.get("FAKE_RC", "0")))
"""


def make_ctx(tmp_path: Path, plan: Plan) -> BuildContext:
    attempt = tmp_path / "attempt"
    return BuildContext(
        plan=plan,
        plan_root=tmp_path,
        store=ArtifactStore(tmp_path / "artifacts"),
        work=tmp_path / "work",
        run_id="r_1",
        job_id="j_1",
        attempt=1,
        attempt_dir=attempt,
        environment={},
        timeout_s=60,
    )


def fake_plan(tmp_path: Path, rc: int = 0) -> tuple[Plan, Build]:
    script = tmp_path / "fake_build.py"
    root = str(Path(__file__).parents[2])
    script.write_text(FAKE_BUILD.format(root=root))
    build = Build(
        id="app", targets=["qemu_cortex_m3"], command=f"FAKE_RC={rc} {sys.executable} {script}"
    )
    return Plan(schema_version="1", name="demo", builds=[build]), build


def test_run_build_success(tmp_path):
    plan, build = fake_plan(tmp_path)
    ctx = make_ctx(tmp_path, plan)
    rec = run_build(ctx, build, "qemu_cortex_m3")
    assert rec.status == "passed", rec.message
    assert rec.artifact and rec.artifact.startswith("sha256:")
    assert set(rec.artifacts) == {"zephyr/zephyr.elf", "zephyr/zephyr.hex"}
    assert rec.measurement("build", "rom_bytes").value == 1264
    assert rec.measurement("build", "ram_bytes").value == 576
    assert Path(rec.environment["build_dir"]).is_dir()
    assert "built qemu_cortex_m3" in (ctx.attempt_dir / "attachments" / "build.log").read_text()


def test_rebuilding_the_same_source_gives_the_same_artifact(tmp_path):
    """Compilers write the build directory into the binary (debug info, include paths): each job
    building in its own directory made every rebuild a new artifact, so a seeded simulation could
    never replay. A (plan, build, target) builds in one stable directory; a job that finds it in
    use (a concurrent run) builds in its own."""
    import dataclasses
    import fcntl

    script = tmp_path / "path_build.py"
    script.write_text(
        "import os; from pathlib import Path\n"
        "d = Path(os.environ['JIGWORKS_BUILD_DIR'])\n"
        "(d / 'zephyr.hex').write_text(':00000001FF\\n; built in ' + str(d) + '\\n')\n"
    )
    build = Build(
        id="app", targets=["t"], command=f"{sys.executable} {script}", artifacts=["*.hex"]
    )
    plan = Plan(schema_version="1", name="demo", builds=[build])
    ctx = make_ctx(tmp_path, plan)
    first = run_build(ctx, build, "t")
    again = run_build(dataclasses.replace(ctx, job_id="j_2"), build, "t")
    assert first.status == again.status == "passed", (first.message, again.message)
    assert first.artifact == again.artifact

    (stable,) = (tmp_path / "work" / "builds").glob("tmp-*.lock")
    with stable.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        busy = run_build(dataclasses.replace(ctx, job_id="j_3"), build, "t")
    assert busy.status == "passed" and busy.artifact != first.artifact
    assert not [d for d in (tmp_path / "work" / "builds").glob("tmp-*") if d.is_dir()]


def test_run_build_failure_is_code_failure(tmp_path):
    plan, build = fake_plan(tmp_path, rc=3)
    rec = run_build(make_ctx(tmp_path, plan), build, "qemu_cortex_m3")
    assert rec.status == "failed"
    assert rec.diagnoses[0].code == "build_failed"


def test_materialize_keeps_names_and_store_clean(tmp_path):
    store = ArtifactStore(tmp_path / "artifacts")
    hexf = tmp_path / "zephyr.hex"
    hexf.write_text(":00000001FF\n")
    art, _ = store.put_build({"zephyr/zephyr.hex": hexf})
    files = store.materialize(art, tmp_path / "attempt" / "artifact")
    path = files["zephyr/zephyr.hex"]
    assert path.name == "zephyr.hex" and path.read_text() == ":00000001FF\n"
    (path.parent / "scratch.json").write_text("{}")  # a flash tool writing next to the image
    assert not list((tmp_path / "artifacts").rglob("scratch.json"))


def test_failed_build_summary_names_the_error():
    from jigworks.build.runner import _error_line

    log = (
        "$ west build -b nrf52840dk/nrf52840 app\n"
        "usage: west [-h] [-z ZEPHYR_BASE] [-v] [-q] [-V] <command> ...\n"
        'west: unknown command "build"; do you need to run this inside a workspace?\n'
    )
    assert _error_line(log).startswith('west: unknown command "build"')
    cmake = "-- Configuring\nCMake Error at CMakeLists.txt:3 (find_package):\n  Could not find Zephyr\n-- Configuring incomplete, errors occurred!\n"
    assert _error_line(cmake) == (
        "CMake Error at CMakeLists.txt:3 (find_package): Could not find Zephyr"
    )
    # the compiler's first error, not ninja's or idf.py's summary after it; colors stripped
    idf = (
        "[612/709] Building C object esp-idf/main/CMakeFiles/__idf_main.dir/main.c.obj\n"
        "\x1b[01m\x1b[Kmain/main.c:10:10:\x1b[m\x1b[K \x1b[01;31m\x1b[Kfatal error: \x1b[m\x1b[K"
        "esp_app_desc.h: No such file or directory\n"
        "main/main.c:12:1: error: expected ';'\n"
        "ninja: build stopped: subcommand failed.\n"
        "ninja failed with exit code 1, output of the command is in the build.log\n"
    )
    assert _error_line(idf) == (
        "main/main.c:10:10: fatal error: esp_app_desc.h: No such file or directory"
    )


def test_west_builds_name_the_zephyr_toolchain():
    from jigworks.build.systems import Zephyr

    west_env_defaults = Zephyr().environment

    assert west_env_defaults({})["ZEPHYR_TOOLCHAIN_VARIANT"] == "zephyr"
    assert (
        west_env_defaults({"ZEPHYR_TOOLCHAIN_VARIANT": "gnuarmemb"})["ZEPHYR_TOOLCHAIN_VARIANT"]
        == "gnuarmemb"
    )


def test_a_build_in_a_container_runtime(tmp_path, monkeypatch):
    """Decision 0008: the build runs through the engine (a fake one here), with only its own
    variables (not the host's PATH or HOME), at the same paths, and its container is removed
    afterwards, a timed-out one too."""
    import dataclasses

    from jigworks.plan.models import ContainerRuntime
    from tests.helpers.fake_engine import calls, install

    exe = install(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{exe.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("HOST_ONLY", "leaks")
    script = tmp_path / "inside.py"
    script.write_text(
        "import os, pathlib\n"
        "d = pathlib.Path(os.environ['JIGWORKS_BUILD_DIR'])\n"
        "(d / 'zephyr.hex').write_text(':00000001FF\\n')\n"
        "print('cwd', os.getcwd(), 'plan', os.environ.get('PLAN_VAR'))\n"
        "import time; time.sleep(float(os.environ.get('SLEEP', '0')))\n"
    )
    build = Build(
        id="app", targets=["t"], command=f"{sys.executable} {script}", artifacts=["*.hex"]
    )
    plan = Plan(schema_version="1", name="demo", builds=[build])
    plan.defaults.env["PLAN_VAR"] = "yes"
    image = "ghcr.io/embeddedcontainers/zephyr:posix-1.0.1SDK@sha256:" + "c" * 64
    ctx = dataclasses.replace(make_ctx(tmp_path, plan), runtime=ContainerRuntime(image=image))
    rec = run_build(ctx, build, "t")
    log = (ctx.attempt_dir / "attachments" / "build.log").read_text()
    assert rec.status == "passed", (rec.message, log)
    assert rec.environment["runtime"] == image
    assert f"cwd {tmp_path.resolve()} plan yes" in log
    run = next(c for c in calls(exe) if c[0] == "run")
    names = [run[i + 1] for i, a in enumerate(run) if a == "-e"]
    assert "PLAN_VAR" in names and "JIGWORKS_BUILD_DIR" in names
    assert "PATH" not in names and "HOST_ONLY" not in names
    assert ("HOME=/tmp" in names) == sys.platform.startswith("linux")
    assert run[run.index(image) + 1 :][:3] == ["sh", "-c", build.command]
    assert not list((exe.parent / "docker-state").glob("*.json"))  # nothing left

    plan.defaults.env["SLEEP"] = "30"
    slow = dataclasses.replace(ctx, job_id="j_2", timeout_s=1)
    rec = run_build(slow, build, "t")
    assert rec.status == "failed" and "timed out" in (rec.message or "")
    assert ["rm", "-f", "jw-build-j_2-1"] in calls(exe)


def test_the_west_workspace_is_found_without_west(tmp_path, monkeypatch):
    """A host using a container runtime may have no west (the image has it): the workspace is
    the nearest directory with .west/config, west's own rule."""
    from jigworks.build import provenance

    ws = tmp_path / "ws"
    (ws / ".west").mkdir(parents=True)
    (ws / ".west" / "config").write_text("[manifest]\npath = zephyr\n")
    (ws / "zephyr").mkdir()
    app = tmp_path / "elsewhere" / "app"
    app.mkdir(parents=True)
    monkeypatch.setattr(provenance, "tool", lambda name: "/nonexistent/west")
    monkeypatch.setenv("ZEPHYR_BASE", str(ws / "zephyr"))
    assert provenance.west_workspace(app) == ws.resolve()
    monkeypatch.delenv("ZEPHYR_BASE")
    assert provenance.west_workspace(app) is None
    assert provenance.west_workspace(ws / "zephyr") == ws.resolve()


def test_zephyr_builds_map_their_paths_out_of_the_binary(tmp_path, monkeypatch):
    """Debug info and __FILE__ carry the paths a build ran at; mapped to fixed names, a rebuild
    from another checkout (jigworks repro) gives the same bytes. General paths first: GCC
    applies the last map that matches. A plan's own EXTRA_CFLAGS keeps its flags."""
    from jigworks.build.systems import Zephyr, zephyr_path_maps
    from jigworks.plan.models import Build

    ws = tmp_path / "ws"
    (ws / ".west").mkdir(parents=True)
    (ws / ".west" / "config").write_text("[manifest]\n")
    plan = ws / "apps" / "proj"
    source, build_dir = plan / "app", tmp_path / "home" / "builds" / "tmp-1"
    for d in (source, build_dir):
        d.mkdir(parents=True)
    monkeypatch.delenv("ZEPHYR_BASE", raising=False)
    maps = zephyr_path_maps(build_dir, source, plan)
    assert maps == {
        str(ws.resolve()): "/jigworks/ws",
        str(plan.resolve()): "/jigworks/plan",
        str(source.resolve()): "/jigworks/src",
        str(build_dir.resolve()): "/jigworks/build",
    }
    order = list(maps.values())
    assert (
        order.index("/jigworks/ws") < order.index("/jigworks/plan") < order.index("/jigworks/src")
    )
    flags = " ".join(f"-ffile-prefix-map={p}={t}" for p, t in maps.items())
    b = Build(id="app", targets=["native_sim"], extra_args=["-DEXTRA_CFLAGS=-DFOO=1", "-DX=1"])
    argv = Zephyr().command(b, "native_sim", build_dir, source, plan_root=plan)
    tail = argv[argv.index("--") + 1 :]
    assert f"-DEXTRA_CFLAGS=-DFOO=1 {flags}" in tail and "-DX=1" in tail
    assert f"-DEXTRA_CXXFLAGS={flags}" in tail and f"-DEXTRA_AFLAGS={flags}" in tail
    chosen = tmp_path / "envs" / "zephyr" / "abc"
    assert zephyr_path_maps(build_dir, source, plan, chosen)[str(chosen.resolve())] == (
        "/jigworks/ws"
    )  # the environment the build was given, wherever it is


def test_a_skipped_job_has_nothing_to_reproduce():
    """A test skipped because its build failed never ran: a rerun that skips it again isn't a
    reproduction of anything (it said "reproduced" with --exact)."""
    from jigworks.records.models import JobSummary
    from jigworks.sched.repro import Comparison

    skipped = JobSummary.model_construct(status="skipped", reason="build_failed", diagnoses=[])
    c = Comparison(skipped, JobSummary.model_construct(status="skipped", diagnoses=[]))
    assert c.never_ran and not c.reproduced
    assert any("never ran" in ln for ln in c.lines())
