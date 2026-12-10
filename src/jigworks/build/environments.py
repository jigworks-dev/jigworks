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
from typing import Any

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


def _git(repo: Path, *args: str, timeout: float = 30) -> str | None:
    from jigworks.build.provenance import run_quiet

    return run_quiet(["git", "-C", str(repo), *args], timeout=timeout)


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
    """An environment found on this machine, not made by Jigworks."""

    kind: str
    path: Path
    lock: dict[str, Any]
    freeze: str | None = None  # Zephyr: the frozen manifest, for the record's west_lock

    @property
    def key(self) -> str:
        return key_of(self.kind, self.lock)

    def record(self, wanted: str | None = None) -> EnvironmentRecord:
        return EnvironmentRecord(
            kind=self.kind,  # type: ignore[arg-type]
            key=self.key,
            source="ambient",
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
        "projects": {n: {"url": p["url"], "revision": p["revision"]} for n, p in projects.items()},
    }
    return Ambient("zephyr", workspace, lock, freeze)


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip() or None
    except OSError:
        return None


def resolve_ref(zephyr: Path, url: str, ref: str, cache: Path | None = None) -> str | None:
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
    if re.fullmatch(r"[0-9a-f]{7,40}", ref):
        full = _git(zephyr, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
        if full:
            return full
    local = _git(zephyr, "rev-parse", "--verify", "-q", f"refs/tags/{ref}^{{commit}}")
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
                f"uses {actual or 'another manifest'}. Check the app out as the workspace's "
                "manifest repository (west init -l), or wait for several environments per "
                "machine (decision 0010, M4d step 2)"
            )
        return None
    zephyr = env.lock["projects"].get("zephyr") or {}
    have = zephyr.get("revision", "")
    zpath = env.path / "zephyr"
    for name, p in parse_freeze(env.freeze or "", env.path).items():
        if name == "zephyr":
            zpath = env.path / p["path"]
    if have and want.version in (_git(zpath, "tag", "--points-at", have) or "").split():
        commit: str | None = have  # a tag of the checked-out commit: no need to ask the remote
    else:
        commit = resolve_ref(zpath, zephyr.get("url", ""), want.version or "", ref_cache)
    if commit is None:
        return f"can't resolve Zephyr {want.version!r} (not a tag, branch or commit of {zephyr.get('url') or 'zephyr'})"
    if commit != have:
        return (
            f"the plan wants Zephyr {want.version} ({commit[:12]}), but the west workspace at "
            f"{env.path} has {env.lock.get('version')} ({have[:12]}). Several environments per "
            "machine come with decision 0010's M4d step 2"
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
    return (
        f"the plan wants ESP-IDF {want}, but the one at {env.path} is v{have or '?'}. Several "
        "environments per machine come with decision 0010's M4d step 2"
    )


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
    environments: dict[str, EnvironmentRecord]  # kind -> what this run builds against
    by_build: dict[str, str]  # build id -> key
    problems: list[str]
    unfound: dict[str, list[str]] = field(default_factory=dict)  # kind -> builds, none found


def resolve(
    plan: Plan,
    builds: list[Build],
    project_root: Path,
    *,
    zephyr_workspace: Path | None,
    west_freeze: str | None,
    idf_root: Path | None,
    ref_cache: Path | None = None,
) -> Resolution:
    """The ambient environments the selected builds use, checked against what the plan names."""
    envs: dict[str, EnvironmentRecord] = {}
    by_build: dict[str, str] = {}
    problems: dict[str, list[str]] = {}  # problem -> builds
    unfound: dict[str, list[str]] = {}
    ambient: dict[str, Ambient | None] = {}
    for b in builds:
        w = wanted(b, plan)
        if w is None:
            continue
        kind, _ = w
        if kind not in ambient:
            if kind == "zephyr":
                ambient[kind] = (
                    zephyr_ambient(zephyr_workspace, west_freeze)
                    if zephyr_workspace is not None
                    else None
                )
            else:
                ambient[kind] = idf_ambient(idf_root) if idf_root is not None else None
        env = ambient[kind]
        if kind == "zephyr":
            want = zephyr_env(b.zephyr if b.zephyr is not None else plan.defaults.zephyr)
        else:
            want = b.esp_idf or plan.defaults.esp_idf  # type: ignore[assignment]
        if env is None:
            if want is not None:
                problems.setdefault(f"wants {kind} {w[1]}, but none was found here", []).append(
                    b.id
                )
            unfound.setdefault(kind, []).append(b.id)
            continue
        problem = None
        if isinstance(want, ZephyrEnv):
            problem = zephyr_problem(want, env, project_root, ref_cache)
        elif isinstance(want, str):
            problem = idf_problem(want, env)
        if problem:
            problems.setdefault(problem, []).append(b.id)
        by_build[b.id] = env.key
        if kind not in envs or (envs[kind].wanted is None and w[1] is not None):
            envs[kind] = env.record(w[1])
    grouped = [
        f"{'build' if len(ids) == 1 else 'builds'} {', '.join(ids)}: {problem}"
        for problem, ids in problems.items()
    ]
    return Resolution(envs, by_build, grouped, unfound)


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
