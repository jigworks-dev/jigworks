"""Build systems: what differs between building Zephyr, ESP-IDF and (later) Yocto (Phase 2b D24).

The build runner (``runner.py``) owns everything the systems share: the work directory, the
log, timeouts, diagnoses, the artifact store and the build record. A system supplies the rest:

* ``command``: the argv for one target, run in ``cwd`` with ``environment`` added;
* ``default_artifacts`` (globs in the build dir) and ``extra_files``: what is stored;
* ``sizes``: ROM and RAM for the size gates;
* ``tool_versions`` and ``check_toolchain``: provenance and the plan's ``toolchain`` pin;
* ``preflight``: a reason the system can't build here at all, checked once per run.

Written with Yocto in view (bitbake through kas) so the seam doesn't fix an MCU-only shape:
an image is many files, found by globs; per-build provenance (``dependencies.lock``, the kas
lock) is kept as artifacts, content-addressed like the binaries; a build may take hours, so
timeouts stay the plan's; ``target`` is whatever the system builds for (a board, a chip, a
``MACHINE``). The seam is internal: it can change when Yocto lands without a format change.
"""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from jigworks.build import size
from jigworks.placement import Requirement
from jigworks.util.tools import tool

if TYPE_CHECKING:
    from jigworks.build.provenance import ToolchainCheck
    from jigworks.plan.models import Build


class BuildSystem(Protocol):
    name: str  # the plan's ``system``
    runner: str  # the build record's ``runner``
    tool_name: str  # named when the build command isn't found
    default_artifacts: tuple[str, ...]

    def command(
        self,
        build: Build,
        target: str,
        build_dir: Path,
        source: Path,
        plan_root: Path | None = None,
        workspace: Path | None = None,
    ) -> list[str]: ...
    def extra_files(self, build_dir: Path, source: Path) -> dict[str, Path]:
        """Files stored beyond the plan's ``artifacts``, by their name in the artifact."""
        ...

    def cwd(self, plan_root: Path, source: Path) -> Path: ...
    def environment(self, env: dict[str, str]) -> dict[str, str]: ...
    def sizes(
        self, log_text: str, build_dir: Path, files: dict[str, Path]
    ) -> tuple[int | None, int | None, str]: ...
    def tool_versions(self) -> dict[str, str]: ...
    def check_toolchain(self, name: str, want: str, versions: dict[str, str]) -> ToolchainCheck: ...
    def toolchain_names(self) -> tuple[str, ...]: ...
    def preflight(self, plan_root: Path) -> str | None: ...
    def requirements(self, target: str | None, in_container: bool) -> list[Requirement]: ...


def _elf_sizes(log_text: str, files: dict[str, Path]) -> tuple[int | None, int | None, str]:
    elf = next((p for rel, p in files.items() if rel.endswith(".elf")), None)
    return size.measure(log_text, elf)


PATH_MAP_ROOT = "/jigworks"


def zephyr_path_maps(
    build_dir: Path, source: Path, plan_root: Path | None = None, workspace: Path | None = None
) -> dict[str, str]:
    """Where the paths a build writes into its binaries (debug info, ``__FILE__``) are mapped
    to, so the artifact doesn't depend on where the project is checked out or built: a rerun
    from another checkout (``jigworks repro``) gives the same bytes. Ordered general to
    specific: GCC applies the last map that matches.

    A debugger finds the sources again with ``set substitute-path /jigworks/src <source>``
    (and the same for the others)."""
    from jigworks.build.provenance import west_workspace

    paths: dict[Path, str] = {}
    # the environment the build was given (decision 0010), else the one around the source
    workspace = (
        workspace
        or west_workspace(source)
        or (Path(os.environ["ZEPHYR_BASE"]).parent if os.environ.get("ZEPHYR_BASE") else None)
    )
    if workspace is not None:
        paths[workspace.resolve()] = f"{PATH_MAP_ROOT}/ws"
    if plan_root is not None:
        paths[plan_root.resolve()] = f"{PATH_MAP_ROOT}/plan"
    paths[source.resolve()] = f"{PATH_MAP_ROOT}/src"
    paths[build_dir.resolve()] = f"{PATH_MAP_ROOT}/build"
    return {str(p): to for p, to in sorted(paths.items(), key=lambda kv: len(str(kv[0])))}


class Zephyr:
    name = "zephyr"
    runner = "west"
    tool_name = "west"
    default_artifacts: tuple[str, ...] = (
        "zephyr/zephyr.elf",
        "zephyr/zephyr.hex",
        "zephyr/zephyr.bin",
        "zephyr/zephyr.exe",  # native_sim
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
        argv = [tool("west"), "build", "-b", target, "-d", str(build_dir), "--pristine", "auto"]
        for s in build.snippets:
            argv += ["-S", s]
        argv.append(str(source))
        maps = " ".join(
            f"-ffile-prefix-map={p}={to}"
            for p, to in zephyr_path_maps(build_dir, source, plan_root, workspace).items()
        )
        extra = list(build.extra_args)
        for var in ("EXTRA_CFLAGS", "EXTRA_CXXFLAGS", "EXTRA_AFLAGS"):
            # the plan's own value, if it sets one, keeps its flags (ours after them)
            i = next((i for i, a in enumerate(extra) if a.startswith(f"-D{var}=")), None)
            if i is None:
                extra.append(f"-D{var}={maps}")
            else:
                extra[i] = f"{extra[i]} {maps}"
        return [*argv, "--", *extra]

    def extra_files(self, build_dir: Path, source: Path) -> dict[str, Path]:
        # what flashing and QEMU need beyond the binaries (decision D5)
        names = ("zephyr/runners.yaml", "zephyr/.config")
        return {n: build_dir / n for n in names if (build_dir / n).is_file()}

    def cwd(self, plan_root: Path, source: Path) -> Path:
        from jigworks.build.provenance import west_workspace

        return west_workspace(plan_root) or plan_root

    def environment(self, env: dict[str, str]) -> dict[str, str]:
        """Zephyr's own default, spelled out: with CMake 4 (Homebrew's, on macOS) Zephyr 4.2's
        SDK lookup fails when ``ZEPHYR_TOOLCHAIN_VARIANT`` is unset ("if given arguments ...
        Unknown arguments specified" in FindZephyr-sdk.cmake)."""
        env.setdefault("ZEPHYR_TOOLCHAIN_VARIANT", "zephyr")
        return env

    def sizes(
        self, log_text: str, build_dir: Path, files: dict[str, Path]
    ) -> tuple[int | None, int | None, str]:
        return _elf_sizes(log_text, files)

    def tool_versions(self) -> dict[str, str]:
        from jigworks.build import provenance as prov

        versions: dict[str, str] = {}
        for name, argv in {
            "west": [tool("west"), "--version"],
            "cmake": ["cmake", "--version"],
            "ninja": ["ninja", "--version"],
            "dtc": ["dtc", "--version"],
        }.items():
            v = prov.first_version(prov.run_quiet(argv))
            if v:
                versions[name] = v
        sdk, _ = prov.find_zephyr_sdk()
        if sdk:
            versions["zephyr-sdk"] = sdk
        return versions

    def toolchain_names(self) -> tuple[str, ...]:
        return ("zephyr-sdk",)

    def check_toolchain(self, name: str, want: str, versions: dict[str, str]) -> ToolchainCheck:
        from jigworks.build.provenance import ToolchainCheck

        spec = f"{name}@{want}"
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

    def requirements(self, target: str | None, in_container: bool) -> list[Requirement]:
        """west on the host (a container runtime's image has its own), and what the target's
        simulator needs to be built: a native_sim or ``*_bsim`` build is one (decision 0009)."""
        reqs = (
            []
            if in_container
            else [Requirement("tool", "west", "a Zephyr build", hint="pip install west")]
        )
        board = (target or "").split("/")[0]
        if board.endswith("_bsim"):
            from jigworks.station.providers.bsim import requirements as bsim

            reqs += bsim(target)
        elif board in ("native_sim", "native_posix"):
            from jigworks.station.providers.native_sim import requirements as native_sim

            reqs += native_sim(target)
        return reqs

    def preflight(self, plan_root: Path) -> str | None:
        from jigworks.build.provenance import NO_WORKSPACE_HELP, west_workspace

        if west_workspace(plan_root) is None:
            return NO_WORKSPACE_HELP.format(root=plan_root)
        return None


# ---------------------------------------------------------------------------------------- ESP-IDF


def idf_path(env: Mapping[str, str] | None = None) -> Path | None:
    """The ESP-IDF to build with: ``env``'s ``IDF_PATH`` (a chosen environment, decision 0010),
    else this process's, else the install guide's ``~/esp/esp-idf``."""
    for candidate in (
        (env or {}).get("IDF_PATH"),
        os.environ.get("IDF_PATH"),
        str(Path.home() / "esp" / "esp-idf"),
    ):
        if candidate and (Path(candidate) / "tools" / "idf.py").is_file():
            return Path(candidate)
    return None


def idf_version(root: Path) -> str | None:
    """``6.1.1`` from ``tools/cmake/version.cmake``."""
    try:
        text = (root / "tools" / "cmake" / "version.cmake").read_text()
    except OSError:
        return None
    parts = [re.search(rf"IDF_VERSION_{k}\s+(\d+)", text) for k in ("MAJOR", "MINOR", "PATCH")]
    return ".".join(m.group(1) for m in parts if m) if all(parts) else None


def _tools_dir(tools_path: str | None = None) -> Path:
    return Path(tools_path or os.environ.get("IDF_TOOLS_PATH") or Path.home() / ".espressif")


def idf_python(root: Path, tools_path: str | None = None) -> Path | None:
    """The Python environment ``install.sh`` made for this ESP-IDF. ``idf_tools.py`` names the
    environment after the Python running it, so it has to run with this one, not ours."""
    env = os.environ.get("IDF_PYTHON_ENV_PATH")
    if env and (Path(env) / "bin" / "python").exists():
        return Path(env) / "bin" / "python"
    version = idf_version(root)
    if version is None:
        return None
    major_minor = ".".join(version.split(".")[:2])
    found = sorted(
        (_tools_dir(tools_path) / "python_env").glob(f"idf{major_minor}_py*_env/bin/python"),
        key=lambda p: [int(x) for x in re.findall(r"\d+", p.parent.parent.name.split("_py")[1])],
    )
    return found[-1] if found else None


@functools.cache
def idf_environment(root: Path, tools_path: str | None = None) -> tuple[dict[str, str], str | None]:
    """(variables, problem): what ``export.sh`` would set, from ``idf_tools.py export``."""
    py = idf_python(root, tools_path)
    if py is None:
        return {}, (
            f"ESP-IDF at {root} has no Python environment; run {root}/install.sh <chip> first"
        )
    try:
        out = subprocess.run(
            [str(py), str(root / "tools" / "idf_tools.py"), "export", "--format", "key-value"],
            env={
                **os.environ,
                "IDF_PATH": str(root),
                **({"IDF_TOOLS_PATH": tools_path} if tools_path else {}),
            },
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return {}, f"couldn't read ESP-IDF's environment: {e}"
    if out.returncode != 0:
        tail = (out.stderr or out.stdout).strip().splitlines()[-1:] or [""]
        return {}, f"couldn't read ESP-IDF's environment (idf_tools.py export): {tail[0]}"
    env = {"IDF_PATH": str(root)}
    for line in out.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.isidentifier():
            env[key] = value
    return env, None


def _sum_ram(layout: list[dict[str, object]]) -> int:
    """Used bytes of the chip's RAM regions: every memory type with a size, except flash."""
    total = 0
    for m in layout:
        name = str(m.get("name", ""))
        if not name.lower().startswith("flash") and int(m.get("total", 0) or 0) > 0:  # type: ignore[call-overload]
            total += int(m.get("used", 0) or 0)  # type: ignore[call-overload]
    return total


class EspIdf:
    name = "esp-idf"
    runner = "idf.py"
    tool_name = "idf.py"
    # flasher_args.json names the images and offsets (Phase 2b D27); the ELF is for decoding
    # backtraces. Everything flasher_args.json names is added by extra_files.
    default_artifacts: tuple[str, ...] = ("flasher_args.json", "*.elf", "*.bin")

    def command(
        self,
        build: Build,
        target: str,
        build_dir: Path,
        source: Path,
        plan_root: Path | None = None,
        workspace: Path | None = None,
    ) -> list[str]:
        # sdkconfig in the build dir: ESP-IDF writes it into the project by default, which would
        # dirty the checkout and mix up builds for different chips.
        return [
            "idf.py",
            "-C",
            str(source),
            "-B",
            str(build_dir),
            f"-DIDF_TARGET={target}",
            f"-DSDKCONFIG={build_dir / 'sdkconfig'}",
            *build.extra_args,
            "build",
        ]

    def extra_files(self, build_dir: Path, source: Path) -> dict[str, Path]:
        files: dict[str, Path] = {}
        for name in ("sdkconfig",):
            if (build_dir / name).is_file():
                files[name] = build_dir / name
        if (source / "dependencies.lock").is_file():  # the component manager's lock
            files["dependencies.lock"] = source / "dependencies.lock"
        try:
            args = json.loads((build_dir / "flasher_args.json").read_text())
        except (OSError, ValueError):
            return files
        for rel in (args.get("flash_files") or {}).values():
            if (build_dir / rel).is_file():
                files[rel] = build_dir / rel
        return files

    def cwd(self, plan_root: Path, source: Path) -> Path:
        return source

    def environment(self, env: dict[str, str]) -> dict[str, str]:
        root = idf_path(env)  # the chosen environment's IDF_PATH (decision 0010), if any
        if root is None:
            return env
        extra, _ = idf_environment(root, env.get("IDF_TOOLS_PATH"))
        for key, value in extra.items():
            if key == "PATH":
                value = value.replace("$PATH", env.get("PATH", ""))
            env[key] = value
        env.pop("IDF_DEACTIVATE_FILE_PATH", None)
        return env

    def sizes(
        self, log_text: str, build_dir: Path, files: dict[str, Path]
    ) -> tuple[int | None, int | None, str]:
        """ROM: the image's size in flash; RAM: the chip's RAM regions in use (esp_idf_size)."""
        root = idf_path()
        py = idf_python(root) if root else None
        maps = sorted(p for p in build_dir.glob("*.map") if p.is_file())
        if py is not None and maps:
            try:
                out = subprocess.run(
                    [str(py), "-m", "esp_idf_size", "--format", "json2", str(maps[0])],
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
                data = json.loads(out.stdout) if out.returncode == 0 else None
            except (OSError, subprocess.TimeoutExpired, ValueError):
                data = None
            if isinstance(data, dict) and "total_size" in data:
                return int(data["total_size"]), _sum_ram(data.get("layout") or []), "esp_idf_size"
        return _elf_sizes(log_text, files)

    def tool_versions(self) -> dict[str, str]:
        root = idf_path()
        version = idf_version(root) if root else None
        return {"esp-idf": version} if version else {}

    def toolchain_names(self) -> tuple[str, ...]:
        return ("esp-idf",)

    def check_toolchain(self, name: str, want: str, versions: dict[str, str]) -> ToolchainCheck:
        from jigworks.build.provenance import ToolchainCheck

        spec = f"{name}@{want}"
        found = versions.get("esp-idf")
        if found is None:
            return ToolchainCheck(
                False, f"toolchain {spec} required but no ESP-IDF was found (set IDF_PATH)", spec
            )
        # "v6.1" pins the minor release, "v6.1.1" the patch
        want_parts = want.removeprefix("v").split(".")
        if found.split(".")[: len(want_parts)] != want_parts:
            return ToolchainCheck(
                False, f"toolchain {spec} required but ESP-IDF {found} is installed", spec, found
            )
        return ToolchainCheck(True, f"esp-idf {found}", spec, found)

    def requirements(self, target: str | None, in_container: bool) -> list[Requirement]:
        """ESP-IDF finds its tools through ``IDF_PATH`` (its preflight checks that)."""
        return []

    def preflight(self, plan_root: Path) -> str | None:
        root = idf_path()
        if root is None:
            return (
                "no ESP-IDF found: set IDF_PATH to your ESP-IDF checkout (e.g. ~/esp/esp-idf), "
                "installed with its install.sh"
            )
        _, problem = idf_environment(root)
        return problem


def _systems() -> dict[str, BuildSystem]:
    from jigworks.build.yocto import Yocto

    return {"zephyr": Zephyr(), "esp-idf": EspIdf(), "yocto": Yocto()}


SYSTEMS: dict[str, BuildSystem] = _systems()


def system_for(build: Build) -> BuildSystem:
    try:
        return SYSTEMS[build.system]
    except KeyError:
        raise ValueError(f"build {build.id!r}: system {build.system!r} is not supported") from None
