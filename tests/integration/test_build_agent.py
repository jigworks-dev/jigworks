"""A build agent (decision 0011, section 4): the coordinator sends a Yocto build to an agent
that offers yocto, gets its record, log and artifacts back, and runs the image's ptest and oeqa
tests on the same agent, where its work dir is. kas and runqemu are stand-ins; the agent is the
real HTTP server on loopback."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from jigworks.build.artifacts import ArtifactStore
from jigworks.home import Home
from jigworks.plan.compile import Filters
from jigworks.remote.buildclient import BuildAgent
from jigworks.sched.engine import Engine, RunRequest
from jigworks.station.inventory import Inventory
from tests.helpers.agent import loopback_agent

# kas: "build <file>" makes an image (and the layers' runqemu), "dump --lock" prints a lock,
# "build --task testimage <files>" appends a run to testresults.json
FAKE_KAS = r"""#!/bin/sh
W="$KAS_WORK_DIR"
echo "kas $* on $(hostname)" >> "$W/calls"
if [ "$1" = "dump" ]; then
  printf 'header:\n  version: 14\noverrides:\n  repos:\n    oe:\n      commit: abc\n'
  exit 0
fi
if [ "$2" = "--task" ]; then
  out="$W/build/tmp/log/oeqa/testresults.json"
  mkdir -p "$(dirname "$out")"
  echo '{"runtime_1": {"result": {"ping.PingTest.test_ping": {"status": "PASSED", "duration": 0.1}}}}' > "$out"
  exit 0
fi
d="$W/build/tmp/deploy/images/$KAS_MACHINE"
mkdir -p "$d" "$W/build/tmp/work/x86_64-linux/qemu-helper-native/usr/bin" "$W/oe/scripts"
echo kernel > "$d/Image"
echo rootfs > "$d/core-image-minimal-$KAS_MACHINE.rootfs.ext4"
echo '{}' > "$d/core-image-minimal-$KAS_MACHINE.rootfs.testdata.json"
cat > "$d/core-image-minimal-$KAS_MACHINE.rootfs.qemuboot.conf" <<EOF
[config_bsp]
deploy_dir_image = .
staging_bindir_native = ../../../work/x86_64-linux/qemu-helper-native/usr/bin
EOF
cp "$FAKE_RUNQEMU" "$W/oe/scripts/runqemu"
echo "NOTE: Tasks Summary: Attempted 1 tasks of which 0 didn't need to be rerun and all succeeded."
"""

# runqemu: a guest on stdio that boots, logs root in and runs ptest-runner
FAKE_RUNQEMU = """\
import sys
print("[    0.000000] Linux version 6.18 (fake)")
print("qemuarm64 login: ", end="", flush=True)
for line in sys.stdin:
    line = line.strip()
    if line == "root":
        print("root@qemuarm64:~# ", end="", flush=True)
    elif line.startswith("dmesg"):
        print("JW-SHELL# ", end="", flush=True)
    elif line.startswith("ptest-runner"):
        print("BEGIN: /usr/lib/zlib/ptest\\nPASS: example\\nDURATION: 1\\nEND: /usr/lib/zlib/ptest")
        print("JW-PTEST-RC=0")
        print("JW-SHELL# ", end="", flush=True)
    else:
        print("\\nqemuarm64 login: ", end="", flush=True)
"""

PLAN = """\
schema_version: "1"
name: yocto-demo
builds:
  - id: image
    system: yocto
    kas: kas/image.yml
    machine: qemuarm64
    runtime: host
tests:
  - id: ptest
    build: image
    runner: ptest
    packages: [zlib]
    timeout: 2m
    variants:
      qemu: { provider: qemu }
  - id: oeqa
    build: image
    runner: oeqa
    args: [ping]
    timeout: 2m
    variants:
      qemu: { provider: qemu }
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    kas = bin_dir / "kas"
    kas.write_text(FAKE_KAS)
    kas.chmod(kas.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "runqemu.py").write_text(FAKE_RUNQEMU)
    monkeypatch.setenv("FAKE_RUNQEMU", str(tmp_path / "runqemu.py"))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    proj = tmp_path / "proj"
    (proj / "kas").mkdir(parents=True)
    (proj / "kas" / "image.yml").write_text("header: {version: 14}\n")
    (proj / "jigworks.yaml").write_text(PLAN)
    return proj


def test_a_yocto_build_and_its_tests_run_on_the_build_agent(project: Path, tmp_path: Path):
    with loopback_agent(Inventory(), tmp_path / "agent", builds=["yocto"]) as lb:
        ref = BuildAgent("homelab", lb.url, lb.agent.key, ["yocto"], [])
        home = Home(tmp_path / "coordinator")
        engine = Engine(home, build_agents=lambda: [ref])
        prepared = engine.prepare(RunRequest(plan_root=project))
        run = engine.execute(prepared)
        jobs = list(prepared.jobs.values())
        agent_home = tmp_path / "agent" / "agent-jigworks"
        statuses = {j.key: j.status for j in run.jobs}
        assert set(statuses.values()) == {"passed"}, statuses

        build = next(j for j in jobs if j.job.kind == "build")
        rec = build.attempts[-1]
        assert rec.environment["agent"] == "homelab"
        # the work dir is the agent's, under its own home; the source came as a tarball
        assert rec.environment["build_dir"].startswith(str(agent_home / "work" / "yocto"))
        assert rec.environment["layer.oe"] == "abc"
        # its artifacts and attachments came home
        store = ArtifactStore(home.artifacts)
        manifest = store.manifest(rec.artifact)
        assert "Image" in manifest["files"]
        for digest in manifest["files"].values():
            assert store.path(digest).is_file()
        attempt = home.results / "runs" / run.run_id / "jobs" / build.job_id / "attempts" / "1"
        assert (attempt / "attachments" / "build.log").is_file()
        assert (attempt / "attachments" / "kas.lock.yml").is_file()

        tests = {j.job.test_id: j.attempts[-1] for j in jobs if j.job.kind == "test"}
        assert tests["ptest"].environment["agent"] == "homelab"
        assert [c.name for c in tests["ptest"].cases] == ["ptest:zlib"]
        assert [c.name for c in tests["oeqa"].cases] == ["oeqa:ping"]
        assert tests["oeqa"].variant == "qemu"
        test_attempt = home.results / "runs" / run.run_id / "jobs" / tests["ptest"].job_id
        assert (test_attempt / "attempts" / "1" / "attachments" / "ptest.log").is_file()


def test_the_same_plan_builds_in_the_same_work_dir_on_the_agent(project: Path, tmp_path: Path):
    """Each run's source unpacks somewhere new; the work dir (hours of TMPDIR) is the plan's."""
    with loopback_agent(Inventory(), tmp_path / "agent", builds=["yocto"]) as lb:
        ref = BuildAgent("homelab", lb.url, lb.agent.key, ["yocto"], [])
        engine = Engine(Home(tmp_path / "coordinator"), build_agents=lambda: [ref])
        dirs = []
        for edit in ("", "# changed\n"):
            (project / "kas" / "image.yml").write_text("header: {version: 14}\n" + edit)
            prepared = engine.prepare(RunRequest(plan_root=project, filters=_builds_only()))
            run = engine.execute(prepared)
            assert {j.status for j in run.jobs} == {"passed"}
            build = next(j for j in prepared.jobs.values() if j.job.kind == "build")
            dirs.append(build.attempts[-1].environment["build_dir"])
        assert dirs[0] == dirs[1]
        assert (
            len(list((tmp_path / "agent" / "agent-jigworks" / "agent" / "sources").iterdir())) == 2
        )


def test_with_no_build_agent_connected_the_build_runs_here(project: Path, tmp_path: Path):
    engine = Engine(Home(tmp_path / "coordinator"), build_agents=lambda: [])
    prepared = engine.prepare(RunRequest(plan_root=project, filters=_builds_only()))
    run = engine.execute(prepared)
    assert {j.status for j in run.jobs} == {"passed"}
    build = next(j for j in prepared.jobs.values() if j.job.kind == "build")
    assert "agent" not in build.attempts[-1].environment


def _builds_only() -> Filters:
    return Filters(builds_only=True)
