"""The ptest runner (decision 0011, sections 5 and 6): booting a Yocto image through its build's
runqemu, staged boot verification, and ptest-runner's output as cases."""

from __future__ import annotations

import shutil
import textwrap
from pathlib import Path

import pytest

from jigworks.build import yocto
from jigworks.runners import ptest
from jigworks.runners.spec import AttemptSpec, NodeImage
from jigworks.sched.attempt import execute

OUTPUT = """\
START: ptest-runner
2026-12-11T04:00
BEGIN: /usr/lib/zlib/ptest
PASS: example
[   12.3] random kernel line
PASS: minigzip
DURATION: 2
END: /usr/lib/zlib/ptest
BEGIN: /usr/lib/lzo/ptest
PASS: lzotest
FAIL: lzo-align
SKIP: lzo-big
DURATION: 4
END: /usr/lib/lzo/ptest
BEGIN: /usr/lib/empty/ptest
DURATION: 0
END: /usr/lib/empty/ptest
BEGIN: /usr/lib/bzip2/ptest
TIMEOUT: /usr/lib/bzip2/ptest
DURATION: 300
END: /usr/lib/bzip2/ptest
STOP: ptest-runner
TOTAL: 4 FAIL: 2
"""


def test_ptest_output_becomes_a_group_of_cases_per_package():
    groups = ptest.parse(OUTPUT.replace("\n", "\r\n"))
    assert [g.name for g in groups] == ["ptest:zlib", "ptest:lzo", "ptest:empty", "ptest:bzip2"]
    zlib, lzo, empty, bzip2 = groups
    assert [(c.name, c.status) for c in zlib.children] == [
        ("example", "passed"),
        ("minigzip", "passed"),
    ]
    assert zlib.duration_ms == 2000
    assert [c.status for c in lzo.children] == ["passed", "failed", "skipped"]
    assert empty.status == "passed" and not empty.children
    assert bzip2.children[0].name == "timeout" and bzip2.children[0].status == "failed"


def test_output_cut_off_mid_package_fails_that_package():
    groups = ptest.parse("BEGIN: /usr/lib/zlib/ptest\nPASS: example\n")
    assert groups[0].children[-1].name == "incomplete"
    assert groups[0].children[-1].status == "failed"


# A stand-in for oe-core's runqemu: a "guest" on stdio that boots, logs root in and answers
# ptest-runner. What it does comes from the file "mode" next to the build's layers.
FAKE_RUNQEMU = """\
import sys, time
from pathlib import Path
here = Path(__file__).resolve().parents[2]
mode = (here / "mode").read_text().strip()
(here / "argv").write_text("\\n".join(sys.argv[1:]))
print("Booting Linux on physical CPU 0x0")
print("[    0.000000] Linux version 6.18.59-yocto-standard (fake)", flush=True)
if mode == "no-login":
    time.sleep(60)
    sys.exit(0)
print("qemuarm64 login: ", end="", flush=True)
for line in sys.stdin:
    line = line.strip()
    if line == "root":
        print("root@qemuarm64:~# ", end="", flush=True)
    elif line.startswith("dmesg"):
        print("JW-SHELL# ", end="", flush=True)
    elif line.startswith("ptest-runner"):
        (here / "ptest-cmd").write_text(line)
        print(OUT, flush=True)
        print("JW-PTEST-RC=" + ("1" if mode == "fail" else "0"), flush=True)
        print("JW-SHELL# ", end="", flush=True)
    elif not line.strip("\\x00"):
        print("\\nqemuarm64 login: ", end="", flush=True)
"""

PASSING = """\
BEGIN: /usr/lib/zlib/ptest
PASS: example
DURATION: 1
END: /usr/lib/zlib/ptest
"""


def _image(tmp_path: Path, mode: str, out: str = PASSING) -> tuple[Path, dict[str, Path]]:
    """A build dir as kas leaves it (layers, deploy dir, the native sysroot) and the image's
    stored files, under content-addressed names."""
    build = tmp_path / "work"
    scripts = build / "openembedded-core" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "runqemu").write_text(f"OUT = {out!r}\n" + FAKE_RUNQEMU)
    (build / "mode").write_text(mode)
    deploy = yocto.deploy_dir(build, "qemuarm64")
    deploy.mkdir(parents=True)
    native = (
        build / "build" / "tmp" / "work" / "x86_64-linux" / "qemu-helper-native" / "usr" / "bin"
    )
    native.mkdir(parents=True)
    store = tmp_path / "store"
    store.mkdir()
    conf = textwrap.dedent(
        """\
        [config_bsp]
        deploy_dir_image = .
        machine = qemuarm64
        qb_default_fstype = ext4.zst
        staging_bindir_native = ../../../work/x86_64-linux/qemu-helper-native/usr/bin
        """
    )
    files = {"core-image-minimal-qemuarm64.rootfs.qemuboot.conf": conf, "Image": "kernel"}
    stored = {}
    for i, (name, text) in enumerate(files.items()):
        (store / f"h{i}").write_text(text)
        stored[name] = store / f"h{i}"
    (store / "rootfs").write_text("ext4")
    stored["core-image-minimal-qemuarm64.rootfs.ext4"] = store / "rootfs"
    return build, stored


def test_the_image_is_laid_out_for_runqemu_with_the_builds_qemu(tmp_path):
    build, files = _image(tmp_path, "ok")
    argv, conf = yocto.boot_dir(files, build, "qemuarm64", tmp_path / "boot")
    assert argv[:2] == ["python3", str(build / "openembedded-core" / "scripts" / "runqemu")]
    assert argv[2] == str(conf) and argv[-4:] == list(yocto.RUNQEMU_ARGS)
    assert argv[3] == str(tmp_path / "boot" / "core-image-minimal-qemuarm64.rootfs.ext4")
    text = conf.read_text()
    native = build / "build/tmp/work/x86_64-linux/qemu-helper-native/usr/bin"
    assert f"staging_bindir_native = {native}" in text
    assert "deploy_dir_image = ." in text  # the boot dir, with the files under their names
    assert (tmp_path / "boot" / "Image").resolve() == files["Image"]


@pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd not installed")
def test_a_compressed_rootfs_is_decompressed_into_the_boot_dir(tmp_path):
    import subprocess

    build, files = _image(tmp_path, "ok")
    raw = files.pop("core-image-minimal-qemuarm64.rootfs.ext4")
    subprocess.run(["zstd", "-q", str(raw), "-o", str(tmp_path / "store" / "z")], check=True)
    files["core-image-minimal-qemuarm64.rootfs.ext4.zst"] = tmp_path / "store" / "z"
    argv, _ = yocto.boot_dir(files, build, "qemuarm64", tmp_path / "boot")
    out = tmp_path / "boot" / "core-image-minimal-qemuarm64.rootfs.ext4"
    assert argv[3] == str(out) and not out.is_symlink() and out.read_text() == "ext4"


def test_the_image_must_be_booted_where_it_was_built(tmp_path):
    _, files = _image(tmp_path, "ok")
    with pytest.raises(FileNotFoundError, match="where the image was built"):
        yocto.boot_dir(files, tmp_path / "elsewhere", "qemuarm64", tmp_path / "boot")


def _spec(tmp_path: Path, build: Path, files: dict[str, Path]) -> AttemptSpec:
    return AttemptSpec(
        run_id="r",
        job_id="j",
        job_key="k",
        attempt=1,
        attempt_dir=str(tmp_path / "attempt"),
        results_root=str(tmp_path / "results"),
        plan_root=str(tmp_path),
        plan_name="demo",
        test={
            "id": "ptest",
            "runner": "ptest",
            "build": "image",
            "packages": ["zlib"],
            "variants": {"qemu": {"provider": "qemu"}},
        },
        variant="qemu",
        provider="qemu",
        target="qemuarm64",
        nodes={
            "dut": NodeImage(
                build="image",
                artifact="sha256:a",
                files={k: str(v) for k, v in files.items()},
                build_dir=str(build),
            )
        },
        timeout_s=60,
        work_dir=str(tmp_path / "attempt-work"),
    )


def test_ptest_boots_the_image_and_records_its_cases(tmp_path):
    build, files = _image(tmp_path, "ok")
    rec = execute(_spec(tmp_path, build, files))
    assert rec.status == "passed", (rec.message, rec.diagnoses)
    assert [c.name for c in rec.cases] == ["ptest:zlib"]
    assert (build / "ptest-cmd").read_text() == "ptest-runner zlib; echo JW-PTEST-RC=$?"
    assert [p.name for p in rec.phases] == ["boot", "ptest"]
    assert rec.phases[0].measurements[0].name == "boot_time"
    assert "attachments/ptest.log" in rec.attachments
    assert "nographic" in (build / "argv").read_text()
    assert not (tmp_path / "attempt-work" / "qemu" / "boot").exists()  # removed afterwards


def test_a_failing_ptest_fails_the_test(tmp_path):
    out = PASSING.replace("PASS: example", "FAIL: example")
    build, files = _image(tmp_path, "fail", out)
    rec = execute(_spec(tmp_path, build, files))
    assert rec.status == "failed"
    assert rec.message == "1 failed: ptest:zlib/example"


def test_a_boot_that_stops_short_names_the_stage_and_is_broken(tmp_path, monkeypatch):
    from jigworks.station import linux

    monkeypatch.setattr(linux, "LOGIN", linux.Stage("login", r"login: ?", 1, "login_timeout"))
    build, files = _image(tmp_path, "no-login")
    rec = execute(_spec(tmp_path, build, files))
    assert rec.status == "broken"
    assert [d.code for d in rec.diagnoses] == ["login_timeout"]
    assert rec.diagnoses[0].kind == "station"


BOARD_PLAN = """\
schema_version: "1"
name: yocto-board
builds:
  - id: frdm
    system: yocto
    kas: kas/frdm.yml
    machine: imx93-11x11-lpddr4x-frdm
tests:
  - id: on-board
    build: frdm
    runner: {runner}
    variants:
      hw: {{ provider: lab }}
events:
  manual: {{}}
"""


@pytest.mark.parametrize(("runner", "codes"), [("ptest", []), ("oeqa", ["unsupported"])])
def test_ptest_runs_on_a_lab_station_oeqa_not_yet(tmp_path, runner, codes):
    from jigworks.plan.check import check_plan
    from jigworks.plan.loader import load_plan

    (tmp_path / "kas").mkdir()
    (tmp_path / "kas" / "frdm.yml").write_text("header: {version: 14}\n")
    (tmp_path / "jigworks.yaml").write_text(BOARD_PLAN.format(runner=runner))
    lp = load_plan(tmp_path / "jigworks.yaml")
    check_plan(lp)
    errors = [d for d in lp.diagnostics if d.severity == "error"]
    assert [d.code for d in errors] == codes, [d.message for d in errors]
