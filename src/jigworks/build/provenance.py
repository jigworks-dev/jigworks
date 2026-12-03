"""Provenance: commit, west manifest lock, toolchain and tool versions; the toolchain check.

The POC verifies that the installed toolchain matches the plan's ``toolchain`` and fails the run
if it doesn't. It does not install toolchains.
"""

from __future__ import annotations

import contextlib
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from jigworks.records.models import Provenance
from jigworks.util.tools import tool


def _run(argv: list[str], cwd: Path | None = None, timeout: float = 30) -> str | None:
    if shutil.which(argv[0]) is None and not Path(argv[0]).is_file():
        return None
    try:
        out = subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip()


def _first_version(text: str | None) -> str | None:
    if not text:
        return None
    m = re.search(r"\d+\.\d+(?:\.\d+)?(?:[-.\w]*)?", text)
    return m.group(0) if m else text.splitlines()[0]


def git_info(repo: Path) -> tuple[str | None, str | None, bool]:
    commit = _run(["git", "rev-parse", "HEAD"], cwd=repo)
    ref = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo)
    status = _run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=repo)
    return commit, ref, bool(status)


def find_zephyr_sdk() -> tuple[str | None, Path | None]:
    """(version, install dir) of the Zephyr SDK, if one can be found."""
    candidates: list[Path] = []
    env = os.environ.get("ZEPHYR_SDK_INSTALL_DIR")
    if env:
        candidates.append(Path(env))
    for base in (Path.home(), Path("/opt"), Path("/usr/local")):
        if base.exists():
            candidates.extend(sorted(base.glob("zephyr-sdk-*"), reverse=True))
    # CMake user package registry entries written by the SDK's setup.sh
    reg = Path.home() / ".cmake" / "packages" / "Zephyr-sdk"
    if reg.exists():
        for entry in reg.iterdir():
            with contextlib.suppress(OSError):
                candidates.append(Path(entry.read_text().strip()).parent.parent)
    for c in candidates:
        vf = c / "sdk_version"
        if vf.exists():
            return vf.read_text().strip(), c
    return None, None


def tool_versions() -> dict[str, str]:
    versions: dict[str, str] = {}
    for name, argv in {
        "west": [tool("west"), "--version"],
        "cmake": ["cmake", "--version"],
        "ninja": ["ninja", "--version"],
        "dtc": ["dtc", "--version"],
        "git": ["git", "--version"],
    }.items():
        v = _first_version(_run(argv))
        if v:
            versions[name] = v
    sdk, _ = find_zephyr_sdk()
    if sdk:
        versions["zephyr-sdk"] = sdk
    return versions


def west_workspace(start: Path) -> Path | None:
    """The west workspace to run west in: the one containing ``start``, else ``$ZEPHYR_BASE``'s.

    ``west build`` and ``west twister`` are workspace extension commands, so they fail when run
    from an app checked out outside the workspace.
    """
    bases = [start]
    if os.environ.get("ZEPHYR_BASE"):
        bases.append(Path(os.environ["ZEPHYR_BASE"]))
    for base in bases:
        if not base.exists():
            continue
        out = _run([tool("west"), "topdir"], cwd=base, timeout=30)
        if out:
            return Path(out.strip())
    return None


NO_WORKSPACE_HELP = (
    "west can't find a Zephyr workspace from {root}, so `west build` won't work. Either check "
    "the app out inside your west workspace, or point west at it: "
    "export ZEPHYR_BASE=<your workspace>/zephyr (e.g. ~/zephyrproject/zephyr)"
)


def west_lock(workspace: Path) -> str | None:
    """``west manifest --freeze`` output, or None when not in a west workspace."""
    return _run([tool("west"), "manifest", "--freeze"], cwd=workspace, timeout=120)


@dataclass
class ToolchainCheck:
    ok: bool
    message: str
    pinned: str | None = None
    found: str | None = None


def check_toolchain(spec: str | None, versions: dict[str, str]) -> ToolchainCheck:
    """Compare the plan's ``toolchain`` with what's installed."""
    if not spec:
        return ToolchainCheck(True, "no toolchain pinned")
    if "@sha256:" in spec:
        return ToolchainCheck(
            True,
            f"container toolchain {spec} recorded; container builds are not executed yet",
            pinned=spec,
        )
    name, _, want = spec.partition("@")
    if name == "zephyr-sdk":
        found = versions.get("zephyr-sdk")
        if found is None:
            return ToolchainCheck(
                False, f"toolchain {spec} required but no Zephyr SDK was found", spec
            )
        if found != want:
            return ToolchainCheck(
                False, f"toolchain {spec} required but zephyr-sdk {found} is installed", spec, found
            )
        return ToolchainCheck(True, f"zephyr-sdk {found}", spec, found)
    if name in versions:
        found = versions[name]
        return ToolchainCheck(found == want, f"{name} {found} (want {want})", spec, found)
    return ToolchainCheck(
        False, f"unknown toolchain {spec!r}; use zephyr-sdk@X.Y.Z or image@sha256:...", spec
    )


def collect(repo: Path, toolchain: str | None, manifest: str | None) -> Provenance:
    commit, ref, dirty = git_info(repo)
    versions = tool_versions()
    ws = west_workspace(repo)
    lock = west_lock(ws) if ws is not None else None
    return Provenance(
        commit=commit,
        ref=ref,
        dirty=dirty,
        west_lock=lock,
        toolchain=toolchain,
        tools=versions,
        builder=f"{socket.gethostname()} ({platform.system()} {platform.machine()})",
        python=sys.version.split()[0],
    )
