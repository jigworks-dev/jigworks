"""The oeqa runner (decision 0011, section 6): testimage in the build's work dir, the image it
tests checked against the test's, and testresults.json as cases."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from jigworks.build import yocto
from jigworks.runners import oeqa
from jigworks.runners.spec import AttemptSpec, NodeImage
from jigworks.sched.attempt import execute

RESULTS = {
    "runtime_core-image-minimal_qemuarm64_20261211125528": {
        "configuration": {"MACHINE": "qemuarm64"},
        "result": {
            "ping.PingTest.test_ping": {"duration": 0.01, "status": "PASSED"},
            "ssh.SSHTest.test_ssh": {"duration": 0.6, "status": "FAILED", "log": "Traceback..."},
            "ssh.SSHTest.test_ssh_root": {"duration": 0, "status": "SKIPPED"},
        },
    }
}


def test_testresults_become_a_group_of_cases_per_module():
    groups = oeqa.parse(RESULTS, list(RESULTS))
    assert [g.name for g in groups] == ["oeqa:ping", "oeqa:ssh"]
    ssh = groups[1]
    assert [(c.name, c.status) for c in ssh.children] == [
        ("SSHTest.test_ssh", "failed"),
        ("SSHTest.test_ssh_root", "skipped"),
    ]
    assert ssh.children[0].message == "Traceback..." and ssh.children[0].duration_ms == 600


def test_jigworks_kas_file_boots_headless_and_sets_the_suites():
    text = oeqa.overlay(["ping", "ssh"])
    assert 'IMAGE_CLASSES += "testimage"' in text
    assert 'TEST_RUNQEMUPARAMS = "slirp nographic"' in text
    assert 'TEST_SUITES = "ping ssh"' in text
    assert "TEST_SUITES" not in oeqa.overlay([])


# kas, as an oeqa test runs it: "build --task testimage <files>". It appends a run to
# testresults.json (testimage keeps every run) from the file "results" in the work dir.
FAKE_KAS = """#!/bin/sh
echo "kas $*" >> "$KAS_WORK_DIR/calls"
[ -f "$KAS_WORK_DIR/rebuild" ] && echo rebuilt > "$KAS_WORK_DIR/build/tmp/deploy/images/qemuarm64/Image"
python3 - "$KAS_WORK_DIR" <<'PY'
import json, sys
from pathlib import Path
work = Path(sys.argv[1])
out = work / "build/tmp/log/oeqa/testresults.json"
out.parent.mkdir(parents=True, exist_ok=True)
old = json.loads(out.read_text()) if out.exists() else {}
new = json.loads((work / "results").read_text()) if (work / "results").exists() else {}
out.write_text(json.dumps({**old, **new}))
PY
[ -f "$KAS_WORK_DIR/qemu-fails" ] && { echo "ERROR: Failed to start QEMU - see the logs"; exit 1; }
grep -q FAILED "$KAS_WORK_DIR/results" 2>/dev/null && exit 1
exit 0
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


def _built(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """A work dir as a build leaves it, and the image's files as the store holds them."""
    work = tmp_path / "work"
    deploy = yocto.deploy_dir(work, "qemuarm64")
    deploy.mkdir(parents=True)
    (deploy / "Image").write_text("kernel")
    store = tmp_path / "store"
    store.mkdir()
    (store / "Image").write_text("kernel")  # laid out for the attempt under its name
    yocto.write_build_info(
        work,
        kas=str(tmp_path / "kas.yml"),
        plan_root=tmp_path,
        env={"KAS_WORK_DIR": str(work), "KAS_MACHINE": "qemuarm64"},
        mounts={tmp_path},
        cpus=None,
        memory=None,
    )
    # an earlier run's results, which this run's mustn't include
    old = work / "build/tmp/log/oeqa/testresults.json"
    old.parent.mkdir(parents=True)
    old.write_text(
        json.dumps({"runtime_old": {"result": {"df.DfTest.test_df": {"status": "FAILED"}}}})
    )
    return work, {"Image": str(store / "Image")}


def _spec(tmp_path: Path, work: Path, files: dict[str, str]) -> AttemptSpec:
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
            "id": "oeqa",
            "runner": "oeqa",
            "build": "image",
            "args": ["ping", "ssh"],
            "variants": {"qemu": {"provider": "qemu"}},
        },
        variant="qemu",
        provider="qemu",
        target="qemuarm64",
        nodes={
            "dut": NodeImage(build="image", artifact="sha256:a", files=files, build_dir=str(work))
        },
        timeout_s=60,
    )


def test_testimage_runs_in_the_builds_work_dir_and_records_this_runs_results(fake_kas, tmp_path):
    work, files = _built(tmp_path)
    one = {k: v for k, v in RESULTS.items()}
    one[next(iter(one))] = {"result": {"ping.PingTest.test_ping": {"status": "PASSED"}}}
    (work / "results").write_text(json.dumps(one))
    rec = execute(_spec(tmp_path, work, files))
    assert rec.status == "passed", (rec.message, rec.diagnoses)
    assert [c.name for c in rec.cases] == ["oeqa:ping"]  # not the earlier run's df
    kas_files = f"{tmp_path / 'kas.yml'}:{work / oeqa.OVERLAY}"
    assert (work / "calls").read_text() == f"kas build --task testimage {kas_files}\n"
    assert 'TEST_SUITES = "ping ssh"' in (work / oeqa.OVERLAY).read_text()
    assert "attachments/testresults.json" in rec.attachments


def test_a_failed_oeqa_case_fails_the_test(fake_kas, tmp_path):
    work, files = _built(tmp_path)
    (work / "results").write_text(json.dumps(RESULTS))
    rec = execute(_spec(tmp_path, work, files))
    assert rec.status == "failed"
    assert rec.message == "1 failed: oeqa:ssh/SSHTest.test_ssh"


def test_qemu_that_doesnt_start_is_the_stations_fault(fake_kas, tmp_path):
    work, files = _built(tmp_path)
    (work / "qemu-fails").touch()
    rec = execute(_spec(tmp_path, work, files))
    assert rec.status == "broken"
    assert [(d.code, d.kind) for d in rec.diagnoses] == [("boot_failed", "station")]


def test_an_image_replaced_since_the_build_isnt_tested(fake_kas, tmp_path):
    work, files = _built(tmp_path)
    (yocto.deploy_dir(work, "qemuarm64") / "Image").write_text("a later build's")
    rec = execute(_spec(tmp_path, work, files))
    assert rec.status == "broken" and rec.diagnoses[0].code == "image_changed"
    assert not (work / "calls").exists()


def test_an_image_testimage_rebuilt_isnt_the_one_tested(fake_kas, tmp_path):
    work, files = _built(tmp_path)
    (work / "rebuild").touch()
    (work / "results").write_text(json.dumps(RESULTS))
    rec = execute(_spec(tmp_path, work, files))
    assert rec.status == "broken" and rec.diagnoses[0].code == "image_changed"


def test_oeqa_runs_where_the_image_was_built(tmp_path):
    rec = execute(_spec(tmp_path, tmp_path / "elsewhere", {}))
    assert rec.status == "broken" and rec.diagnoses[0].kind == "station"


def test_an_oeqa_job_runs_in_its_builds_runtime():
    from jigworks.plan.compile import compile_plan
    from jigworks.plan.models import KAS_IMAGE, Plan

    plan = Plan.model_validate(
        {
            "schema_version": "1",
            "name": "demo",
            "builds": [{"id": "image", "system": "yocto", "kas": "k.yml", "machine": "qemuarm64"}],
            "tests": [
                {
                    "id": t,
                    "build": "image",
                    "runner": t,
                    "variants": {"qemu": {"provider": "qemu"}},
                }
                for t in ("oeqa", "ptest")
            ],
        }
    )
    jobs = {j.test_id: j for j in compile_plan(plan, "manual").jobs if j.kind == "test"}
    assert jobs["oeqa"].runtime is not None and jobs["oeqa"].runtime.image == KAS_IMAGE
    assert jobs["ptest"].runtime is None  # the build's QEMU, on the host
