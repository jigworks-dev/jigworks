"""Run one build job and write its build record."""

from __future__ import annotations

import glob
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from jigworks.build import size
from jigworks.build.artifacts import ArtifactStore
from jigworks.plan.models import Build, Plan
from jigworks.records.models import (
    DiagnosisRecord,
    MeasurementRecord,
    PhaseRecord,
    TestRecord,
)
from jigworks.util.timefmt import iso
from jigworks.util.tools import tool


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


def build_command(build: Build, target: str, build_dir: Path, source: Path) -> list[str] | str:
    """``west build`` for the target, or the plan's ``build.command`` (run through the shell)."""
    if build.command is not None:
        return build.command
    argv = [tool("west"), "build", "-b", target, "-d", str(build_dir), "--pristine", "auto"]
    for s in build.snippets:
        argv += ["-S", s]
    argv.append(str(source))
    if build.extra_args:
        argv += ["--", *build.extra_args]
    return argv


def _collect_artifacts(build: Build, build_dir: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for pattern in build.artifacts:
        for match in sorted(glob.glob(str(build_dir / pattern), recursive=True)):
            p = Path(match)
            if p.is_file():
                files[str(p.relative_to(build_dir))] = p
    # Keep what flashing and QEMU need beyond the binaries (decision D5).
    for extra in ("zephyr/runners.yaml", "zephyr/.config"):
        p = build_dir / extra
        if p.exists():
            files.setdefault(extra, p)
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
    tmp_dir = ctx.work / "builds" / f"tmp-{ctx.job_id}-{ctx.attempt}"
    shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True)
    source = (ctx.plan_root / build.source).resolve()

    cmd = build_command(build, target, tmp_dir, source)
    env = {
        **(os.environ if ctx.base_env is None else ctx.base_env),
        **ctx.plan.defaults.env,
        "JIGWORKS_TARGET": target,
        "JIGWORKS_BUILD_DIR": str(tmp_dir),
        "JIGWORKS_SOURCE": str(source),
        "JIGWORKS_BUILD_ID": build.id,
    }
    if build.command is None:
        west_env_defaults(env)
    record = TestRecord(
        kind="build",
        test_id=f"{ctx.plan.name}/build:{build.id}",
        job_id=ctx.job_id,
        attempt=ctx.attempt,
        run_id=ctx.run_id,
        target=target,
        runner="command" if build.command is not None else "west",
        status="passed",
        started_at=started,
        environment=dict(ctx.environment),
        attachments=["attachments/build.log"],
    )
    phase = PhaseRecord(name="build", started_at=started)
    record.phases.append(phase)

    cwd = ctx.plan_root
    if build.command is None:
        from jigworks.build.provenance import west_workspace

        cwd = west_workspace(ctx.plan_root) or ctx.plan_root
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
    elapsed = time.monotonic() - t0
    log_text = log_path.read_text(errors="replace")

    if rc != 0:
        if rc is None:
            msg = f"build timed out after {ctx.timeout_s:.0f}s"
            diag = DiagnosisRecord(code="build_timeout", kind="code", message=msg, phase="build")
        elif rc == 127:
            msg = "build command not found (is west on PATH?)"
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

    files = _collect_artifacts(build, tmp_dir)
    elf = next((p for rel, p in files.items() if rel.endswith(".elf")), None)
    rom, ram, source_kind = size.measure(log_text, elf)
    meta: dict[str, object] = {"build": build.id, "target": target, "size_source": source_kind}
    if target.startswith("qemu") or (tmp_dir / "qemu-command.json").exists():
        from jigworks.station.providers.qemu import capture_qemu_command

        qemu_cmd = capture_qemu_command(tmp_dir)
        if qemu_cmd:
            meta["qemu_command"] = qemu_cmd
    if not files:
        msg = f"build produced none of the declared artifacts {build.artifacts}"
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


_ERROR_RX = re.compile(
    r"(error|fatal|unknown command|not found|No such file|FAILED)", re.IGNORECASE
)


def _error_line(log_text: str) -> str | None:
    """The most telling line of a failed build's log (the last one that looks like an error)."""
    lines = [ln.strip() for ln in log_text.splitlines() if ln.strip() and not ln.startswith("$ ")]
    for ln in reversed(lines):
        if _ERROR_RX.search(ln) and not ln.lower().startswith("usage:"):
            return ln[:200]
    return lines[-1][:200] if lines else None


def west_env_defaults(env: dict[str, str]) -> dict[str, str]:
    """Zephyr's own default, spelled out: with CMake 4 (Homebrew's, on macOS) Zephyr 4.2's SDK
    lookup fails when ``ZEPHYR_TOOLCHAIN_VARIANT`` is unset ("if given arguments ... Unknown
    arguments specified" in FindZephyr-sdk.cmake)."""
    env.setdefault("ZEPHYR_TOOLCHAIN_VARIANT", "zephyr")
    return env
