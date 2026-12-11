"""Yocto builds through kas (decision 0011, D37).

A Yocto build differs from a Zephyr or ESP-IDF one in scale, so where it keeps things matters:

* **The build directory persists.** ``<work>/yocto/<key>`` holds kas's layer checkouts and
  bitbake's build directory (``build/``, with ``TMPDIR``), stable for a (plan, build, machine)
  and locked while a build uses it (another build of it waits). bitbake reuses it: a rebuild
  after a small change takes minutes, not hours. It isn't moved to the retained build dirs.
* **Downloads and sstate are per machine**, shared by every Yocto build here:
  ``<home>/cache/yocto/{downloads,sstate}`` (kas passes ``DL_DIR`` and ``SSTATE_DIR`` on).
* **This machine's limits** (``config.yaml``'s ``builds:``) go into ``build/conf/site.conf``,
  which bitbake reads and kas never writes; the project's kas file stays the project's.
* **Artifacts** come from ``tmp/deploy/images/<machine>/``, by their stable names (the
  symlinks bitbake makes to each timestamped file).
* **An interrupted build** (its container killed, the machine rebooted) leaves half-written
  objects that ``make`` takes as up to date on the next run (measured: binutils and GCC failed
  to link). A marker records the build in progress; the next build of that directory first runs
  ``bitbake -c clean`` for the recipes whose tasks the log shows started but not finished.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from jigworks.build.provenance import ToolchainCheck
    from jigworks.placement import Requirement
    from jigworks.plan.models import Build

MARKER = ".jigworks-building"  # in the work dir while a build runs; its log's path inside
LAST_LOG = "last-build.log"  # a copy of the last build's log, for the next run to read
# Exit codes of a build killed from outside: SIGINT (kas's "execution cancelled"), SIGKILL
# (the engine's stop, after its grace period; the OOM killer), SIGTERM.
INTERRUPTED = (130, 137, 143)


def work_dir(work: Path, plan_root: Path, build_id: str, target: str) -> Path:
    key = hashlib.sha256(f"{plan_root.resolve()}\0{build_id}\0{target}".encode()).hexdigest()
    return work / "yocto" / key[:16]


def caches(home_root: Path) -> tuple[Path, Path]:
    """(downloads, sstate): shared by every Yocto build on this machine."""
    root = home_root / "cache" / "yocto"
    return root / "downloads", root / "sstate"


@contextmanager
def locked(d: Path) -> Iterator[Path]:
    """The work dir, held for one build at a time (a second build of it waits: another
    directory would mean another first build, hours and tens of GB)."""
    d.mkdir(parents=True, exist_ok=True)
    with (d.parent / f"{d.name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield d


def write_site_conf(build_dir: Path, cpus: float | None) -> None:
    """This machine's share for bitbake: threads and make jobs from ``builds.cpus``."""
    conf = build_dir / "conf"
    conf.mkdir(parents=True, exist_ok=True)
    lines = ["# Written by Jigworks for each build: this machine's limits (config.yaml builds:)."]
    if cpus:
        n = max(1, int(cpus))
        lines += [f'BB_NUMBER_THREADS = "{n}"', f'PARALLEL_MAKE = "-j {n}"']
    (conf / "site.conf").write_text("\n".join(lines) + "\n")


_STARTED = re.compile(r"NOTE: recipe (\S+): task (\w+): Started")
_ENDED = re.compile(r"NOTE: recipe (\S+): task (\w+): (?:Succeeded|Failed)")
# NOTE: Running task 3978 of 4672 (virtual:native:/work/.../binutils_2.46.bb:do_compile)
_RUNNING = re.compile(r"NOTE: Running (?:setscene )?task \d+ of \d+ \(([^)]+):(\w+)\)")


def _pn(fn: str) -> str:
    """A recipe's name from a ``Running task`` file reference: ``virtual:native:/x/gcc_15.bb``
    is ``gcc-native``; ``virtual:nativesdk:`` gives ``nativesdk-gcc``; ``mc:...`` is ignored."""
    parts = fn.split(":")
    path = parts[-1]
    stem = Path(path).name.removesuffix(".bb").split("_")[0]
    if "native" in parts[:-1]:
        return f"{stem}-native"
    if "nativesdk" in parts[:-1]:
        return f"nativesdk-{stem}"
    return stem


def lock_commits(lock_text: str) -> dict[str, str]:
    """Each repo's commit in ``kas dump --lock`` output (``overrides: repos: <name>: commit:``)."""
    from ruamel.yaml import YAML

    try:
        doc = YAML(typ="safe").load(lock_text)
    except Exception:
        return {}
    repos = ((doc or {}).get("overrides") or {}).get("repos") or {}
    return {
        str(name): str(r["commit"])
        for name, r in repos.items()
        if isinstance(r, dict) and r.get("commit")
    }


def unfinished_recipes(log_text: str) -> list[str]:
    """The recipes with a task that started and never ended: what a killed build may have left
    half-written."""
    started: dict[tuple[str, str], None] = {}
    for m in _STARTED.finditer(log_text):
        started[(m.group(1), m.group(2))] = None
    for m in _ENDED.finditer(log_text):
        started.pop((m.group(1), m.group(2)), None)
    names = {_pn(m.group(1)) for m in _RUNNING.finditer(log_text)}
    out: set[str] = set()
    for pnpvpr, _task in started:
        # "binutils-native-2.46.1-r0": the longest recipe name it starts with
        match = max((n for n in names if pnpvpr.startswith(f"{n}-")), key=len, default=None)
        if match:
            out.add(match)
    return sorted(out)


def collect(deploy: Path, patterns: list[str]) -> dict[str, Path]:
    """The files in ``deploy`` matching ``patterns``, by their stable names: a timestamped file
    that a symlink points to is stored once, under the symlink's name."""
    if not deploy.is_dir():
        return {}
    targets = {(deploy / os.readlink(p)).resolve() for p in deploy.iterdir() if p.is_symlink()}
    files: dict[str, Path] = {}
    for pattern in patterns:
        for p in sorted(deploy.glob(pattern)):
            if not p.is_file():
                continue
            if not p.is_symlink() and p.resolve() in targets:
                continue
            files[p.name] = p
    return files


class Yocto:
    name = "yocto"
    runner = "kas"
    tool_name = "kas"
    persistent = True
    # relative to tmp/deploy/images/<machine>/ (decision 0011): the disk image or rootfs, the
    # kernel and device trees, the image manifest, the SBOM, and what QEMU and oeqa need
    default_artifacts: tuple[str, ...] = (
        "*.rootfs.wic*",
        "*.rootfs.ext4*",
        "*.rootfs.manifest",
        "*.rootfs.spdx.json",
        "*.rootfs.qemuboot.conf",
        "*.rootfs.testdata.json",
        "Image",
        "zImage",
        "bzImage",
        "*.dtb",
    )

    def command(
        self,
        build: Build,
        target: str,
        build_dir: Path,
        source: Path,
        plan_root: Path | None = None,
        workspace: Path | None = None,
    ) -> list[str]:
        root = plan_root or source
        files = [str((root / f).resolve()) for f in (build.kas or "").split(":") if f]
        return ["kas", "build", ":".join(files)]

    def kas_env(self, build: Build, target: str, work: Path, home_root: Path) -> dict[str, str]:
        downloads, sstate = caches(home_root)
        env = {
            "KAS_WORK_DIR": str(work),
            "KAS_BUILD_DIR": str(work / "build"),
            "DL_DIR": str(downloads),
            "SSTATE_DIR": str(sstate),
            "KAS_MACHINE": target,
        }
        if build.image:
            env["KAS_TARGET"] = build.image
        return env

    def deploy_dir(self, work: Path, target: str) -> Path:
        return work / "build" / "tmp" / "deploy" / "images" / target

    def extra_files(self, build_dir: Path, source: Path) -> dict[str, Path]:
        return {}

    def cwd(self, plan_root: Path, source: Path) -> Path:
        return plan_root

    def environment(self, env: dict[str, str]) -> dict[str, str]:
        return env

    def sizes(
        self, log_text: str, build_dir: Path, files: dict[str, Path]
    ) -> tuple[int | None, int | None, str]:
        return None, None, "none"

    def tool_versions(self) -> dict[str, str]:
        return {}

    def toolchain_names(self) -> tuple[str, ...]:
        return ()

    def check_toolchain(self, name: str, want: str, versions: dict[str, str]) -> ToolchainCheck:
        from jigworks.build.provenance import ToolchainCheck

        spec = f"{name}@{want}"
        return ToolchainCheck(False, f"a yocto build has no toolchain pin ({spec})", spec)

    def requirements(self, target: str | None, in_container: bool) -> list[Requirement]:
        from jigworks.placement import Requirement

        reqs = [Requirement("os", "linux", "a Yocto build", why="bitbake runs on Linux")]
        if not in_container:
            reqs.append(Requirement("tool", "kas", "a Yocto build", hint="pip install kas"))
        return reqs

    def preflight(self, plan_root: Path) -> str | None:
        return None
