"""Yocto builds through kas (decision 0011): the plan, the runner's persistent work dir, the
caches, this machine's limits, artifacts by stable name, and interrupted builds."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from jigworks.build import yocto
from jigworks.build.artifacts import ArtifactStore
from jigworks.build.runner import BuildContext, run_build
from jigworks.plan.compile import compile_plan
from jigworks.plan.models import KAS_IMAGE, Build, ContainerRuntime, Plan

# What bitbake prints, cut down: a native recipe (from a virtual: file), one with a '-' in its
# version, and one that finished.
INTERRUPTED_LOG = """\
NOTE: Running task 3977 of 4672 (virtual:native:/work/oe/meta/recipes-devtools/binutils/binutils_2.46.bb:do_compile)
NOTE: recipe binutils-native-2.46.1-r0: task do_compile: Started
NOTE: Running task 3978 of 4672 (/work/oe/meta/recipes-devtools/libedit/libedit_20251016-3.1.bb:do_package)
NOTE: recipe libedit-20251016-3.1-r0: task do_package: Started
NOTE: Running task 3979 of 4672 (/work/oe/meta/recipes-support/nettle/nettle_3.10.2.bb:do_package)
NOTE: recipe nettle-3.10.2-r0: task do_package: Started
NOTE: recipe nettle-3.10.2-r0: task do_package: Succeeded
ERROR - kas execution cancelled
"""


def test_a_yocto_build_names_a_kas_file_and_its_machines():
    b = Build(id="img", system="yocto", kas="kas/a.yml", machine="qemuarm64")
    assert b.targets == ["qemuarm64"]
    b = Build(id="img", system="yocto", kas="kas/a.yml", targets=["qemuarm64", "qemux86-64"])
    assert b.targets == ["qemuarm64", "qemux86-64"]
    with pytest.raises(ValidationError, match="kas file"):
        Build(id="img", system="yocto", machine="qemuarm64")
    with pytest.raises(ValidationError, match=r"targets \(machines\) or a machine"):
        Build(id="img", system="yocto", kas="kas/a.yml")


def test_a_yocto_build_runs_in_the_kas_image_for_hours_unless_told_otherwise():
    img = Build(id="img", system="yocto", kas="k.yml", machine="qemuarm64")
    app = Build(id="app", targets=["native_sim"])
    zephyr_rt = ContainerRuntime(image="ghcr.io/x/zephyr@sha256:" + "0" * 64)
    plan = Plan(
        schema_version="1",
        name="p",
        builds=[img, app],
        defaults={"runtime": zephyr_rt.model_dump()},  # type: ignore[arg-type]
    )
    rt = plan.build_runtime(img)
    assert rt is not None and rt.image == KAS_IMAGE  # not the plan's Zephyr image
    assert plan.build_runtime(app) == zephyr_rt
    assert plan.build_runtime(img.model_copy(update={"runtime": "host"})) is None
    jobs = {j.key: j for j in compile_plan(plan, "manual").jobs}
    assert jobs["build:img:qemuarm64"].timeout_s == 6 * 3600
    assert jobs["build:app:native_sim"].timeout_s == 600
    own = Plan(schema_version="1", name="p", builds=[img], defaults={"timeout": "2h"})  # type: ignore[arg-type]
    assert compile_plan(own, "manual").jobs[0].timeout_s == 7200


def test_a_kas_lock_names_each_repos_commit():
    lock = "header:\n  version: 14\noverrides:\n  repos:\n    a:\n      commit: abc\n    b: {}\n"
    assert yocto.lock_commits(lock) == {"a": "abc"}
    assert yocto.lock_commits("not: [yaml") == {}
    assert yocto.lock_commits("") == {}


def test_the_recipes_an_interrupted_build_left_unfinished():
    assert yocto.unfinished_recipes(INTERRUPTED_LOG) == ["binutils-native", "libedit"]
    assert yocto.unfinished_recipes("") == []


def test_artifacts_are_stored_once_under_their_stable_names(tmp_path):
    d = tmp_path / "deploy"
    d.mkdir()
    (d / "img-qemuarm64.rootfs-20261211.ext4.zst").write_bytes(b"rootfs")
    (d / "img-qemuarm64.rootfs.ext4.zst").symlink_to("img-qemuarm64.rootfs-20261211.ext4.zst")
    (d / "Image--6.18-r0-qemuarm64-20261211.bin").write_bytes(b"kernel")
    (d / "Image").symlink_to("Image--6.18-r0-qemuarm64-20261211.bin")
    (d / "Image-qemuarm64.bin").symlink_to("Image--6.18-r0-qemuarm64-20261211.bin")
    (d / "img-qemuarm64.rootfs.manifest").write_text("busybox aarch64 1.37\n")  # no link
    # oeqa's export for a board (TEST_EXPORT_DIR in the deploy dir): only its tarball
    (d / "testexport-img" / "lib").mkdir(parents=True)
    (d / "testexport-img" / "oe-test").write_text("#!/usr/bin/env python3\n")
    (d / "testexport-img" / "testexport.tar.gz").write_bytes(b"tests")
    files = yocto.collect(d, list(yocto.Yocto.default_artifacts))
    assert set(files) == {
        "img-qemuarm64.rootfs.ext4.zst",
        "Image",
        "img-qemuarm64.rootfs.manifest",
        "testexport.tar.gz",
    }
    assert yocto.collect(tmp_path / "missing", ["*"]) == {}


FAKE_KAS = """#!/bin/sh
# kas, as far as the runner sees it: "build <files>", "shell <files> -c <cmd>" or "dump --lock"
if [ "$1" = "dump" ]; then
  echo "INFO - Repository bitbake checked out to 6e260eb" >&2
  printf 'header:\n  version: 14\noverrides:\n  repos:\n    bitbake:\n      commit: 6e260eb\n'
  exit 0
fi
echo "kas $*" >> "$KAS_WORK_DIR/calls"
env | grep -E '^(KAS_|DL_DIR|SSTATE_DIR|GIT_CEILING)' | sort > "$KAS_WORK_DIR/env"
cp "$KAS_BUILD_DIR/conf/site.conf" "$KAS_WORK_DIR/site.conf.seen"
[ "$1" = "shell" ] && exit 0
if [ -f "$KAS_WORK_DIR/interrupt-once" ]; then
  rm "$KAS_WORK_DIR/interrupt-once"
  cat "$KAS_WORK_DIR/partial.log"
  exit 130
fi
d="$KAS_BUILD_DIR/tmp/deploy/images/$KAS_MACHINE"
mkdir -p "$d"
echo rootfs > "$d/core-image-minimal-$KAS_MACHINE.rootfs-1.ext4.zst"
ln -sf "core-image-minimal-$KAS_MACHINE.rootfs-1.ext4.zst" "$d/core-image-minimal-$KAS_MACHINE.rootfs.ext4.zst"
echo "NOTE: Tasks Summary: Attempted 2 tasks of which 0 didn't need to be rerun and all succeeded."
"""


@pytest.fixture
def fake_kas(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    kas = bin_dir / "kas"
    kas.write_text(FAKE_KAS)
    kas.chmod(kas.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return kas


def _ctx(tmp_path: Path, build: Build, job: str = "j_1") -> BuildContext:
    plan = Plan(schema_version="1", name="demo", builds=[build])
    return BuildContext(
        plan=plan,
        plan_root=tmp_path / "proj",
        store=ArtifactStore(tmp_path / "home" / "artifacts"),
        work=tmp_path / "home" / "work",
        run_id="r_1",
        job_id=job,
        attempt=1,
        attempt_dir=tmp_path / "attempts" / job,
        environment={},
        timeout_s=60,
        home_root=tmp_path / "home",
        cpus=10,
    )


def test_a_kas_build_keeps_its_work_dir_and_shares_the_machines_caches(fake_kas, tmp_path):
    (tmp_path / "proj" / "kas").mkdir(parents=True)
    (tmp_path / "proj" / "kas" / "img.yml").write_text("header: {version: 14}\n")
    build = Build(id="img", system="yocto", kas="kas/img.yml", machine="qemuarm64", runtime="host")
    rec = run_build(_ctx(tmp_path, build), build, "qemuarm64")
    log = (tmp_path / "attempts" / "j_1" / "attachments" / "build.log").read_text()
    assert rec.status == "passed", (rec.message, log)
    assert rec.runner == "kas"
    assert set(rec.artifacts) == {"core-image-minimal-qemuarm64.rootfs.ext4.zst"}
    work = Path(rec.environment["build_dir"])
    assert work.parent == tmp_path / "home" / "work" / "yocto"
    assert (work / "build" / "tmp").is_dir()  # kept for the next build
    env = dict(line.split("=", 1) for line in (work / "env").read_text().splitlines())
    cache = tmp_path / "home" / "cache" / "yocto"
    assert env["DL_DIR"] == str(cache / "downloads")
    assert env["SSTATE_DIR"] == str(cache / "sstate")
    assert env["KAS_MACHINE"] == "qemuarm64" and env["KAS_BUILD_DIR"] == str(work / "build")
    # kas finds the plan's own layers from the kas file's directory, in a git repo or not
    assert env["GIT_CEILING_DIRECTORIES"] == str(tmp_path / "proj")
    site = (work / "site.conf.seen").read_text()
    assert 'BB_NUMBER_THREADS = "10"' in site and 'PARALLEL_MAKE = "-j 10"' in site
    assert (work / "calls").read_text() == f"kas build {tmp_path / 'proj' / 'kas' / 'img.yml'}\n"
    assert not (work / yocto.MARKER).exists()
    # provenance: the commit each layer was built at
    assert rec.environment["layer.bitbake"] == "6e260eb"
    assert rec.environment["kas.lock"].startswith("sha256:")
    assert "attachments/kas.lock.yml" in rec.attachments
    lock = tmp_path / "attempts" / "j_1" / "attachments" / "kas.lock.yml"
    assert "commit: 6e260eb" in lock.read_text()
    assert "checked out to" in log  # kas's own chatter goes to the log, not the lock
    # the same build again: the same work dir
    again = run_build(_ctx(tmp_path, build, "j_2"), build, "qemuarm64")
    assert again.environment["build_dir"] == str(work)


def test_an_interrupted_build_is_cleaned_and_retried_once(fake_kas, tmp_path):
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "img.yml").write_text("header: {version: 14}\n")
    build = Build(id="img", system="yocto", kas="img.yml", machine="qemuarm64", runtime="host")
    work = yocto.work_dir(tmp_path / "home" / "work", tmp_path / "proj", "img", "qemuarm64")
    work.mkdir(parents=True)
    (work / "interrupt-once").touch()
    (work / "partial.log").write_text(INTERRUPTED_LOG)
    rec = run_build(_ctx(tmp_path, build), build, "qemuarm64")
    log = (tmp_path / "attempts" / "j_1" / "attachments" / "build.log").read_text()
    assert rec.status == "passed", (rec.message, log)
    calls = (work / "calls").read_text().splitlines()
    kasfile = tmp_path / "proj" / "img.yml"
    assert calls == [
        f"kas build {kasfile}",
        f"kas shell {kasfile} -c bitbake -c clean binutils-native libedit",
        f"kas build {kasfile}",
    ]
    assert "interrupted (exit 130): retrying once" in log
    assert not (work / yocto.MARKER).exists()


def test_a_build_interrupted_in_an_earlier_run_is_cleaned_first(fake_kas, tmp_path):
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "img.yml").write_text("header: {version: 14}\n")
    build = Build(id="img", system="yocto", kas="img.yml", machine="qemuarm64", runtime="host")
    work = yocto.work_dir(tmp_path / "home" / "work", tmp_path / "proj", "img", "qemuarm64")
    work.mkdir(parents=True)
    # Jigworks itself was stopped mid-build: the marker and that build's log remain
    (work / yocto.MARKER).write_text("elsewhere")
    (work / yocto.LAST_LOG).write_text(INTERRUPTED_LOG)
    rec = run_build(_ctx(tmp_path, build), build, "qemuarm64")
    assert rec.status == "passed", rec.message
    calls = (work / "calls").read_text().splitlines()
    assert calls[0].endswith("-c bitbake -c clean binutils-native libedit")
    assert len(calls) == 2


def test_a_failed_kas_build_names_bitbakes_error(fake_kas, tmp_path):
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "img.yml").write_text("header: {version: 14}\n")
    fake_kas.write_text(
        "#!/bin/sh\necho 'ERROR: gcc-15.3.0-r0 do_compile: oe_runmake failed'\nexit 1\n"
    )
    build = Build(id="img", system="yocto", kas="img.yml", machine="qemuarm64", runtime="host")
    rec = run_build(_ctx(tmp_path, build), build, "qemuarm64")
    assert rec.status == "failed"
    assert (
        rec.message == "build failed with exit code 1: gcc-15.3.0-r0 do_compile: oe_runmake failed"
    )
    work = yocto.work_dir(tmp_path / "home" / "work", tmp_path / "proj", "img", "qemuarm64")
    assert not (work / yocto.MARKER).exists()  # it ended on its own: nothing to clean next time


def test_a_build_stopped_by_nxps_eula_is_broken_and_says_who_accepts_it(fake_kas, tmp_path):
    """Decision 0012: a plan never accepts a license; the machine's owner does, in config."""
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "img.yml").write_text("header: {version: 14}\n")
    fake_kas.write_text(
        "#!/bin/sh\n"
        "echo \"ERROR: To use 'firmware-ele-imx' you need to accept the NXP EULA at "
        "'/work/EULA.txt'. Please read it and in case you accept it, write: "
        'ACCEPT_FSL_EULA = \\"1\\" in your local.conf."\n'
        "exit 1\n"
    )
    build = Build(id="img", system="yocto", kas="img.yml", machine="imx93-11x11-lpddr4x-frdm")
    build.runtime = "host"
    rec = run_build(_ctx(tmp_path, build), build, "imx93-11x11-lpddr4x-frdm")
    assert rec.status == "broken"
    assert [d.code for d in rec.diagnoses] == ["license_not_accepted"]
    assert "accept_licenses: [fsl-eula]" in rec.message
    assert "accepted_licenses" not in rec.environment


def test_a_license_the_machines_owner_accepted_reaches_bitbake(fake_kas, tmp_path):
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "img.yml").write_text("header: {version: 14}\n")
    build = Build(id="img", system="yocto", kas="img.yml", machine="qemuarm64", runtime="host")
    ctx = _ctx(tmp_path, build)
    ctx.accept_licenses = ("fsl-eula",)
    rec = run_build(ctx, build, "qemuarm64")
    assert rec.status == "passed", rec.message
    assert rec.environment["accepted_licenses"] == "fsl-eula"
    site = (Path(rec.environment["build_dir"]) / "site.conf.seen").read_text()
    assert 'ACCEPT_FSL_EULA = "1"' in site
    # without it, nothing is accepted
    rec2 = run_build(_ctx(tmp_path, build, "j_2"), build, "qemuarm64")
    site2 = (Path(rec2.environment["build_dir"]) / "site.conf.seen").read_text()
    assert "ACCEPT_FSL_EULA" not in site2


def test_check_warns_that_a_build_with_nxps_layers_needs_its_license(tmp_path):
    from jigworks.plan.check import check_plan
    from jigworks.plan.loader import load_plan

    (tmp_path / "kas").mkdir()
    (tmp_path / "kas" / "frdm.yml").write_text(
        "header: {version: 14}\nrepos:\n  meta-freescale:\n    url: x\n"
    )
    (tmp_path / "kas" / "qemu.yml").write_text("header: {version: 14}\nrepos:\n  meta-yocto:\n")
    (tmp_path / "jigworks.yaml").write_text(
        'schema_version: "1"\nname: x\nbuilds:\n'
        "  - {id: a, system: yocto, kas: kas/frdm.yml, machine: imx93-11x11-lpddr4x-frdm}\n"
        "  - {id: b, system: yocto, kas: kas/qemu.yml, machine: qemuarm64}\n"
    )
    lp = load_plan(tmp_path)
    check_plan(lp)
    codes = [(d.code, d.message.split(":")[0]) for d in lp.diagnostics]
    assert ("needs_license", "build 'a'") in codes
    assert not any(c == "needs_license" and "'b'" in m for c, m in codes)


def test_a_bbappend_without_its_recipe_names_the_recipe():
    from jigworks.build.runner import _bitbake_error

    log = (
        "2026-12-11 17:11:45 - ERROR    - ERROR: No recipes in default available for:\n"
        "2026-12-11 17:11:45 - ERROR    - /w/meta-imx/meta-imx-bsp/recipes-multimedia/"
        "wireplumber/wireplumber_%.bbappend\n"
    )
    assert _bitbake_error(log) == (
        "no layer has the recipe wireplumber_%.bbappend extends (a missing layer?)"
    )


def test_kas_in_a_container_runs_as_kas_container_does(tmp_path):
    from jigworks.station.container import ContainerEngine

    rt = ContainerRuntime(image=KAS_IMAGE, engine="docker")
    engine = ContainerEngine(rt, which=lambda n: f"/usr/bin/{n}")
    engine._rootless = False
    argv = engine.run_argv(["build", "k.yml"], entry_user=True, cpus=10, memory="24g")
    assert argv[argv.index("--cpus") + 1] == "10"
    assert argv[argv.index("--memory") + 1] == "24g"
    assert argv[argv.index("--memory-swap") + 1] == "24g"
    assert argv[argv.index("--user") + 1] == "0:0"
    assert f"USER_ID={os.getuid()}" in argv and f"GROUP_ID={os.getgid()}" in argv
    assert not any(a.startswith("HOME=") for a in argv)  # the entrypoint's user has one
