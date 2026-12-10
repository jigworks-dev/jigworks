"""Run one build job and write its build record."""

from __future__ import annotations

import fcntl
import glob
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from jigworks.build import size
from jigworks.build.artifacts import ArtifactStore
from jigworks.build.systems import system_for, zephyr_path_maps
from jigworks.plan.models import Build, ContainerRuntime, Plan
from jigworks.records.models import (
    DiagnosisRecord,
    MeasurementRecord,
    PhaseRecord,
    TestRecord,
)
from jigworks.util.timefmt import iso


@dataclass
class BuildContext:
    plan: Plan
    plan_root: Path
    store: ArtifactStore
    work: Path  # home/work
    run_id: str
    job_id: str
    attempt: int
    attempt_dir: Path
    environment: dict[str, str]
    timeout_s: float
    base_env: dict[str, str] | None = None  # util/env.run_env; None: this process's environment
    runtime: ContainerRuntime | None = None  # None: on the host (decision 0008)
    workspace: Path | None = None  # Zephyr: the chosen environment's west workspace (0010)


def build_command(
    build: Build,
    target: str,
    build_dir: Path,
    source: Path,
    plan_root: Path | None = None,
    workspace: Path | None = None,
) -> list[str] | str:
    """The build system's command for the target, or the plan's ``build.command`` (run through
    the shell)."""
    if build.command is not None:
        return build.command
    return system_for(build).command(
        build, target, build_dir, source, plan_root=plan_root, workspace=workspace
    )


def artifact_patterns(build: Build) -> list[str]:
    return (
        list(build.artifacts)
        if build.artifacts is not None
        else [*system_for(build).default_artifacts]
    )


def _collect_artifacts(build: Build, build_dir: Path, source: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for pattern in artifact_patterns(build):
        for match in sorted(glob.glob(str(build_dir / pattern), recursive=True)):
            p = Path(match)
            if p.is_file():
                files[str(p.relative_to(build_dir))] = p
    if build.command is None:
        for name, p in system_for(build).extra_files(build_dir, source).items():
            files.setdefault(name, p)
    return files


def _measurement(name: str, value: float | int | None, unit: str) -> MeasurementRecord:
    return MeasurementRecord(
        name=name,
        value=value,
        unit=unit,
        display_unit=unit,
        outcome="pass" if value is not None else "unset",
    )


def retained_build_dir(work: Path, artifact: str) -> Path:
    return work / "builds" / artifact.removeprefix("sha256:")[:16]


def prune_build_dirs(work: Path, keep: int) -> None:
    root = work / "builds"
    if not root.exists():
        return
    dirs = sorted(
        (d for d in root.iterdir() if d.is_dir() and not d.name.startswith("tmp-")),
        key=lambda d: d.stat().st_mtime,
        reverse=True,
    )
    for d in dirs[keep:]:
        shutil.rmtree(d, ignore_errors=True)


def run_build(ctx: BuildContext, build: Build, target: str) -> TestRecord:
    started = iso()
    t0 = time.monotonic()
    attachments_dir = ctx.attempt_dir / "attachments"
    attachments_dir.mkdir(parents=True, exist_ok=True)
    log_path = attachments_dir / "build.log"
    source = (ctx.plan_root / build.source).resolve()
    with _build_dir(ctx, build, target, source) as tmp_dir:
        return _run_build(ctx, build, target, source, tmp_dir, started, t0, log_path)


@contextmanager
def _build_dir(ctx: BuildContext, build: Build, target: str, source: Path) -> Iterator[Path]:
    """Where the build runs. Compilers write the build directory's path into the binary (debug
    info, generated include paths), so the same source built in a new directory each time gives
    a different artifact, and a seeded simulation could never replay. The directory is stable
    for a (plan, build, target), locked while in use; when another job holds it, the job's own."""
    root = ctx.work / "builds"
    root.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(f"{ctx.plan_root.resolve()}\0{build.id}\0{target}".encode()).hexdigest()
    lock = (root / f"tmp-{key[:16]}.lock").open("a")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            tmp_dir = root / f"tmp-{key[:16]}"
        except BlockingIOError:
            lock.close()
            lock = None
            tmp_dir = root / f"tmp-{ctx.job_id}-{ctx.attempt}"
        shutil.rmtree(tmp_dir, ignore_errors=True)
        tmp_dir.mkdir(parents=True)
        try:
            yield tmp_dir
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)  # gone already when it was kept
    finally:
        if lock is not None:
            lock.close()


def _run_build(
    ctx: BuildContext,
    build: Build,
    target: str,
    source: Path,
    tmp_dir: Path,
    started: str,
    t0: float,
    log_path: Path,
) -> TestRecord:

    cmd: list[str] | str = build_command(
        build, target, tmp_dir, source, ctx.plan_root, ctx.workspace
    )
    base = dict(os.environ if ctx.base_env is None else ctx.base_env)
    if isinstance(cmd, list) and base.get("JIGWORKS_WEST") and Path(cmd[0]).name == "west":
        cmd = [base["JIGWORKS_WEST"], *cmd[1:]]  # a built environment's own west (decision 0010)
    own = {
        **ctx.plan.defaults.env,
        "JIGWORKS_TARGET": target,
        "JIGWORKS_BUILD_DIR": str(tmp_dir),
        "JIGWORKS_SOURCE": str(source),
        "JIGWORKS_BUILD_ID": build.id,
    }
    system = system_for(build)
    if build.command is None:
        # what the build system adds, on top of what's already set
        added = system.environment(dict(base) | own)
        own |= {k: v for k, v in added.items() if base.get(k) != v or k in own}
        if system.name == "zephyr":
            # the path maps of its command, for what EXTRA_CFLAGS doesn't reach: native_sim's
            # runner, built by its own Makefile, which takes this from the environment
            maps = zephyr_path_maps(tmp_dir, source, ctx.plan_root, ctx.workspace)
            own["NSI_BUILD_C_OPTIONS"] = " ".join(
                [base.get("NSI_BUILD_C_OPTIONS", "")]
                + [f"-ffile-prefix-map={p}={to}" for p, to in maps.items()]
            ).strip()
    env = base | own
    record = TestRecord(
        kind="build",
        test_id=f"{ctx.plan.name}/build:{build.id}",
        job_id=ctx.job_id,
        attempt=ctx.attempt,
        run_id=ctx.run_id,
        target=target,
        runner="command" if build.command is not None else system.runner,
        status="passed",
        started_at=started,
        environment=dict(ctx.environment),
        attachments=["attachments/build.log"],
    )
    phase = PhaseRecord(name="build", started_at=started)
    record.phases.append(phase)

    cwd = ctx.plan_root if build.command is not None else system.cwd(ctx.plan_root, source)
    if build.command is None and system.name == "zephyr" and ctx.workspace is not None:
        cwd = ctx.workspace  # west runs in the chosen environment's workspace
    container = None
    if ctx.runtime is not None:
        from jigworks.station.container import ContainerEngine, RuntimeUnavailable, owner_labels

        try:
            engine = ContainerEngine(ctx.runtime)
        except RuntimeUnavailable as e:
            return _broken(record, phase, str(e), "runtime_unavailable", t0)
        container = f"jw-build-{ctx.job_id}-{ctx.attempt}".lower()
        record.environment["runtime"] = ctx.runtime.image
        requirements = _workspace_requirements(build, base, cwd)
        if requirements is not None:
            # the workspace's Python packages (decision 0008): the consumer adds them
            try:
                record.environment["runtime.image"] = engine.with_requirements(requirements)
            except RuntimeUnavailable as e:
                return _broken(record, phase, str(e), "runtime_unavailable", t0)
        # inside: only the build's own variables (the host's PATH or HOME mean nothing there);
        # the tool by name, as the image has it; the paths it touches mounted where they are
        inner = dict(own)
        if base.get("ZEPHYR_BASE"):
            inner["ZEPHYR_BASE"] = base["ZEPHYR_BASE"]
        argv = ["sh", "-c", cmd] if isinstance(cmd, str) else [Path(cmd[0]).name, *cmd[1:]]
        mounts = {ctx.plan_root, source, tmp_dir, cwd}
        if is_bsim_target(target):
            # BabbleSim, built in the runtime from the workspace's sources (decision 0008)
            components = bsim_components(base, cwd)
            if components is None:
                return _broken(record, phase, NO_BSIM_SOURCES, "runtime_unavailable", t0)
            try:
                out = engine.babblesim(components, bsim_runtime_root(components, ctx.work))
            except RuntimeUnavailable as e:
                return _broken(record, phase, str(e), "runtime_unavailable", t0)
            inner["BSIM_OUT_PATH"] = str(out)
            inner["BSIM_COMPONENTS_PATH"] = str(components)
            mounts.add(out)
            record.environment["runtime.bsim"] = out.name
        if inner.get("ZEPHYR_BASE"):
            mounts.add(Path(inner["ZEPHYR_BASE"]).parent)  # the west workspace
        cmd = engine.run_argv(
            argv,
            cwd=cwd,
            env=inner,
            mounts=mounts,
            labels={**owner_labels(), "job": ctx.job_id},
            name=container,
        )
        env = base | inner  # the client passes them on (-e NAME)
    shell = isinstance(cmd, str)
    printable = cmd if shell else shlex.join(cmd)
    with log_path.open("w") as log:
        log.write(f"$ {printable}\n")
        log.flush()
        try:
            proc = subprocess.run(
                cmd,
                shell=shell,
                cwd=cwd,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=ctx.timeout_s,
                check=False,
            )
            rc: int | None = proc.returncode
        except subprocess.TimeoutExpired:
            rc = None
        except FileNotFoundError as e:
            log.write(f"\n{e}\n")
            rc = 127
        finally:
            if container is not None:
                # a client killed by the timeout leaves its container running
                engine.remove(container)  # pyright: ignore[reportPossiblyUnboundVariable]
    elapsed = time.monotonic() - t0
    log_text = log_path.read_text(errors="replace")

    if rc != 0:
        if rc is None:
            msg = f"build timed out after {ctx.timeout_s:.0f}s"
            diag = DiagnosisRecord(code="build_timeout", kind="code", message=msg, phase="build")
        elif rc == 127:
            msg = (
                "build command not found"
                if build.command is not None
                else f"build command not found (is {system.tool_name} on PATH?)"
            )
            diag = DiagnosisRecord(
                code="build_tool_missing", kind="test", message=msg, phase="build"
            )
        else:
            msg = f"build failed with exit code {rc}"
            reason = _error_line(log_text)
            if reason:
                msg += f": {reason}"
            diag = DiagnosisRecord(code="build_failed", kind="code", message=msg, phase="build")
        record.status = "broken" if diag.kind == "test" else "failed"
        record.message = msg
        record.diagnoses.append(diag)
        phase.result = "fail"
        phase.message = msg
        phase.duration_ms = int(elapsed * 1000)
        phase.measurements.append(_measurement("build_time", elapsed, "s"))
        record.duration_ms = phase.duration_ms
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return record

    files = _collect_artifacts(build, tmp_dir, source)
    if build.command is None:
        rom, ram, source_kind = system.sizes(log_text, tmp_dir, files)
    else:
        elf = next((p for rel, p in files.items() if rel.endswith(".elf")), None)
        rom, ram, source_kind = size.measure(log_text, elf)
    meta: dict[str, object] = {"build": build.id, "target": target, "size_source": source_kind}
    if target.startswith("qemu") or (tmp_dir / "qemu-command.json").exists():
        from jigworks.station.providers.qemu import capture_qemu_command

        qemu_cmd = capture_qemu_command(tmp_dir)
        if qemu_cmd:
            meta["qemu_command"] = qemu_cmd
    if not files:
        msg = f"build produced none of the declared artifacts {artifact_patterns(build)}"
        record.status = "broken"
        record.message = msg
        record.diagnoses.append(
            DiagnosisRecord(code="no_artifacts", kind="test", message=msg, phase="build")
        )
        phase.result = "fail"
        phase.message = msg
    else:
        artifact, manifest = ctx.store.put_build(files, meta)
        record.artifact = artifact
        record.artifacts = manifest
        keep = retained_build_dir(ctx.work, artifact)
        if keep.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
            os.utime(keep)
        else:
            tmp_dir.rename(keep)
        record.environment["build_dir"] = str(keep)
    phase.measurements += [
        _measurement("rom_bytes", rom, "B"),
        _measurement("ram_bytes", ram, "B"),
        _measurement("build_time", round(elapsed, 3), "s"),
    ]
    phase.duration_ms = int(elapsed * 1000)
    record.duration_ms = phase.duration_ms
    return record


NO_BSIM_SOURCES = (
    "a *_bsim build in a container runtime builds BabbleSim from the west workspace's sources "
    "(tools/bsim/components), and this workspace has none: add the babblesim group "
    "(west config manifest.group-filter -- +babblesim; west update), or set BSIM_COMPONENTS_PATH"
)


def is_bsim_target(target: str) -> bool:
    """A BabbleSim board (``nrf52_bsim``, ``nrf5340bsim/nrf5340/cpunet``...)."""
    return "bsim" in target.split("/")[0]


def bsim_runtime_root(components: Path, work: Path) -> Path:
    """Where BabbleSim built in a runtime goes (decision 0010): under the environment when
    Jigworks built it, so it's pruned with it; else (a workspace that isn't Jigworks's to write
    to) ``<work>/bsim``. Keyed inside by image and sources (``ContainerEngine.babblesim``)."""
    from jigworks.build.instances import MARKER

    ws = components.resolve().parents[2]  # <ws>/tools/bsim/components
    if (ws / MARKER).is_file():
        return ws / ".jigworks" / "bsim"
    return work / "bsim"


def bsim_components(env: Mapping[str, str], cwd: Path) -> Path | None:
    """BabbleSim's sources: ``$BSIM_COMPONENTS_PATH``, else the west workspace's."""
    if env.get("BSIM_COMPONENTS_PATH"):
        p = Path(env["BSIM_COMPONENTS_PATH"])
        return p if (p / "common" / "Makefile").is_file() else None
    roots = [Path(env["ZEPHYR_BASE"]).parent] if env.get("ZEPHYR_BASE") else []
    from jigworks.build.provenance import west_workspace

    ws = west_workspace(cwd)
    roots += [ws] if ws else []
    for r in roots:
        p = r / "tools" / "bsim" / "components"
        if (p / "common" / "Makefile").is_file():
            return p
    return None


def _workspace_requirements(build: Build, env: dict[str, str], cwd: Path) -> Path | None:
    """The Python requirements a Zephyr build of this workspace needs (None for other build
    systems and ``command:`` builds)."""
    if build.command is not None or build.system != "zephyr":
        return None
    zephyr = Path(env["ZEPHYR_BASE"]) if env.get("ZEPHYR_BASE") else cwd / "zephyr"
    req = zephyr / "scripts" / "requirements-base.txt"
    return req if req.is_file() else None


def _broken(record: TestRecord, phase: PhaseRecord, msg: str, code: str, t0: float) -> TestRecord:
    record.status = "broken"
    record.message = msg
    record.diagnoses.append(DiagnosisRecord(code=code, kind="test", message=msg, phase="build"))
    phase.result = "fail"
    phase.message = msg
    phase.duration_ms = record.duration_ms = int((time.monotonic() - t0) * 1000)
    return record


_ERROR_RX = re.compile(
    r"(error|fatal|unknown command|not found|No such file|FAILED)", re.IGNORECASE
)


_ANSI_RX = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# A compiler's or CMake's own error: the first one is usually the cause, the rest follow from it.
_CAUSE_RX = re.compile(r"(?:^|\s)(?:fatal )?error: |^CMake Error\b|undefined reference to ")


def _error_line(log_text: str) -> str | None:
    """The most telling line of a failed build's log: the first compiler, linker or CMake
    error, else the last line that looks like an error."""
    text = _ANSI_RX.sub("", log_text)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("$ ")]
    for i, ln in enumerate(lines):
        if _CAUSE_RX.search(ln):
            if ln.startswith("CMake Error") and i + 1 < len(lines):
                ln = f"{ln} {lines[i + 1]}"  # the reason is on the next line
            return ln[:200]
    for ln in reversed(lines):
        if _ERROR_RX.search(ln) and not ln.lower().startswith("usage:"):
            return ln[:200]
    return lines[-1][:200] if lines else None
