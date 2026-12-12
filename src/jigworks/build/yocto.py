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
from collections.abc import Iterable, Iterator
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


def work_dir(
    work: Path, plan_root: Path, build_id: str, target: str, source: str | None = None
) -> Path:
    """A build's work dir: one per plan, build and machine. ``source`` names the plan when
    its path doesn't (a build agent unpacks each commit's source somewhere new, so the
    coordinator names it: the repo, or its own host and path)."""
    where = source if source is not None else str(plan_root.resolve())
    key = hashlib.sha256(f"{where}\0{build_id}\0{target}".encode()).hexdigest()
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


# licenses a machine's owner may accept (config.yaml builds.accept_licenses) and how bitbake
# is told; a plan never sets these (decision 0012)
LICENSES = {"fsl-eula": 'ACCEPT_FSL_EULA = "1"'}
_LICENSE_NEEDED = {"fsl-eula": re.compile(r"ACCEPT_FSL_EULA")}


def write_site_conf(build_dir: Path, cpus: float | None, licenses: Iterable[str] = ()) -> None:
    """This machine's share for bitbake: threads and make jobs from ``builds.cpus``, and the
    licenses its owner accepted (``builds.accept_licenses``)."""
    conf = build_dir / "conf"
    conf.mkdir(parents=True, exist_ok=True)
    lines = ["# Written by Jigworks for each build: this machine's limits (config.yaml builds:)."]
    if cpus:
        n = max(1, int(cpus))
        lines += [f'BB_NUMBER_THREADS = "{n}"', f'PARALLEL_MAKE = "-j {n}"']
    for lic in sorted(set(licenses)):
        lines += [f"# accepted by this machine's owner ({lic})", LICENSES[lic]]
    (conf / "site.conf").write_text("\n".join(lines) + "\n")


def license_needed(log_text: str) -> str | None:
    """The license a failed build stopped on, if it was one (bitbake's own error names it)."""
    for line in log_text.splitlines():
        if "ERROR" not in line:
            continue
        for lic, pat in _LICENSE_NEEDED.items():
            if pat.search(line):
                return lic
    return None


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


BUILD_INFO = "jigworks-build.json"  # how kas ran here: what an oeqa test runs it with again


def write_build_info(
    work: Path,
    *,
    kas: str,
    plan_root: Path,
    env: dict[str, str],
    mounts: set[Path],
    cpus: float | None,
    memory: str | None,
) -> None:
    import json

    info = {
        "kas": kas,
        "plan_root": str(plan_root),
        "env": env,
        "mounts": sorted(str(m) for m in mounts),
        "cpus": cpus,
        "memory": memory,
    }
    (work / BUILD_INFO).write_text(json.dumps(info, indent=1) + "\n")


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
        "imx-boot",  # i.MX's boot image (U-Boot, firmware), for boards (decision 0012)
        "*.itb",  # FIT images, e.g. the recovery Linux that writes a board (decision 0012)
        # Yocto's runtime tests exported (TEST_EXPORT_DIR in the deploy dir): oeqa on a board
        "testexport-*/testexport.tar.gz",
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


# ------------------------------------------------------------------ booting in QEMU (step 2)

QEMUBOOT = ".qemuboot.conf"
# runqemu: no display, user-mode networking (no TAP, no root), the rootfs left untouched, and
# the serial console on stdio, which the provider attaches to a PTY (decision 0011, section 5)
RUNQEMU_ARGS = ("nographic", "slirp", "snapshot", "serialstdio")


def qemu_requirements() -> list[Requirement]:
    """What booting a Yocto image in QEMU needs from the machine: the build's QEMU runs on
    Linux, through its runqemu (Python), from a decompressed rootfs."""
    from jigworks.placement import Requirement

    by = "a Yocto image in QEMU"
    return [
        Requirement("os", "linux", by, why="the build's QEMU is a Linux binary"),
        Requirement("tool", "python3", by, why="runqemu"),
        Requirement("tool", "zstd", by, why="the rootfs is zstd-compressed"),
    ]


def runqemu_script(build_dir: Path) -> Path | None:
    """oe-core's ``scripts/runqemu`` among the layers kas checked out in ``build_dir``."""
    for p in sorted(build_dir.glob("*/scripts/runqemu")):
        return p
    return None


def deploy_dir(build_dir: Path, machine: str) -> Path:
    return build_dir / "build" / "tmp" / "deploy" / "images" / machine


def boot_dir(
    files: dict[str, Path], build_dir: Path, machine: str, dest: Path
) -> tuple[list[str], Path]:
    """Lay out an image's stored files in ``dest`` for runqemu, and return its argv and the
    conf. The stored files have no names (the store is content-addressed), so each is linked
    under its own; the rootfs is decompressed (runqemu would follow the link and decompress
    next to the store); the conf's paths, relative to the build's deploy dir, become absolute,
    so QEMU is the build's own (``qemu-helper-native``'s sysroot) and boots exactly these
    files. Raises ``FileNotFoundError`` saying what's missing."""
    import shutil
    import subprocess

    conf_name = next((n for n in files if n.endswith(QEMUBOOT)), None)
    if conf_name is None:
        raise FileNotFoundError(f"the image has no {QEMUBOOT}")
    script = runqemu_script(build_dir)
    if script is None:
        raise FileNotFoundError(
            f"no scripts/runqemu under {build_dir}: QEMU tests run where the image was built"
        )
    deploy = deploy_dir(build_dir, machine)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    conf: dict[str, str] = {}
    lines = []
    for line in files[conf_name].read_text().splitlines():
        key, sep, value = line.partition(" = ")
        if sep and value.startswith("../"):
            value = os.path.normpath(deploy / value)
            line = f"{key} = {value}"
        if sep:
            conf[key] = value
        lines.append(line)
    if "staging_bindir_native" in conf and not Path(conf["staging_bindir_native"]).is_dir():
        raise FileNotFoundError(
            f"the build's QEMU ({conf['staging_bindir_native']}) is gone: rebuild the image here"
        )
    (dest / Path(conf_name).name).write_text("\n".join(lines) + "\n")
    rootfs = None
    for name, src in files.items():
        base = Path(name).name
        if base == Path(conf_name).name:
            continue
        if base.endswith(".zst") and ".rootfs." in base:
            if shutil.which("zstd") is None:
                raise FileNotFoundError("zstd is needed to decompress the rootfs")
            out = dest / base.removesuffix(".zst")
            subprocess.run(["zstd", "-q", "-d", "-f", str(src), "-o", str(out)], check=True)
            out.chmod(0o644)
            rootfs = out
        else:
            (dest / base).symlink_to(src)
            if ".rootfs." in base and base.split(".rootfs.")[-1] in ("ext4", "ext3", "wic"):
                rootfs = dest / base
    argv = ["python3", str(script), str(dest / Path(conf_name).name)]
    if rootfs is not None:
        argv.append(str(rootfs))
    return [*argv, *RUNQEMU_ARGS], dest / Path(conf_name).name
