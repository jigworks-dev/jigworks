"""Where a tool can run (decision 0009): what it needs, what a place has, one matcher.

A **requirement** is on one axis:

- ``os``: ``linux``, ``darwin``, ``windows``;
- ``arch``: ``x86_64``, ``x86`` (32-bit: met by ``x86_64`` too), ``arm64``;
- ``access``: something outside the process (``net_admin``, ``tun``, ``usb``, ``serial``,
  ``probe``, ``gpio``);
- ``tool``: a program on the place's ``PATH``.

Tools declare their requirements next to their use (a provider, a build system, a driver); this
module only matches. A **place** describes itself: the host, probed; a container runtime, from
its engine and image. An ``arch`` requirement can be met by emulation (slower, its timing less
steady); the others can't.
"""

from __future__ import annotations

import functools
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

Axis = Literal["os", "arch", "access", "tool"]

_ARCH_NAMES = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "x64": "x86_64",
    "aarch64": "arm64",
    "arm64": "arm64",
    "armv8": "arm64",
    "i386": "x86",
    "i686": "x86",
    "x86": "x86",
    "386": "x86",
}
# what code each architecture runs natively
_RUNS = {"x86_64": {"x86_64", "x86"}, "arm64": {"arm64"}, "x86": {"x86"}}


def norm_arch(name: str | None) -> str | None:
    """A known architecture's name (``amd64`` -> ``x86_64``), or None."""
    return _ARCH_NAMES.get(name.strip().lower()) if name else None


def norm_os(name: str) -> str:
    name = name.lower()
    return "linux" if name.startswith("linux") else "windows" if name.startswith("win") else name


@dataclass(frozen=True)
class Requirement:
    axis: Axis
    value: str
    by: str  # who needs it, for messages: "bsim", "BabbleSim", "west", "the ip medium"
    why: str = ""  # why, if it isn't obvious
    hint: str = ""  # what would meet it, if not met

    def describe(self) -> str:
        return f"{self.by} needs {_what(self.axis, self.value)}" + (
            f" ({self.why})" if self.why else ""
        )


def _what(axis: str, value: str) -> str:
    if axis == "os":
        return _os_name(value)
    if axis == "arch":
        return _arch_name(value)
    if axis == "access":
        return {"net_admin": "NET_ADMIN", "tun": "/dev/net/tun"}.get(value, f"{value} access")
    return f"{value} on PATH"


def _os_name(v: str) -> str:
    return {"linux": "Linux", "darwin": "macOS", "windows": "Windows"}.get(v, v)


def _arch_name(v: str) -> str:
    return {"x86": "x86 (32-bit; x86-64 runs it)", "x86_64": "x86-64", "arm64": "arm64"}.get(v, v)


@dataclass
class Place:
    """Somewhere a job's processes run."""

    name: str  # "the host", "runtime ghcr.io/...:posix-1.0.1SDK"
    kind: Literal["host", "container"]
    os: str | None  # None: unknown
    arch: str | None  # None: unknown (an image not pulled yet)
    native_arch: str | None = None  # the machine's own, when the place emulates (a container)
    emulates: frozenset[str] = frozenset()  # architectures it runs under emulation
    access: frozenset[str] = frozenset()
    tools: Callable[[str], bool] | None = None  # None: not probed (a container's image)
    engine: str | None = None  # a container's: docker or podman

    def describe(self) -> str:
        bits = f"{self.os or '?'}/{self.arch or '?'}"
        if self.emulated:
            bits += f" emulated on {self.native_arch}"
        return f"{self.name} ({bits})"

    @property
    def emulated(self) -> bool:
        return bool(self.arch and self.native_arch and self.native_arch != self.arch)


@dataclass
class Fit:
    place: Place
    unmet: list[Requirement] = field(default_factory=list)
    emulated: list[Requirement] = field(default_factory=list)  # met only by emulation
    unknown: list[Requirement] = field(default_factory=list)  # the place can't tell yet

    @property
    def ok(self) -> bool:
        return not self.unmet

    @property
    def runs_emulated(self) -> bool:
        """Its processes run under emulation: the place is (an amd64 image on arm64), or a
        requirement is met only by the host's emulator."""
        return self.place.emulated or bool(self.emulated)

    def explain(self) -> str:
        """One line: where, and what's wrong or notable about it."""
        where = ("on " if self.place.kind == "host" else "in ") + self.place.describe()
        if self.unmet:
            return f"can't run {where}: {self.reasons()}"
        out = f"runs {where}"
        if self.runs_emulated:
            out += ": slower under emulation, and its timing less steady"
        return out

    def reasons(self) -> str:
        """The unmet requirements, grouped: on the wrong OS, only that (the rest is moot)."""
        unmet = [r for r in self.unmet if r.axis == "os"] or self.unmet
        groups: dict[tuple[str, str, str, str], list[str]] = {}
        for r in unmet:
            groups.setdefault((r.axis, r.value, r.why, r.hint), []).append(r.by)
        parts = []
        for (axis, value, why, hint), who in groups.items():
            names = list(dict.fromkeys(who))
            subject = " and ".join(names)
            verb = "needs" if len(names) == 1 else "need"
            text = f"{subject} {verb} {_what(axis, value)}" + (f" ({why})" if why else "")
            parts.append(text + (f": {hint}" if hint else ""))
        return "; ".join(parts)


def fit(reqs: list[Requirement], place: Place) -> Fit:
    """How well ``place`` meets ``reqs``."""
    out = Fit(place)
    for r in reqs:
        if r.axis == "os":
            if place.os is None:
                out.unknown.append(r)
            elif place.os != r.value:
                out.unmet.append(r)
        elif r.axis == "arch":
            if place.arch is None:
                out.unknown.append(r)
            elif r.value in _RUNS.get(place.arch, {place.arch}):
                if place.emulated:
                    out.emulated.append(r)
            elif r.value in place.emulates:
                out.emulated.append(r)
            else:
                out.unmet.append(r)
        elif r.axis == "access":
            if r.value not in place.access:
                out.unmet.append(r)
        elif r.axis == "tool":
            if place.tools is None:
                out.unknown.append(r)
            elif not place.tools(r.value):
                out.unmet.append(r)
    return out


# --------------------------------------------------------------------------------- places


HOST_PLATFORM = sys.platform  # tests change these
HOST_MACHINE = platform.machine()


def _binfmt(names: tuple[str, ...]) -> bool:
    """A Linux binfmt_misc handler (QEMU user mode, Rosetta for Linux) is registered."""
    d = Path("/proc/sys/fs/binfmt_misc")
    return any((d / n).exists() for n in names)


@functools.lru_cache(maxsize=1)
def _host_emulates(os_: str, arch: str) -> frozenset[str]:
    if os_ != "linux":
        return frozenset()
    out = set()
    if arch != "x86_64" and _binfmt(("qemu-x86_64", "rosetta")):
        out |= {"x86_64", "x86"}
    if arch != "arm64" and _binfmt(("qemu-aarch64",)):
        out.add("arm64")
    return frozenset(out)


def host_place() -> Place:
    """This machine, probed."""
    os_ = norm_os(HOST_PLATFORM)
    arch = norm_arch(HOST_MACHINE) or "?"
    access = set()
    if os_ == "linux":
        # the ip medium's namespaces: the jigworks-netns helper, or unprivileged user namespaces
        access |= {"net_admin", "tun"}
    return Place(
        "the host",
        "host",
        os_,
        arch,
        emulates=_host_emulates(os_, arch),
        access=frozenset(access),
        tools=lambda name: shutil.which(name) is not None,
    )


def container_place(runtime: Any, which: Callable[[str], str | None] | None = None) -> Place:
    """A container runtime: Linux (decision 0008), the image's architecture if the image is
    here (else unknown until it's pulled), on its engine's. The attempt grants the container
    ``NET_ADMIN`` and ``/dev/net/tun`` when its test has a network. Its tools are the image's:
    not probed here."""
    ref = runtime.image
    if runtime.digest and "@" not in ref:
        ref = f"{ref}@{runtime.digest}"
    short, _, digest = ref.partition("@")
    name = f"runtime {short}" + (f"@{digest[:19]}" if digest else "")
    which = which or shutil.which
    engine_arch, image_arch = _engine_arch(runtime.engine, which), None
    found = next(((n, p) for n in _engines(runtime.engine) if (p := which(n))), None)
    if found is not None:
        image_arch = _image_arch(found[1], ref)
    return Place(
        name,
        "container",
        "linux",
        image_arch,
        native_arch=engine_arch,
        access=frozenset({"net_admin", "tun"}),
        tools=None,
        engine=found[0] if found else runtime.engine,
    )


def _engines(engine: str | None) -> tuple[str, ...]:
    return (engine,) if engine else ("docker", "podman")


@functools.lru_cache(maxsize=8)
def _engine_arch(engine: str | None, which: Callable[[str], str | None]) -> str | None:
    """The architecture the engine runs natively (Docker Desktop's VM: the Mac's)."""
    for n in _engines(engine):
        cli = which(n)
        if cli is None:
            continue
        fmt = "{{.Host.Arch}}" if n == "podman" else "{{.Architecture}}"
        out = _quiet([cli, "info", "--format", fmt])
        if out:
            return norm_arch(out)
    return norm_arch(platform.machine())


_IMAGE_ARCH: dict[tuple[str, str], str] = {}


def _image_arch(cli: str, ref: str) -> str | None:
    """The image's architecture if it's here. Only known answers are kept: an image pulled
    later (a daemon runs for days) is looked at again."""
    if (cli, ref) not in _IMAGE_ARCH:
        arch = norm_arch(_quiet([cli, "image", "inspect", "--format", "{{.Architecture}}", ref]))
        if arch is None:
            return None
        _IMAGE_ARCH[cli, ref] = arch
    return _IMAGE_ARCH[cli, ref]


def _quiet(argv: list[str]) -> str | None:
    try:
        res = subprocess.run(
            argv, capture_output=True, text=True, timeout=20, check=False, env=os.environ.copy()
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else None


# ------------------------------------------------------------------------ jobs' requirements


def provider_requirements(provider: str | None, target: str | None) -> list[Requirement]:
    """What a ``runner: jigworks`` test's simulator needs (the providers declare it)."""
    if provider == "native_sim":
        from jigworks.station.providers.native_sim import requirements

        return requirements(target)
    if provider == "bsim":
        from jigworks.station.providers.bsim import requirements

        return requirements(target)
    if provider == "qemu":
        from jigworks.station.providers.qemu import requirements

        return requirements(target)
    return []  # lab: the station's host, through its drivers


def job_requirements(job: Any, plan: Any = None) -> list[Requirement]:
    """A compiled job's requirements. A ``command`` build or a test whose runner isn't Jigworks
    runs the plan's own commands, whose needs Jigworks can't know."""
    if job.kind == "build":
        build = plan.build_by_id(job.build_id) if plan is not None else None
        if build is None or build.command is not None:
            return []
        from jigworks.build.systems import system_for

        return system_for(build).requirements(job.target, in_container=job.runtime is not None)
    if job.runner != "jigworks":
        return []
    reqs = provider_requirements(job.provider, job.target)
    if plan is not None and job.test_id:
        test = next((t for t in plan.tests if t.id == job.test_id), None)
        topo = plan.topology_for(test)[1] if test is not None else None
        if topo is not None and topo.medium is not None and topo.medium.kind == "ip":
            from jigworks.station.network import requirements as ip_requirements

            reqs += ip_requirements(in_container=job.runtime is not None)
    return reqs


def place_of(job: Any) -> Place | None:
    """Where a simulated or build job runs: its runtime, else the host. A lab job runs on its
    station's host, known at lease time (None)."""
    if job.kind == "test" and job.provider == "lab":
        return None
    return container_place(job.runtime) if job.runtime is not None else host_place()


def record_of(place: Place | None) -> dict[str, Any]:
    """What a record keeps about where it ran (decision 0009): the place, its OS and
    architecture, and, when it ran emulated, the machine's own and what emulated it."""
    if place is None:
        return {}
    out: dict[str, Any] = {"kind": place.kind, "os": place.os, "arch": place.arch}
    if place.emulated:
        out |= {"emulated": True, "host_arch": place.native_arch, "emulator": place.engine}
    return out


def job_fit(job: Any, plan: Any = None) -> Fit | None:
    place = place_of(job)
    return None if place is None else fit(job_requirements(job, plan), place)
