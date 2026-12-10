"""The container engine's command line (decision 0008), against a fake engine."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from jigworks.plan.models import ContainerRuntime
from jigworks.station.container import LABEL, ContainerEngine, RuntimeUnavailable
from tests.helpers.fake_engine import calls, install

IMAGE = "ghcr.io/embeddedcontainers/zephyr:posix-1.0.1SDK@sha256:" + "b" * 64


def test_picks_an_engine_on_path():
    found = {"podman": "/usr/bin/podman"}
    eng = ContainerEngine(ContainerRuntime(image=IMAGE), which=found.get)
    assert (eng.name, eng.cli) == ("podman", "/usr/bin/podman")
    with pytest.raises(RuntimeUnavailable, match="docker not found"):
        ContainerEngine(ContainerRuntime(image=IMAGE, engine="docker"), which=found.get)


def test_run_mounts_paths_where_they_are_and_names_env_without_values(tmp_path):
    exe = install(tmp_path / "bin")
    eng = ContainerEngine(ContainerRuntime(image=IMAGE), which={"docker": str(exe)}.get)
    work = tmp_path / "work"
    work.mkdir()
    argv = eng.run_argv(
        [sys.executable, "-c", "import os; print(os.getcwd(), os.environ['SECRET_X'])"],
        cwd=work,
        env=["SECRET_X"],
        mounts=[work, work / "."],
        labels={"attempt": "j_1-1"},
    )
    assert "s3cret" not in " ".join(argv)
    assert argv.count("-v") == 1 and f"{work.resolve()}:{work.resolve()}" in argv
    assert f"{LABEL}.attempt=j_1-1" in argv and argv[argv.index(IMAGE) - 1] == str(work.resolve())
    out = subprocess.run(
        argv, capture_output=True, text=True, env={"SECRET_X": "s3cret", "PATH": "/usr/bin:/bin"}
    )
    assert out.stdout.split() == [str(work.resolve()), "s3cret"], out.stderr


def test_an_attempt_container_runs_execs_and_is_found_by_label(tmp_path):
    exe = install(tmp_path / "bin")
    eng = ContainerEngine(ContainerRuntime(image=IMAGE), which={"docker": str(exe)}.get)
    eng.start("jw-a1", labels={"owner": "123", "attempt": "a1"}, caps=["NET_ADMIN"])
    assert eng.labelled(owner="123") == ["jw-a1"] and eng.labelled(owner="999") == []
    out = subprocess.run(
        eng.exec_argv("jw-a1", ["echo", "inside"], interactive=False),
        capture_output=True,
        text=True,
    )
    assert out.stdout.strip() == "inside", out.stderr
    assert eng.remove("jw-a1") and not eng.remove("jw-a1")
    assert eng.labelled(owner="123") == []
    started = next(c for c in calls(exe) if c[:2] == ["run", "-d"])
    assert started[started.index("--cap-add") : started.index("--cap-add") + 2] == [
        "--cap-add",
        "NET_ADMIN",
    ]
    assert started[-2:] == [IMAGE, "infinity"]


def test_the_ledger_sweep_removes_a_container(tmp_path, monkeypatch):
    """A killed attempt never runs its teardown: the ledger's sweep removes its container,
    since killing the engine's client leaves the container running."""
    from jigworks.station import children

    exe = install(tmp_path / "bin")
    eng = ContainerEngine(ContainerRuntime(image=IMAGE), which={"docker": str(exe)}.get)
    ledger = tmp_path / children.LEDGER
    monkeypatch.setenv(children.ENV, str(ledger))
    children.register_container("jw-killed-1", eng.cli)
    eng.start("jw-killed-1", labels={"attempt": "killed-1"})
    assert children.sweep(ledger) == ["container:jw-killed-1"]
    assert eng.labelled() == [] and not ledger.exists()
    # registered but never started (killed in between): nothing to remove, nothing reported
    children.register_container("jw-never", eng.cli)
    assert children.sweep(ledger) == []


def test_a_workspaces_requirements_make_a_derived_image_once(tmp_path):
    """The published images carry no workspace-specific Python packages (decision 0008): the
    consumer adds them, as an image derived once per (image, requirements) and reused."""
    exe = install(tmp_path / "bin")
    req = tmp_path / "requirements-base.txt"
    req.write_text("pyelftools>=0.29\n")

    def engine():
        return ContainerEngine(ContainerRuntime(image=IMAGE), which={"docker": str(exe)}.get)

    first = engine()
    derived = first.with_requirements(req)
    assert derived.startswith("sha256:") and first.image == derived
    assert first.run_argv(["true"])[-2] == derived
    assert engine().with_requirements(req) == derived  # reused: built once
    assert len([c for c in calls(exe) if c[0] == "build"]) == 1
    req.write_text("pyelftools>=0.29\nPyYAML>=6\n")  # another workspace: another image
    assert engine().with_requirements(req) != derived
    assert len([c for c in calls(exe) if c[0] == "build"]) == 2


def test_user_mapping_only_on_a_rootful_linux_engine(tmp_path, monkeypatch):
    """Rootful Docker on Linux runs containers as root: --user keeps mounted files the
    user's. Rootless engines already map root to the user, and Docker Desktop maps ownership."""
    from jigworks.station import container

    eng = ContainerEngine(ContainerRuntime(image=IMAGE), which={"docker": "/x/docker"}.get)
    monkeypatch.setattr(container.sys, "platform", "linux")
    eng._rootless = False
    assert "--user" in eng.run_argv(["true"]) and "HOME=/tmp" in eng.run_argv(["true"])
    eng._rootless = True
    assert "--user" not in eng.run_argv(["true"])
    monkeypatch.setattr(container.sys, "platform", "darwin")
    eng._rootless = False
    assert "--user" not in eng.run_argv(["true"])


def test_a_derived_image_can_add_debian_packages(tmp_path):
    """A simulated network needs ip and tc in the image: packages are derived the same way,
    and the pair (requirements, packages) picks the image."""
    exe = install(tmp_path / "bin")

    def engine():
        return ContainerEngine(ContainerRuntime(image=IMAGE), which={"docker": str(exe)}.get)

    net = engine().derive(packages=["iproute2", "iputils-ping"])
    assert engine().derive(packages=["iputils-ping", "iproute2"]) == net  # order doesn't matter
    req = tmp_path / "requirements-base.txt"
    req.write_text("pyelftools\n")
    assert engine().derive(requirements=req) != net
    assert len([c for c in calls(exe) if c[0] == "build"]) == 2


def test_network_commands_run_as_root_in_a_user_container(monkeypatch):
    from jigworks.station import container

    eng = ContainerEngine(ContainerRuntime(image=IMAGE), which={"docker": "/x/docker"}.get)
    monkeypatch.setattr(container.sys, "platform", "linux")
    eng._rootless = False
    assert eng.uid == container.os.getuid()
    plain = eng.exec_argv("c", ["true"])
    assert plain[plain.index("--user") + 1] != "0:0"
    root = eng.exec_argv("c", ["true"], root=True)
    assert root[root.index("--user") + 1] == "0:0" and "HOME=/tmp" not in root
    eng._rootless = True
    assert eng.uid == 0 and "--user" not in eng.exec_argv("c", ["true"])


def test_babblesim_is_rebuilt_for_new_sources_and_a_failure_says_why(tmp_path):
    import os

    exe = install(tmp_path / "bin")
    components = tmp_path / "ws" / "tools" / "bsim" / "components"
    (components / "common").mkdir(parents=True)
    (components / "libUtilv1").mkdir()
    makefile = components / "common" / "Makefile"
    makefile.write_text(
        "everything:\n\tmkdir -p $(BSIM_OUT_PATH)/bin\n\ttouch $(BSIM_OUT_PATH)/bin/bs_2G4_phy_v1\n"
    )

    def engine():
        return ContainerEngine(ContainerRuntime(image=IMAGE), which={"docker": str(exe)}.get)

    first = engine().babblesim(components, tmp_path / "bsim")
    assert (first / "bin" / "bs_2G4_phy_v1").exists()
    assert engine().babblesim(components, tmp_path / "bsim") == first  # reused
    os.utime(components / "libUtilv1", (1, 1))  # another revision of a component
    assert engine().babblesim(components, tmp_path / "bsim") != first
    os.utime(components / "libUtilv1", (2, 2))
    makefile.write_text("everything:\n\t@echo 'gcc: error: no 32-bit libc' >&2; false\n")
    with pytest.raises(RuntimeUnavailable, match=r"could not build BabbleSim.*no 32-bit libc"):
        engine().babblesim(components, tmp_path / "bsim")


def test_babblesim_on_arm64_says_it_needs_x86_64(tmp_path):
    exe = install(tmp_path / "bin")
    components = tmp_path / "ws" / "tools" / "bsim" / "components"
    (components / "common").mkdir(parents=True)
    (components / "common" / "Makefile").write_text(
        "everything:\n\t@echo \"gcc: error: unrecognized command-line option '-m32'\" >&2\n"
    )
    eng = ContainerEngine(ContainerRuntime(image=IMAGE), which={"docker": str(exe)}.get)
    with pytest.raises(RuntimeUnavailable, match=r"only on x86-64.*amd64 image"):
        eng.babblesim(components, tmp_path / "bsim")


def test_containers_whose_owner_died_are_swept(tmp_path):
    """A build's container is in no ledger, and a ledger can be lost: containers labelled
    with an owner that's gone (pid and start time) are removed; a live owner's stay."""
    from jigworks.station.container import owner_labels

    exe = install(tmp_path / "bin")
    eng = ContainerEngine(ContainerRuntime(image=IMAGE), which={"docker": str(exe)}.get)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    eng.start("jw-dead", labels={"owner": str(dead.pid), "owner_start": "long ago"})
    eng.start("jw-reused", labels={"owner": str(os.getpid()), "owner_start": "not this one"})
    eng.start("jw-live", labels=owner_labels())
    eng.start("jw-old-label", labels={"owner": str(os.getpid())})  # no start time: pid alive
    assert sorted(eng.sweep_orphans()) == ["jw-dead", "jw-reused"]
    assert sorted(eng.labelled()) == ["jw-live", "jw-old-label"]
    for n in ("jw-live", "jw-old-label"):
        eng.remove(n)
