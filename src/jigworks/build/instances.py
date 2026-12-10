"""Environments Jigworks builds itself (decision 0010, M4d step 3).

An *instance* is an environment materialised under ``<home>/envs/<kind>/<id>``, where ``id``
is a hash of what it was built from (its *spec*: a west manifest, or an ESP-IDF commit). It's
built under a lock, complete or not at all (``.jigworks/instance.json`` is written last), and
never changed afterwards: an upgrade builds another one beside it.

Heavy parts are shared: git objects through a store of bare repositories by project name,
``<home>/envs/git/<name>`` (west's ``--name-cache``: local clones hardlink git objects, and only
what's missing is fetched). Each new workspace's repositories go into the store after it's
built, so the next one finds them. A shallow repository can't be shared that way (git copies
from it), so a shallow seed workspace isn't cloned from: the first build downloads the full
histories once (about 1.3 GB for Zephyr 4.5 narrowed to a few boards). SDKs
by version in ``<home>/toolchains``, ESP-IDF's tools in ``<home>/toolchains/espressif``. (Not
west's ``--auto-cache``: its mirror clones of GitHub repositories fetch every pull request.) Each
Zephyr instance has its own venv (the workspace's requirements) and, on an x86-64 Linux host
that needs it, its own BabbleSim.

Unused instances are deleted after ``keep_days`` (90 by default), unless a release run still
references them; below the free-space floor, the least recently used go first.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

from jigworks.util.tools import tool

ZEPHYR_URL = "https://github.com/zephyrproject-rtos/zephyr"
IDF_URL = "https://github.com/espressif/esp-idf"
MARKER = ".jigworks/instance.json"
SDK_INSTALLED = ".jigworks-installed"  # an SDK Jigworks installed (only those are pruned)
SDK_USED = ".jigworks-last-used"
USED = ".jigworks/last-used"
# the babblesim group's projects, by path (name-allowlist and path-allowlist add up)
BSIM_PATHS = ["tools/bsim/components", "tools/bsim/components/*"]
BSIM_PROJECTS = ["nrf_hw_models"]

ARCH_TOOLCHAINS = {
    "arm": "arm-zephyr-eabi",
    "arm64": "aarch64-zephyr-elf",
    "riscv": "riscv64-zephyr-elf",
    "x86": "x86_64-zephyr-elf",
    "arc": "arc-zephyr-elf",
    "mips": "mips-zephyr-elf",
    "sparc": "sparc-zephyr-elf",
    "nios2": "nios2-zephyr-elf",
    "microblaze": "microblazeel-zephyr-elf",
    "posix": None,  # the host's compiler
}


class InstanceError(Exception):
    """An environment couldn't be built (a station-kind problem: the lab, not the code)."""


Progress = Callable[[str], None]


def _yaml_dump(data: Any) -> str:
    y = YAML()
    y.default_flow_style = False
    out = io.StringIO()
    y.dump(data, out)
    return out.getvalue()


def _yaml_load(text: str) -> Any:
    return YAML(typ="safe", pure=True).load(text) or {}


# ---------------------------------------------------------------------------------- specs


@dataclass(frozen=True)
class ZephyrSpec:
    """A west workspace to build: the manifest ``west init -l`` starts from."""

    manifest: str  # west.yml text, its self.path being "manifest"
    what: str  # for messages: "Zephyr v4.2.0 (…)", "manifest west.yml", "lock 71fa…"

    @property
    def id(self) -> str:
        return hashlib.sha256(self.manifest.encode()).hexdigest()[:16]


def spec_for_version(
    commit: str, ref: str, projects: list[str] | None, bsim: bool, url: str = ZEPHYR_URL
) -> ZephyrSpec:
    """Zephyr's own manifest at ``commit``, narrowed to ``projects`` (and BabbleSim's)."""
    zephyr: dict[str, Any] = {"name": "zephyr", "url": url, "revision": commit}
    if projects is None:
        zephyr["import"] = True
    else:
        allow: dict[str, Any] = {
            "name-allowlist": sorted(set(projects) | set(BSIM_PROJECTS if bsim else []))
        }
        if bsim:
            allow["path-allowlist"] = BSIM_PATHS
        zephyr["import"] = allow
    manifest: dict[str, Any] = {"projects": [zephyr], "self": {"path": "manifest"}}
    if bsim:
        manifest["group-filter"] = ["+babblesim"]
    narrowed = f", {len(projects)} projects" if projects is not None else ""
    return ZephyrSpec(
        _yaml_dump({"manifest": manifest}),
        f"Zephyr {ref} ({commit[:12]}{narrowed}{', BabbleSim' if bsim else ''})",
    )


def spec_for_manifest(text: str, name: str) -> ZephyrSpec:
    """The project's own west manifest, as the workspace's manifest repository."""
    data = _yaml_load(text)
    manifest = data.get("manifest") if isinstance(data, dict) else None
    if not isinstance(manifest, dict):
        raise InstanceError(f"{name} isn't a west manifest (no manifest: key)")
    own = manifest.get("self") or {}
    if own.get("import"):
        raise InstanceError(
            f"{name} imports from its own repository (self: import:); Jigworks can't build a "
            "workspace from it yet. Adopt a workspace made from it instead (jigworks env adopt)"
        )
    manifest["self"] = {**own, "path": "manifest"}
    return ZephyrSpec(_yaml_dump({"manifest": manifest}), f"manifest {name}")


def spec_for_lock(lock: dict[str, Any], key: str) -> ZephyrSpec:
    """Exactly the projects a recorded environment had, at their commits (for repro)."""
    projects = []
    for name, p in sorted((lock.get("projects") or {}).items()):
        if not p.get("path"):
            raise InstanceError(
                f"environment {key} was recorded without project paths (before 0.9), so it "
                "can't be rebuilt from its lock"
            )
        project = {"name": name, "url": p["url"], "revision": p["revision"], "path": p["path"]}
        if name == "zephyr":
            # listed, not imported, so its manifest's extension commands (west build, flash,
            # sdk, ...) have to be named here
            project["west-commands"] = "scripts/west-commands.yml"
        projects.append(project)
    manifest = {"projects": projects, "self": {"path": "manifest"}}
    return ZephyrSpec(_yaml_dump({"manifest": manifest}), f"lock {key}")


# ------------------------------------------------------------------------------- the store


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def built(envs_dir: Path) -> list[tuple[str, Path]]:
    """Complete instances: ``(kind, path)``."""
    out = []
    for kind in ("zephyr", "esp-idf"):
        root = envs_dir / kind
        if root.is_dir():
            out += [(kind, d) for d in sorted(root.iterdir()) if (d / MARKER).is_file()]
    return out


def info(inst: Path) -> dict[str, Any]:
    try:
        return json.loads((inst / MARKER).read_text())
    except (OSError, ValueError):
        return {}


def touch(inst: Path) -> None:
    used = inst / USED
    used.parent.mkdir(parents=True, exist_ok=True)
    used.touch()


def last_used(inst: Path) -> float:
    for p in (inst / USED, inst / MARKER):
        with contextlib.suppress(OSError):
            return p.stat().st_mtime
    return 0.0


def dir_size(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, f)).st_size
    return total


def free_gb(path: Path) -> float:
    path.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(path).free / 1e9


# ------------------------------------------------------------------------------- building


@dataclass
class Builder:
    """Builds instances, SDKs and toolchains for one Jigworks home."""

    envs_dir: Path
    toolchains: Path
    min_free_gb: float = 20.0
    progress: Progress = lambda msg: None
    prune: Callable[[float], Any] | None = None  # frees space: called with the GB needed

    # -- running things

    def _run(
        self,
        argv: list[str],
        cwd: Path,
        log: Path,
        env: dict[str, str] | None = None,
        timeout: float = 3600,
    ) -> None:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as out:
            out.write(f"$ {' '.join(argv)}\n")
            out.flush()
            try:
                res = subprocess.run(
                    argv,
                    cwd=cwd,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    env=_clean_env(env),
                    timeout=timeout,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as e:
                raise InstanceError(f"{Path(argv[0]).name}: {e} (log: {log})") from e
        if res.returncode != 0:
            tail = [ln for ln in log.read_text(errors="replace").splitlines() if ln.strip()][-3:]
            raise InstanceError(
                f"{' '.join(Path(a).name if i == 0 else a for i, a in enumerate(argv[:3]))} "
                f"failed ({res.returncode}): {' | '.join(tail)} (log: {log})"
            )

    def _room(self) -> None:
        if free_gb(self.envs_dir) >= self.min_free_gb:
            return
        if self.prune is not None:
            self.prune(self.min_free_gb)
        if free_gb(self.envs_dir) < self.min_free_gb:
            raise InstanceError(
                f"less than {self.min_free_gb:g} GB free under {self.envs_dir} after removing "
                "unused environments (env_disk_full): free space or lower environments.min_free_gb"
            )

    # -- Zephyr

    def zephyr(self, spec: ZephyrSpec, bsim: bool = False, seed: Path | None = None) -> Path:
        """The instance for ``spec``, built if it isn't yet; cloned from the workspace ``seed``
        where it has a project (git objects hardlinked), the rest from upstream."""
        inst = self.envs_dir / "zephyr" / spec.id
        with _locked(self.envs_dir / "zephyr" / f".{spec.id}.lock"):
            if (inst / MARKER).is_file():
                return inst
            self._room()
            if inst.exists():
                shutil.rmtree(inst)  # a build that didn't finish
            self.progress(f"building environment {spec.what} in {inst}")
            log = inst / ".jigworks" / "build.log"
            t0 = time.monotonic()
            try:
                (inst / "manifest").mkdir(parents=True)
                (inst / "manifest" / "west.yml").write_text(spec.manifest)
                west = tool("west")
                self._run([west, "init", "-l", "manifest"], inst, log)
                store = self.envs_dir / "git"
                cache = ["--name-cache", str(store)] if store.is_dir() else []
                if seed is not None and seed.is_dir() and not _shallow(seed / "zephyr"):
                    cache += ["--path-cache", str(seed)]  # after the store (west's priority)
                self._run([west, "update", "--narrow", *cache], inst, log, timeout=4 * 3600)
                self._stash(inst, spec.id, log)
                self._venv(inst, log)
                if bsim:
                    self._babblesim(inst, log)
            except BaseException:
                # keep the log for the error message; the half-built rest goes
                keep = log.read_text(errors="replace") if log.exists() else ""
                shutil.rmtree(inst, ignore_errors=True)
                failed = self.envs_dir / "zephyr" / f"{spec.id}.failed.log"
                failed.write_text(keep)
                raise
            (self.envs_dir / "zephyr" / f"{spec.id}.failed.log").unlink(missing_ok=True)
            (inst / MARKER).write_text(
                json.dumps(
                    {
                        "kind": "zephyr",
                        "spec": spec.what,
                        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "seconds": round(time.monotonic() - t0),
                        "babblesim": bsim and (inst / "tools" / "bsim" / "bin").is_dir(),
                    },
                    indent=1,
                )
            )
            touch(inst)
            self.progress(f"built {spec.what} in {round(time.monotonic() - t0)} s")
            return inst

    def _projects(self, inst: Path) -> list[tuple[str, Path]]:
        """The workspace's cloned projects: (name, path)."""
        res = subprocess.run(
            [tool("west"), "list", "-f", "{name} {abspath}"],
            cwd=inst,
            capture_output=True,
            text=True,
            env=_clean_env(None),
            check=False,
        )
        out = []
        for line in res.stdout.splitlines():
            name, _, path = line.partition(" ")
            if name and name != "manifest" and (Path(path) / ".git").exists():
                out.append((name, Path(path)))
        return out

    def _stash(self, inst: Path, key: str, log: Path) -> None:
        """Put the new workspace's repositories into the store, for the next one: a bare
        local clone (objects hardlinked) for a project it hasn't got, else a fetch of what's
        new, kept by a ref per environment (refs/jigworks/<id>). Never fails the build."""
        store = self.envs_dir / "git"
        store.mkdir(parents=True, exist_ok=True)
        with _locked(store / ".lock"), log.open("a") as out:
            for name, path in self._projects(inst):
                if _shallow(path):
                    continue  # git would copy from it, and anything cloned from it is shallow too
                repo = store / name
                ref = f"+HEAD:refs/jigworks/{key}"
                if (repo / "HEAD").is_file():
                    argv = ["git", "-C", str(repo), "fetch", "-q", "--no-tags", str(path), ref]
                else:
                    tmp = store / f".{name}.tmp"
                    shutil.rmtree(tmp, ignore_errors=True)
                    argv = ["git", "clone", "-q", "--bare", str(path), str(tmp)]
                try:
                    res = subprocess.run(argv, stdout=out, stderr=subprocess.STDOUT, check=False)
                    if res.returncode == 0 and not (repo / "HEAD").is_file():
                        subprocess.run(
                            ["git", "-C", str(tmp), "fetch", "-q", str(path), ref],
                            stdout=out,
                            stderr=subprocess.STDOUT,
                            check=False,
                        )
                        tmp.rename(repo)
                except OSError as e:
                    out.write(f"store: {name}: {e}\n")

    def _venv(self, inst: Path, log: Path) -> None:
        """The workspace's Python requirements, in a venv of its own (plus west)."""
        venv = inst / ".jigworks" / "venv"
        req = inst / "zephyr" / "scripts" / "requirements-base.txt"
        uv = shutil.which("uv")
        if uv:
            self._run([uv, "venv", "-q", "--python", sys.executable, str(venv)], inst, log)
            pip = [uv, "pip", "install", "-q", "--python", str(venv / "bin" / "python")]
        else:
            self._run([sys.executable, "-m", "venv", str(venv)], inst, log)
            pip = [str(venv / "bin" / "python"), "-m", "pip", "install", "-q"]
        self._run([*pip, "west", *(["-r", str(req)] if req.is_file() else [])], inst, log)

    def _babblesim(self, inst: Path, log: Path) -> None:
        bsim = inst / "tools" / "bsim"
        if not (bsim / "components" / "common" / "Makefile").is_file():
            raise InstanceError(f"{inst} has no BabbleSim sources (tools/bsim/components)")
        if platform.system() != "Linux" or platform.machine() not in ("x86_64", "AMD64"):
            return  # BabbleSim builds only on x86-64 Linux; a container runtime builds its own
        self._run(
            [
                "make",
                "-f",
                "components/common/Makefile",
                "everything",
                f"-j{min(8, os.cpu_count() or 2)}",
            ],
            bsim,
            log,
            env={"BSIM_OUT_PATH": str(bsim), "BSIM_COMPONENTS_PATH": str(bsim / "components")},
        )

    # -- SDKs

    def sdk(self, version: str, zephyr: Path, toolchains: set[str]) -> Path:
        """Install Zephyr SDK ``version`` (minimal, plus ``toolchains``) in ``<home>/toolchains``
        with that Zephyr's ``west sdk``."""
        target = self.toolchains / f"zephyr-sdk-{version}"
        with _locked(self.toolchains / f".zephyr-sdk-{version}.lock"):
            if not (target / "sdk_version").is_file():
                self._room()
                self.progress(f"installing Zephyr SDK {version} in {self.toolchains}")
                log = self.toolchains / f"zephyr-sdk-{version}.log"
                argv = [
                    tool("west"),
                    "sdk",
                    "install",
                    "--version",
                    version,
                    "-b",
                    str(self.toolchains),
                    "-H",
                ]
                argv += ["-t", *sorted(toolchains)] if toolchains else ["-T"]
                self._run(argv, zephyr.parent, log, env={"ZEPHYR_BASE": str(zephyr)})
                if not (target / "sdk_version").is_file():
                    raise InstanceError(f"west sdk install didn't create {target} (log: {log})")
                (target / SDK_INSTALLED).touch()  # Jigworks's: retention may remove it
                return target
            missing = sorted(t for t in toolchains if not has_toolchain(target, t))
            if missing:
                self.progress(f"adding {', '.join(missing)} to Zephyr SDK {version}")
                log = self.toolchains / f"zephyr-sdk-{version}.log"
                for t in missing:
                    self._run(["./setup.sh", "-t", t], target, log)
            return target

    # -- ESP-IDF

    def esp_idf(self, tag: str, commit: str, chips: set[str]) -> Path:
        """ESP-IDF at ``tag`` with its tools for ``chips`` (shared IDF_TOOLS_PATH)."""
        ident = commit[:16]
        inst = self.envs_dir / "esp-idf" / ident
        tools_dir = self.toolchains / "espressif"
        with _locked(self.envs_dir / "esp-idf" / f".{ident}.lock"):
            if (inst / MARKER).is_file():
                installed = set(info(inst).get("chips") or [])
                if chips <= installed:
                    return inst
            else:
                self._room()
                if inst.exists():
                    shutil.rmtree(inst)
                installed = set()
                self.progress(f"building environment ESP-IDF {tag} in {inst}")
            log = inst.parent / f"{ident}.log"
            inst.parent.mkdir(parents=True, exist_ok=True)
            if not (inst / "tools" / "idf.py").is_file():
                self._run(
                    [
                        "git",
                        "clone",
                        "--branch",
                        tag,
                        "--depth",
                        "1",
                        "--recurse-submodules",
                        "--shallow-submodules",
                        IDF_URL,
                        str(inst),
                    ],
                    inst.parent,
                    log,
                    timeout=4 * 3600,
                )
            want = sorted(chips | installed) or ["all"]
            self._run(
                ["./install.sh", ",".join(want)],
                inst,
                log,
                env={"IDF_TOOLS_PATH": str(tools_dir)},
                timeout=4 * 3600,
            )
            (inst / ".jigworks").mkdir(exist_ok=True)
            (inst / MARKER).write_text(
                json.dumps({"kind": "esp-idf", "spec": f"ESP-IDF {tag}", "chips": want}, indent=1)
            )
            touch(inst)
            return inst


def _shallow(repo: Path) -> bool:
    """A shallow clone (or not a git repository at all)."""
    if not (repo / ".git").exists() and not (repo / "HEAD").is_file():
        return True
    res = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--is-shallow-repository"],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.stdout.strip() != "false"


def _clean_env(extra: dict[str, str] | None) -> dict[str, str]:
    """This process's environment without another workspace's ``ZEPHYR_BASE`` (west would
    search for the workspace there) or BabbleSim, plus ``extra``."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in ("ZEPHYR_BASE", "BSIM_OUT_PATH", "BSIM_COMPONENTS_PATH", "ZEPHYR_SDK_INSTALL_DIR")
    }
    return {**env, **(extra or {})}


def has_toolchain(sdk: Path, name: str) -> bool:
    """SDK 0.x keeps toolchains at the top; 1.x under gnu/."""
    return (sdk / name / "bin").is_dir() or (sdk / "gnu" / name / "bin").is_dir()


def board_toolchains(zephyr: Path, targets: list[str]) -> tuple[set[str], list[str]]:
    """The SDK toolchains these board targets need, from their boards' ``arch:`` metadata, and
    the targets whose architecture couldn't be told (left to Zephyr to complain about)."""
    names = sorted({t.split("/")[0] for t in targets})
    try:
        out = subprocess.run(
            [
                tool("west"),
                "boards",
                "-n",
                "^(" + "|".join(map(re.escape, names)) + ")$",
                "-f",
                "{name}|{dir}",
            ],
            cwd=zephyr.parent,
            env=_clean_env({"ZEPHYR_BASE": str(zephyr)}),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        out = ""
    dirs = dict(ln.split("|", 1) for ln in out.splitlines() if "|" in ln)
    need: set[str] = set()
    unknown: list[str] = []
    for name in names:
        archs: set[str] = set()
        d = Path(dirs.get(name, ""))
        for f in d.glob("*.yaml") if d.is_dir() else []:
            m = re.search(r"^arch:\s*(\S+)", f.read_text(errors="replace"), re.M)
            if m:
                archs.add(m.group(1))
        if not archs:
            unknown.append(name)
        for a in archs:
            if a in ARCH_TOOLCHAINS:
                tc = ARCH_TOOLCHAINS[a]
                if tc:
                    need.add(tc)
            else:
                unknown.append(name)
    return need, unknown


# ------------------------------------------------------------------------------- retention


@dataclass
class Removal:
    path: Path
    kind: str
    size: int
    why: str


def prune_plan(
    envs_dir: Path,
    toolchains: Path,
    *,
    keep_days: float,
    protected: set[Path],
    in_use: set[Path],
    now: float | None = None,
    need_free_gb: float | None = None,
) -> list[Removal]:
    """What to delete: built instances unused for ``keep_days``, then (to get ``need_free_gb``
    free) the least recently used others; never a ``protected`` or ``in_use`` one. Then SDKs in
    ``toolchains`` no instance uses that were unused as long."""
    now = time.time() if now is None else now
    cutoff = now - keep_days * 86400
    out: list[Removal] = []
    candidates = sorted(
        (p for _, p in built(envs_dir) if p not in protected and p not in in_use),
        key=last_used,
    )
    for p in candidates:
        if last_used(p) < cutoff:
            out.append(
                Removal(p, info(p).get("kind", "?"), dir_size(p), f"unused for {keep_days:g} days")
            )
    if need_free_gb is not None:
        free = free_gb(envs_dir) + sum(r.size for r in out) / 1e9
        for p in candidates:
            if free >= need_free_gb:
                break
            if any(r.path == p for r in out) or last_used(p) > now - 86400:
                continue  # used in the last day: maybe by a run going on now
            size = dir_size(p)
            out.append(
                Removal(p, info(p).get("kind", "?"), size, "to free space (least recently used)")
            )
            free += size / 1e9
    if toolchains.is_dir():
        for sdk in sorted(toolchains.glob("zephyr-sdk-*")):
            if not (sdk / SDK_INSTALLED).is_file() or sdk in in_use:
                continue  # one put there by hand is the user's (and tar keeps old mtimes)
            used = sdk / SDK_USED
            when = (used if used.exists() else sdk / SDK_INSTALLED).stat().st_mtime
            if when < cutoff:
                out.append(
                    Removal(sdk, "zephyr-sdk", dir_size(sdk), f"unused for {keep_days:g} days")
                )
    return out


def remove(removals: list[Removal]) -> None:
    for r in removals:
        shutil.rmtree(r.path, ignore_errors=True)
    zephyrs = [r.path for r in removals if r.kind == "zephyr"]
    if zephyrs:
        forget(zephyrs[0].parent.parent / "git", [p.name for p in zephyrs])  # <envs>/zephyr/<id>


def forget(store: Path, keys: list[str]) -> None:
    """Drop removed environments' refs from the git store, and objects nothing else needs."""
    if not store.is_dir():
        return
    with _locked(store / ".lock"):
        for repo in sorted(p for p in store.iterdir() if (p / "HEAD").is_file()):
            refs = [f"refs/jigworks/{k}" for k in keys]
            listed = subprocess.run(
                ["git", "-C", str(repo), "for-each-ref", "--format=%(refname)", *refs],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.split()
            for ref in listed:
                subprocess.run(["git", "-C", str(repo), "update-ref", "-d", ref], check=False)
            if listed:
                subprocess.run(
                    ["git", "-C", str(repo), "gc", "-q", "--prune=now"],
                    capture_output=True,
                    check=False,
                )


# ------------------------------------------------------------------- what resolution calls


@dataclass
class Maker:
    """Turns what a plan names into an instance (``environments.Maker``)."""

    builder: Builder
    ref_cache: Path | None = None

    def _as_instance(self, kind: str, path: Path) -> Any:
        from jigworks.build import environments as envs

        inst = envs.instance(kind, path, source="built")
        if inst is None:
            raise InstanceError(f"built {path}, but couldn't read it back")
        touch(path)
        return inst

    def built(self) -> list[Any]:
        from jigworks.build import environments as envs

        out = []
        for kind, path in built(self.builder.envs_dir):
            inst = envs.instance(kind, path, source="built")
            if inst is not None:
                out.append(inst)
        return out

    def zephyr(self, want: Any, project_root: Path, bsim: bool, seeds: list[Path]) -> Any:
        from jigworks.build.environments import resolve_ref

        if want.manifest is not None:
            path = project_root / want.manifest
            try:
                text = path.read_text()
            except OSError as e:
                raise InstanceError(f"can't read the plan's manifest {want.manifest}: {e}") from e
            spec = spec_for_manifest(text, want.manifest)
        else:
            commit = resolve_ref(None, ZEPHYR_URL, want.version, self.ref_cache)
            if commit is None:
                raise InstanceError(f"can't resolve Zephyr {want.version!r} at {ZEPHYR_URL}")
            spec = spec_for_version(commit, want.version, want.projects, bsim)
        return self._as_instance("zephyr", self.builder.zephyr(spec, bsim, _seed(seeds)))

    def wanted_sdk(self, want: Any) -> str | None:
        """The SDK the Zephyr a plan names asks for (its ``SDK_VERSION``), read from the git
        store before anything is built; None when it can't be known yet (no store, a plan's
        own manifest, a commit the store hasn't got)."""
        from jigworks.build.environments import resolve_ref

        store = self.builder.envs_dir / "git" / "zephyr"
        if want.manifest is not None or not (store / "HEAD").is_file():
            return None
        commit = resolve_ref(None, ZEPHYR_URL, want.version, self.ref_cache)
        if commit is None:
            return None
        res = subprocess.run(
            ["git", "-C", str(store), "show", f"{commit}:SDK_VERSION"],
            capture_output=True,
            text=True,
            check=False,
        )
        return (res.stdout.strip() or None) if res.returncode == 0 else None

    def zephyr_lock(self, rec: Any, bsim: bool, seeds: list[Path]) -> Any:
        spec = spec_for_lock(rec.lock, rec.key)
        return self._as_instance("zephyr", self.builder.zephyr(spec, bsim, _seed(seeds)))

    def esp_idf(self, want: str, chips: set[str]) -> Any:
        tag, commit = idf_release(want)
        return self._as_instance("esp-idf", self.builder.esp_idf(tag, commit, chips))

    def sdk(self, version: str, inst: Any, targets: list[str]) -> Path:
        need, _ = board_toolchains(inst.zephyr_dir, targets)
        return self.builder.sdk(version, inst.zephyr_dir, need)

    def toolchains_ok(self, sdk: Path, inst: Any, targets: list[str]) -> None:
        """Add the toolchains these targets need to an SDK Jigworks installed; SDKs installed
        by hand are left as they are (Zephyr says what's missing)."""
        if sdk.parent != self.builder.toolchains:
            return
        (sdk / SDK_USED).touch()
        need, _ = board_toolchains(inst.zephyr_dir, targets)
        if any(not has_toolchain(sdk, t) for t in need):
            version = (sdk / "sdk_version").read_text().strip()
            self.builder.sdk(version, inst.zephyr_dir, need)

    def idf_tools(self) -> Path:
        return self.builder.toolchains / "espressif"


def _seed(workspaces: list[Path]) -> Path | None:
    """The workspace to clone a new one from: the most recently used."""
    found = [w for w in workspaces if (w / ".west").is_dir()]
    return max(found, key=last_used) if found else None


def idf_release(want: str) -> tuple[str, str]:
    """``v6.1`` -> the newest ``v6.1.x`` tag (``v6.1.1``) and its commit; ``v6.1.1`` as is."""
    from jigworks.build.provenance import run_quiet

    out = run_quiet(["git", "ls-remote", "--tags", IDF_URL, f"{want}*"], timeout=60) or ""
    tags: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, ref = line.partition("\t")
        name = ref.removeprefix("refs/tags/")
        if name.endswith("^{}"):
            tags[name[:-3]] = sha  # the commit of an annotated tag
        else:
            tags.setdefault(name, sha)
    if want in tags:
        return want, tags[want]
    patches = [t for t in tags if re.fullmatch(re.escape(want) + r"\.\d+", t)]
    if not patches:
        raise InstanceError(f"no ESP-IDF release {want} at {IDF_URL}")
    best = max(patches, key=lambda t: int(t.rsplit(".", 1)[1]))
    return best, tags[best]
