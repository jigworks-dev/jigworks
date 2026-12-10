"""Environments (decision 0010): what a build's framework resolves to, and its key.

An environment's *lock* is what a build of it depends on: for Zephyr, every project of the west
workspace at a commit, Zephyr's version, the SDK and the Python requirements; for ESP-IDF, its
version and commit, the tool versions ``tools.json`` names and its Python requirements. The
*key* is a hash of the lock, so two machines (or two runs) with the same key built against the
same thing.

Step 1 of M4d: Jigworks resolves the *ambient* environment (the workspace ``west`` finds, the
ESP-IDF in ``$IDF_PATH``), records its key and lock, and checks a plan's ``zephyr:`` /
``esp-idf:`` against it. Several environments per machine come with step 2.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ruamel.yaml import YAML

from jigworks.plan.models import Build, Plan, ZephyrEnv, zephyr_env
from jigworks.records.models import EnvironmentRecord
from jigworks.util.tools import tool

KINDS = ("zephyr", "esp-idf")


def _sha(text: str | bytes) -> str:
    data = text.encode() if isinstance(text, str) else text
    return hashlib.sha256(data).hexdigest()


def _file_sha(path: Path) -> str | None:
    try:
        return _sha(path.read_bytes())[:16]
    except OSError:
        return None


def key_of(kind: str, lock: dict[str, Any]) -> str:
    return _sha(json.dumps({"kind": kind, **lock}, sort_keys=True))[:16]


def _git(repo: Path | None, *args: str, timeout: float = 30) -> str | None:
    from jigworks.build.provenance import run_quiet

    where = ["-C", str(repo)] if repo is not None and repo.is_dir() else []
    return run_quiet(["git", *where, *args], timeout=timeout)


# ------------------------------------------------------------------------------------- Zephyr


def zephyr_version(zephyr: Path) -> str | None:
    """``4.5.0`` from Zephyr's ``VERSION`` file."""
    try:
        text = (zephyr / "VERSION").read_text()
    except OSError:
        return None
    fields = {k.strip(): v.strip() for k, _, v in (ln.partition("=") for ln in text.splitlines())}
    try:
        version = f"{fields['VERSION_MAJOR']}.{fields['VERSION_MINOR']}.{fields['PATCHLEVEL']}"
    except KeyError:
        return None
    extra = fields.get("EXTRAVERSION")
    return f"{version}-{extra}" if extra else version


def parse_freeze(text: str, topdir: Path | None = None) -> dict[str, dict[str, str]]:
    """``west manifest --freeze`` output as ``{name: {url, revision, path}}``. With ``topdir``,
    only projects checked out there (inactive projects aren't part of what a build sees)."""
    data = YAML(typ="safe", pure=True).load(text) or {}
    projects: dict[str, dict[str, str]] = {}
    for p in (data.get("manifest") or {}).get("projects") or []:
        name = p.get("name")
        if not name:
            continue
        path = p.get("path") or name
        if topdir is not None and not (topdir / path).exists():
            continue
        projects[name] = {
            "url": p.get("url") or "",
            "revision": str(p.get("revision") or ""),
            "path": path,
        }
    return projects


@dataclass
class Ambient:
    """An environment on this machine: found through the environment (``ZEPHYR_BASE``,
    ``IDF_PATH``), or adopted (``jigworks env adopt``). Jigworks never changes either."""

    kind: str
    path: Path
    lock: dict[str, Any]
    freeze: str | None = None  # Zephyr: the frozen manifest, for the record's west_lock
    source: str = "ambient"  # ambient (found through the environment), adopted or built

    @property
    def zephyr_dir(self) -> Path:
        """Zephyr's checkout in this workspace (``ZEPHYR_BASE``)."""
        for name, p in parse_freeze(self.freeze or "", self.path).items():
            if name == "zephyr":
                return self.path / p["path"]
        return self.path / "zephyr"

    @property
    def key(self) -> str:
        return key_of(self.kind, self.lock)

    def record(self, wanted: str | None = None) -> EnvironmentRecord:
        return EnvironmentRecord(
            kind=self.kind,  # type: ignore[arg-type]
            key=self.key,
            source=self.source,  # type: ignore[arg-type]
            path=str(self.path),
            wanted=wanted,
            lock=self.lock,
        )


def zephyr_ambient(workspace: Path, freeze: str | None) -> Ambient | None:
    """The lock of the west workspace at ``workspace``."""
    if freeze is None:
        return None
    projects = parse_freeze(freeze, workspace)
    zephyr = workspace / (projects.get("zephyr", {}).get("path") or "zephyr")
    if "zephyr" not in projects:
        # the workspace's manifest repository is Zephyr itself (west init's default layout)
        commit = _git(zephyr, "rev-parse", "HEAD")
        if commit:
            projects["zephyr"] = {
                "url": _git(zephyr, "remote", "get-url", "origin") or "",
                "revision": commit,
                "path": str(zephyr.relative_to(workspace))
                if zephyr.is_relative_to(workspace)
                else "zephyr",
            }
    lock = {
        "version": zephyr_version(zephyr),
        # the SDK this Zephyr asks for; the one a build used is in its tools (host) or its
        # image (container): the key is about the sources, the place is recorded apart
        "sdk": _read(zephyr / "SDK_VERSION"),
        "requirements": _file_sha(zephyr / "scripts" / "requirements-base.txt"),
        # with paths, a lock is enough to rebuild the workspace (decision 0010: repro)
        "projects": {
            n: {"url": p["url"], "revision": p["revision"], "path": p["path"]}
            for n, p in projects.items()
        },
    }
    return Ambient("zephyr", workspace, lock, freeze)


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip() or None
    except OSError:
        return None


def resolve_ref(zephyr: Path | None, url: str, ref: str, cache: Path | None = None) -> str | None:
    """The commit a Zephyr ref names: a local tag or commit first, else the remote (a branch,
    or a tag not fetched here; west fetches by commit, so usually). Tags found remotely are
    kept in ``cache`` (tags don't move; branches do, so they're always asked)."""
    tags: dict[str, str] = {}
    if cache is not None:
        try:
            tags = json.loads(cache.read_text())
        except (OSError, ValueError):
            tags = {}
        if f"{url} {ref}" in tags:
            return tags[f"{url} {ref}"]
    local_repo = zephyr is not None and (zephyr / ".git").exists()
    if local_repo and re.fullmatch(r"[0-9a-f]{7,40}", ref):
        full = _git(zephyr, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
        if full:
            return full
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        return ref  # a full commit needs no asking (the build fetches it)
    local = (
        _git(zephyr, "rev-parse", "--verify", "-q", f"refs/tags/{ref}^{{commit}}")
        if local_repo
        else None
    )
    if local:
        return local
    if not url:
        return None
    out = _git(zephyr, "ls-remote", url, ref, f"{ref}^{{}}", timeout=60)
    if not out:
        return None
    found: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, name = line.partition("\t")
        found[name] = sha
    for name in (f"refs/tags/{ref}^{{}}", f"refs/tags/{ref}"):
        if name in found:
            if cache is not None:
                tags[f"{url} {ref}"] = found[name]
                cache.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache.with_suffix(".tmp")
                tmp.write_text(json.dumps(tags, indent=1, sort_keys=True))
                tmp.replace(cache)
            return found[name]
    if f"refs/heads/{ref}" in found:
        return found[f"refs/heads/{ref}"]
    return next(iter(found.values()), None)


def zephyr_problem(
    want: ZephyrEnv, env: Ambient, project_root: Path, ref_cache: Path | None = None
) -> str | None:
    """Why this workspace isn't the Zephyr the plan names, or None when it is."""
    if want.manifest is not None:
        wanted = (project_root / want.manifest).resolve()
        from jigworks.build.provenance import run_quiet

        mpath = run_quiet([tool("west"), "config", "manifest.path"], cwd=env.path)
        mfile = run_quiet([tool("west"), "config", "manifest.file"], cwd=env.path) or "west.yml"
        actual = (env.path / mpath / mfile).resolve() if mpath else None
        if actual != wanted:
            return (
                f"the plan names manifest {want.manifest}, but the west workspace at {env.path} "
                f"uses {actual or 'another manifest'}"
            )
        return None
    zephyr = env.lock["projects"].get("zephyr") or {}
    have = zephyr.get("revision", "")
    zpath = env.zephyr_dir
    if have and want.version in (_git(zpath, "tag", "--points-at", have) or "").split():
        commit: str | None = have  # a tag of the checked-out commit: no need to ask the remote
    else:
        commit = resolve_ref(zpath, zephyr.get("url", ""), want.version or "", ref_cache)
    if commit is None:
        return f"can't resolve Zephyr {want.version!r} (not a tag, branch or commit of {zephyr.get('url') or 'zephyr'})"
    if commit != have:
        return (
            f"the plan wants Zephyr {want.version} ({commit[:12]}), but the west workspace at "
            f"{env.path} has {env.lock.get('version')} ({have[:12]})"
        )
    missing = [p for p in want.projects or [] if p not in env.lock["projects"]]
    if missing:
        return f"the west workspace at {env.path} doesn't have {', '.join(missing)}"
    return None


# ------------------------------------------------------------------------------------ ESP-IDF


def idf_ambient(root: Path) -> Ambient:
    from jigworks.build.systems import idf_version

    lock = {
        "version": idf_version(root),
        "commit": _git(root, "rev-parse", "HEAD"),
        "tools": _file_sha(root / "tools" / "tools.json"),
        "requirements": _file_sha(root / "tools" / "requirements" / "requirements.core.txt"),
    }
    return Ambient("esp-idf", root, lock)


def idf_problem(want: str, env: Ambient) -> str | None:
    have = env.lock.get("version") or ""
    w = want.removeprefix("v")
    if have == w or have.startswith(w + "."):
        return None
    return f"the plan wants ESP-IDF {want}, but the one at {env.path} is v{have or '?'}"


# ---------------------------------------------------------------------------- instances


ADOPTED = "adopted.json"


def adopted(envs_dir: Path) -> list[dict[str, str]]:
    """Workspaces registered with ``jigworks env adopt``: ``[{kind, path}]``."""
    try:
        data = json.loads((envs_dir / ADOPTED).read_text())
    except (OSError, ValueError):
        return []
    return [e for e in data if isinstance(e, dict) and e.get("kind") in KINDS and e.get("path")]


def _save_adopted(envs_dir: Path, entries: list[dict[str, str]]) -> None:
    envs_dir.mkdir(parents=True, exist_ok=True)
    tmp = envs_dir / f"{ADOPTED}.tmp"
    tmp.write_text(json.dumps(entries, indent=1))
    tmp.replace(envs_dir / ADOPTED)


def kind_of(path: Path) -> str | None:
    """``zephyr`` for a west workspace, ``esp-idf`` for an ESP-IDF checkout."""
    if (path / ".west" / "config").is_file():
        return "zephyr"
    if (path / "tools" / "idf.py").is_file():
        return "esp-idf"
    return None


def instance(kind: str, path: Path, source: str = "adopted") -> Ambient | None:
    """The environment at ``path`` as it is now (its key is recomputed each time: an adopted
    workspace someone updates by hand is simply a different environment)."""
    if kind == "zephyr":
        from jigworks.build.provenance import west_lock

        amb = zephyr_ambient(path, west_lock(path))
    elif (path / "tools" / "idf.py").is_file():
        amb = idf_ambient(path)
    else:
        amb = None
    if amb is not None:
        amb.source = source
    return amb


def adopt(envs_dir: Path, path: Path) -> Ambient:
    path = path.expanduser().resolve()
    kind = kind_of(path)
    if kind is None:
        raise ValueError(f"{path} is neither a west workspace (.west/) nor an ESP-IDF checkout")
    inst = instance(kind, path)
    if inst is None:
        import shutil

        if kind == "zephyr" and shutil.which(tool("west")) is None:
            raise ValueError("west isn't on PATH: it reads the workspace (west manifest --freeze)")
        raise ValueError(f"couldn't read the {kind} environment at {path} (west manifest --freeze)")
    entries = [e for e in adopted(envs_dir) if Path(e["path"]) != path]
    _save_adopted(envs_dir, [*entries, {"kind": kind, "path": str(path)}])
    return inst


def forget(envs_dir: Path, what: str) -> list[str]:
    """Stop using adopted environments, by path or key prefix. Returns the paths forgotten
    (their files are left alone: Jigworks didn't make them)."""
    keep, gone = [], []
    target = Path(what).expanduser().resolve() if "/" in what or what.startswith(".") else None
    for e in adopted(envs_dir):
        hit = Path(e["path"]) == target
        if not hit and target is None:
            inst = instance(e["kind"], Path(e["path"]))
            hit = inst is not None and inst.key.startswith(what)
        (gone if hit else keep).append(e)
    _save_adopted(envs_dir, keep)
    return [e["path"] for e in gone]


# ----------------------------------------------------------------------------------- SDKs


def _vtuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def image_sdk_problem(zephyr: str | None, wants: str, has: str | None, image: str) -> str | None:
    """Why a container image's SDK can't build a Zephyr that asks for ``wants`` (decision 0010:
    the image supplies the toolchain), or None: the same major version will do."""
    if has is None:
        return f"the image {image} has no Zephyr SDK"
    if _vtuple(has)[:1] != _vtuple(wants)[:1]:
        return (
            f"Zephyr {zephyr or '?'} asks for SDK {wants} and the image {image} carries SDK "
            f"{has}: use an image with SDK {_vtuple(wants)[0]}.x, or name a Zephyr that takes "
            f"SDK {has}"
        )
    return None


def zephyr_sdks(extra: list[Path] | None = None) -> list[tuple[str, Path]]:
    """Every Zephyr SDK this machine has: ``(version, dir)``, ``extra`` directories first
    (``<home>/toolchains``), then where the SDK's own setup puts them."""
    import contextlib
    import os

    dirs: list[Path] = []
    for base in [*(extra or []), Path.home(), Path("/opt"), Path("/usr/local")]:
        if base.is_dir():
            dirs += sorted(base.glob("zephyr-sdk-*"))
    if os.environ.get("ZEPHYR_SDK_INSTALL_DIR"):
        dirs.append(Path(os.environ["ZEPHYR_SDK_INSTALL_DIR"]))
    reg = Path.home() / ".cmake" / "packages" / "Zephyr-sdk"
    if reg.is_dir():
        for entry in reg.iterdir():
            with contextlib.suppress(OSError):
                dirs.append(Path(entry.read_text().strip()).parent.parent)
    found: dict[Path, str] = {}
    for d in dirs:
        version = _read(d / "sdk_version")
        if version and d.resolve() not in found:
            found[d.resolve()] = version
    return [(v, d) for d, v in found.items()]


def pick_sdk(wanted: str | None, sdks: list[tuple[str, Path]]) -> tuple[str, Path] | None:
    """The SDK for a Zephyr that asks for ``wanted``: that version, else the newest with the same
    major (Zephyr refuses another major)."""
    if not wanted:
        return None
    exact = [s for s in sdks if s[0] == wanted]
    if exact:
        return exact[0]
    same = [s for s in sdks if _vtuple(s[0])[:1] == _vtuple(wanted)[:1]]
    return max(same, key=lambda s: _vtuple(s[0])) if same else None


# --------------------------------------------------------------------------------- per plan


def wanted(build: Build, plan: Plan) -> tuple[str, str | None] | None:
    """(kind, what the plan names) for a build of a framework, None for others."""
    if build.command is not None:
        return None
    if build.system == "zephyr":
        z = zephyr_env(build.zephyr if build.zephyr is not None else plan.defaults.zephyr)
        return "zephyr", z.describe() if z else None
    if build.system == "esp-idf":
        return "esp-idf", build.esp_idf or plan.defaults.esp_idf
    return None


@dataclass
class Resolution:
    environments: dict[str, EnvironmentRecord]  # key -> what this run builds against
    by_build: dict[str, str]  # build id -> key
    problems: list[str]
    unfound: dict[str, list[str]] = field(default_factory=dict)  # kind -> builds, none found
    # build id -> what the build runs with: variables (ZEPHYR_BASE, the SDK, BabbleSim, IDF_PATH)
    # and the west workspace to run west in; empty for builds that keep the ambient one as is
    env_vars: dict[str, dict[str, str]] = field(default_factory=dict)
    workspaces: dict[str, Path] = field(default_factory=dict)
    sdks: dict[str, str] = field(default_factory=dict)  # build id -> SDK version picked


def build_vars(inst: Ambient, sdk: Path | None, idf_tools: Path | None = None) -> dict[str, str]:
    """What a build of this environment runs with."""
    venv = inst.path / ".jigworks" / "venv"
    out: dict[str, str] = {}
    if (venv / "bin" / "python").exists():
        # a built Zephyr's own Python (its requirements, its west): Zephyr's CMake uses the
        # interpreter west runs in. The engine puts venv/bin first on PATH.
        out["JIGWORKS_VENV"] = str(venv)
    if inst.kind == "esp-idf":
        out["IDF_PATH"] = str(inst.path)
        if idf_tools is not None:
            out["IDF_TOOLS_PATH"] = str(idf_tools)
        return out
    out["ZEPHYR_BASE"] = str(inst.zephyr_dir)
    if sdk is not None:
        out["ZEPHYR_SDK_INSTALL_DIR"] = str(sdk)
    bsim = inst.path / "tools" / "bsim"
    if (bsim / "components" / "common" / "Makefile").is_file():
        out["BSIM_COMPONENTS_PATH"] = str(bsim / "components")
        out["BSIM_OUT_PATH"] = str(bsim)
    return out


class Maker(Protocol):
    """Builds what's missing (``instances.Maker``); resolution works without one too."""

    def zephyr(
        self, want: ZephyrEnv, project_root: Path, bsim: bool, seeds: list[Path]
    ) -> Ambient: ...
    def zephyr_lock(self, rec: EnvironmentRecord, bsim: bool, seeds: list[Path]) -> Ambient: ...
    def esp_idf(self, want: str, chips: set[str]) -> Ambient: ...
    def sdk(self, version: str, inst: Ambient, targets: list[str]) -> Path: ...
    def toolchains_ok(self, sdk: Path, inst: Ambient, targets: list[str]) -> None: ...
    def built(self) -> list[Ambient]: ...
    def idf_tools(self) -> Path: ...


def _is_bsim(target: str) -> bool:
    return "bsim" in target.split("/")[0]


def resolve(
    plan: Plan,
    builds: list[Build],
    project_root: Path,
    *,
    zephyr_workspace: Path | None,
    west_freeze: str | None,
    idf_root: Path | None,
    ref_cache: Path | None = None,
    envs_dir: Path | None = None,
    host_builds: set[str] | None = None,
    sdk_dirs: list[Path] | None = None,
    maker: Maker | None = None,
    pins: dict[str, EnvironmentRecord] | None = None,
    image_sdks: dict[str, tuple[str, str]] | None = None,
) -> Resolution:
    """Choose each selected build's environment.

    - The plan names none: the ambient one, as before environments.
    - It names one: the first match among the ambient, the adopted (``envs_dir``) and the
      built ones; with a ``maker``, one is built when none matches.
    - ``pins`` (repro): exactly that environment, by key; rebuilt from its lock if it's gone.

    A host build of a named Zephyr gets the SDK that Zephyr asks for (``sdk_dirs`` first;
    installed by the ``maker`` if none of that major is there); a container build its image's.
    ``image_sdks`` (build id -> the SDK its image declares, and the image): a Zephyr that asks
    for another SDK is refused before the ``maker`` builds it, when the SDK it asks for is
    known beforehand (a pin's lock, or the git store)."""
    from jigworks.build.instances import InstanceError

    res = Resolution({}, {}, [])
    problems: dict[str, list[str]] = {}  # problem -> builds
    image_sdks = image_sdks or {}

    def _refuse_early(build_id: str, zephyr: str | None, wants: str | None) -> None:
        if build_id in image_sdks and wants:
            has, image = image_sdks[build_id]
            problem = image_sdk_problem(zephyr, wants, has, image)
            if problem is not None:
                raise InstanceError(problem + " (found before building the environment)")

    pools: dict[str, list[Ambient]] = {}
    sdks: list[tuple[str, Path]] | None = None
    pin = (plan.defaults.toolchain or "").partition("@")
    pins = pins or {}

    def pool(kind: str) -> list[Ambient]:
        if kind not in pools:
            found: list[Ambient] = []
            if kind == "zephyr" and zephyr_workspace is not None:
                amb = zephyr_ambient(zephyr_workspace, west_freeze)
                found += [amb] if amb else []
            elif kind == "esp-idf" and idf_root is not None:
                found.append(idf_ambient(idf_root))
            seen = {a.path.resolve() for a in found}
            for e in adopted(envs_dir) if envs_dir is not None else []:
                p = Path(e["path"])
                if e["kind"] == kind and p.resolve() not in seen and p.exists():
                    inst = instance(kind, p)
                    if inst is not None:
                        found.append(inst)
                        seen.add(p.resolve())
            for inst in maker.built() if maker is not None else []:
                if inst.kind == kind and inst.path.resolve() not in seen:
                    found.append(inst)
            pools[kind] = found
        return pools[kind]

    def check(want: ZephyrEnv | str, c: Ambient, bsim: bool) -> str | None:
        if isinstance(want, ZephyrEnv):
            problem = zephyr_problem(want, c, project_root, ref_cache)
            if problem is None and bsim and not (c.path / "tools" / "bsim" / "components").is_dir():
                problem = f"the west workspace at {c.path} has no BabbleSim (tools/bsim)"
            return problem
        return idf_problem(want, c)

    for b in builds:
        w = wanted(b, plan)
        if w is None:
            continue
        kind, described = w
        bsim = kind == "zephyr" and any(_is_bsim(t) for t in b.targets)
        want: ZephyrEnv | str | None = (
            zephyr_env(b.zephyr if b.zephyr is not None else plan.defaults.zephyr)
            if kind == "zephyr"
            else (b.esp_idf or plan.defaults.esp_idf)
        )
        cands = pool(kind)
        chosen: Ambient | None = None
        try:
            if b.id in pins:
                key = pins[b.id].key
                chosen = next((c for c in cands if c.key == key), None)
                if chosen is None:
                    if maker is None or kind != "zephyr":
                        raise InstanceError(f"environment {key} isn't on this machine")
                    _refuse_early(b.id, pins[b.id].lock.get("version"), pins[b.id].lock.get("sdk"))
                    chosen = maker.zephyr_lock(pins[b.id], bsim, [c.path for c in cands])
                    cands.append(chosen)
                    if chosen.key != key:
                        raise InstanceError(
                            f"rebuilt environment {key} from its lock, but it came out as "
                            f"{chosen.key}"
                        )
                described = described or pins[b.id].wanted
            elif want is None:
                chosen = next((c for c in cands if c.source == "ambient"), None)
                if chosen is None:
                    res.unfound.setdefault(kind, []).append(b.id)
                    continue
            else:
                why: list[str] = []
                for c in cands:
                    problem = check(want, c, bsim)
                    if problem is None:
                        chosen = c
                        break
                    why.append(problem)
                if chosen is None and maker is not None:
                    if isinstance(want, ZephyrEnv) and b.id in image_sdks:
                        wanted_sdk = getattr(maker, "wanted_sdk", None)
                        _refuse_early(b.id, want.version, wanted_sdk(want) if wanted_sdk else None)
                    made = (
                        maker.zephyr(want, project_root, bsim, [c.path for c in cands])
                        if isinstance(want, ZephyrEnv)
                        else maker.esp_idf(want, set(b.targets))
                    )
                    problem = check(want, made, bsim)
                    if problem is not None:
                        raise InstanceError(f"built {made.path}, but {problem}")
                    cands.append(made)
                    chosen = made
                if chosen is None:
                    if not cands:
                        msg = f"wants {kind} {described}, but none was found here"
                        res.unfound.setdefault(kind, []).append(b.id)
                    else:
                        msg = why[0] + (
                            f" (and {len(why) - 1} other environments don't match either)"
                            if len(why) > 1
                            else ""
                        )
                    problems.setdefault(
                        msg + "; adopt one that does (jigworks env adopt <path>) or let "
                        "Jigworks build it (environments.build: auto)",
                        [],
                    ).append(b.id)
                    continue
            if kind == "esp-idf" and chosen.source == "built" and maker is not None:
                maker.esp_idf(
                    want if isinstance(want, str) else str(chosen.lock.get("version") or ""),
                    set(b.targets),
                )
            sdk_dir: Path | None = None
            if (
                kind == "zephyr"
                and (want is not None or b.id in pins)
                and (host_builds is None or b.id in host_builds)
                and chosen.lock.get("sdk")
            ):
                if sdks is None:
                    sdks = zephyr_sdks(sdk_dirs)
                picked = pick_sdk(chosen.lock["sdk"], sdks)
                if picked is None and maker is not None:
                    path = maker.sdk(chosen.lock["sdk"], chosen, b.targets)
                    picked = (chosen.lock["sdk"], path)
                    sdks.append(picked)
                if picked is None:
                    problems.setdefault(
                        f"Zephyr {chosen.lock.get('version')} asks for SDK {chosen.lock['sdk']} "
                        "and no SDK of that major version is installed: west sdk install "
                        f"--version {chosen.lock['sdk']} -b <dir>",
                        [],
                    ).append(b.id)
                    continue
                if pin[0] == "zephyr-sdk" and pin[2] and pin[2] != picked[0]:
                    problems.setdefault(
                        f"toolchain zephyr-sdk@{pin[2]} pinned, but Zephyr "
                        f"{chosen.lock.get('version')} gets SDK {picked[0]}",
                        [],
                    ).append(b.id)
                    continue
                if maker is not None:
                    maker.toolchains_ok(picked[1], chosen, b.targets)
                sdk_dir = picked[1]
                res.sdks[b.id] = picked[0]
        except InstanceError as e:
            problems.setdefault(str(e), []).append(b.id)
            continue
        res.by_build[b.id] = chosen.key
        if chosen.source == "built":
            from jigworks.build.instances import touch

            touch(chosen.path)  # in use: retention counts from here
        if want is not None or chosen.source != "ambient" or b.id in pins:
            res.env_vars[b.id] = build_vars(
                chosen,
                sdk_dir,
                maker.idf_tools() if maker is not None and chosen.source == "built" else None,
            )
            if kind == "zephyr":
                res.workspaces[b.id] = chosen.path
        rec = res.environments.get(chosen.key)
        if rec is None or (rec.wanted is None and described is not None):
            res.environments[chosen.key] = chosen.record(described)
    res.problems = [
        f"{'build' if len(ids) == 1 else 'builds'} {', '.join(ids)}: {problem}"
        for problem, ids in problems.items()
    ]
    return res


# ------------------------------------------------------------------------------- the store


def remember(locks_dir: Path, env: EnvironmentRecord) -> Path:
    """Keep the lock under ``<home>/envs/locks/<key>.json`` so ``env diff`` finds it by key."""
    locks_dir.mkdir(parents=True, exist_ok=True)
    path = locks_dir / f"{env.key}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(env.model_dump_json(indent=2))
    tmp.replace(path)
    return path


def known(locks_dir: Path) -> list[EnvironmentRecord]:
    out = []
    for p in sorted(locks_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            out.append(EnvironmentRecord.model_validate_json(p.read_text()))
        except (OSError, ValueError):
            continue
    return out


def find(locks_dir: Path, prefix: str) -> list[EnvironmentRecord]:
    return [e for e in known(locks_dir) if e.key.startswith(prefix)]


def summary(env: EnvironmentRecord) -> str:
    lock = env.lock
    if env.kind == "zephyr":
        n = len(lock.get("projects") or {})
        return f"Zephyr {lock.get('version') or '?'}, SDK {lock.get('sdk') or '?'}, {n} projects"
    return f"ESP-IDF v{lock.get('version') or '?'} ({(lock.get('commit') or '?')[:12]})"


def diff(a: EnvironmentRecord, b: EnvironmentRecord) -> list[str]:
    """What changed from ``a`` to ``b``, one line each."""
    if a.kind != b.kind:
        return [f"different kinds: {a.kind} and {b.kind}"]
    lines: list[str] = []
    la, lb = a.lock, b.lock
    for name in ("version", "commit", "sdk", "tools", "requirements"):
        va, vb = la.get(name), lb.get(name)
        if va != vb:
            label = {"sdk": "SDK", "tools": "tools.json"}.get(name, name)
            if name in ("requirements", "tools"):
                lines.append(f"{label}: changed")
            else:
                lines.append(f"{label}: {va} -> {vb}")
    pa, pb = la.get("projects") or {}, lb.get("projects") or {}
    for name in sorted(set(pa) | set(pb)):
        if name not in pa:
            lines.append(f"+ {name} {pb[name]['revision'][:12]}")
        elif name not in pb:
            lines.append(f"- {name} {pa[name]['revision'][:12]}")
        elif pa[name]["revision"] != pb[name]["revision"]:
            lines.append(f"~ {name} {pa[name]['revision'][:12]} -> {pb[name]['revision'][:12]}")
        elif pa[name]["url"] != pb[name]["url"]:
            lines.append(f"~ {name} url {pa[name]['url']} -> {pb[name]['url']}")
    return lines
