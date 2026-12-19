"""Decision 0015, section 4: the sandbox's container command, its relay, and its records."""

from __future__ import annotations

import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from hillab.home import SandboxConfig
from hillab.records.models import DiagnosisRecord, TestRecord
from hillab.sched import job_attempts
from hillab.service.workers.relay import relay_app
from hillab.service.workers.sandbox import INSIDE_SOCKET_DIR, Prepared, Sandbox, own_wheel


def _prep(maps_user: bool = False) -> Prepared:
    engine = SimpleNamespace(cli="/usr/bin/podman", name="podman", maps_user=maps_user)
    return Prepared("sha256:abc", "ghcr.io/x/zephyr:1", engine)


def test_the_sandbox_has_no_network_capabilities_or_writable_root(tmp_path):
    sb = Sandbox("podman", SandboxConfig(cpus=2, memory="4g", pids=256), tmp_path)
    argv = sb.argv(
        _prep(),
        "hl-sandbox-j-1",
        ["python3", "-m", "hillab.sched.attempt", "/w/spec.json"],
        rw=[tmp_path / "attempt"],
        ro=[tmp_path / "src", tmp_path / "attempt"],
        socket_dir=tmp_path / "relay",
        env={"X": "1"},
        labels={"attempt": "j-1"},
    )
    joined = " ".join(argv)
    for flag in (
        "--network none",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--read-only",
        "--pids-limit 256",
        "--memory 4g",
        "--cpus 2",
        f"{(tmp_path / 'relay').resolve()}:{INSIDE_SOCKET_DIR}",
        f"{(tmp_path / 'src').resolve()}:{(tmp_path / 'src').resolve()}:ro",
    ):
        assert flag in joined, flag
    # writable only where it must be: its attempt dir wins over a read-only mount of it
    assert f"{(tmp_path / 'attempt').resolve()}:{(tmp_path / 'attempt').resolve()}:ro" not in joined
    assert "NET_ADMIN" not in joined and "--privileged" not in joined
    assert argv[-4:] == ["python3", "-m", "hillab.sched.attempt", "/w/spec.json"]
    assert "HOME=/tmp/home" in argv and "X=1" in argv
    # nothing of the worker's: no home, no token
    assert not any("TOKEN" in a for a in argv)


def test_an_ip_medium_gets_net_admin_in_its_own_namespace_only(tmp_path):
    sb = Sandbox("podman", SandboxConfig(), tmp_path)
    argv = sb.argv(
        _prep(), "n", ["true"], rw=[], ro=[], socket_dir=None, env={}, labels={}, network_admin=True
    )
    assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
    assert "NET_ADMIN" in argv


def test_the_relay_forwards_only_its_attempts_routes():
    seen: list[str] = []
    client = TestClient(relay_app("http://127.0.0.1:9", "j1-1", "secret-token"))
    for path in (
        "/attempts/j2-1/stations/lab~a/leases",  # another attempt's
        "/runs",  # the API
        "/attempts/j1-1/../j2-1/stations/lab~a/leases",
        "/agents/register",
    ):
        r = client.post(path, json={})
        seen.append(path)
        assert r.status_code == 403, (path, r.status_code)
        assert r.json()["error"]["code"] == "not_leased"
    # its own route goes to the coordinator (unreachable here: a station-kind 502)
    r = client.post("/attempts/j1-1/stations/lab~a/leases", json={"station": "lab/a"})
    assert r.status_code == 502 and r.json()["error"]["type"] == "AgentUnreachable"
    assert "secret-token" not in r.text


def test_a_sandboxed_record_cant_blame_a_station_the_proxy_never_saw_fail():
    p = SimpleNamespace(run=SimpleNamespace(run_id="r_real"))
    js = SimpleNamespace(job_id="j_real")
    rec = TestRecord(
        test_id="demo/t",
        job_id="j_forged",
        attempt=9,
        run_id="r_forged",
        status="broken",
        started_at="2026-12-12T00:00:00Z",
        diagnoses=[
            DiagnosisRecord(code="device_gone", kind="station", message="the board vanished"),
            DiagnosisRecord(code="agent_unreachable", kind="station", message="lost"),
        ],
    )
    job_attempts.as_data(p, js, 2, rec, seen={"agent_unreachable"})  # type: ignore[arg-type]
    assert (rec.run_id, rec.job_id, rec.attempt) == ("r_real", "j_real", 2)
    kinds = {d.code: d.kind for d in rec.diagnoses}
    assert kinds == {"device_gone": "test", "agent_unreachable": "station"}


def test_the_sandbox_gets_this_hillab_as_a_wheel(tmp_path: Path):
    import hillab

    w = own_wheel(tmp_path)
    assert w.name.endswith("-py3-none-any.whl")
    names = zipfile.ZipFile(w).namelist()
    assert "hillab/sched/attempt.py" in names
    assert any(n.endswith(".dist-info/METADATA") for n in names)
    assert any(n.endswith(".dist-info/RECORD") for n in names)
    assert not any("__pycache__" in n for n in names)
    pkg = Path(next(iter(hillab.__path__)))
    assert (
        zipfile.ZipFile(w).read("hillab/sched/attempt.py")
        == (pkg / "sched" / "attempt.py").read_bytes()
    )
    assert own_wheel(tmp_path).read_bytes() == w.read_bytes()  # the same package, the same wheel


def test_an_untrusted_run_never_prepares_an_environment(tmp_path):
    """west, pip and SDK installs run the plan's code with the network: only trusted runs."""
    import pytest

    from hillab.build.instances import Builder, InstanceError

    b = Builder(envs_dir=tmp_path / "envs", toolchains=tmp_path / "tc", may_build=False)
    with pytest.raises(InstanceError, match="environment_needs_trust"):
        b._room()
    with pytest.raises(InstanceError, match="environment_needs_trust"):
        b._run(["true"], tmp_path, tmp_path / "log")
    assert not (tmp_path / "log").exists()


def test_a_sandboxed_build_writes_only_its_build_dir(tmp_path, monkeypatch):
    sb = Sandbox("podman", SandboxConfig(), tmp_path)
    monkeypatch.setattr(sb.backend, "engine", lambda image: _prep().engine)
    wrap = sb.build_wrap({"job": "j1"})
    src, ws, out = tmp_path / "src", tmp_path / "ws", tmp_path / "build"
    argv, ran = wrap("img:1", ["west", "build"], ws, {"A": "1"}, [out], [src], "hl-build-j1-1")
    assert ran["backend"] == "oci" and ran["engine"] == "podman"
    joined = " ".join(argv)
    assert f"{out.resolve()}:{out.resolve()} " in joined + " "  # writable
    assert f"{src.resolve()}:{src.resolve()}:ro" in joined
    assert f"{ws.resolve()}:{ws.resolve()}:ro" in joined  # its workspace: read-only
    assert "--network none" in joined and "--read-only" in joined
    assert argv[argv.index("-w") + 1] == str(ws)
    i = argv.index("img:1")
    assert argv[i + 1 : i + 3] == ["sh", "-c"] and argv[-2:] == ["west", "build"]
    # HOME starts as a copy of the image's (its SDK's CMake registration); then the command
    import subprocess

    seed = argv[i + 3]
    assert "/home/hillab" in seed
    home = tmp_path / "home"
    home.mkdir()
    out = subprocess.run(
        ["sh", "-c", seed, "hl-sandbox", "echo", "ran"],
        capture_output=True,
        text=True,
        env={**os.environ, "HOME": str(home)},
    )
    assert out.stdout == "ran\n"
    assert (home / ".cache").is_dir()  # else Zephyr caches in the read-only ZEPHYR_BASE


def test_a_sandbox_refuses_images_from_other_registries(tmp_path):
    import pytest

    from hillab.plan.models import ContainerRuntime
    from hillab.service.workers.sandbox import SandboxError

    sb = Sandbox("podman", SandboxConfig(registries=["ghcr.io/ok/"]), tmp_path)
    with pytest.raises(SandboxError) as e:
        sb.runtime_for(ContainerRuntime(image="docker.io/evil/img:1"))
    assert e.value.code == "sandbox_image_refused"
    with pytest.raises(SandboxError) as e:
        sb.runtime_for(None)
    assert e.value.code == "sandbox_needs_image"
    rt = sb.runtime_for(ContainerRuntime(image="ghcr.io/ok/zephyr:1"))
    assert (rt.image, rt.engine) == ("ghcr.io/ok/zephyr:1", "podman")


def test_a_coordinator_that_builds_nothing_runs_no_build_tools(tmp_path, monkeypatch):
    """With execution.local false the daemon only records the source's provenance: no west,
    cmake or compiler runs on it (criterion 3), and none records its tools as the build's."""
    from hillab.build import provenance as prov

    def boom(*a, **k):
        raise AssertionError("a build tool ran on the coordinator")

    for name in ("tool_versions", "west_lock", "west_workspace"):
        monkeypatch.setattr(prov, name, boom)
    got = prov.collect(tmp_path, None, None, host=False)
    assert got.tools == {} and got.west_lock is None


def test_untrusted_source_never_chooses_the_west_workspace(tmp_path, monkeypatch):
    """A commit can carry a .west/config: on a worker, outside the sandbox, west must not run on
    it. The workspace is the worker's own ($ZEPHYR_BASE's)."""
    from hillab.build import provenance as prov

    src, ws = tmp_path / "src", tmp_path / "ws"
    for d in (src, ws):
        (d / ".west").mkdir(parents=True)
        (d / ".west" / "config").write_text("[manifest]\npath = zephyr\n")
    (ws / "zephyr").mkdir()
    monkeypatch.setenv("ZEPHYR_BASE", str(ws / "zephyr"))
    monkeypatch.setattr(prov, "tool_versions", lambda: {})
    locked: list[Path] = []
    monkeypatch.setattr(prov, "west_lock", lambda w: locked.append(w) or "lock")
    prov.collect(src, None, None, trusted=False)
    prov.collect(src, None, None)
    assert locked == [ws.resolve(), src.resolve()]


def test_a_test_gets_its_builds_systems_image(tmp_path):
    """A test with no runtime of its own (a Yocto ptest in QEMU) runs in the worker's image
    for the system of the build it tests, before the default."""
    import pytest

    from hillab.service.workers.sandbox import SandboxError

    seen: list[str] = []

    class Backend:
        def prepare(self, image: str, *, hillab: bool) -> str:
            seen.append(image)
            return image

    kas = "ghcr.io/siemens/kas/kas:5.5"
    sb = Sandbox("podman", SandboxConfig(images={"yocto": kas}), tmp_path, Backend())  # type: ignore[arg-type]
    sb.prepare(None, "yocto")
    sb.prepare("ghcr.io/plan/img:2", "yocto")  # the plan's own image wins
    assert seen == [kas, "ghcr.io/plan/img:2"]
    with pytest.raises(SandboxError) as e:  # no image for zephyr, no default
        sb.prepare(None, "zephyr")
    assert e.value.code == "sandbox_needs_image"


def test_a_build_gets_its_systems_image_then_the_default(tmp_path):
    cfg = SandboxConfig(
        images={"esp-idf": "docker.io/espressif/idf:v6.1.1"}, default_image="ghcr.io/z/zephyr:1"
    )
    sb = Sandbox("podman", cfg, tmp_path)
    assert sb.runtime_for(None, "esp-idf").image == "docker.io/espressif/idf:v6.1.1"
    assert sb.runtime_for(None, "zephyr").image == "ghcr.io/z/zephyr:1"
    assert sb.image_for(None) == "ghcr.io/z/zephyr:1"  # a test attempt: the default
    # the plan's own image wins, and every choice meets the registry list
    assert sb.image_for("ghcr.io/plan/img:2", "esp-idf") == "ghcr.io/plan/img:2"
    import pytest

    from hillab.service.workers.sandbox import SandboxError

    strict = Sandbox("podman", cfg.model_copy(update={"registries": ["ghcr.io/"]}), tmp_path)
    with pytest.raises(SandboxError) as e:
        strict.runtime_for(None, "esp-idf")
    assert e.value.code == "sandbox_image_refused"


def test_the_oci_backend_keeps_the_entrypoint_and_takes_a_runtime(tmp_path):
    sb = Sandbox("podman", SandboxConfig(runtime="runsc"), tmp_path)
    argv = sb.argv(
        _prep(), "n", ["idf.py", "build"], rw=[], ro=[], socket_dir=None, env={}, labels={}
    )
    assert "--entrypoint" not in argv  # the ESP-IDF image's sets up idf.py, then runs ours
    assert argv[argv.index("--runtime") + 1] == "runsc"
    assert sb.backend.describe(_prep())["runtime"] == "runsc"


def test_backends_are_named_and_the_network_policy_is_explicit(tmp_path):
    import pytest

    from hillab.service.workers.sandbox import OciBackend, SandboxError

    assert isinstance(Sandbox("docker", SandboxConfig(), tmp_path).backend, OciBackend)
    with pytest.raises(SandboxError) as e:
        Sandbox("firecracker", SandboxConfig(), tmp_path)
    assert e.value.code == "sandbox_unknown"
    sb = Sandbox("podman", SandboxConfig(), tmp_path)
    with pytest.raises(SandboxError) as e:  # egress: only through its proxy
        sb.argv(
            _prep(),
            "n",
            ["true"],
            rw=[],
            ro=[],
            socket_dir=None,
            env={},
            labels={},
            network="egress",
        )
    assert e.value.code == "sandbox_setup_failed"


def test_a_yocto_sandbox_runs_as_the_workers_own_user_on_podman_only(tmp_path):
    import pytest

    from hillab.service.workers.sandbox import SandboxError

    sb = Sandbox("podman", SandboxConfig(), tmp_path)
    argv = sb.argv(
        _prep(),
        "n",
        ["kas", "build"],
        rw=[],
        ro=[],
        socket_dir=None,
        env={},
        labels={},
        as_user=True,
    )
    assert argv[argv.index("--userns") + 1] == "keep-id"
    assert argv[argv.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    assert "--cap-drop" in argv and "--cap-add" not in argv  # nothing to switch users with
    docker = Sandbox("docker", SandboxConfig(), tmp_path)
    prep = Prepared(
        "sha256:abc", "img", SimpleNamespace(cli="/usr/bin/docker", name="docker", maps_user=False)
    )
    with pytest.raises(SandboxError) as e:
        docker.argv(
            prep, "n", ["kas"], rw=[], ro=[], socket_dir=None, env={}, labels={}, as_user=True
        )
    assert e.value.code == "sandbox_unsupported"


def test_an_untrusted_yocto_build_on_a_worker_runs_in_its_sandbox(tmp_path, monkeypatch):
    """A worker's Yocto builds take their own path: an untrusted one still gets the sandbox
    (and its mirrors), never this worker's own engine."""
    from hillab.home import Home
    from hillab.remote.sources import pack
    from hillab.service.workers.jobs import AgentJob, AgentJobs, JobError
    from tests.helpers.sandbox import FakeSandbox

    proj = tmp_path / "proj"
    (proj / "kas").mkdir(parents=True)
    (proj / "kas" / "img.yml").write_text("header: {version: 14}\n")
    (proj / "hillab.yaml").write_text(
        'schema_version: "1"\nname: y\nbuilds:\n'
        "  - {id: image, system: yocto, kas: kas/img.yml, machine: qemuarm64}\n"
    )
    blob, digest = pack(proj)
    tarball = tmp_path / "src.tar"
    tarball.write_bytes(blob)
    home = Home.resolve(tmp_path / "home").ensure()
    seen: list = []

    def fake_run_build(ctx, build, target):
        seen.append(ctx)
        return TestRecord(
            test_id="y/build:image",
            job_id="j",
            attempt=1,
            run_id="r",
            status="passed",
            started_at="2026-12-13T00:00:00Z",
        )

    monkeypatch.setattr("hillab.build.runner.run_build", fake_run_build)
    body = {
        "kind": "build",
        "build_id": "image",
        "target": "qemuarm64",
        "run_id": "r_1",
        "job_id": "j_1",
        "source": digest,
        "plan": "hillab.yaml",
    }
    sb = FakeSandbox(tmp_path / "sbhome")
    sb.cfg = sb.cfg.model_copy(update={"yocto_mirrors": "/srv/hillab/yocto-trusted"})
    jobs = AgentJobs(home, ["yocto"], lambda d: tarball, sandbox=sb, untrusted_only=True)
    jobs._build(AgentJob("a", "build", {**body, "trusted": False}))
    (ctx,) = seen
    assert ctx.sandbox is not None and ctx.yocto_mirrors == Path("/srv/hillab/yocto-trusted")
    # without a sandbox an untrusted Yocto build is refused, not run as the worker
    bare = AgentJobs(home, ["yocto"], lambda d: tarball)
    import pytest

    with pytest.raises(JobError):
        bare._build(AgentJob("b", "build", {**body, "trusted": False}))
    # a trusted one on a plain agent: as before, no sandbox
    bare._build(AgentJob("c", "build", {**body, "trusted": True}))
    assert seen[-1].sandbox is None


def test_own_wheel_written_by_several_sandboxes_at_once(tmp_path):
    """Two sandboxes starting at once on a worker both write the wheel: each to a temporary
    file of its own, so neither moves the other's away (the fork-PR kit's CI run found it)."""
    import threading
    import zipfile

    from hillab.service.workers.sandbox import own_wheel

    errors: list[BaseException] = []
    outs: list[Path] = []

    def write() -> None:
        try:
            outs.append(own_wheel(tmp_path))
        except BaseException as e:  # reported below
            errors.append(e)

    threads = [threading.Thread(target=write) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    assert len(set(outs)) == 1
    with zipfile.ZipFile(outs[0]) as z:
        assert z.testzip() is None
    assert [p.name for p in tmp_path.iterdir()] == [outs[0].name]  # no temporary left
