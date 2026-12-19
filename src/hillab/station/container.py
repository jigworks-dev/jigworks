"""A container engine's command line (Docker or Podman), for container runtimes (decision 0008).

HIL Lab doesn't run inside the container: it runs a build tool or a simulator there, through
the engine's client. Paths are mounted at the same place inside, so build directories,
artifacts and attachments need no translation (this needs a local engine). Environment values
go to the client process and the command line names only the variables (``-e NAME``), so a
value never shows in ``ps``. Every container is labelled with its owner, which the cleanup of a
dead owner's containers finds them by.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Protocol

from hillab.plan.models import ContainerRuntime


class EngineKind(Protocol):
    """What differs between engines whose command line is Docker's (``run``, ``exec``, ``ps``,
    ``image inspect``, ``build``, ``rm``): only these. Another such engine (nerdctl, say) is one
    class here and an entry in ``KINDS``; the plan's ``runtime.engine`` accepts any name in
    ``KINDS``."""

    name: str
    rootless_format: str  # ``info --format``: says whether the engine runs rootless
    arch_format: str  # ``info --format``: the architecture it runs natively

    def is_rootless(self, info: str) -> bool:
        """From ``info --format rootless_format``'s output."""
        ...

    def registry_config_argv(self, cli: str, image: str) -> list[str] | None:
        """A command printing the image's config from its registry as JSON (an index: one per
        platform), without pulling layers; None if the engine can't."""
        ...


def _says_rootless(info: str) -> bool:
    out = info.strip().lower()
    return "rootless" in out or out == "true"


class Docker:
    name = "docker"
    rootless_format = "{{json .SecurityOptions}}"  # name=rootless among them
    arch_format = "{{.Architecture}}"

    def is_rootless(self, info: str) -> bool:
        return _says_rootless(info)

    def registry_config_argv(self, cli: str, image: str) -> list[str] | None:
        return [cli, "buildx", "imagetools", "inspect", image, "--format", "{{json .Image}}"]


class Podman:
    name = "podman"
    rootless_format = "{{.Host.Security.Rootless}}"  # true or false
    arch_format = "{{.Host.Arch}}"

    def is_rootless(self, info: str) -> bool:
        return _says_rootless(info)

    def registry_config_argv(self, cli: str, image: str) -> list[str] | None:
        return None  # read from the local image once pulled


KINDS: dict[str, EngineKind] = {k.name: k for k in (Docker(), Podman())}
ENGINES = tuple(KINDS)  # in the order one is looked for on PATH
DERIVED_HOME = "/home/hillab"
DERIVED_FORMAT = "4"  # bump when the derived image's Dockerfile changes
LABEL = "dev.hillab"  # label prefix: dev.hillab.owner, dev.hillab.attempt


class RuntimeUnavailable(Exception):
    """No engine to run the container runtime with."""


class ContainerEngine:
    def __init__(
        self, runtime: ContainerRuntime, which: Callable[[str], str | None] = shutil.which
    ):
        names = (runtime.engine,) if runtime.engine else ENGINES
        found = next(((n, p) for n in names if (p := which(n))), None)
        if found is None:
            raise RuntimeUnavailable(
                f"container runtime {runtime.image}: {' or '.join(names)} not found on PATH"
            )
        self.name, self.cli = found
        if self.name not in KINDS:
            raise RuntimeUnavailable(
                f"container runtime {runtime.image}: unknown engine {self.name!r} "
                f"(known: {', '.join(ENGINES)})"
            )
        self.image = runtime.image
        self.base_image = runtime.image  # the plan's, before anything is derived from it
        self._rootless: bool | None = None
        self.home = "/tmp"  # HOME for a --user container (a derived image has its own)

    @property
    def kind(self) -> EngineKind:
        """What this engine does its own way (``KINDS``)."""
        return KINDS[self.name]

    @property
    def rootless(self) -> bool:
        """A rootless engine (rootless Docker, Podman as a user): root in the container is the
        calling user already, so ``--user`` would map files to a sub-uid instead."""
        if self._rootless is None:
            res = subprocess.run(
                [self.cli, "info", "--format", self.kind.rootless_format],
                capture_output=True,
                text=True,
                check=False,
            )
            self._rootless = res.returncode == 0 and self.kind.is_rootless(res.stdout)
        return self._rootless

    @property
    def maps_user(self) -> bool:
        """Processes run as the caller's uid (rootful Linux), not as the container's root."""
        return sys.platform.startswith("linux") and not self.rootless

    @property
    def uid(self) -> int:
        """The uid processes in the container run as."""
        return os.getuid() if self.maps_user else 0

    def _common(
        self,
        cwd: Path | None,
        env: Iterable[str],
        mounts: Iterable[Path],
        labels: Mapping[str, str],
        root: bool = False,
        entry_user: bool = False,
        ro_mounts: Mapping[Path, str] | None = None,
    ) -> list[str]:
        out: list[str] = []
        for k, v in sorted(labels.items()):
            out += ["--label", f"{LABEL}.{k}={v}"]
        for m in sorted({Path(p).resolve() for p in mounts}):
            out += ["-v", f"{m}:{m}"]
        # read-only, where the container sees it (an attempt's secrets: decision 0016)
        for host, inside in sorted((ro_mounts or {}).items()):
            out += ["-v", f"{Path(host).resolve()}:{inside}:ro"]
        if entry_user:
            # the image's entrypoint switches to the user itself (the kas image: root, then a
            # user "builder" given the caller's ids), as kas-container runs it
            out += [
                "--user",
                "0:0",
                "-e",
                f"USER_ID={os.getuid()}",
                "-e",
                f"GROUP_ID={os.getgid()}",
            ]
        elif root:
            out += ["--user", "0:0"]  # in a container started as the user: network setup
        elif self.maps_user:
            # files written to the mounts belong to the user, not root; such a user has no
            # passwd entry, so no home. (Docker Desktop and Podman machine map ownership
            # themselves, and root keeps its home, where an image may have registered things:
            # the Zephyr SDK's CMake package.)
            out += ["--user", f"{os.getuid()}:{os.getgid()}", "-e", f"HOME={self.home}"]
        for name in sorted(set(env)):
            out += ["-e", name]
        if cwd is not None:
            out += ["-w", str(Path(cwd).resolve())]
        return out

    def run_argv(
        self,
        argv: list[str],
        *,
        cwd: Path | None = None,
        env: Iterable[str] = (),
        mounts: Iterable[Path] = (),
        labels: Mapping[str, str] | None = None,
        name: str | None = None,
        interactive: bool = False,
        entry_user: bool = False,
        cpus: float | None = None,
        memory: str | None = None,
        ro_mounts: Mapping[Path, str] | None = None,
    ) -> list[str]:
        """``argv`` in a new container removed when it exits. ``env`` names variables whose
        values the caller gives the client process (``-e NAME``: a value never goes on a
        command line); ``cpus`` and ``memory`` cap it; ``ro_mounts`` maps host paths to
        read-only paths inside."""
        head = [self.cli, "run", "--rm"]
        if interactive:
            head.append("-i")
        if name:
            head += ["--name", name]
        if cpus:
            head += ["--cpus", f"{cpus:g}"]
        if memory:
            head += ["--memory", memory, "--memory-swap", memory]
        common = self._common(
            cwd, env, mounts, labels or {}, entry_user=entry_user, ro_mounts=ro_mounts
        )
        return head + common + [self.image, *argv]

    def start(
        self,
        name: str,
        *,
        mounts: Iterable[Path] = (),
        labels: Mapping[str, str] | None = None,
        caps: Iterable[str] = (),
        devices: Iterable[str] = (),
    ) -> None:
        """A long-lived container that processes are ``exec``'d in (one per attempt)."""
        argv = [self.cli, "run", "-d", "--name", name, "--init"]
        for c in caps:
            argv += ["--cap-add", c]
        for d in devices:
            argv += ["--device", d]
        argv += self._common(None, (), mounts, labels or {})
        argv += ["--entrypoint", "sleep", self.image, "infinity"]
        res = subprocess.run(argv, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise RuntimeUnavailable(
                f"{self.name} could not start {self.image}: {_last_line(res.stderr)}"
            )

    def exec_argv(
        self,
        name: str,
        argv: list[str],
        *,
        cwd: Path | None = None,
        env: Iterable[str] = (),
        interactive: bool = True,
        root: bool = False,
    ) -> list[str]:
        head = [self.cli, "exec"] + (["-i"] if interactive else [])
        return head + self._common(cwd, env, (), {}, root=root) + [name, *argv]

    def with_requirements(self, requirements: Path) -> str:
        """Use an image derived from this one with ``requirements`` (a pip requirements file:
        a workspace's own Python packages, which the published images can't carry)."""
        return self.derive(requirements=requirements)

    def derive(
        self,
        requirements: Path | None = None,
        packages: Iterable[str] = (),
        wheel: Path | None = None,
    ) -> str:
        """Use an image derived from this one with what the consumer adds (decision 0008): a
        workspace's Python ``requirements``, and Debian ``packages`` (the tools a simulated
        network needs). Built once per (image, additions), tagged by their hash, and reused.
        Returns the derived image's id; later ``run_argv``/``start`` use it."""
        pkgs = sorted(set(packages))
        digest = hashlib.sha256(DERIVED_FORMAT.encode() + b"\0" + self.image.encode())
        digest.update(b"\0" + (requirements.read_bytes() if requirements else b""))
        digest.update(b"\0" + " ".join(pkgs).encode())
        if wheel is not None:  # a sandbox's HIL Lab (decision 0015): its exact content
            digest.update(b"\0" + hashlib.sha256(wheel.read_bytes()).digest())
        tag = f"hillab-runtime:{digest.hexdigest()[:16]}"
        found = self._image_id(tag)
        if found is None:
            base = self.image
            if base.startswith("sha256:"):
                # BuildKit reads FROM sha256:... as a registry name: a local image (built
                # here, never pushed) is a base only by a local tag
                base = f"hillab-runtime-base:{base.removeprefix('sha256:')[:16]}"
                subprocess.run(
                    [self.cli, "tag", self.image, base], capture_output=True, check=False
                )
            what = [
                x
                for x in (
                    requirements.name if requirements else "",
                    " ".join(pkgs),
                    wheel.name if wheel else "",
                )
                if x
            ]
            lines = [f"# derived by HIL Lab: {self.image} + {' + '.join(what)}", f"FROM {base}"]
            # an image that runs as its own user (the kas image's builder) installs as root:
            # pip would put HIL Lab in that user's ~/.local, which a job's uid doesn't read, and
            # couldn't remove the files COPY leaves root's. Its user is restored at the end.
            user = self._image_user(base)
            as_user = user not in (None, "", "root", "0", "0:0")
            if as_user:
                lines.append("USER root")
            if pkgs:
                lines.append(
                    # an image tracking a suite (stable) may carry lists from before it
                    # moved on: take the codename it has now
                    "RUN apt-get update --allow-releaseinfo-change"
                    " && apt-get install -y --no-install-recommends "
                    f"{' '.join(pkgs)} && rm -rf /var/lib/apt/lists/*"
                )
            with tempfile.TemporaryDirectory(prefix="hl-runtime-") as ctx:
                if requirements is not None:
                    shutil.copyfile(requirements, Path(ctx) / "requirements.txt")
                    lines += [
                        "COPY requirements.txt /tmp/hillab-requirements.txt",
                        "RUN pip install --no-cache-dir -r /tmp/hillab-requirements.txt"
                        " && rm /tmp/hillab-requirements.txt",
                    ]
                if wheel is not None:
                    shutil.copyfile(wheel, Path(ctx) / wheel.name)
                    lines += [
                        f"COPY {wheel.name} /tmp/{wheel.name}",
                        # PEP 668 images refuse a system install without the flag; older pips
                        # don't know it. A dependency Debian installed (the kas image's
                        # typing_extensions) has no pip record to uninstall: then pip installs
                        # its own beside it, in /usr/local, which comes first.
                        f"RUN (python3 -m pip install --no-cache-dir --break-system-packages"
                        f" /tmp/{wheel.name} || python3 -m pip install --no-cache-dir"
                        f" --break-system-packages --ignore-installed /tmp/{wheel.name}"
                        f" || python3 -m pip install --no-cache-dir"
                        f" /tmp/{wheel.name}) && rm /tmp/{wheel.name}",
                    ]
                # a home any user can read, with what the image registered for root (the
                # Zephyr SDK's CMake package): on Linux processes run as the caller's uid
                lines.append(
                    f"RUN mkdir -p {DERIVED_HOME}"
                    f" && if [ -d /root/.cmake ]; then cp -a /root/.cmake {DERIVED_HOME}/; fi"
                    f" && chmod -R a+rwX {DERIVED_HOME}"
                )
                if as_user:
                    lines.append(f"USER {user}")
                (Path(ctx) / "Dockerfile").write_text("\n".join(lines) + "\n", encoding="utf-8")
                res = subprocess.run(
                    [self.cli, "build", "-q", "-t", tag, ctx],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            found = self._image_id(tag) if res.returncode == 0 else None
            if found is None:
                raise RuntimeUnavailable(
                    f"could not add {' + '.join(what)} to {self.image}: "
                    f"{_last_line(res.stderr) or _last_line(res.stdout)}"
                )
        self.image = found
        self.home = DERIVED_HOME
        return found

    def babblesim(self, components: Path, out_root: Path) -> Path:
        """BabbleSim built in this runtime from a workspace's sources (``components``: its
        ``tools/bsim/components``), as ``*_bsim`` builds and the bsim provider need it: built
        once per (image, the components' revisions) into ``out_root/<key>``, a host directory
        mounted where it is, and reused. The sources aren't written to. Returns the directory
        (``BSIM_OUT_PATH``)."""
        from hillab.util import hostos

        components = components.resolve()
        parts = [self.base_image]
        for d in sorted(p for p in components.iterdir() if p.is_dir()):
            rev = subprocess.run(
                ["git", "-C", str(d), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.strip()
            parts.append(f"{d.name}={rev or int(d.stat().st_mtime)}")
        key = hashlib.sha256("\0".join(parts).encode()).hexdigest()[:16]
        out = out_root.resolve() / key
        done = out / ".hillab-built"
        out_root.mkdir(parents=True, exist_ok=True)
        with (out_root / f"{key}.lock").open("w", encoding="utf-8") as lock:
            hostos.lock(lock.fileno())  # one build at a time; the others wait and reuse
            if done.exists():
                return out
            shutil.rmtree(out, ignore_errors=True)
            out.mkdir()
            env = {"BSIM_OUT_PATH": str(out), "BSIM_COMPONENTS_PATH": str(components)}
            argv = self.run_argv(
                ["make", "-f", str(components / "common" / "Makefile"), "-j4", "everything"],
                cwd=components.parent,  # the Makefile works on components/<name>
                env=env,
                mounts=[components.parent, out],
            )
            res = subprocess.run(
                argv, env=os.environ | env, capture_output=True, text=True, check=False
            )
            if res.returncode != 0 or not (out / "bin" / "bs_2G4_phy_v1").exists():
                (out_root / f"{key}.log").write_text(res.stdout + res.stderr, encoding="utf-8")
                if "'-m32'" in res.stdout + res.stderr:
                    raise RuntimeUnavailable(
                        f"BabbleSim doesn't build in {self.image}: it builds only on x86-64 (each "
                        "library is also built 32-bit, -m32, and its crypto library is OpenSSL "
                        "for i386). Use an amd64 image; on Apple silicon, Docker Desktop runs "
                        f"one under emulation (the whole log: {out_root / f'{key}.log'})"
                    )
                raise RuntimeUnavailable(
                    f"could not build BabbleSim from {components} in {self.image}: "
                    f"{_make_error(res.stdout + res.stderr)} "
                    f"(the whole log: {out_root / f'{key}.log'})"
                )
            done.write_text(self.base_image + "\n", encoding="utf-8")
        return out

    def declared_sdk(self) -> tuple[str, str] | None:
        """The Zephyr SDK the image's config declares, ``(version, where)``, without running
        it: the local image's config, else the registry's (no layers pulled). None when the
        image declares none (``sdk_from_config``) or neither can be read."""
        cfg = self._local_config() or self._registry_config()
        return sdk_from_config(cfg) if cfg else None

    def _local_config(self) -> dict[str, Any] | None:
        res = subprocess.run(
            [self.cli, "image", "inspect", "--format", "{{json .Config}}", self.image],
            capture_output=True,
            text=True,
            check=False,
        )
        return _json_dict(res.stdout) if res.returncode == 0 else None

    def _registry_config(self) -> dict[str, Any] | None:
        argv = self.kind.registry_config_argv(self.cli, self.image)
        if argv is None:
            return None
        try:
            res = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        doc = _json_dict(res.stdout) if res.returncode == 0 else None
        if doc is None:
            return None
        if "config" not in doc:  # an index: one image per platform
            import platform  # the engine runs the host's platform unless the ref names another

            machine = platform.machine().lower()
            arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
            doc = doc.get(f"linux/{arch}") if isinstance(doc.get(f"linux/{arch}"), dict) else None
        cfg = doc.get("config") if doc else None
        return cfg if isinstance(cfg, dict) else None

    def zephyr_sdk(self) -> str | None:
        """The Zephyr SDK version this runtime's image carries (decision 0010: for a container
        build the image supplies the toolchain), or None if it has none. What its config
        declares (``declared_sdk``), else looked up inside it once per image: where
        ``$ZEPHYR_SDK_INSTALL_DIR`` points, CMake's package registry (where the SDK's setup
        registers it), then ``/opt/toolchains`` and ``/opt``."""
        declared = self.declared_sdk()
        if declared is not None:
            return declared[0]
        key = self._image_id(self.image) or self.image
        if key in _IMAGE_SDK:
            return _IMAGE_SDK[key]
        probe = (
            'for d in "$ZEPHYR_SDK_INSTALL_DIR" '
            "$(cat $HOME/.cmake/packages/Zephyr-sdk/* 2>/dev/null) "
            "/opt/toolchains/zephyr-sdk-* /opt/zephyr-sdk-* $HOME/zephyr-sdk-*; do "
            'case "$d" in */cmake) d="${d%/cmake}";; esac; '
            '[ -f "$d/sdk_version" ] && { cat "$d/sdk_version"; exit 0; }; done; exit 3'
        )
        argv = [self.cli, "run", "--rm", "--entrypoint", "sh", self.image, "-c", probe]
        try:
            res = subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise RuntimeUnavailable(f"can't look into {self.image}: {e}") from e
        if res.returncode not in (0, 3):
            raise RuntimeUnavailable(
                f"can't look into {self.image}: {_last_line(res.stderr) or res.returncode}"
            )
        version = (
            res.stdout.strip().splitlines()[0]
            if res.returncode == 0 and res.stdout.strip()
            else None
        )
        _IMAGE_SDK[key] = version
        return version

    def _image_user(self, ref: str) -> str | None:
        """The user an image runs as (``""``: root), pulling it if it isn't here; None if it
        can't be read (the build then fails on its FROM, with the engine's reason)."""
        for pulled in (False, True):
            res = subprocess.run(
                [self.cli, "image", "inspect", "--format", "{{.Config.User}}", ref],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                return res.stdout.strip()
            if not pulled:
                subprocess.run([self.cli, "pull", "-q", ref], capture_output=True, check=False)
        return None

    def _image_id(self, ref: str) -> str | None:
        res = subprocess.run(
            [self.cli, "image", "inspect", "--format", "{{.Id}}", ref],
            capture_output=True,
            text=True,
            check=False,
        )
        out = res.stdout.strip()
        if re.fullmatch(r"[0-9a-f]{64}", out):  # Podman: the bare hex; Docker: sha256:<hex>
            out = "sha256:" + out
        return out if res.returncode == 0 and out.startswith("sha256:") else None

    def remove(self, name: str) -> bool:
        """Remove the container, running or not. False if there was none."""
        res = subprocess.run(
            [self.cli, "rm", "-f", name], capture_output=True, text=True, check=False
        )
        # it prints the name of what it removed; a missing one: nothing, and exit 0 (Docker 29)
        return res.returncode == 0 and name in res.stdout.split()

    def sweep_orphans(self) -> list[str]:
        """Remove HIL Lab' containers whose owner process is gone (an engine or attempt
        killed before its teardown or ledger sweep: a build's ``run --rm`` is in no ledger).
        Returns the names removed."""
        from hillab.station.children import owner_gone

        fmt = (
            f'{{{{.Names}}}}\t{{{{.Label "{LABEL}.owner"}}}}\t{{{{.Label "{LABEL}.owner_start"}}}}'
        )
        try:
            res = subprocess.run(
                [self.cli, "ps", "-a", "--filter", f"label={LABEL}.owner", "--format", fmt],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return []
        removed = []
        for line in res.stdout.splitlines() if res.returncode == 0 else []:
            name, owner, start = ([*line.split("\t"), "", ""])[:3]
            if owner.isdigit() and owner_gone(int(owner), start or None) and self.remove(name):
                removed.append(name)
        return removed

    def labelled(self, **labels: str) -> list[str]:
        """Names of the containers carrying these labels, running or not."""
        argv = [self.cli, "ps", "-a", "--format", "{{.Names}}"]
        for k, v in sorted(labels.items()):
            argv += ["--filter", f"label={LABEL}.{k}={v}"]
        res = subprocess.run(argv, capture_output=True, text=True, check=False)
        return res.stdout.split() if res.returncode == 0 else []


_IMAGE_SDK: dict[str, str | None] = {}  # image id -> its Zephyr SDK version

SDK_LABEL = "org.zephyrproject.sdk.version"
_SDK_DIR = re.compile(r"zephyr-sdk-(\d+\.\d+\.\d+[^/]*)/?$")


def sdk_from_config(cfg: Mapping[str, Any]) -> tuple[str, str] | None:
    """The Zephyr SDK an image's config declares, ``(version, where)``: the label
    ``org.zephyrproject.sdk.version`` (embeddedcontainers), else ``ZSDK_VERSION`` in its
    environment (Zephyr's own CI images), else the version in ``ZEPHYR_SDK_INSTALL_DIR``'s
    directory name (``/opt/toolchains/zephyr-sdk-1.0.1``)."""
    labels = cfg.get("Labels") or {}
    env = dict(e.partition("=")[::2] for e in cfg.get("Env") or [])
    if labels.get(SDK_LABEL):
        return labels[SDK_LABEL].strip(), f"label {SDK_LABEL}"
    if env.get("ZSDK_VERSION"):
        return env["ZSDK_VERSION"].strip(), "ZSDK_VERSION"
    m = _SDK_DIR.search(env.get("ZEPHYR_SDK_INSTALL_DIR", ""))
    if m:
        return m.group(1), "ZEPHYR_SDK_INSTALL_DIR"
    return None


def _json_dict(text: str) -> dict[str, Any] | None:
    import json

    try:
        doc = json.loads(text)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def owner_labels() -> dict[str, str]:
    """Labels naming this process as a container's owner (its start time too: pids are
    reused), for the orphan sweep."""
    from hillab.station.children import process_start

    return {"owner": str(os.getpid()), "owner_start": process_start(os.getpid()) or ""}


# Runs a command in the container, writing its in-container pid to $0 first: killing the
# engine's client doesn't stop what it started, so a stop kills that pid inside.
PID_WRAPPER = 'echo $$ > "$0"; exec "$@"'


def kill_inside(engine: ContainerEngine, name: str, pidfile: Path, grace_s: float = 5) -> None:
    """Stop the process a ``PID_WRAPPER`` command started in container ``name``."""
    try:
        pid = int(pidfile.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return
    script = (
        f"kill -TERM {pid} 2>/dev/null || exit 0; i=0; "
        f"while kill -0 {pid} 2>/dev/null && [ $i -lt {int(grace_s * 10)} ]; do "
        "sleep 0.1; i=$((i+1)); done; "
        f"kill -KILL {pid} 2>/dev/null; true"
    )
    subprocess.run(
        engine.exec_argv(name, ["sh", "-c", script], interactive=False),
        capture_output=True,
        timeout=grace_s + 30,
        check=False,
    )
    pidfile.unlink(missing_ok=True)


def _make_error(text: str) -> str:
    """The error that stopped a make: the last compiler/linker ``error`` line, not make's own
    closing ``*** [target] Error 1``."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    errors = [ln for ln in lines if "error" in ln.lower() and "***" not in ln]
    return (errors or lines or [""])[-1][:300]


def _last_line(text: str) -> str:
    """The line that says what went wrong: the engine's ``ERROR`` line if there is one (Docker
    Desktop ends with a link to its dashboard), else the last."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    errors = [ln for ln in lines if ln.upper().startswith(("ERROR", "ERRO", "ERROR:"))]
    return (errors or lines or [""])[-1][:300]
